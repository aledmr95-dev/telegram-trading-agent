"""Connessione ai dati: porta 443 con indirizzo di riserva, flusso a gocce, eventi di stato uniti, avvisi senza rumore."""
import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from agent.data import binance_live as bl
from agent.data.binance_live import BinanceLiveSource, check_url, stream_url
from agent.data.source import BookTop, Candle, MarketStatus, Trade

T0 = datetime(2026, 12, 8, 17, 0, tzinfo=UTC)


def book(bid, ts=T0, sym="BTC/USDT"):
    return BookTop(sym, Decimal(bid), Decimal(1), Decimal(bid) + 1, Decimal(1), ts)


def kline(closed, close="100", sym="BTC/USDT", t=T0):
    d = Decimal(close)
    return Candle(sym, "1m", t, d, d, d, d, Decimal(1), closed)


def test_stream_uses_port_443_and_the_fallback_is_allowed():
    assert stream_url(["BTC/USDT"]).startswith("wss://stream.binance.com:443/stream?streams=btcusdt@bookTicker")
    assert check_url(stream_url(["BTC/USDT"], "wss://data-stream.binance.vision/stream"))
    assert not any("9443" in p for p in bl.ALLOWED_URL_PREFIXES)


def test_books_and_open_candles_are_merged_while_the_engine_is_behind():
    async def run():
        src = BinanceLiveSource(["BTC/USDT", "ETH/USDT"], clock=lambda: T0)
        trade = Trade("BTC/USDT", Decimal(1), Decimal(1), False, T0)
        for ev in (book(1), trade, book(2), book(5, sym="ETH/USDT"), book(3), kline(False, "1"),
                   kline(False, "2"), kline(True, "3")):
            await src._put(ev)
        return [await src._next() for _ in range(src._queue.qsize())], src

    out, src = asyncio.run(run())
    assert [type(e).__name__ for e in out] == ["BookTop", "Trade", "BookTop", "Candle"]
    assert out[0].bid == Decimal(3) and out[2].symbol == "ETH/USDT"  # l'ultimo book, al posto del primo
    assert out[3].closed and out[3].close == Decimal(3)  # la candela chiusa sostituisce quella aperta
    assert not src._latest


def test_a_delivered_book_does_not_swallow_the_next_one():
    async def run():
        src = BinanceLiveSource(["BTC/USDT"], clock=lambda: T0)
        await src._put(book(1))
        first = await src._next()
        await src._put(book(2))
        return first, await src._next()

    first, second = asyncio.run(run())
    assert (first.bid, second.bid) == (Decimal(1), Decimal(2))


class ClosingWS:
    def __init__(self, exc=None, messages=()):
        self.exc, self.messages = exc, list(messages)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for m in self.messages:
            yield json.dumps(m)
        if self.exc:
            raise self.exc


def _run_ws(connect, clock, statuses_wanted):
    real_sleep = asyncio.sleep

    async def no_sleep(_):
        await real_sleep(0)

    async def run():
        src = BinanceLiveSource(["BTC/USDT"], ws_connect=connect, clock=clock, sleep=no_sleep)
        task = asyncio.create_task(src._ws_loop())
        seen = []
        while sum(isinstance(e, MarketStatus) and not e.healthy for e in seen) < statuses_wanted:
            seen.append(await asyncio.wait_for(src._next(), 1))
        task.cancel()
        return seen

    return asyncio.run(run())


def test_early_drop_switches_address_and_the_status_says_why():
    urls = []

    def connect(url, **kw):
        urls.append(url)
        assert kw["ping_timeout"] == bl.PING_TIMEOUT_S
        return ClosingWS(RuntimeError("sent 1011 (internal error) keepalive ping timeout"))

    seen = _run_ws(connect, lambda: T0, 3)
    bases = [u.split("/stream?")[0] for u in urls[:3]]
    assert bases == ["wss://stream.binance.com:443", "wss://data-stream.binance.vision", "wss://stream.binance.com:443"]
    down = [e for e in seen if isinstance(e, MarketStatus) and not e.healthy]
    assert "keepalive ping timeout" in down[0].detail and "RuntimeError" in down[0].detail


def test_a_long_good_connection_retries_the_same_address():
    urls, now = [], [T0]

    def clock():
        return now[0]

    def connect(url, **kw):
        urls.append(url)
        ws = ClosingWS(RuntimeError("24 ore"))
        orig = ws._gen

        async def gen():
            now[0] += timedelta(seconds=bl.STAY_AFTER_S + 1)  # la connessione e durata a lungo
            async for m in orig():
                yield m
        ws._gen = gen
        return ws

    _run_ws(connect, clock, 2)
    assert urls[0] == urls[1]


