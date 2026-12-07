"""Controlli della catena di misura.

1. Anti-dati-futuri: strategie A, B, C e aggregatore di candele non usano eventi successivi
   alla decisione; una strategia che sbircia il futuro viene scoperta.
2. Controllo positivo: su un mercato costruito con un vantaggio noto, la catena intera
   (motore, rischio, broker paper, portafoglio, gemelli, metriche) lo deve vedere.
3. Controllo negativo: su un mercato casuale, entrate a caso devono perdere esattamente
   i costi e non battere i gemelli.
4. Mutazioni: rompendo apposta un pezzo (commissioni a zero, gemelli presi nello stesso
   momento del trade) i controlli devono accorgersene.
"""

import asyncio
import math
import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.broker.paper import PaperBroker
from agent.checks import (
    FakePosition,
    aggregator_runner,
    event_time,
    lookahead_check,
    strategy_runner,
)
from agent.data.source import BookTop, Candle, FundingInfo, Trade
from agent.engine import Engine
from agent.events import EventStore
from agent.metrics import strategy_metrics
from agent.models import Exit, Intent, OrderType
from agent.strategies.flow_divergence import FlowDivergence
from agent.strategies.funding_squeeze import FundingSqueeze
from agent.strategies.trend_basket import TrendBasket

T0 = datetime(2026, 9, 7, tzinfo=UTC)  # un lunedi
SYM = "BTC/USDT"
H, H4 = timedelta(hours=1), timedelta(hours=4)


def walk(n, seed, start=10000.0, drift=0.0, vol=0.01):
    rng = random.Random(seed)
    p, out = start, []
    for _ in range(n):
        o = p
        p *= math.exp(drift + rng.gauss(0, vol))
        hi, lo = max(o, p) * (1 + abs(rng.gauss(0, vol / 3))), min(o, p) * (1 - abs(rng.gauss(0, vol / 3)))
        out.append((o, hi, lo, p, rng.uniform(50, 150), rng.uniform(0.3, 0.7)))
    return out


def candles(interval, rows, start=T0):
    span = H4 if interval == "4h" else H
    return [Candle(SYM, interval, start + i * span, D(f"{o:.2f}"), D(f"{h:.2f}"), D(f"{lo:.2f}"), D(f"{c:.2f}"),
                   D(f"{v:.3f}"), True, taker_buy_volume=D(f"{v * b:.3f}"))
            for i, (o, h, lo, c, v, b) in enumerate(rows)]


def signals_in(run, events):
    return sum(1 for out in run(events) if out)


def cuts_for(events, n=8):
    step = len(events) // (n + 1)
    return [step * (i + 1) for i in range(n)]


# --- 1. anti-dati-futuri ---------------------------------------------------------------------

def test_strategy_a_uses_no_future_data():
    up = walk(220, seed=3, drift=0.004)
    events = candles("4h", up + walk(100, seed=8, start=up[-1][3], drift=-0.006))
    for pos in (None, FakePosition(T0)):
        run = strategy_runner(lambda ev: TrendBasket((SYM,)), pos)
        assert signals_in(run, events) > 0  # il controllo ha senso solo se ci sono decisioni
        assert lookahead_check(run, events, cuts_for(events)) == []


