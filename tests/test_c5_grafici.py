"""Grafici a occhio del candidato 5: la strategia ritracciata trova gli stessi ritest e i livelli giusti."""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

from agent.backtest import c5_charts
from agent.data.source import Candle
from agent.strategies.support_reclaim import SupportReclaim

P = "XXX/USDT"
DAY0 = date(2024, 1, 1)


def candle(day, o, h, low, c):
    return Candle(P, "1d", datetime(day.year, day.month, day.day, tzinfo=UTC), D(str(o)), D(str(h)), D(str(low)),
                  D(str(c)), D("1000"), True, complete=True)


def series():
    cs = [candle(DAY0 + timedelta(days=i), 100 + i % 3, 104, 99, 100 + i % 3) for i in range(70)]  # S = 100
    d = DAY0 + timedelta(days=70)
    cs += [candle(d, 100, 100, 93, 95),                                    # 1: chiusura sotto S, D = 93
           candle(d + timedelta(days=1), 95, 102, 94, 101),                # 2: riconquista
           candle(d + timedelta(days=2), 101, 104, 101.5, 103)]            # 3: ritest (minimo entro il 2%)
    cs += [candle(d + timedelta(days=3 + i), 103 + i, 105 + i, 102 + i, 104 + i) for i in range(20)]
    return cs, d


def test_tracing_finds_the_same_signals_as_the_frozen_strategy_and_their_dates():
    cs, d = series()
    frozen = SupportReclaim((P,))
    frozen.warmup(cs)
    traced = c5_charts.trace(cs)
    assert [s.day for s in frozen.signals] == sorted(traced) == [d + timedelta(days=2)]
    tr = traced[d + timedelta(days=2)]
    assert tr.signal == frozen.signals[0]
    assert (tr.started, tr.reclaimed, tr.signal.support, tr.signal.deviation_low) == (d, d + timedelta(days=1),
                                                                                       D(100), D(93))
    by_day = {c.open_time.date(): c for c in cs}
    sd = c5_charts.support_day(by_day, d, D(100))
    assert sd is not None and d - timedelta(days=60) <= sd <= d - timedelta(days=11)


def test_page_draws_every_level_and_pick_is_half_winners_and_stable():
    cs, d = series()
    tr = c5_charts.trace(cs)[d + timedelta(days=2)]
    trade = {"pair": P, "signal_day": str(d + timedelta(days=2)), "entry_day": str(d + timedelta(days=3)),
             "exit_day": str(d + timedelta(days=12)), "entry": 103.0, "exit": 112.0, "reason": "30 giorni", "r": 0.8}
    svg = c5_charts.chart(cs, tr, trade)
    for label in ("S 100", "stop 92.07", "obiettivo", "fissa S", "finestra del supporto", ">D<", ">3<", ">5<"):
        assert label in svg
    html = c5_charts.page([(trade, svg)], "c5-x-trade.json")
    assert html.startswith("<!DOCTYPE html>") and "XXX · ingresso" in html and "tentativo nuovo" in html
    trades = [dict(trade, r=r, entry_day=f"2024-0{1 + i % 9}-01") for i, r in enumerate([1, -1, 2, -1, -0.3, 3, 0.5])]
    trades.append(dict(trade, exit_day=None, r=None))
    a, b = c5_charts.pick(trades, 4, "f.json"), c5_charts.pick(trades, 4, "f.json")
    assert a == b and len(a) == 4 and sum(t["r"] > 0 for t in a) == 2 and all(t["r"] is not None for t in a)
