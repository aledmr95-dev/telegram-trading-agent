"""Revisore: corsa veloce contro completa su prezzi molto volatili, pesi che cambiano ogni giorno, crollo."""
import asyncio, math, random, sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
import pytest
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from agent.backtest import slow
from agent.backtest.data import Archive
from agent.models import Target
from test_backtest import Offline, _zip

BTC, ETH = "BTC/USDT", "ETH/USDT"
T0 = datetime(2024, 6, 1, tzinfo=UTC)


def rows(seed, vol, crash_day=None, crash=0.0):
    rng = random.Random(seed); p = 100.0; out = []
    for i in range(30 * 1440):
        t = T0 + timedelta(minutes=i)
        o = p
        p *= math.exp(rng.gauss(0, vol))
        if crash_day and t.day == crash_day and t.hour == 13 and t.minute < 30:
            p *= (1 - crash) ** (1 / 30)
        hi, lo = max(o, p) * (1 + rng.uniform(0, vol)), min(o, p) * (1 - rng.uniform(0, vol))
        ms = int(t.timestamp() * 1000)
        out.append([ms, f"{o:.4f}", f"{hi:.4f}", f"{lo:.4f}", f"{p:.4f}", "3", ms + 59999, "0", 10, "1", "0", "0"])
    return out


class Flip:
    name, version, interval = "flip", "test", "1d"
    def __init__(self, symbols, listed=None):
        self.symbols = symbols
    def warmup(self, candles): pass
    def on_candle(self, c, has_position): return []
    def targets(self, day, current):
        k = day.toordinal() % 3
        w = {0: {BTC: D("0.35"), ETH: D("0.35")}, 1: {BTC: D("0.10"), ETH: D("0.30")}, 2: {BTC: D("0.30"), ETH: D("0")}}[k]
        return [Target(self.name, s, w[s]) for s in self.symbols]


@pytest.mark.parametrize("seed,vol,crash", [(1, 0.002, 0.45), (2, 0.004, 0.0), (3, 0.0015, 0.30), (4, 0.003, 0.6)])
def test_fast_equals_full(tmp_path, monkeypatch, cfg, seed, vol, crash):
    monkeypatch.setattr(slow, "WARM_DAYS", 3)
    root = tmp_path / "s"
    a = Archive(root, today=date(2024, 8, 1))
    _zip(a.kline_month(BTC, date(2024, 6, 1)).path, rows(seed, vol, 7, crash))
    _zip(a.kline_month(ETH, date(2024, 6, 1)).path, rows(seed + 100, vol, 7, crash))
    start, end = date(2024, 6, 4), date(2024, 6, 28)
    g, listed, _ = asyncio.run(slow.prepare(["BTC", "ETH"], "USDT", root, start - timedelta(days=3), end,
                                            date(2024, 8, 1), client=Offline()))
    e = {"id": "T", "nome": "t", "classe": "test_revisore_veloce_completa.Flip", "monete": ["BTC", "ETH"]}
    fast = asyncio.run(slow.run_one(cfg, e, ("BTC", "ETH"), 10, g, listed, start, end, tmp_path / "f.sqlite3"))
    full = asyncio.run(slow.run_one(cfg, e, ("BTC", "ETH"), 10, g, listed, start, end, tmp_path / "c.sqlite3", full=True))
    print(seed, {k: (fast[k], full[k]) for k in ("locks", "pauses", "fills", "trades", "final", "detailed")})
    for k in ("locks", "pauses", "decisions", "fills", "trades"):
        assert fast[k] == full[k], k
    assert fast.get("timeline") == full.get("timeline")
    assert fast["final"] == pytest.approx(full["final"], rel=1e-9)
    assert [v for _, v in fast["navs"]] == pytest.approx([v for _, v in full["navs"]], rel=1e-9)
