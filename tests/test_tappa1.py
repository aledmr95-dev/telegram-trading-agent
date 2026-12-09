import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.data.binance_live import (
    BinanceLiveSource,
    UrlNotAllowed,
    check_url,
    parse_funding,
    parse_message,
    perp_symbol,
    stream_url,
)
from agent.data.candles import CandleAggregator
from agent.data.source import BookTop, Candle, MarketStatus, Trade
from agent.engine import Engine
from agent.events import EventStore
from agent.logsafe import RedactSecrets
from agent.telegram.panel import ControlPanel

T0 = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
SYMS = {"BTCUSDT": "BTC/USDT", "ETHUSDT": "ETH/USDT"}


def minute(i, symbol="BTC/USDT", o="100", h="101", lo="99", c="100.5", v="2"):
    return Candle(symbol, "1m", T0 + timedelta(minutes=i), D(o), D(h), D(lo), D(c), D(v), True)


# --- candele -------------------------------------------------------------------------

def test_hour_candle_from_60_minutes():
    agg = CandleAggregator(("1h", "4h"))
    out = []
    for i in range(60):
        out += agg.add(minute(i, o=str(100 + i), h=str(110 + i), lo=str(90 - i), c=str(101 + i)))
    assert len(out) == 1
    c = out[0]
    assert (c.interval, c.open_time, c.complete) == ("1h", T0, True)
    assert (c.open, c.high, c.low, c.close, c.volume) == (D(100), D(169), D(31), D(160), D(120))


def test_four_hour_candle_and_alignment():
    agg = CandleAggregator(("1h", "4h"))
    out = [c for i in range(240) for c in agg.add(minute(i))]
    assert [c.interval for c in out] == ["1h", "1h", "1h", "1h", "4h"]
    assert out[-1].open_time == T0 and out[-1].volume == D(480)


def test_gap_marks_candle_incomplete():
    agg = CandleAggregator(("1h",))
    out = [c for i in range(60) if i != 30 for c in agg.add(minute(i))]
    assert len(out) == 1 and out[0].complete is False


def test_missing_last_minute_closes_on_next_period():
    agg = CandleAggregator(("1h",))
    out = [c for i in range(59) for c in agg.add(minute(i))]
    assert out == []
    out = agg.add(minute(60))
    assert len(out) == 1 and out[0].open_time == T0 and out[0].complete is False


def test_duplicates_and_open_candles_ignored():
    agg = CandleAggregator(("1h",))
    agg.add(minute(0))
    assert agg.add(minute(0)) == []
    open_candle = Candle("BTC/USDT", "1m", T0 + timedelta(minutes=1), D(1), D(1), D(1), D(1), D(1), False)
    assert agg.add(open_candle) == []
    out = [c for i in range(1, 60) for c in agg.add(minute(i))]
    assert out[0].volume == D(120)  # il minuto duplicato non e contato due volte


# --- adattatore Binance -------------------------------------------------------------

def test_stream_url_and_allowlist():
    url = stream_url(["BTC/USDT", "ETH/USDT"])
    assert url.startswith("wss://stream.binance.com:443/stream?streams=btcusdt@bookTicker/")
    assert "ethusdt@kline_1m" in url
    with pytest.raises(UrlNotAllowed):
        check_url("https://api.binance.com/api/v3/order")
    with pytest.raises(UrlNotAllowed):
        check_url("https://fapi.binance.com/fapi/v1/account")
    assert perp_symbol("BTC/EUR") == "BTCUSDT"


def test_parse_book_trade_kline():
    book = {"stream": "btcusdt@bookTicker",
            "data": {"u": 1, "s": "BTCUSDT", "b": "100.1", "B": "2", "a": "100.2", "A": "3"}}
    trade = {"stream": "ethusdt@aggTrade",
             "data": {"e": "aggTrade", "s": "ETHUSDT", "p": "3000.5", "q": "0.4", "T": 1765065600000, "m": True}}
    kline = {"stream": "btcusdt@kline_1m", "data": {"e": "kline", "s": "BTCUSDT", "k": {
        "t": 1765065600000, "i": "1m", "o": "1", "h": "2", "l": "0.5", "c": "1.5", "v": "10", "x": True}}}
    (b,) = parse_message(book, SYMS, now=T0)
    (t,) = parse_message(trade, SYMS)
    (k,) = parse_message(kline, SYMS)
    assert isinstance(b, BookTop) and b.symbol == "BTC/USDT" and b.ask == D("100.2")
    assert isinstance(t, Trade) and t.symbol == "ETH/USDT" and t.buyer_is_maker
    assert isinstance(k, Candle) and k.closed and k.open_time.tzinfo is not None


