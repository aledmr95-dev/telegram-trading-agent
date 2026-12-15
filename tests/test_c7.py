"""Candidato 7 (C7-v1): rottura e retest dei livelli settimanali, calendario macro e backtest su candele da 1 ora."""
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.backtest import c7
from agent.data.source import Candle
from agent.strategies import macro_calendar
from agent.strategies.weekly_retest import Signal, WeeklyRetest, week_start

T0 = datetime(2024, 1, 1, tzinfo=UTC)  # lunedi
H = timedelta(hours=1)
SOL, BTC = "SOL/USDT", "BTC/USDT"


def series(n, base=100.0, amp=0.25, drift=0.0):
    out, px = [], base
    for i in range(n):
        o, c = px, base + drift * i + (amp if i % 2 else -amp)
        out.append([o, max(o, c) + 0.1, min(o, c) - 0.1, c, 1000.0])
        px = c
    return out


def candles(pair, rows, t0=T0):
    return [Candle(pair, "1h", t0 + i * H, *(D(str(round(x, 6))) for x in r), closed=True) for i, r in enumerate(rows)]


def run(rows, btc_drift=-0.001, t0=T0):
    btc = candles(BTC, series(len(rows), base=200.0, drift=btc_drift), t0)
    return WeeklyRetest().signals(SOL, candles(SOL, rows, t0), {c.open_time: c.close for c in btc})


def base_rows():
    rows = series(5 * 168) + series(10)
    return rows, max(r[1] for r in rows[:5 * 168])  # livello: massimo delle settimane prima (100,35)


BREAK = [100.2, 101.6, 100.1, 101.5, 3000.0]


def test_breakout_then_retest_gives_an_entry_at_the_retest_close():
    rows, level = base_rows()
    rows += [BREAK, [101.5, 101.9, level + 0.05, 101.7, 1000.0]]
    (s,) = run(rows)
    assert s.skipped is None and s.kind == "L4" and s.next_level is None and s.level == D("100.35")
    assert s.entry == D("101.7") and s.at == s.candle + H and s.volume_ratio == 3
    assert 50 <= s.rsi <= 75
    r = s.entry - s.stop
    assert D("0.008") <= r / s.entry <= D("0.03")
    assert s.t1 == s.entry + D("1.5") * r and s.t2 == s.entry + 3 * r


def test_close_below_the_level_cancels_and_the_window_is_24_hours():
    rows, level = base_rows()
    assert run(rows + [BREAK, [101.5, 101.5, 100.0, 100.2, 1000.0], [100.2, 101.9, level, 101.7, 1000.0]]) == []
    late = rows + [BREAK] + [[101.6, 101.9, 101.4, 101.7, 1000.0]] * 24 + [[101.7, 101.9, level, 101.7, 1000.0]]
    assert run(late) == []  # retest alla 25esima ora: finestra scaduta
    inside = rows + [BREAK] + [[101.6, 101.9, 101.4, 101.7, 1000.0]] * 23 + [[101.7, 101.9, level, 101.7, 1000.0]]
    assert len(run(inside)) == 1


def test_breakout_needs_volume_and_a_real_cross():
    rows, level = base_rows()
    weak = [100.2, 101.6, 100.1, 101.5, 1400.0]  # 1,4 volte la media
    assert run(rows + [weak, [101.5, 101.9, level, 101.7, 1000.0]]) == []
    above = rows[:-1] + [[100.2, 100.6, 100.4, 100.5, 1000.0], BREAK, [101.5, 101.9, level, 101.7, 1000.0]]
    assert run(above) == []  # l'ora prima chiudeva gia sopra: nessuna rottura


def test_filters_strength_btc_drop_and_macro():
    rows, level = base_rows()
    rows += [BREAK, [101.5, 101.9, level + 0.05, 101.7, 1000.0]]
    (s,) = run(rows, btc_drift=0.01)
    assert s.skipped == "non piu forte di BTC a 7 e 30 giorni"
    crash = series(len(rows), base=200.0, drift=-0.001)
    for k in range(1, 4):
        crash[-k][3] = 180.0  # BTC -10% nelle ultime 24 ore
    btc = {c.open_time: c.close for c in candles(BTC, crash)}
    (s,) = WeeklyRetest().signals(SOL, candles(SOL, rows), btc)
    assert s.skipped == "BTC giu di oltre il 5% in 24 ore"