def squeeze_market():
    """Candele 4h con funding negativo e open interest in crescita a tratti."""
    rows = walk(240, seed=11, vol=0.015)
    out = []
    oi = 1000.0
    for i, c in enumerate(candles("4h", rows)):
        close = c.open_time + H4
        phase = (i // 12) % 2 == 0
        for k in range(4):
            t = c.open_time + k * H + timedelta(minutes=30)
            oi *= 1.008 if phase else 0.995
            settled_t = t.replace(minute=0) - timedelta(hours=t.hour % 8)
            rate = D("-0.0002") if phase else D("0.0002")
            out.append(FundingInfo(SYM, rate, D(f"{oi:.2f}"), t, rate, settled_t))
        out.append(c)
        assert event_time(c) == close
    return out


def test_strategy_b_uses_no_future_data():
    events = squeeze_market()
    for pos in (None, FakePosition(T0)):
        run = strategy_runner(lambda ev: FundingSqueeze((SYM,)), pos)
        assert signals_in(run, events) > 0
        assert lookahead_check(run, events, cuts_for(events)) == []


def flow_market():
    """Candele 1h con flusso degli acquisti e scambi dopo ogni chiusura."""
    rows = walk(900, seed=5, vol=0.012)
    rng = random.Random(9)
    out = []
    for c in candles("1h", rows):
        out.append(c)
        for k in (5, 25, 45):
            out.append(Trade(SYM, c.close * D(str(round(rng.uniform(0.985, 1.02), 4))), D("0.5"), False,
                             c.open_time + H + timedelta(minutes=k)))
    return out


def test_strategy_c_uses_no_future_data():
    events = flow_market()
    for pos in (None, FakePosition(T0)):
        run = strategy_runner(lambda ev: FlowDivergence((SYM,)), pos)
        assert signals_in(run, events) > 0
        assert lookahead_check(run, events, cuts_for(events)) == []


def test_candle_aggregator_uses_no_future_minutes():
    rows = walk(60 * 30, seed=2, vol=0.001)
    minutes = [Candle(SYM, "1m", T0 + timedelta(minutes=i), D(f"{o:.2f}"), D(f"{h:.2f}"), D(f"{lo:.2f}"),
                      D(f"{c:.2f}"), D("1"), True, taker_buy_volume=D("0.5"))
               for i, (o, h, lo, c, _, _) in enumerate(rows)]
    run = aggregator_runner()
    assert signals_in(run, minutes) == 30  # 30 orarie; le 7 da 4h escono con l'oraria dello stesso minuto
    assert lookahead_check(run, minutes, [59, 61, 239, 240, 1000, 1439]) == []


class Peeker:
    """Strategia truccata: compra se la candela SUCCESSIVA chiudera piu in alto."""

    name, version, interval = "trend_basket", "truccata", "4h"

    def __init__(self, series):
        self.series = series
        self.i = -1

    def on_candle(self, c, has_position):
        self.i += 1
        nxt = self.series[self.i + 1] if self.i + 1 < len(self.series) else None
        if nxt is not None and nxt.close > c.close:
            return [Intent(self.name, SYM, c.close, c.close * D("0.95"), OrderType.LIMIT)]
        return []


def test_a_strategy_that_peeks_at_the_future_is_caught():
    events = candles("4h", walk(200, seed=4))
    cuts = list(range(10, 190, 5))
    problems = lookahead_check(strategy_runner(Peeker), events, cuts)
    assert len({p.cut for p in problems}) >= len(cuts) // 3  # ne basta uno per bocciare
    assert {p.kind for p in problems} == {"troncata", "futuro alterato"}


# --- 2-4. controlli della catena intera --------------------------------------------------------

SPREAD = 1.0  # 1 USDT su ~10000: 1 punto base
WARM_DAYS, DAYS = 8, 22


class Clocked:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


class Every:
    """Entra a mercato ogni `every` ore (dopo il warm-up dei gemelli), esce dopo `hold` ore."""

    name, version, interval, symbols = "trend_basket", "controllo", "1h", (SYM,)

    def __init__(self, every, hold, stop_pct, target_pct=None):
        self.every, self.hold = every, hold
        self.stop_pct, self.target_pct = D(str(stop_pct)), None if target_pct is None else D(str(target_pct))
        self.p = type("P", (), {"entry_ttl_minutes": 60, "chase_bid": False})()

    def warmup(self, candles):
        pass

    def on_candle(self, c, has_position):
        close = c.open_time + H
        pos = has_position(SYM)
        if pos:
            if close - pos.opened_at >= timedelta(hours=self.hold):
                return [Exit(self.name, SYM, "uscita a tempo")]
            return []
        if close < T0 + timedelta(days=WARM_DAYS) or close.hour % self.every:
            return []
        target = None if self.target_pct is None else c.close * (1 + self.target_pct)
        return [Intent(self.name, SYM, c.close, c.close * (1 - self.stop_pct), OrderType.MARKET,
                       target_price=target, reason="controllo")]


def run_chain(cfg, tmp_path, strategy, price_at, broker=None):
    """Fa girare la catena intera, un minuto alla volta: book, scambio, candela 1m."""
    clock = Clocked()
    e = Engine(cfg, EventStore(tmp_path / f"{strategy.version}-{id(strategy)}.sqlite3"), [SYM],
               strategies=[strategy], clock=clock, broker=broker)
    half = SPREAD / 2

    async def go():
        prev = price_at(0)
        for m in range(DAYS * 1440):
            t = T0 + timedelta(minutes=m)
            clock.t = t
            p = price_at(m)
            await e.handle(BookTop(SYM, D(f"{p - half:.2f}"), D("100"), D(f"{p + half:.2f}"), D("100"), t))
            await e.handle(Trade(SYM, D(f"{p:.2f}"), D("100"), False, t))
            await e.handle(Candle(SYM, "1m", t, D(f"{prev:.2f}"), D(f"{max(prev, p):.2f}"),
                                  D(f"{min(prev, p):.2f}"), D(f"{p:.2f}"), D("1"), True))
            prev = p

    asyncio.run(go())
    trades = [ev.payload for ev in e.store.iter("position_closed")]
    twins = {ev.payload["trade_id"]: float(ev.payload["return_pct"]) for ev in e.store.iter("twin_closed")}
    return e, trades, strategy_metrics(trades, twins)


def sawtooth(m):
    """Mercato con vantaggio noto: dopo ogni 00:00 e 12:00 sale del 3% in 3 ore, poi ridiscende."""
    k = m % 720
    bump = 0.03 * k / 180 if k < 180 else 0.03 * (720 - k) / 540
    return 10000 * (1 + bump)


def random_walk(seed=21):
    rng = random.Random(seed)
    prices, p = [], 10000.0
    for _ in range(DAYS * 1440 + 1):
        prices.append(p)
        p *= math.exp(rng.gauss(0, 0.0005))
    return prices.__getitem__


def test_positive_control_sees_a_known_edge(cfg, tmp_path):
    e, trades, m = run_chain(cfg, tmp_path, Every(12, 6, 0.02, 0.024), sawtooth)
    assert m.trades >= 25 and m.paired == m.trades
    assert all(t["exit_reason"] == "target" for t in trades)
    assert m.net_pnl > 0 and m.mean_return > 0.02
    assert m.twin_edge > 0.015 and m.twin_p_value_trade < 0.001
    assert e.store.verify() == (True, None)


def cost_gaps(trades, price_at, fee=0.001, spread=SPREAD):
    """Per ogni trade: rendimento registrato meno (movimento del prezzo medio - costi attesi)."""
    gaps = []
    for t in trades:
        opened, closed = (datetime.fromisoformat(t[k]) for k in ("opened_at", "closed_at"))
        mid_in = price_at(int((opened - T0).total_seconds() // 60))
        mid_out = price_at(int((closed - T0).total_seconds() // 60))
        expected = ((mid_out - spread / 2) * (1 - fee)) / ((mid_in + spread / 2) * (1 + fee)) - 1
        gaps.append(float(t["return_pct"]) - expected)
    return gaps


def test_negative_control_pays_exactly_the_costs(cfg, tmp_path):
    price_at = random_walk()
    _, trades, m = run_chain(cfg, tmp_path, Every(4, 2, 0.10), price_at)
    assert m.trades >= 70
    assert max(abs(g) for g in cost_gaps(trades, price_at)) < 2e-5  # nessun vantaggio nascosto, costi tutti pagati
    assert abs(m.twin_edge) < 0.003 and m.twin_p_value_trade > 0.05  # non batte i gemelli


def test_mutation_zero_fees_is_caught_by_the_negative_control(cfg, tmp_path):
    price_at = random_walk()
    _, trades, _ = run_chain(cfg, tmp_path, Every(4, 2, 0.10), price_at, broker=PaperBroker(D(0), D(0)))
    gaps = cost_gaps(trades, price_at)
    assert min(gaps) > 0.0015  # ogni trade risulta migliore di quanto avrebbe dovuto: costi spariti


def test_mutation_twins_at_the_same_time_is_caught_by_the_positive_control(cfg, tmp_path, monkeypatch):
    import agent.metrics as mod

    class LastHour(random.Random):
        def choice(self, seq):
            return seq[-1]  # con HOUR a zero: l'ora del trade stesso, invece che a caso nei 7 giorni prima

    monkeypatch.setattr(mod.random, "Random", LastHour)
    monkeypatch.setattr(mod, "HOUR", timedelta(0))
    _, _, m = run_chain(cfg, tmp_path, Every(12, 6, 0.02, 0.024), sawtooth)
    assert m.twin_edge < 0.015  # il vantaggio vero non si vede piu: il gemello rotto e scoperto


@pytest.mark.parametrize("hour", [0, 12])
def test_sawtooth_peaks_three_hours_after_each_signal(hour):
    m = hour * 60
    assert sawtooth(m) == 10000 and abs(sawtooth(m + 180) - 10300) < 1e-9
