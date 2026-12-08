"""Backtest delle strategie lente: sorgente che salta i minuti inutili, metriche, benchmark, soglie."""
import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.backtest import slow
from agent.backtest.data import Archive, Minute
from agent.backtest.slow_source import SlowSource, daily_candles
from agent.backtest.source import Clock
from agent.data.source import BookTop, Candle, Trade
from agent.models import Target

from test_backtest import Offline, _zip, kline_rows

BTC, ETH = "BTC/USDT", "ETH/USDT"
T0 = datetime(2024, 6, 1, tzinfo=UTC)


def mins(start, n, price=100.0, step=0.0):
    out = []
    for i in range(n):
        p = D(str(round(price + step * i, 4)))
        out.append(Minute(int((start + timedelta(minutes=i)).timestamp() * 1000), p, p + 1, p - 1, p, D(2), D(1)))
    return out


async def collect(src):
    return [ev async for ev in src.events()]


# --- sorgente -------------------------------------------------------------------------------------

def test_daily_candle_at_midnight_and_quiet_minutes_skipped():
    data = mins(T0, 2 * 1440, step=0.01)
    src = SlowSource({BTC: lambda: iter(data)}, {}, Clock(T0))
    evs = asyncio.run(collect(src))
    (c1, c2) = [e for e in evs if isinstance(e, Candle)]
    assert (c1.open_time, c1.open, c1.close, c1.complete) == (T0, data[0].open, data[1439].close, True)
    assert c1.high == max(m.high for m in data[:1440]) and c1.low == min(m.low for m in data[:1440])
    books = [e for e in evs if isinstance(e, BookTop)]
    # al giorno: 24 book di fine ora + quello delle 00:04 + 4 del percorso completo delle 00:05
    assert len(books) == 2 * (24 + 1 + 4)
    assert sum(isinstance(e, Trade) for e in evs) == 2 * 4
    assert src.stats.minutes == 2880 and src.stats.detailed == 2
    first_full = [e.ts for e in books if e.ts.date() == T0.date()][:2]
    assert first_full[0] == T0 + timedelta(minutes=4, seconds=59)  # book delle 00:04 per decidere
    assert first_full[1] == T0 + timedelta(minutes=5)              # poi il minuto delle 00:05


def test_busy_pair_and_stop_at_risk_get_every_minute():
    data = mins(T0, 120)
    src = SlowSource({BTC: lambda: iter(data)}, {}, Clock(T0), busy=lambda p: True)
    asyncio.run(collect(src))
    assert src.stats.detailed == 120
    risky = SlowSource({BTC: lambda: iter(data)}, {}, Clock(T0),
                       stop_at_risk=lambda p, low: low <= D(99))  # il minimo di ogni minuto e 99
    asyncio.run(collect(risky))
    assert risky.stats.detailed == 120


def test_events_of_one_minute_are_in_time_order_across_coins():
    a, b = mins(T0, 10), mins(T0, 10, price=50)
    src = SlowSource({BTC: lambda: iter(a), ETH: lambda: iter(b)}, {}, Clock(T0), busy=lambda p: True)
    ts = [e.ts for e in asyncio.run(collect(src)) if not isinstance(e, Candle)]
    assert ts == sorted(ts)


def test_warmup_daily_candles_only_complete_days():
    data = mins(T0, 1440 + 100)
    cs = daily_candles(BTC, data)
    assert len(cs) == 1 and cs[0].complete


# --- metriche e benchmark (a mano) ---------------------------------------------------------------

def test_nav_metrics_by_hand():
    d = [date(2024, 1, 1) + timedelta(days=i) for i in range(4)]
    m = slow.nav_metrics(list(zip(d, [100.0, 110.0, 99.0, 120.0])))
    assert m["total_return"] == pytest.approx(0.2)
    assert m["max_dd"] == pytest.approx(1 - 99 / 110)


def test_benchmark_equal_weights_monthly_with_costs():
    d = [date(2024, 1, 31), date(2024, 2, 1), date(2024, 2, 2)]
    closes = {"A": {d[0]: 100.0, d[1]: 200.0, d[2]: 200.0}, "B": {d[0]: 100.0, d[1]: 100.0, d[2]: 50.0}}
    navs = slow.benchmark(closes, d, share=0.5, cost=0.0, initial=1000.0)
    # 31/1: 250 su A e 250 su B, 500 in cassa. 1/2: A raddoppia -> 500 + 500 + 250 = 1250, e si ribilancia
    # (nuovo mese): 312,5 su ciascuna. 2/2: B dimezza -> 625 + 312,5 + 156,25 = 1093,75
    assert [round(v, 2) for _, v in navs] == [1000.0, 1250.0, 1093.75]
    with_cost = slow.benchmark(closes, d[:1], share=0.5, cost=0.001, initial=1000.0)
    assert with_cost[0][1] == pytest.approx(1000 - 500 * 0.001)  # si comprano 500: costo 0,5