def test_macro_window_blocks_the_entry(monkeypatch):
    rows, level = base_rows()
    rows += [BREAK, [101.5, 101.9, level + 0.05, 101.7, 1000.0]]
    seen = []

    def fake(at):
        seen.append(at)
        return "CPI 2024-02-05T12:00 UTC"
    monkeypatch.setattr(macro_calendar, "blocked", fake)
    (s,) = run(rows)
    assert s.skipped == "finestra macro (CPI 2024-02-05T12:00 UTC)" and seen == [s.at]


def test_l1_breakout_takes_profit_at_the_four_week_level_when_it_is_between():
    rows = series(168, base=100.0) + [[100, 102.0, 99.9, 100, 1000.0]] + series(167, base=100.0)  # settimana 2: 102
    rows += series(3 * 168) + series(10)
    l1 = max(r[1] for r in rows[4 * 168:5 * 168])
    rows += [[100.2, 100.9, 100.1, 100.8, 3000.0], [100.8, 100.95, l1 + 0.05, 100.85, 1000.0]]
    (s,) = run(rows)
    assert s.kind == "L1" and s.next_level == D("102.0")
    if s.skipped is None:
        assert s.t2 == (D("102.0") if s.t1 < D("102.0") < s.entry + 3 * (s.entry - s.stop) else s.entry + 3 * (s.entry - s.stop))


def test_macro_calendar_windows():
    at = datetime(2024, 6, 12, 12, 30, tzinfo=UTC)  # CPI alle 8:30 di New York
    assert macro_calendar.blocked(at - timedelta(minutes=30)) and macro_calendar.blocked(at + timedelta(hours=2))
    assert macro_calendar.blocked(at - timedelta(minutes=31)) is None
    assert macro_calendar.blocked(datetime(2024, 6, 12, 18, 0, tzinfo=UTC)).startswith("FOMC")  # 14:00 EDT
    assert macro_calendar.blocked(datetime(2024, 12, 18, 19, 0, tzinfo=UTC)).startswith("FOMC")  # 14:00 EST
    assert macro_calendar.blocked(datetime(2020, 3, 15, 21, 0, tzinfo=UTC))  # straordinaria delle 17:00
    kinds = {k for _, k in macro_calendar.EVENTS}
    assert kinds == {"FOMC", "CPI", "NFP"} and len(macro_calendar.EVENTS) == 222
    assert week_start(datetime(2024, 1, 7, 23, tzinfo=UTC)) == T0


# --- simulazione -------------------------------------------------------------------------------------

def sig(pair, i, entry="100", stop="99", t1="101.5", t2="103", t0=T0, skipped=None):
    t = t0 + i * H
    return Signal(pair, t, t + H, D("99.5"), "L4", None, D(entry), D(stop), D(t1), D(t2), 60.0, D(2), skipped)


def hourly(path, t0=T0, n=None):
    """path: {indice ora: (open, high, low, close)}; il resto delle ore a 100."""
    n = n or 48
    cs = []
    for i in range(n):
        o, h, lo, c = path.get(i, (100, 100.2, 99.8, 100))
        cs.append(Candle(SOL, "1h", t0 + i * H, D(str(o)), D(str(h)), D(str(lo)), D(str(c)), D(1), True))
    return c7.compact(cs, t0, n)


def simulate(cfg, path, signals, basket=(SOL,), fee=0, n=None, pairs=None):
    hs = pairs or {SOL: hourly(path, n=n)}
    baskets = {T0.date() - timedelta(days=1) + timedelta(days=k): list(basket) for k in range(10)}
    sigs = {}
    for s in signals:
        sigs.setdefault(int((s.candle - T0) / H), []).append(s)
    n = len(next(iter(hs.values())).c)
    end = (T0 + n * H).date()
    return c7.simulate(hs, T0, sigs, baskets, T0.date(), end, fee, replace(cfg, costs=cfg.costs))


def test_half_at_1_5r_then_breakeven_then_final_target(cfg):
    s = simulate(cfg, {3: (100, 101.6, 99.9, 101), 4: (101, 103.1, 100.5, 102)}, [sig(SOL, 2)])
    (t,) = c7.closed(s.trades)
    assert t["half"] and t["reason"] == "obiettivo finale" and not s.problems
    assert t["r"] == pytest.approx((0.5 * 1.5 + 0.5 * 3) * 0.99, rel=0.05)  # spread incluso