@pytest.mark.parametrize("msg", [
    {}, {"data": "x"}, {"stream": "btcusdt@bookTicker", "data": {"s": "BTCUSDT", "b": "nan?"}},
    {"stream": "dogeusdt@aggTrade", "data": {"e": "aggTrade", "s": "DOGEUSDT"}},
])
def test_bad_messages_never_raise(msg):
    assert parse_message(msg, SYMS) == []


def test_parse_funding():
    f = parse_funding("BTC/USDT", {"lastFundingRate": "-0.00012", "time": 1765065600000},
                      {"openInterest": "81234.5", "time": 1765065600000})
    assert f.funding_rate == D("-0.00012") and f.open_interest == D("81234.5")


def test_no_false_alarm_at_startup():
    now = [T0]
    src = BinanceLiveSource(["BTC/USDT"], clock=lambda: now[0])
    now[0] = T0 + timedelta(seconds=30)
    assert src.check_stale() == []
    now[0] = T0 + timedelta(seconds=61)
    assert [s.healthy for s in src.check_stale()] == [False]


def test_stale_detection():
    now = [T0]
    src = BinanceLiveSource(["BTC/USDT", "ETH/USDT"], clock=lambda: now[0])
    src._last_seen = {"BTC/USDT": T0, "ETH/USDT": T0}
    assert src.check_stale() == []
    now[0] = T0 + timedelta(seconds=61)
    src._last_seen["ETH/USDT"] = now[0]
    out = src.check_stale()
    assert [(s.symbol, s.healthy) for s in out] == [("BTC/USDT", False)]
    assert src.check_stale() == []  # segnalato una volta sola
    src._last_seen["BTC/USDT"] = now[0]
    assert [(s.symbol, s.healthy) for s in src.check_stale()] == [("BTC/USDT", True)]


class FakeWS:
    def __init__(self, messages, fail=False):
        self.messages, self.fail = messages, fail

    async def __aenter__(self):
        if self.fail:
            raise OSError("rete giu")
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for m in self.messages:
            yield json.dumps(m)


def test_ws_reconnects_after_failure():
    msg = {"stream": "btcusdt@bookTicker",
           "data": {"u": 1, "s": "BTCUSDT", "b": "1", "B": "1", "a": "2", "A": "1"}}
    attempts = []

    def connect(url, **kw):
        attempts.append(url)
        return FakeWS([msg], fail=len(attempts) == 1)

    real_sleep = asyncio.sleep

    async def no_sleep(_):
        await real_sleep(0)

    async def run():
        src = BinanceLiveSource(["BTC/USDT"], ws_connect=connect, sleep=no_sleep)
        task = asyncio.create_task(src._ws_loop())
        seen = []
        while not any(isinstance(e, BookTop) for e in seen):
            seen.append(await asyncio.wait_for(src._next(), 1))
        task.cancel()
        return seen

    seen = asyncio.run(run())
    statuses = [(e.symbol, e.healthy) for e in seen if isinstance(e, MarketStatus)]
    assert ("*", False) in statuses and ("*", True) in statuses
    assert len(attempts) >= 2


# --- motore e pannello ----------------------------------------------------------------

@pytest.fixture
def engine(cfg, tmp_path):
    sent = []

    async def notify(text):
        sent.append(text)

    e = Engine(cfg, EventStore(tmp_path / "ev.sqlite3"), ["BTC/USDT", "ETH/USDT"], notify=notify,
               clock=lambda: T0)
    e.sent = sent
    return e