def test_late_one_minute_candles_mean_a_trickling_feed():
    now = [T0]
    src = BinanceLiveSource(["BTC/USDT", "ETH/USDT"], clock=lambda: now[0])
    assert src.late_candles() == []  # non connesso
    src._connected_at = T0
    now[0] = T0 + timedelta(seconds=bl.CANDLES_LATE_S)
    assert src.late_candles() == []  # periodo di grazia dopo la connessione
    src._last_closed["BTC/USDT"] = T0 + timedelta(seconds=bl.CANDLES_LATE_S - 30)
    now[0] = T0 + timedelta(seconds=bl.CANDLES_LATE_S + 1)
    assert src.late_candles() == ["ETH/USDT"]


def test_watchdog_closes_a_trickling_connection():
    closed = []

    class WS:
        async def close(self):
            closed.append(True)

    now = [T0]
    calls = [0]
    real_sleep = asyncio.sleep

    async def sleep(_):
        calls[0] += 1
        if calls[0] > 1:
            raise asyncio.CancelledError
        await real_sleep(0)

    async def run():
        src = BinanceLiveSource(["BTC/USDT"], clock=lambda: now[0], sleep=sleep)
        src._ws, src._connected_at = WS(), T0
        src._last_seen["BTC/USDT"] = T0 + timedelta(minutes=5)
        now[0] = T0 + timedelta(minutes=5)
        with pytest.raises(asyncio.CancelledError):
            await src._watchdog()
        return src

    src = asyncio.run(run())
    assert closed and "candele da 1 minuto ferme" in src._kick_reason



def test_watchdog_cuts_the_transport_when_closing_hangs(monkeypatch):
    aborted = []

    class Transport:
        def abort(self):
            aborted.append(True)

    class WS:
        transport = Transport()

        async def close(self):
            await asyncio.Event().wait()  # collegamento bloccato: la chiusura non torna

    monkeypatch.setattr(bl, "CLOSE_WAIT_S", 0.01)
    now = [T0]
    calls = [0]
    real_sleep = asyncio.sleep

    async def sleep(_):
        calls[0] += 1
        if calls[0] > 1:
            raise asyncio.CancelledError
        await real_sleep(0)

    async def run():
        src = BinanceLiveSource(["BTC/USDT"], clock=lambda: now[0], sleep=sleep)
        src._ws, src._connected_at = WS(), T0
        now[0] = T0 + timedelta(minutes=5)
        with pytest.raises(asyncio.CancelledError):
            await src._watchdog()

    asyncio.run(run())
    assert aborted == [True]


def test_a_long_gap_between_watchdog_ticks_means_the_pc_slept_and_reopens_at_once():
    closed = []

    class WS:
        async def close(self):
            closed.append(True)

    now = [T0]
    calls = [0]
    real_sleep = asyncio.sleep

    async def sleep(_):
        calls[0] += 1
        if calls[0] > 1:
            raise asyncio.CancelledError
        now[0] = T0 + timedelta(minutes=40)  # il giro da 15 s riparte dopo 40 minuti
        await real_sleep(0)

    async def run():
        src = BinanceLiveSource(["BTC/USDT"], clock=lambda: now[0], sleep=sleep)
        src._ws, src._connected_at = WS(), T0
        with pytest.raises(asyncio.CancelledError):
            await src._watchdog()
        return src

    src = asyncio.run(run())
    assert closed and "sospensione" in src._kick_reason and "40 minuti" in src._kick_reason


