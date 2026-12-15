"""Candidato 9 (C9-v1): segnale dell'ultima mezz'ora e simulatore del backtest."""
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.backtest import c9, slow
from agent.strategies.last_half_hour import LastHalfHour

S = LastHalfHour()
START = date(2024, 1, 1)  # lunedi


def data(days=7, at=None, funding=()):
    """Chiusure a 100 per ogni mezz'ora; `at` = {istante: prezzo} sovrascrive."""
    t = datetime(START.year, START.month, START.day, tzinfo=UTC) - timedelta(days=2)
    close = {}
    while t < datetime(START.year, START.month, START.day, tzinfo=UTC) + timedelta(days=days + 1):
        close[t] = D(100)
        t += c9.BAR
    close.update({k: D(str(v)) for k, v in (at or {}).items()})
    return {"close": close, "funding": sorted((k, D(str(v))) for k, v in funding)}


def up(day, first=110, entry=101, out=102, last_from=100):
    """Giorno long; la chiusura delle 17:00 del giorno prima e l'uscita di ieri (o 100), sempre sotto 110."""
    p = S.plan(day)
    return {p.first: first, p.last_from: last_from, p.entry: entry, p.exit: out}


def run(cfg, d, days=7, **kw):
    return c9.simulate(d, START, START + timedelta(days=days), kw.pop("bp", 5), cfg, **kw)


def test_direction_needs_both_halves_with_the_same_sign():
    f = LastHalfHour.direction
    assert f(D(100), D(101), D(100), D(100.5)) == 1
    assert f(D(100), D(99), D(100), D(99.5)) == -1
    assert f(D(100), D(101), D(100), D(99)) == 0
    assert f(D(100), D(100), D(100), D(101)) == 0  # zero: nessun trade


def test_times_follow_new_york_daylight_saving():
    w, s = S.plan(date(2024, 1, 15)), S.plan(date(2024, 7, 15))
    assert (w.entry.hour, w.entry.minute, w.exit.hour) == (21, 30, 22)
    assert (s.entry.hour, s.entry.minute, s.exit.hour) == (20, 30, 21)
    m = S.plan(date(2024, 3, 11))  # il giorno dopo il cambio d'ora: 17:00 EDT del 10 marzo = 21:00 UTC
    assert m.prev_close == datetime(2024, 3, 10, 21, 0, tzinfo=UTC) and m.first.hour == 14
    assert S.plan(date(2024, 3, 10)).prev_close == datetime(2024, 3, 9, 22, 0, tzinfo=UTC)


def test_long_and_short_pnl_with_costs(cfg):
    s = run(cfg, data(at=up(START)), days=1, bp=0)
    (t,) = s.trades
    half = float(c9.default_spread(c9.PAIR)) / 2
    qty = 3500 / (101 * (1 + half))
    assert t["side"] == "long" and t["pnl"] == pytest.approx(qty * (102 * (1 - half) - 101 * (1 + half)))
    down = up(START, first=90, entry=99, out=98)
    s = run(cfg, data(at=down), days=1, bp=5)
    (t,) = s.trades
    assert t["side"] == "short" and 0 < t["pnl"] < 3500 * 1 / 99
    assert s.fees == pytest.approx(3500 * 2 * 0.0005, rel=0.02)


def test_stress_doubles_fee_and_spread(cfg):
    base = run(cfg, data(at=up(START)), days=1, bp=5)
    stress = run(cfg, data(at=up(START)), days=1, bp=10, stress=True)
    cost = lambda s: 3500 * 0.01 - s.trades[0]["pnl"]  # noqa: E731 - lordo circa 35 USDT
    assert cost(stress) == pytest.approx(2 * cost(base), rel=0.05)


def test_missing_candle_means_no_trade_and_discordant_days_are_counted(cfg):
    d = data(at=up(START))
    del d["close"][S.plan(START).entry]
    s = run(cfg, d, days=2)
    assert s.trades == [] and s.missing_days == 1 and s.skipped == {"segnali discordi": 1}


def test_funding_counts_only_inside_the_half_hour(cfg):
    p = S.plan(START)
    inside, outside = p.entry + timedelta(minutes=15), p.entry - timedelta(minutes=1)
    s = run(cfg, data(at=up(START), funding=[(inside, "0.001"), (outside, "0.5")]), days=1, bp=0)
    assert s.funding_events == 1 and s.funding == pytest.approx(-3500 / 101 * 101 * 0.001, rel=0.01)


def test_drawdown_pause_lasts_until_monday(cfg):
    tight = replace(cfg, risk=replace(cfg.risk, strategy_drawdown=D("0.005")))
    at = up(START, out=90)  # lunedi: -10% sul 35%, oltre lo 0,5%
    for k in (1, 2, 7):  # martedi, mercoledi, lunedi dopo
        at |= up(START + timedelta(days=k))
    s = run(tight, data(days=8, at=at), days=8)
    assert [t["day"] for t in s.trades] == ["2024-01-01", "2024-01-08"]
    assert s.skipped["in pausa per drawdown (ripresa il lunedi)"] == 2 and s.pauses == 1


def test_benchmark_is_always_long_and_sides_filter(cfg):
    at = up(START) | up(START + timedelta(days=1), first=90, entry=99, out=98)
    d = data(at=at)
    assert len(run(cfg, d, always_long=True).trades) == 7
    assert [t["side"] for t in run(cfg, d, only=-1).trades] == ["short"]
    assert [t["side"] for t in run(cfg, d, only=1).trades] == ["long"]


def test_holdout_months_are_never_planned_or_read(tmp_path):
    with pytest.raises(slow.HoldoutError):
        c9.files(tmp_path, slow.HOLDOUT + timedelta(days=1))
    fs = c9.files(tmp_path, slow.HOLDOUT)
    assert fs["perp30m"][0].url.endswith("BTCUSDT-30m-2019-12.zip")
    assert fs["perp30m"][-1].url.endswith("BTCUSDT-30m-2026-08.zip")


def test_theory_and_verdict_shape(cfg):
    s = run(cfg, data(at=up(START) | up(START + timedelta(days=1))), days=3)
    ok, txt = c9.theory(s.trades)
    assert ok and "bp a trade" in txt
    m = slow.nav_metrics(s.navs)
    v = c9.verdict(m, m, m, {"solo long": m}, [], (ok, txt), 2, 30, valid=True, full=False)
    assert len(v["checks"]) == 8 and v["label"].startswith("periodo parziale")


def test_time_zones_ship_with_the_package_for_windows():
    """Windows non ha il database dei fusi orari: zoneinfo lo prende dal pacchetto tzdata (pyproject)."""
    import tomllib
    from pathlib import Path
    deps = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())["project"]["dependencies"]
    assert any(d.startswith("tzdata") for d in deps)
