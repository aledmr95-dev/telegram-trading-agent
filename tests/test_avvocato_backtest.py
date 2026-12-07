"""Revisione indipendente del backtest: attacchi con dati sintetici.

Scritti dalla revisione dopo il primo report (tutti i minuti etichettati XRP, 82 pause): erano
xfail sul codice di allora, ora passano. B4 verifica anche che /riprendi azzeri il riferimento
del drawdown della strategia.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.backtest.data import Minute
from agent.backtest.source import Clock, HistoricalSource
from agent.data.source import BookTop, Candle, Trade
from agent.engine import Engine
from agent.events import EventStore
from agent.models import Intent, OrderType

T0 = datetime(2024, 7, 1, tzinfo=UTC)
T0_MS = int(T0.timestamp() * 1000)
PRICES = {"BTC/USDT": "60000", "ETH/USDT": "3000", "XRP/USDT": "0.5"}


def flat(price, n=3, start_ms=T0_MS):
    def gen():
        for i in range(n):
            p = D(price)
            yield Minute(start_ms + 60_000 * i, p, p, p, p, D(1), D("0.5"))
    return gen


def collect(source):
    async def go():
        return [ev async for ev in source.events()]
    return asyncio.run(go())


def source(active=False, funding=None, n=3):
    return HistoricalSource({p: flat(v, n) for p, v in PRICES.items()}, {}, funding or {}, {},
                            Clock(T0), is_active=lambda: active)


# --- B1. Ogni minuto deve arrivare con la sua coppia ------------------------------------

@pytest.mark.parametrize("active", [False, True])
def test_b1_each_minute_keeps_its_own_pair(active):
    evs = collect(source(active))
    for ev in evs:
        if isinstance(ev, (Candle, BookTop, Trade)):
            price = ev.close if isinstance(ev, Candle) else (ev.price if isinstance(ev, Trade)
                                                             else (ev.bid + ev.ask) / 2)
            assert abs(price / D(PRICES[ev.symbol]) - 1) < D("0.001"), (ev.symbol, price)
    assert {ev.symbol for ev in evs if isinstance(ev, Candle)} == set(PRICES)


# --- B2. Controllo di plausibilita: ogni coppia riceve tutti i suoi minuti ---------------

def test_b2_every_pair_gets_every_minute():
    counts = {}
    for ev in collect(source(n=60)):
        if isinstance(ev, Candle):
            counts[ev.symbol] = counts.get(ev.symbol, 0) + 1
    assert counts == {p: 60 for p in PRICES}


# --- B3. Nessuno sguardo al futuro sul funding delle 08:00 -------------------------------

def test_b3_settlement_at_0800_arrives_after_the_4h_candle_closing_at_0800():
    """Resiste: il regolamento delle 08:00 esce con gli eventi dell'ora 08, dopo il minuto 07:59
    da cui il motore chiude la candela 4h 04:00-08:00."""
    start = T0 + timedelta(hours=7, minutes=58)
    s = HistoricalSource({"BTC/USDT": flat("60000", 3, int(start.timestamp() * 1000))}, {},
                         {"BTC/USDT": [(int((T0 + timedelta(hours=8)).timestamp() * 1000), D("-0.0003"))]},
                         {}, Clock(start), is_active=lambda: False)
    order = [(type(ev).__name__, getattr(ev, "open_time", getattr(ev, "ts", None))) for ev in collect(s)]
    last_minute = order.index(("Candle", T0 + timedelta(hours=7, minutes=59)))
    settled = [i for i, (k, t) in enumerate(order) if k == "FundingInfo" and t >= T0 + timedelta(hours=8)]
    assert settled and min(settled) > last_minute


# --- B4. Dopo una pausa per drawdown, /riprendi non serve a nulla ------------------------

def test_b4_resume_after_strategy_drawdown_allows_trading_again(cfg, tmp_path):
    e = Engine(cfg, EventStore(tmp_path / "e.sqlite3"), ["BTC/USDT"], clock=lambda: T0)
    strat = type("S", (), {"name": "trend_basket", "version": "t",
                           "p": type("P", (), {"entry_ttl_minutes": 60, "chase_bid": False})()})()
    e.portfolio.realized["trend_basket"] = D("-500")  # perdita realizzata del 12,5% del budget di A

    async def go():
        await e.handle(BookTop("BTC/USDT", D(100), D(1000), D("100.01"), D(1000), T0))
        intent = Intent("trend_basket", "BTC/USDT", D(100), D(92), OrderType.LIMIT, reason="t")
        await e._enter(intent, strat)
        assert "trend_basket" in e.portfolio.strategy_paused
        assert e.resume("telegram")
        assert e.portfolio.strategy_paused == set()
        await e._enter(intent, strat)

    asyncio.run(go())
    last = [ev.payload for ev in e.store.iter("risk_decision")][-1]
    assert last["approved"], last["reasons"]
