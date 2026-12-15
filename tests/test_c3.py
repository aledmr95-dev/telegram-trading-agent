"""Candidato 3 (C3-v1): paniere a rotazione, sotto-sistemi a rottura dei massimi e backtest giornaliero."""
import math
import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

from agent.backtest import c3
from agent.data.source import Candle
from agent.strategies.breakout_basket import BreakoutBasket
from agent.strategies.rotating_basket import VolumeBook, excluded, ranking

T0 = date(2019, 1, 1)


def candle(pair, day, close, vol=1000.0, wiggle=0.03, low=None):
    c = D(str(round(close, 8)))
    lo = D(str(round(low, 8))) if low is not None else c * D(str(1 - wiggle))
    return Candle(pair, "1d", datetime(day.year, day.month, day.day, tzinfo=UTC), c, c * D(str(1 + wiggle)), lo, c,
                  D(str(vol)), True, complete=True)


def series(pair, closes, first=T0, vol=1000.0):
    return [candle(pair, first + timedelta(days=i), x, vol) for i, x in enumerate(closes)]


# --- paniere a rotazione --------------------------------------------------------------------------

def test_exclusions_keep_real_coins_ending_like_leveraged_tokens():
    known = {"BTC", "ETH", "JUP", "BTCUP"}
    assert excluded("BTCUP/USDT", known) and excluded("FDUSD/USDT", known) and excluded("XAUT/USDT", known)
    assert not excluded("JUP/USDT", known)  # "J" non e una moneta: JUP non e un token a leva


def test_basket_ranks_by_30_day_median_volume_with_history_and_peg_rules():
    book = VolumeBook()
    t = T0 + timedelta(days=400)
    data = series("AAA/USDT", [100.0] * 401, vol=10) + series("BBB/USDT", [100.0] * 401, vol=20)
    data += series("NEW/USDT", [100.0] * 200, first=t - timedelta(days=199), vol=1000)  # meno di 365 giorni
    peg = [candle("PEG/USDT", T0 + timedelta(days=i), 1.0, 5000, wiggle=0.001) for i in range(401)]  # agganciata
    one_day = series("CCC/USDT", [100.0] * 401, vol=1) + [candle("CCC/USDT", t, 100.0, 10 ** 9)]  # un picco solo
    for c in sorted(data + peg + one_day[:400] + one_day[401:], key=lambda c: c.open_time):
        book.add(c)
    # CCC: la mediana a 30 giorni ignora il picco di un giorno
    assert ranking(book, t) == ["BBB/USDT", "AAA/USDT", "CCC/USDT"]
    # una moneta senza la candela di t non entra
    late = VolumeBook()
    for c in series("AAA/USDT", [100.0] * 400, vol=10):
        late.add(c)
    assert ranking(late, t) == []


# --- sotto-sistemi ---------------------------------------------------------------------------------

def _strategy(closes):
    s = BreakoutBasket()
    s.warmup(series("AAA/USDT", closes))
    return s


def test_breakout_enters_with_the_midpoint_stop_and_the_stop_never_falls():
    closes = [100.0 + (i % 10) for i in range(130)] + [120.0]  # massimo 109: 120 rompe i tre orizzonti
    s = BreakoutBasket()
    days = series("AAA/USDT", closes)
    for c in days[:-1]:
        s.on_candle(c, None)
        s.step(c.open_time.date(), ["AAA/USDT"])
    assert "AAA/USDT" not in s.stops
    s.on_candle(days[-1], None)
    s.step(days[-1].open_time.date(), ["AAA/USDT"])
    assert set(s.stops["AAA/USDT"]) == {20, 60, 120}
    assert s.stops["AAA/USDT"][20] == D("104.5")  # meta fra 109 e 100
    w, why = s.weight("AAA/USDT")
    assert w > 0 and "N=[20, 60, 120]" in why
    # il giorno dopo lo stop sale con la nuova finestra (120 entra nel massimo: meta fra 120 e 100) e resta sotto
    nxt = candle("AAA/USDT", days[-1].open_time.date() + timedelta(days=1), 115.0)
    s.on_candle(nxt, None)
    s.step(nxt.open_time.date(), ["AAA/USDT"])
    assert s.stops["AAA/USDT"][20] == D("110")
    # sotto lo stop si esce, anche fuori dal paniere
    out = candle("AAA/USDT", nxt.open_time.date() + timedelta(days=1), 100.0)
    s.on_candle(out, None)
    s.step(out.open_time.date(), [])
    assert 20 not in s.stops.get("AAA/USDT", {})