def test_theory_compares_exposure_below_and_above_sma200():
    days = [date(2023, 1, 1) + timedelta(days=i) for i in range(260)]
    btc = {d: (100.0 if i < 230 else 50.0) for i, d in enumerate(days)}  # crollo dopo 230 giorni
    exposure = {d + timedelta(days=1): (0.0 if btc[d] < 90 else 0.6) for d in days}
    th = slow.theory(exposure, btc)
    assert th["below"] == 0.0 and th["above"] == 0.6 and th["days_below"] == 30


def test_verdict_needs_every_threshold():
    good = {"total_return": 0.5, "cagr": 0.08, "sharpe": 1.0, "max_dd": 0.2}
    bench = {"total_return": 0.4, "cagr": 0.06, "sharpe": 0.8, "max_dd": 0.3}
    th = {"below": 0.05, "above": 0.5}
    assert slow.verdict(good, good, bench, {"BTC": good}, th, valid=True)["passed"]
    bad25 = dict(good, cagr=-0.031)
    assert not slow.verdict(good, bad25, bench, {"BTC": good}, th, valid=True)["passed"]
    assert not slow.verdict(good, good, bench, {"BTC": dict(good, total_return=-0.01)}, th, valid=True)["passed"]
    assert not slow.verdict(good, good, dict(bench, max_dd=0.2), {}, th, valid=True)["passed"]  # uguale non basta
    v = slow.verdict(good, good, bench, {}, th, valid=False)
    assert not v["passed"] and "NON VALIDO" in v["label"]


# --- giro completo su un archivio finto ----------------------------------------------------------

class Steady:
    """Strategia a pesi di prova: ogni giorno BTC al 30% ed ETH al 20%."""
    name, version, interval = "fissa", "test", "1d"

    def __init__(self, symbols, listed=None):
        self.symbols, self.days = symbols, set()

    def warmup(self, candles):
        pass

    def on_candle(self, c, has_position):
        return []

    def targets(self, day, current):
        w = {BTC: D("0.3"), ETH: D("0.2")}
        return [Target(self.name, s, w[s]) for s in self.symbols]


def test_full_slow_run_on_offline_archive(tmp_path, monkeypatch, cfg):
    monkeypatch.setattr(slow, "WARM_DAYS", 3)
    root = tmp_path / "storico"
    a = Archive(root, today=date(2024, 8, 1))
    _zip(a.kline_month(BTC, date(2024, 6, 1)).path, kline_rows(T0, 30 * 1440, seed=1))
    eth_start = T0 + timedelta(days=2)  # ETH quotata il 3 giugno: prima non e un buco
    _zip(a.kline_month(ETH, date(2024, 6, 1)).path, kline_rows(eth_start, 28 * 1440, seed=2))
    start, end = date(2024, 6, 1), date(2024, 6, 11)
    groups, listed, gaps = asyncio.run(slow.prepare(["BTC", "ETH"], "USDT", root, start - timedelta(days=3), end,
                                                    date(2024, 8, 1), client=Offline()))
    assert listed == {BTC: date(2024, 6, 1), ETH: date(2024, 6, 3)} and gaps == []
    entry = {"id": "T-v1", "nome": "prova", "classe": "test_backtest_lenti.Steady", "monete": ["BTC", "ETH"]}
    r = asyncio.run(slow.run_one(cfg, entry, ("BTC", "ETH"), 10, groups, listed, start, end, tmp_path / "r.sqlite3"))
    assert r["problems"] == []
    assert r["decisions"] == 10  # una al giorno
    assert len(r["navs"]) == 11 and r["navs"][0][1] == float(cfg.initial_equity)
    assert 0.45 < r["exposure"][date(2024, 6, 5)] < 0.55  # 30% + 20% dopo i primi acquisti
    assert r["detailed"] < r["minutes"] / 10  # la gran parte dei minuti non serve


def test_coherence_flags_buy_outside_the_decision_hour(cfg):
    from agent.backtest.slow_source import Stats
    from agent.portfolio import Portfolio
    pf = Portfolio(cfg)
    fills = [{"side": "buy", "at": "2024-06-01T03:00:00+00:00", "symbol": BTC}]
    probs = slow.coherence(cfg, pf, [], fills, Stats(), {}, [BTC], date(2024, 6, 1), date(2024, 6, 2))
    assert any("fuori dall'ora" in p for p in probs)
    dec = [{"day": "2024-06-01", "symbols": {"SOL/USDT": {"target": "0.2"}}}]
    probs = slow.coherence(cfg, pf, dec, [], Stats(), {}, [BTC], date(2024, 6, 1), date(2024, 6, 2))
    assert any("tetto per moneta" in p for p in probs)