def test_engine_records_candles_and_status(engine):
    engine.data_alert_after_s = 0  # l'avviso di connessione persa arriva solo se non torna entro il tempo

    async def run():
        for i in range(60):
            await engine.handle(minute(i))
        await engine.handle(MarketStatus("*", True, "connesso", T0))
        await engine.handle(MarketStatus("*", False, "riconnessione", T0))
        await asyncio.sleep(0.01)
        await engine.handle(MarketStatus("BTC/USDT", False, "nessun dato", T0))
        await asyncio.sleep(0.01)  # anche l'avviso della coppia muta parte solo dopo l'attesa

    asyncio.run(run())
    types = [e.type for e in engine.store.iter()]
    assert types.count("candle") == 1
    assert engine.state.markets["BTC/USDT"].healthy is False
    assert any("Connessione ai dati persa" in s for s in engine.sent)
    assert any("BTC/USDT" in s for s in engine.sent)


OWNER = 4242


def test_panel_ignores_strangers(engine):
    p = ControlPanel(engine, OWNER, clock=lambda: T0)
    assert asyncio.run(p.on_text(999, "private", "/start")) is None
    assert asyncio.run(p.on_text(OWNER, "group", "/start")) is None
    assert asyncio.run(p.on_button(999, "private", "stop")) is None
    assert [e.type for e in engine.store.iter("unauthorized")] == ["unauthorized"] * 3
    assert not engine.state.stopped


def test_panel_menu_status_pause_resume(engine):
    p = ControlPanel(engine, OWNER, clock=lambda: T0)
    assert asyncio.run(p.on_text(OWNER, "private", "/start")).buttons
    assert "attivo" in asyncio.run(p.on_button(OWNER, "private", "stato")).text
    assert "pausa" in asyncio.run(p.on_button(OWNER, "private", "pausa")).text
    assert engine.state.paused
    assert "gia in pausa" in asyncio.run(p.on_button(OWNER, "private", "pausa")).text
    asyncio.run(p.on_button(OWNER, "private", "riprendi"))
    assert not engine.state.paused
    assert "10.000,00 USDT" in asyncio.run(p.on_button(OWNER, "private", "portafoglio")).text


def test_stop_needs_confirmation_within_30s(engine):
    now = [T0]
    p = ControlPanel(engine, OWNER, clock=lambda: now[0])
    r = asyncio.run(p.on_button(OWNER, "private", "stop"))
    confirm = r.buttons[0][0][1]
    assert not engine.state.stopped
    now[0] = T0 + timedelta(seconds=31)
    assert "scaduta" in asyncio.run(p.on_button(OWNER, "private", confirm)).text
    assert not engine.state.stopped
    r = asyncio.run(p.on_button(OWNER, "private", "stop"))
    assert "fermato" in asyncio.run(p.on_button(OWNER, "private", r.buttons[0][0][1])).text
    assert engine.state.stopped
    assert "riavvialo" in asyncio.run(p.on_button(OWNER, "private", "riprendi")).text


def test_forged_confirmation_rejected(engine):
    p = ControlPanel(engine, OWNER, clock=lambda: T0)
    assert "non valida" in asyncio.run(p.on_button(OWNER, "private", "conferma:deadbeef")).text
    assert not engine.state.stopped


# --- log ------------------------------------------------------------------------------

def test_token_never_in_logs(caplog):
    token = "123456789:AAH" + "x" * 32
    logger = logging.getLogger("prova")
    caplog.handler.addFilter(RedactSecrets([token]))
    with caplog.at_level(logging.INFO, logger="prova"):
        logger.info("chiamata a https://api.telegram.org/bot%s/getUpdates", token)
        logger.warning("altro token 987654321:%s", "B" * 35)
        try:
            raise RuntimeError(f"errore con {token}")
        except RuntimeError:
            logger.exception("fallito")
    text = caplog.text
    assert token not in text and "B" * 35 not in text
    assert "***" in text


def test_book_update_marks_pair_fresh(engine):
    from agent.telegram.panel import ControlPanel as CP

    asyncio.run(engine.handle(BookTop("BTC/USDT", D("1"), D("1"), D("2"), D("1"), T0)))
    assert engine.state.markets["BTC/USDT"].healthy is True
    text = asyncio.run(CP(engine, OWNER, clock=lambda: T0).on_button(OWNER, "private", "stato")).text
    assert "Coppie con dati freschi: 1 su 2" in text
