import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.data.source import BookTop, Candle, Trade
from agent.engine import Engine
from agent.events import EventStore
from agent.models import Intent, OrderType
from agent.recovery import RecoveryError, restore

T0 = datetime(2026, 12, 7, tzinfo=UTC)
SYM = "BTC/USDT"
KEY = ("trend_basket", SYM)


class Targeted:
    name = "trend_basket"
    version = "test"
    interval = "1h"
    symbols = (SYM,)

    def __init__(self):
        self.n = 0

    def warmup(self, candles):
        pass

    def on_candle(self, c, has_position):
        self.n += 1
        if self.n == 1:
            return [Intent(self.name, SYM, D("10000"), D("9800"), OrderType.LIMIT, target_price=D("10400"),
                           target_fraction=D("0.5"), breakeven_after_target=True, reason="prova")]
        return []


async def notify(t):
    pass


def engine(cfg, path, now):
    return Engine(cfg, EventStore(path), [SYM], strategies=[Targeted()], notify=notify, clock=lambda: now[0])


async def hour(e, h, close="10000"):
    for m in range(60):
        await e.handle(Candle(SYM, "1m", T0 + timedelta(minutes=h * 60 + m), D(close), D(close), D(close),
                              D(close), D(1), True))


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def half_sold(cfg, tmp_path):
    """Prima vita dell'agente: entra, vende meta al target, poi viene spento."""
    now = [T0]
    e = engine(cfg, tmp_path / "e.sqlite3", now)

    async def go():
        await e.handle(BookTop(SYM, D("9999"), D("10"), D("10001"), D("10"), T0))
        await hour(e, 0)
        now[0] = T0 + timedelta(hours=1)
        await e.handle(Trade(SYM, D("9990"), D("50"), False, now[0]))
        now[0] = T0 + timedelta(hours=2)
        await e.handle(BookTop(SYM, D("10399"), D("10"), D("10401"), D("10"), now[0]))
        await e.handle(Trade(SYM, D("10401"), D("50"), False, now[0]))
    run(go())
    e.store.close()
    return e, now, tmp_path / "e.sqlite3"


def test_restart_resumes_cash_position_stop_and_plan(cfg, half_sold):
    old, now, path = half_sold
    old_pos = old.portfolio.positions[KEY]
    now[0] = T0 + timedelta(hours=5)
    e = engine(cfg, path, now)
    summary = restore(e)
    pos = e.portfolio.positions[KEY]
    assert e.portfolio.cash == old.portfolio.cash
    assert e.portfolio.realized["trend_basket"] == old.portfolio.realized["trend_basket"]
    assert pos.quantity == old_pos.quantity and pos.cost == old_pos.cost
    assert pos.stop_price == old_pos.stop_price > pos.entry_price      # pareggio con fee, ripreso
    assert pos.opened_at == T0 + timedelta(hours=1)                   # per le uscite a tempo
    assert e.plans[KEY].target_hit
    (stop,) = e.broker.open_orders()                                 # stop rimesso, niente target
    assert stop.purpose == "stop" and stop.quantity == pos.quantity and stop.price == pos.stop_price
    assert summary["positions"] == ["trend_basket BTC/USDT"] and summary["fills"] == 2
    assert e.store.verify() == (True, None)


def test_restart_before_target_puts_target_back(cfg, tmp_path):
    now = [T0]
    e = engine(cfg, tmp_path / "e.sqlite3", now)

    async def go():
        await e.handle(BookTop(SYM, D("9999"), D("10"), D("10001"), D("10"), T0))
        await hour(e, 0)
        await e.handle(Trade(SYM, D("9990"), D("50"), False, T0 + timedelta(hours=1)))
    run(go())
    e.store.close()
    e2 = engine(cfg, tmp_path / "e.sqlite3", now)
    restore(e2)
    kinds = sorted((o.purpose, o.price) for o in e2.broker.open_orders())
    assert kinds == [("stop", D("9800")), ("target", D("10400"))]
    target = next(o for o in e2.broker.open_orders() if o.purpose == "target")
    assert target.quantity == (e2.portfolio.positions[KEY].quantity / 2).quantize(D("0.00001"), rounding="ROUND_DOWN")


def test_closed_trades_and_numbering_continue(cfg, half_sold):
    _, now, path = half_sold
    e = engine(cfg, path, now)
    restore(e)

    async def close():
        await e.handle(BookTop(SYM, D("10000"), D("10"), D("10002"), D("10"), now[0]))  # stop a pareggio
    run(close())
    assert e.portfolio.positions == {}
    e.store.close()
    e3 = engine(cfg, path, now)
    s = restore(e3)
    assert s["trades"] == 1 and s["positions"] == []
    assert e3.portfolio.cash == e.portfolio.cash and e3.portfolio.cash > D("10000")
    assert next(e3._trade_ids) == 2


def test_pauses_survive_a_restart_and_an_emergency_stop_restarts_paused(cfg, tmp_path):
    now = [T0]
    path = tmp_path / "e.sqlite3"
    e = engine(cfg, path, now)
    e.pause("telegram")
    e.record("pause", {"by": "risk", "strategy": "flow_divergence"})
    e.store.close()
    e2 = engine(cfg, path, now)
    restore(e2)
    assert e2.state.paused and e2.portfolio.strategy_paused == {"flow_divergence"}
    run(e2.stop("telegram"))
    e2.store.close()
    e3 = engine(cfg, path, now)
    restore(e3)
    # Dopo lo stop d'emergenza si riparte in pausa: serve /riprendi, che toglie tutte le pause.
    assert e3.state.paused and not e3.state.stopped and not e3.pending_stop
    assert e3.resume("telegram") and not e3.state.paused and e3.portfolio.strategy_paused == set()


def test_peak_and_day_start_come_from_the_log(cfg, tmp_path):
    now = [T0 + timedelta(hours=10)]
    path = tmp_path / "e.sqlite3"
    store = EventStore(path)
    strategies = {"trend_basket": "4300", "funding_squeeze": "3000", "flow_divergence": "3000"}
    store.append("equity", {"equity": "10600", "cash": "10600", "strategies": strategies}, ts=T0 - timedelta(days=1))
    store.append("equity", {"equity": "10300", "cash": "10300", "strategies": strategies}, ts=T0 + timedelta(hours=1))
    store.close()
    e = engine(cfg, path, now)
    restore(e)
    assert e.portfolio.peak_equity == D("10600")
    assert e.portfolio.strategy_peaks["trend_basket"] == D("4300")
    assert e.portfolio.day_start_equity == D("10300")
    assert e.portfolio.week_start_equity == D("10300")  # il 7/12/2026 e lunedi: il 6 era la settimana prima


def test_inconsistent_log_blocks_the_start(cfg, tmp_path):
    path = tmp_path / "e.sqlite3"
    store = EventStore(path)
    store.append("fill", {"client_id": "x", "strategy": "trend_basket", "symbol": SYM, "side": "sell",
                          "quantity": "1", "price": "10000", "fee": "10", "purpose": "exit"}, ts=T0)
    store.close()
    with pytest.raises(RecoveryError, match="incoerente"):
        restore(engine(cfg, path, [T0]))
