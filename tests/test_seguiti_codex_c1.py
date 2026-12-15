"""Seguiti della revisione Codex di C1 dal vivo (9/12/2026)."""
import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from agent.broker.base import OrderRequest
from agent.broker.paper import PaperBroker
from agent.config import CostConfig, StrategyConfig
from agent.data import binance_live as bl
from agent.data.binance_live import BinanceLiveSource
from agent.data.source import BookTop, MarketStatus, Trade
from agent.engine import Engine
from agent.events import EventStore
from agent.models import OrderType
from agent.strategies.trend_cash import TrendCash
from test_candidati import BTC, ETH, candles, decision_day

NOW = datetime(2026, 12, 9, 0, 5, tzinfo=UTC)


def test_c1_limit_cannot_fill_from_a_trade_before_submission():
    broker = PaperBroker(D("0"), D("0"))
    broker.submit(OrderRequest(client_id="c1-1", strategy="trend_cassa", symbol=BTC, side="buy", quantity=D("1"),
                               order_type=OrderType.LIMIT, price=D("100"), purpose="entry"), NOW)
    assert broker.on_market(Trade(BTC, D("99"), D("1"), False, NOW - timedelta(seconds=1))) == []
    assert broker.remaining("c1-1") == D("1")
    assert broker.on_market(Trade(BTC, D("99"), D("1"), False, NOW + timedelta(seconds=1)))


def _engine(cfg, tmp_path, clock, st):
    c = replace(cfg, costs=CostConfig(D(0), D(0)),
                strategies={"trend_cassa": StrategyConfig("trend_cassa", D(1), 2, (BTC, ETH))})
    return Engine(c, EventStore(tmp_path / "ev.sqlite3"), [BTC, ETH], strategies=[st], clock=clock)


def test_missing_daily_history_does_not_consume_the_decision(cfg, tmp_path):
    up = [100 + i for i in range(250)]
    day = decision_day(up)
    t0 = datetime(day.year, day.month, day.day, 0, 5, tzinfo=UTC)
    now = {"t": t0}
    calls = []

    async def history(pair, interval, limit):
        calls.append(now["t"])
        if now["t"] < t0 + timedelta(minutes=15):
            raise OSError("rete giu")
        return candles(pair, up)

    st = TrendCash((BTC, ETH))
    st.warmup([x for sym in (BTC, ETH) for x in candles(sym, up)[:-1]])  # ieri manca
    e = _engine(cfg, tmp_path, lambda: now["t"], st)
    e._history = history

    async def books(minutes):
        now["t"] = t0 + timedelta(minutes=minutes)
        for sym in (ETH, BTC):
            await e.handle(BookTop(sym, D(349), D(9), D(349), D(9), now["t"]))

    async def go():
        await books(0)
        assert "trend_cassa" not in e.decided and not e.broker.open_orders()
        await books(2)  # entro 5 minuti: nessun nuovo tentativo
        n = len(calls)
        await books(16)  # dati tornati: si decide una volta sola
        assert len(calls) > n and e.decided["trend_cassa"] == day
        await books(30)

    asyncio.run(go())
    assert {o.symbol for o in e.broker.open_orders()} == {BTC, ETH}
    assert len(list(e.store.iter("decision"))) == 1


def test_a_fresh_book_resumes_a_pair_blocked_for_missing_data(cfg, tmp_path):
    e = _engine(cfg, tmp_path, lambda: NOW, TrendCash((BTC, ETH)))
    e.data_alert_after_s = 60

    async def go():
        await e.handle(MarketStatus(BTC, False, "nessun dato da oltre 60s", NOW))
        assert BTC in e.paused_by_data
        await e.handle(BookTop(BTC, D(100), D(1), D(101), D(1), NOW + timedelta(seconds=5)))

    asyncio.run(go())
    assert BTC not in e.paused_by_data


