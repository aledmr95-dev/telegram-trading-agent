"""Candidato 6 (C6-v1): C1 rovesciato, short sui perpetui di BTC ed ETH con funding e stop d'emergenza."""
import math
import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.backtest import c6, slow
from agent.data.source import Candle
from agent.strategies.trend_short import TrendShort

T0 = date(2019, 1, 1)
PAIRS = ("BTC/USDT", "ETH/USDT")


def candle(pair, day, close, high=None, open_=None):
    c = D(str(round(close, 6)))
    o = D(str(round(open_, 6))) if open_ is not None else c
    h = D(str(round(high, 6))) if high is not None else max(o, c) * D("1.01")
    return Candle(pair, "1d", datetime(day.year, day.month, day.day, tzinfo=UTC), o, h, min(o, c) * D("0.99"), c,
                  D(1000), True, complete=True)


def market(path, funding_rate="0.0001", spike=None):
    """Spot e perpetuo uguali (prezzo `path[i]` il giorno i), funding ogni 8 ore."""
    data = {"spot": {}, "perp": {}, "funding": {}}
    for k, p in enumerate(PAIRS):
        scale = 1 if k == 0 else 0.05
        cs = []
        for i, x in enumerate(path):
            day = T0 + timedelta(days=i)
            hi = x * scale * spike[1] if spike and i == spike[0] else None
            cs.append(candle(p, day, x * scale, hi))
        data["spot"][p] = cs
        data["perp"][p] = list(cs)
        data["funding"][p] = [(datetime(T0.year, T0.month, T0.day, h, tzinfo=UTC) + timedelta(days=i), D(funding_rate))
                              for i in range(len(path)) for h in (0, 8, 16)]
    return data


def test_short_weight_is_c1_reversed():
    s = TrendShort(PAIRS)
    down = [1000 * (0.995 ** i) for i in range(260)]
    s.warmup([candle("BTC/USDT", T0 + timedelta(days=i), x) for i, x in enumerate(down)])
    w, why = s.weight("BTC/USDT")
    assert w > 0 and w <= D("0.35") and "nessuna" in why  # sotto tutte le medie: short pieno x f
    up = TrendShort(PAIRS)
    up.warmup([candle("BTC/USDT", T0 + timedelta(days=i), 100 * (1.004 ** i)) for i in range(260)])
    assert up.weight("BTC/USDT")[0] == 0  # sopra tutte le medie: niente short


def test_a_falling_market_earns_on_the_short_and_receives_positive_funding(cfg):
    path = [1000.0] * 365 + [1000 * (0.997 ** i) for i in range(400)]
    data = market(path)
    end = T0 + timedelta(days=len(path))
    sim = c6.simulate(data, PAIRS, date(2020, 1, 1), end, 10, cfg)
    assert not sim.problems and sim.trades
    assert sim.navs[-1][1] > sim.navs[0][1]
    assert sim.funding > 0
    assert sim.max_leverage <= 0.75


def test_a_spike_through_the_emergency_stop_covers_at_the_stop(cfg):
    path = [1000.0] * 365 + [1000 * (0.997 ** i) for i in range(200)]
    data = market(path, spike=(500, 2.0))
    end = T0 + timedelta(days=len(path))
    sim = c6.simulate(data, PAIRS, date(2020, 1, 1), end, 10, cfg)
    assert sim.stops >= 1 and any(t["reason"] and "stop d'emergenza" in t["reason"] for t in sim.trades)


def test_run_all_and_report_on_a_partial_period(cfg, tmp_path):
    rnd = random.Random(3)
    x, path = 1000.0, []
    for _ in range(900):
        x *= math.exp(rnd.gauss(-0.0003, 0.03))
        path.append(x)
    data = market(path)
    end = T0 + timedelta(days=len(path))
    res = c6.run_all(cfg, data, date(2020, 1, 1), end, progress=lambda *_: None)
    assert res["verdict"]["label"].startswith("periodo parziale") and len(res["loo"]) == 2
    meta = {"start": "2020-01-01", "end": end.isoformat(), "holdout": "2026-09-01", "fingerprint": "x" * 64,
            "equity": "10000", "launches": 1, "rules": {"c6_py": "a" * 64, "backtest_c6": "b" * 64}}
    assert "C6-v1" in c6.write_report(res, meta, tmp_path, "prova").read_text(encoding="utf-8")


def test_the_backtest_never_reads_the_holdout(tmp_path):
    with pytest.raises(slow.HoldoutError):
        c6.files(tmp_path, date(2026, 10, 1))
    names = [f.url for fs in c6.files(tmp_path, slow.HOLDOUT).values() for f in fs]
    assert not any("2026-09" in u for u in names)


def test_a_month_missing_after_the_first_present_is_reported(tmp_path):
    series = c6.files(tmp_path, date(2019, 4, 1))
    fs = series["perp:BTC/USDT"]
    for f in (fs[0], fs[2]):
        f.path.parent.mkdir(parents=True, exist_ok=True)
        f.path.write_bytes(b"x")
    assert any("2019-02" in g for g in c6.gaps({"perp:BTC/USDT": fs}))