def test_keep_awake_asks_windows_and_releases(monkeypatch):
    import ctypes
    import sys

    from agent import keep_awake

    if sys.platform != "win32":
        assert keep_awake.hold() is False  # fuori da Windows non fa nulla
    calls = []

    class Kernel:
        def SetThreadExecutionState(self, flags):  # noqa: N802 - nome della funzione di Windows
            calls.append(flags)
            return 1

    class WinDLL:
        kernel32 = Kernel()

    monkeypatch.setattr(keep_awake.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", WinDLL(), raising=False)
    assert keep_awake.hold() is True
    keep_awake.release()
    assert calls == [0x80000001, 0x80000000]

# --- avvisi del motore -----------------------------------------------------------------------

@pytest.fixture
def engine(cfg, tmp_path):
    from agent.engine import Engine
    from agent.events import EventStore
    sent = []

    async def notify(text):
        sent.append(text)

    e = Engine(cfg, EventStore(tmp_path / "ev.sqlite3"), ["BTC/USDT"], notify=notify, clock=lambda: T0)
    e.sent = sent
    return e


def _status(healthy, minutes, detail="riconnessione tra 1s"):
    return MarketStatus("*", healthy, "connesso" if healthy else detail, T0 + timedelta(minutes=minutes))


def test_a_quick_reconnection_sends_nothing_but_blocks_entries_meanwhile(engine):
    engine.data_alert_after_s = 0.05

    async def run():
        await engine.handle(_status(True, 0))
        await engine.handle(_status(False, 1))
        assert engine.state.connected is False
        await engine.handle(_status(True, 1))
        await asyncio.sleep(0.1)

    asyncio.run(run())
    assert engine.sent == []


def test_data_missing_for_minutes_sends_one_alert_and_then_the_recovery(engine):
    engine.data_alert_after_s = 0.01

    async def run():
        await engine.handle(_status(True, 0))
        await engine.handle(_status(False, 1, "riconnessione tra 1s (ConnectionClosedError: 1011)"))
        await engine.handle(_status(False, 2))  # tentativi falliti: nessun altro avviso
        await asyncio.sleep(0.05)
        await engine.handle(_status(True, 6))

    asyncio.run(run())
    assert len(engine.sent) == 2
    assert "persa da oltre" in engine.sent[0] and "1011" in engine.sent[0]
    assert "ripristinata dopo circa 5 minuti" in engine.sent[1]


def test_many_drops_send_one_instability_message_per_hour(engine):
    engine.data_alert_after_s = 60

    async def run():
        for i in range(12):  # una caduta al minuto, come la porta 9443 rallentata
            await engine.handle(_status(True, i))
            await engine.handle(_status(False, i + 0.5))
        await engine.handle(_status(True, 12))
        for i in range(61, 67):
            await engine.handle(_status(True, i))
            await engine.handle(_status(False, i + 0.5))
        await engine.handle(_status(True, 68))

    asyncio.run(run())
    assert len(engine.sent) == 2 and all("instabile" in s for s in engine.sent)


def test_one_suspended_pair_does_not_reopen_the_connection_for_all():
    closed = []

    class WS:
        async def close(self):
            closed.append(True)

    now = [T0]
    calls = [0]
    real_sleep = asyncio.sleep

    async def sleep(_):
        calls[0] += 1
        if calls[0] > 1:
            raise asyncio.CancelledError
        await real_sleep(0)

    async def run():
        src = BinanceLiveSource(["BTC/USDT", "ETH/USDT", "SOL/USDT"], clock=lambda: now[0], sleep=sleep)
        src._ws, src._connected_at = WS(), T0
        now[0] = T0 + timedelta(minutes=5)
        for p in ("BTC/USDT", "ETH/USDT"):  # solo SOL ferma
            src._last_closed[p] = src._last_seen[p] = now[0]
        src._last_seen["SOL/USDT"] = now[0]
        with pytest.raises(asyncio.CancelledError):
            await src._watchdog()
        return src

    src = asyncio.run(run())
    assert src.late_candles() == ["SOL/USDT"] and not closed


def test_a_pair_silent_for_a_moment_blocks_entries_but_sends_nothing(engine):
    engine.data_alert_after_s = 0.05

    async def run():
        await engine.handle(MarketStatus("BTC/USDT", False, "nessun dato da oltre 60s", T0))
        assert "BTC/USDT" in engine.paused_by_data
        await engine.handle(MarketStatus("BTC/USDT", True, "dati ripresi", T0 + timedelta(minutes=1)))
        assert "BTC/USDT" not in engine.paused_by_data
        await asyncio.sleep(0.1)

    asyncio.run(run())
    assert engine.sent == []


def test_a_pair_silent_for_minutes_sends_one_alert_and_then_the_recovery(engine):
    engine.data_alert_after_s = 0.01

    async def run():
        await engine.handle(MarketStatus("BTC/USDT", False, "nessun dato da oltre 60s", T0))
        await asyncio.sleep(0.05)
        await engine.handle(MarketStatus("BTC/USDT", True, "dati ripresi", T0 + timedelta(minutes=5)))

    asyncio.run(run())
    assert len(engine.sent) == 2
    assert "BTC/USDT: nessun dato da oltre 1 minuti" in engine.sent[0] and engine.sent[1] == "BTC/USDT: dati ripresi"


def test_our_pings_keep_the_connection_alive_but_never_close_it():
    assert bl.PING_INTERVAL_S == 20 and bl.PING_TIMEOUT_S is None