def test_stop_comes_before_targets_in_the_same_hour_and_breakeven_after_half(cfg):
    s = simulate(cfg, {3: (100, 103.5, 98.5, 100)}, [sig(SOL, 2)])
    (t,) = c7.closed(s.trades)
    assert t["reason"] == "stop" and not t["half"]
    s = simulate(cfg, {3: (100, 101.6, 99.9, 101), 4: (101, 101.2, 99.95, 100.5)}, [sig(SOL, 2)])
    (t,) = c7.closed(s.trades)
    assert t["half"] and t["reason"] == "stop a pareggio"


def test_time_exit_after_24_hours_and_basket_filter(cfg):
    s = simulate(cfg, {}, [sig(SOL, 2)])
    (t,) = c7.closed(s.trades)
    assert t["reason"] == "24 ore" and t["exit_at"] == (T0 + 26 * H).isoformat()  # candela che chiude alle 3+24
    s = simulate(cfg, {}, [sig(SOL, 2)], basket=("ETH/USDT",))
    assert s.trades == [] and s.skipped == {"fuori dal paniere del giorno": 1}


def test_risk_sizing_and_limits(cfg):
    crash = {3: (100, 100.1, 98.5, 98.6)}  # A e B fermate allo stop nell'ora 3
    pairs = {"A/USDT": hourly(crash), "B/USDT": hourly(crash), "C/USDT": hourly({})}
    sigs = [sig("A/USDT", 2), sig("B/USDT", 2), sig("C/USDT", 2), sig("C/USDT", 10)]
    s = simulate(cfg, {}, sigs, basket=tuple(pairs), pairs=pairs)
    assert s.skipped == {"gia 2 posizioni aperte": 1, "gia 2 trade oggi": 1}
    a, b = c7.closed(s.trades)
    assert a["reason"] == b["reason"] == "stop"
    assert a["pnl"] == pytest.approx(-75, rel=0.01)  # 0,75% di 10.000 perso allo stop (spread incluso)
    assert a["r"] == pytest.approx(-1, rel=0.001)


def test_skipped_signals_are_counted(cfg):
    s = simulate(cfg, {}, [sig(SOL, 2, skipped="RSI fuori da 50-75")])
    assert s.trades == [] and s.skipped == {"RSI fuori da 50-75": 1}


def test_coins_for_takes_the_first_eleven_and_btc():
    rank = {date(2019, 12, 31): [f"C{i}/USDT" for i in range(20)], date(2020, 1, 1): ["Z/USDT"]}
    out = c7.coins_for(rank, date(2020, 1, 1), date(2020, 1, 3))
    assert out == sorted({BTC, "Z/USDT"} | {f"C{i}/USDT" for i in range(11)})


def test_drawdown_pause_starts_without_a_signal_and_ends_on_monday(cfg):
    """Revisione PR 51 (M1): la pausa si valuta a ogni chiusura oraria, anche senza segnali, e riprende il lunedi."""
    tight = replace(cfg, risk=replace(cfg.risk, strategy_drawdown=D("0.005")))
    dip = {3: (100, 100, 99.2, 99.3)}  # perdita sul segnato 0,52%, sopra lo stop, poi rientra
    sigs = [sig(SOL, 2), sig(SOL, 30), sig(SOL, 170)]  # lunedi, martedi, lunedi dopo
    s = simulate(tight, dip, sigs, n=200)
    assert s.skipped == {"in pausa per drawdown (ripresa il lunedi)": 1} and s.pauses == 1
    assert [t["entry_at"][:10] for t in s.trades] == ["2024-01-01", "2024-01-08"]


def test_day_lock_holds_after_an_intraday_loss_that_recovers(cfg):
    """Revisione PR 51 (M1): una perdita oltre il limite blocca il giorno anche se il patrimonio poi rientra."""
    tight = replace(cfg, risk=replace(cfg.risk, daily_loss=D("0.005")))
    dip = {3: (100, 100, 99.2, 99.3)}
    s = simulate(tight, dip, [sig(SOL, 2), sig("B/USDT", 10)], basket=(SOL, "B/USDT"),
                 pairs={SOL: hourly(dip), "B/USDT": hourly({})})
    assert s.skipped == {"perdita giornaliera oltre il limite": 1} and s.locks == 1
