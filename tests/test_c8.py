"""Candidato 8 (C8-v1): regole del carry e simulatore del backtest."""
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.backtest import c8, slow
from agent.strategies.carry import Carry

T0 = datetime(2024, 1, 1, tzinfo=UTC)  # lunedi
BTC = "BTC/USDT"
S = Carry()


def rates(n, rate="0.0001", t0=T0):
    return [(t0 + timedelta(hours=8 * k), D(rate)) for k in range(n)]


def data(days=20, rate=lambda k: "0.0001", spot=lambda t: 100, perp=lambda t: 100, pairs=(BTC,)):
    hours = [T0 + timedelta(hours=h) for h in range(24 * days)]
    out = {"spot": {}, "perp": {}, "funding": {}}
    for x in pairs:
        out["spot"][x] = {t: D(str(spot(t))) for t in hours}
        out["perp"][x] = {t: D(str(perp(t))) for t in hours}
        out["funding"][x] = [(T0 + timedelta(hours=8 * k), D(rate(k))) for k in range(3 * days)]
    return out


def run(cfg, d, days=20, bp=0, pairs=(BTC,), **kw):
    return c8.simulate(d, pairs, T0.date(), T0.date() + timedelta(days=days), bp, cfg, **kw)


def test_open_needs_seven_full_days_above_ten_percent_and_close_on_negative_three_days():
    r = rates(30)  # 0,01% ogni 8 ore = 10,95% l'anno
    assert S.decide(r[:20], r[19][0], False) == "resta"  # 20 regolamenti: storia incompleta
    assert S.decide(r[:21], r[20][0], False) == "apri"  # 21 regolamenti coprono i 7 giorni
    low = rates(30, "0.00009")  # 9,9% l'anno
    assert S.decide(low, low[29][0], False) == "resta"
    neg = r[:21] + [(t, D("-0.0002")) for t, _ in r[21:]]
    assert S.decide(neg, neg[29][0], True) == "chiudi"
    assert S.decide(r, r[29][0], True) == "resta"


def test_recent_keeps_only_the_last_eight_days():
    r = rates(60)
    times = [t for t, _ in r]
    got = Carry.recent(r, times, r[59][0])
    assert got[-1] == r[59] and got[0][0] >= r[59][0] - timedelta(days=8) and len(got) == 25


def test_opens_after_seven_days_and_earns_funding_from_the_next_settlement(cfg):
    s = run(cfg, data(days=20))
    (tr,) = s.trades
    assert tr["opened"] == (T0 + timedelta(hours=160)).isoformat() and tr["closed"] is None
    half = float(c8.default_spread(BTC)) / 2
    qty = 1750 / (100 * (1 + half))
    settlements = 3 * 20 - 21  # dal regolamento dopo l'apertura (il 21esimo) all'ultimo del periodo
    assert s.funding == pytest.approx(qty * 100 * 0.0001 * settlements, rel=1e-6)
    assert s.navs[-1][1] > 10_000


def test_closes_both_legs_when_funding_turns_negative(cfg):
    s = run(cfg, data(days=20, rate=lambda k: "0.0001" if k < 30 else "-0.0003"), bp=10)
    (tr,) = s.trades
    assert tr["closed"] is not None and tr["reason"] == "funding dei 3 giorni negativo"
    assert s.fees > 0


def test_rebalance_keeps_value_and_restores_equal_legs(cfg):
    up = lambda t: 140 if t >= T0 + timedelta(days=10) else 100  # noqa: E731 - lo short perde 40%
    s0 = run(cfg, data(days=20, spot=up, perp=up), bp=0)
    assert s0.rebalances == 1 and not s0.problems
    assert s0.navs[-1][1] == pytest.approx(10_000 + s0.funding - s0.fees, abs=0.5)


def test_pause_blocks_openings_until_monday_and_benchmark_ignores_only_the_filter(cfg):
    tight = replace(cfg, risk=replace(cfg.risk, strategy_drawdown=D("0.0005")))
    d = data(days=20, pairs=(BTC, "ETH/USDT"))
    d["funding"]["ETH/USDT"] = [(t, D("0") if k < 30 else D("0.0003")) for k, (t, _) in enumerate(d["funding"]["ETH/USDT"])]
    s = run(tight, d, bp=25, pairs=(BTC, "ETH/USDT"))  # le fee dell'apertura di BTC bastano per la pausa
    opened = {tr["pair"]: tr["opened"] for tr in s.trades}
    assert opened[BTC] == (T0 + timedelta(hours=160)).isoformat()
    assert opened["ETH/USDT"] == datetime(2024, 1, 15, tzinfo=UTC).isoformat()  # ripresa il lunedi
    assert s.skipped["in pausa per drawdown (ripresa il lunedi)"] >= 1 and s.pauses == 1
    b = run(cfg, data(days=20, rate=lambda k: "0"), always_open=True)
    assert len(b.trades) == 1 and b.trades[0]["closed"] is None
    assert run(cfg, data(days=20, rate=lambda k: "0")).trades == []


def test_theory_compares_funding_while_open_with_the_whole_period(cfg):
    s = run(cfg, data(days=20, rate=lambda k: "0.0001" if k < 30 else "-0.0003"))
    ok, txt = c8.theory(s)
    assert ok and "l'anno" in txt


def test_holdout_months_are_never_planned():
    from pathlib import Path
    with pytest.raises(slow.HoldoutError):
        c8.files(Path("x"), slow.HOLDOUT + timedelta(days=1))
    fs = c8.files(Path("x"), slow.HOLDOUT)
    assert set(fs) == {f"{k}:{p}" for k, _ in c8.SERIES for p in c8.PAIRS}
    urls = [f.url for f in fs["perp30m:ETH/USDT"]]
    assert urls[0].endswith("ETHUSDT-30m-2020-01.zip") and urls[-1].endswith("ETHUSDT-30m-2026-08.zip")
    assert fs["spot1h:BTC/USDT"][0].url.endswith("spot/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2020-01.zip")


def test_verdict_has_eight_checks(cfg):
    s = run(cfg, data(days=20))
    m = slow.nav_metrics(s.navs)
    v = c8.verdict(m, m, m, {BTC: m}, [], (True, "x"), 1, 10, valid=True, full=False)
    assert len(v["checks"]) == 8 and v["label"].startswith("periodo parziale")
    assert date(2024, 1, 1) == T0.date()