def test_a_status_is_never_dropped_and_never_waits_when_data_fill_the_queue():
    async def go():
        src = BinanceLiveSource([BTC, ETH], clock=lambda: NOW)
        src._queue = asyncio.Queue(maxsize=bl.STATUS_RESERVE + 1)
        await src._put(BookTop(BTC, D(1), D(1), D(2), D(1), NOW))
        await src._put(BookTop(ETH, D(1), D(1), D(2), D(1), NOW))  # i dati si fermano prima della riserva
        assert src._queue.qsize() == 1
        await asyncio.wait_for(src._put(MarketStatus(BTC, True, "dati ripresi", NOW)), 0.1)  # non aspetta
        await src._next()
        return await src._next()

    ev = asyncio.run(go())
    assert isinstance(ev, MarketStatus) and ev.healthy


def test_an_old_silence_status_does_not_block_a_pair_with_a_newer_book(cfg, tmp_path):
    e = _engine(cfg, tmp_path, lambda: NOW, TrendCash((BTC, ETH)))

    async def go():
        await e.handle(BookTop(BTC, D(100), D(1), D(101), D(1), NOW + timedelta(seconds=5)))
        await e.handle(MarketStatus(BTC, False, "nessun dato da oltre 60s", NOW))  # rimasto in coda

    asyncio.run(go())
    assert BTC not in e.paused_by_data


def test_an_error_while_closing_does_not_stop_the_watchdog(monkeypatch):
    aborted = []

    class Transport:
        def abort(self):
            aborted.append(True)

    class WS:
        transport = Transport()

        async def close(self):
            raise OSError("socket chiuso male")

    now = [NOW]
    calls = [0]
    real_sleep = asyncio.sleep

    async def sleep(_):
        calls[0] += 1
        if calls[0] > 3:
            raise asyncio.CancelledError
        now[0] += timedelta(minutes=40)  # ogni giro sembra un risveglio: tre kick di fila
        await real_sleep(0)

    async def go():
        src = BinanceLiveSource([BTC], clock=lambda: now[0], sleep=sleep)
        src._ws, src._connected_at = WS(), NOW
        try:
            await src._watchdog()
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    assert len(aborted) == 3 and bl.CLOSE_WAIT_S == 15


def _c1_with_orders(cfg, tmp_path):
    """C1 deciso alle 00:05 con un limit d'acquisto aperto su BTC e su ETH."""
    up = [100 + i for i in range(250)]
    day = decision_day(up)
    t0 = datetime(day.year, day.month, day.day, 0, 5, tzinfo=UTC)
    now = {"t": t0}

    async def history(pair, interval, limit):
        return candles(pair, up)

    st = TrendCash((BTC, ETH))
    st.warmup([x for sym in (BTC, ETH) for x in candles(sym, up)])
    e = _engine(cfg, tmp_path, lambda: now["t"], st)
    e._history = history

    async def books(minutes, syms=(ETH, BTC)):
        now["t"] = t0 + timedelta(minutes=minutes)
        for sym in syms:
            await e.handle(BookTop(sym, D(349), D(9), D(349), D(9), now["t"]))

    async def status(minutes, sym, healthy):
        now["t"] = t0 + timedelta(minutes=minutes)
        await e.handle(MarketStatus(sym, healthy, "prova", now["t"]))

    return e, t0, books, status


def test_a_c1_buy_cancelled_by_a_data_fault_is_sent_again_when_data_return_in_time(cfg, tmp_path):
    e, _, books, status = _c1_with_orders(cfg, tmp_path)

    async def go():
        await books(0)
        assert {o.symbol for o in e.broker.open_orders()} == {BTC, ETH}
        await status(10, BTC, False)  # BTC muto: il suo acquisto si cancella
        assert {o.symbol for o in e.broker.open_orders()} == {ETH}
        await books(20, (BTC,))  # BTC torna entro l'ora: si rimanda il residuo
        assert {o.symbol for o in e.broker.open_orders()} == {BTC, ETH}

    asyncio.run(go())
    assert [ev.payload["symbol"] for ev in e.store.iter("weight_requeued")] == [BTC]


def test_a_c1_buy_cancelled_by_a_data_fault_is_not_sent_after_the_hour(cfg, tmp_path):
    e, _, books, status = _c1_with_orders(cfg, tmp_path)

    async def go():
        await books(0)
        await status(10, BTC, False)
        await books(70, (BTC,))  # dati tornati dopo l'ora utile: nessun nuovo acquisto

    asyncio.run(go())
    assert BTC not in {o.symbol for o in e.broker.open_orders()}
    assert not list(e.store.iter("weight_requeued"))