def test_no_entry_outside_the_basket():
    closes = [100.0 + (i % 10) for i in range(130)] + [120.0]
    s = BreakoutBasket()
    for c in series("AAA/USDT", closes):
        s.on_candle(c, None)
        s.step(c.open_time.date(), [])
    assert s.stops == {}


def test_targets_are_for_the_day_after_the_close():
    closes = [100.0 + (i % 10) for i in range(130)] + [120.0]
    s = _strategy(closes)
    last = T0 + timedelta(days=len(closes) - 1)
    ts = s.targets(last + timedelta(days=1), {}, ["AAA/USDT"])
    assert [t.symbol for t in ts] == ["AAA/USDT"] and ts[0].weight > 0
    assert s.targets(last + timedelta(days=2), {}, ["AAA/USDT"]) == []  # manca la candela di ieri: resta com'e


# --- backtest ---------------------------------------------------------------------------------------

def _market(n_coins=14, days=800, seed=7):
    rnd = random.Random(seed)
    out = {}
    for k in range(n_coins):
        pair = f"C{k:02d}/USDT"
        x, closes = 100.0, []
        drift = rnd.uniform(-0.001, 0.002)
        for _ in range(days):
            x *= math.exp(drift + rnd.gauss(0, 0.03))
            closes.append(x)
        out[pair] = series(pair, closes, vol=1000 + 100 * k)
    btc = [100.0 * (1.001 ** i) for i in range(days)]
    out["BTC/USDT"] = series("BTC/USDT", btc, vol=10 ** 6)
    return out


def test_simulation_respects_the_mandate_and_balances(cfg):
    daily = _market()
    end = T0 + timedelta(days=800)
    rank = c3.daily_rankings(daily, end)
    baskets = c3.baskets_without(rank, frozenset())
    start = date(2020, 1, 1)
    sim = c3.simulate(daily, baskets, start, end, 10, cfg)
    assert not sim.problems
    assert sim.trades and sim.navs[0][0] == start
    assert max(sim.exposure.values()) <= 0.70 + 0.10
    assert all(t["pnl"] is not None for t in sim.trades)


def test_a_crash_through_the_emergency_stop_sells_at_the_stop(cfg):
    up = [100.0 + i * 0.5 for i in range(500)]
    daily = {"AAA/USDT": series("AAA/USDT", up, vol=10 ** 6)}
    crash_day = T0 + timedelta(days=500)
    daily["AAA/USDT"].append(candle("AAA/USDT", crash_day, up[-1] * 0.9, 10 ** 6, low=up[-1] * 0.5))
    daily["AAA/USDT"] += series("AAA/USDT", [up[-1] * 0.9] * 10, first=crash_day + timedelta(days=1), vol=10 ** 6)
    end = crash_day + timedelta(days=11)
    baskets = c3.baskets_without(c3.daily_rankings(daily, end), frozenset())
    sim = c3.simulate(daily, baskets, date(2020, 1, 1), end, 10, cfg)
    assert sim.stops >= 1 and not sim.problems
    assert any(t["reason"] and "stop d'emergenza" in t["reason"] for t in sim.trades)


def test_the_backtest_never_reads_the_holdout(tmp_path):
    import pytest

    from agent.backtest import slow
    with pytest.raises(slow.HoldoutError):
        c3.plan_files(tmp_path, {"BTCUSDT": [date(2026, 9, 1)]}, date(2026, 10, 1))


def test_run_all_and_report_on_a_partial_period(cfg, tmp_path):
    daily = _market(n_coins=11, days=560)
    end = T0 + timedelta(days=560)
    res = c3.run_all(cfg, daily, date(2020, 1, 1), end, 30, progress=lambda *_: None)
    assert res["verdict"]["label"].startswith("periodo parziale")
    assert len(res["verdict"]["checks"]) == 8 and res["loo"]
    meta = {"start": "2020-01-01", "end": end.isoformat(), "holdout": "2026-09-01", "fingerprint": "x" * 64,
            "equity": "10000", "launches": 1, "rules": {"c3_py": "a" * 64, "backtest_c3": "b" * 64}}
    path = c3.write_report(res, meta, tmp_path, "prova")
    assert "C3-v1" in path.read_text(encoding="utf-8")
