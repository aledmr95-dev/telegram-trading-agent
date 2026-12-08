import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.broker.base import Fill, OrderClosed, OrderRequest
from agent.broker.paper import PaperBroker
from agent.data.binance_live import parse_klines
from agent.data.source import BookTop, Candle, Trade
from agent.engine import Engine
from agent.events import EventStore
from agent.metrics import TwinTracker, daily_sharpe, max_drawdown, permutation_p_value, strategy_metrics
from agent.models import Exit, Intent, OrderType
from agent.portfolio import Portfolio
from agent.strategies.indicators import EMA
from agent.strategies.trend_basket import TrendBasket, TrendBasketParams
from agent.telegram.panel import ControlPanel

T0 = datetime(2026, 12, 7, tzinfo=UTC)
FEE = D("0.001")


def book(sym, bid, ask, t=T0):
    return BookTop(sym, D(bid), D("10"), D(ask), D("10"), t)


def trade(sym, price, qty, t=T0):
    return Trade(sym, D(price), D(qty), False, t)


def req(cid, side, otype, qty, price=None, expires=None, purpose="entry", sym="BTC/USDT"):
    return OrderRequest(cid, "trend_basket", sym, side, D(qty), otype,
                        D(price) if price else None, expires, purpose)


# --- broker paper ---------------------------------------------------------------------

def test_market_buy_pays_ask_and_taker_fee():
    b = PaperBroker(FEE, FEE)
    b.on_market(book("BTC/USDT", "100", "101"))
    (f,) = b.submit(req("m1", "buy", OrderType.MARKET, "2"), T0)
    assert (f.price, f.quantity, f.fee, f.liquidity) == (D("101"), D("2"), D("0.202"), "taker")
    assert b.open_orders() == []


def test_market_order_waits_for_book():
    b = PaperBroker(FEE, FEE)
    assert b.submit(req("m1", "buy", OrderType.MARKET, "1"), T0) == []
    (f,) = b.on_market(book("BTC/USDT", "100", "101"))
    assert f.price == D("101")


def test_limit_touched_is_not_filled():
    b = PaperBroker(FEE, FEE)
    b.submit(req("l1", "buy", OrderType.LIMIT, "1", "100"), T0)
    assert b.on_market(trade("BTC/USDT", "100", "5")) == []
    (f,) = b.on_market(trade("BTC/USDT", "99.99", "5"))
    assert (f.price, f.liquidity, f.fee) == (D("100"), "maker", D("0.1"))


def test_limit_partial_fills_limited_by_traded_volume():
    b = PaperBroker(FEE, FEE)
    b.submit(req("l1", "buy", OrderType.LIMIT, "3", "100"), T0)
    (f1,) = b.on_market(trade("BTC/USDT", "99", "1"))
    (f2,) = b.on_market(trade("BTC/USDT", "98", "5"))
    assert (f1.quantity, f2.quantity) == (D("1"), D("2"))
    assert b.open_orders() == []


def test_volume_is_shared_fifo_between_orders():
    b = PaperBroker(FEE, FEE)
    b.submit(req("a", "buy", OrderType.LIMIT, "1", "100"), T0)
    b.submit(req("b", "buy", OrderType.LIMIT, "1", "100", sym="BTC/USDT"), T0)
    fills = b.on_market(trade("BTC/USDT", "99", "1.5"))
    assert [(f.client_id, f.quantity) for f in fills] == [("a", D("1")), ("b", D("0.5"))]


def test_stop_fills_at_bid_even_in_gap():
    b = PaperBroker(FEE, FEE)
    b.submit(req("s1", "sell", OrderType.STOP, "1", "95", purpose="stop"), T0)
    assert b.on_market(book("BTC/USDT", "96", "96.1")) == []
    (f,) = b.on_market(book("BTC/USDT", "90", "90.1"))  # gap sotto lo stop
    assert (f.price, f.liquidity) == (D("90"), "taker")


def test_expiry_and_cancel():
    b = PaperBroker(FEE, FEE)
    b.submit(req("l1", "buy", OrderType.LIMIT, "1", "100", expires=T0 + timedelta(hours=1)), T0)
    assert b.on_market(book("BTC/USDT", "101", "102", T0 + timedelta(minutes=30))) == []
    (c,) = b.on_market(book("BTC/USDT", "101", "102", T0 + timedelta(hours=1)))
    assert isinstance(c, OrderClosed) and c.reason == "expired" and c.filled == 0
    b.submit(req("l2", "buy", OrderType.LIMIT, "1", "100"), T0)
    assert b.cancel("l2", T0).reason == "cancelled"
    assert b.cancel("l2", T0) is None


@pytest.mark.parametrize("bad", [
    req("x", "buy", OrderType.LIMIT, "1"),            # limit senza prezzo
    req("x", "buy", OrderType.STOP, "1", "10"),       # stop di acquisto
    req("x", "buy", OrderType.MARKET, "0"),
])
def test_invalid_orders(bad):
    with pytest.raises(ValueError):
        PaperBroker(FEE, FEE).submit(bad, T0)


# --- portafoglio: riconciliazione al centesimo ------------------------------------------

def fill(side, qty, price, fee, purpose="entry", t=T0):
    return Fill("x", "trend_basket", "BTC/USDT", side, D(qty), D(price), D(fee), "maker", t, purpose)


def test_round_trip_reconciles(cfg):
    pf = Portfolio(cfg)
    assert pf.apply(fill("buy", "0.5", "1000", "0.5"), stop_price=D("920")) is None
    pf.mark("BTC/USDT", D("1100"))
    assert pf.equity() == D("10000") - D("500.5") + D("550")
    trade = pf.apply(fill("sell", "0.5", "1100", "0.55", "exit", T0 + timedelta(hours=5)), exit_reason="uscita")
    # Calcolo indipendente: 550 - 0,55 - 500 - 0,5
    assert trade.pnl == D("48.95")
    assert pf.cash == D("10048.95") and pf.equity() == D("10048.95")
    assert trade.return_pct == D("48.95") / D("500")
    assert pf.strategy_equity("trend_basket") == D("4048.95")
    assert pf.positions == {}


def test_partial_sells_and_multiple_buys(cfg):
    pf = Portfolio(cfg)
    pf.apply(fill("buy", "1", "100", "0.1"), stop_price=D("90"))
    pf.apply(fill("buy", "1", "110", "0.11"))
    assert pf.positions[("trend_basket", "BTC/USDT")].entry_price == D("105")
    assert pf.apply(fill("sell", "0.5", "120", "0.06", "exit")) is None
    t = pf.apply(fill("sell", "1.5", "90", "0.135", "stop"))
    assert t.pnl == D("60") + D("135") - D("210.21") - D("0.06") - D("0.135")
    assert pf.cash == D("10000") + t.pnl


def test_sell_without_position_rejected(cfg):
    with pytest.raises(ValueError):
        Portfolio(cfg).apply(fill("sell", "1", "100", "0"))


def test_day_and_week_rollover(cfg):
    pf = Portfolio(cfg)
    pf.roll(T0)  # lunedi 7 dicembre 2026
    pf.apply(fill("buy", "1", "1000", "0"), stop_price=D("900"))
    pf.mark("BTC/USDT", D("800"))
    pf.roll(T0 + timedelta(hours=5))
    assert pf.day_start_equity == D("10000")
    pf.roll(T0 + timedelta(days=1))
    assert pf.day_start_equity == D("9800") and pf.week_start_equity == D("10000")
    pf.roll(T0 + timedelta(days=7))
    assert pf.week_start_equity == D("9800")


# --- strategia A ----------------------------------------------------------------------

def c4h(i, close, sym="BTC/USDT", complete=True):
    return Candle(sym, "4h", T0 + timedelta(hours=4 * i), D(close), D(close), D(close), D(close), D(1), True,
                  complete)


def small_params():
    return TrendBasketParams(ema_bars=10, slope_bars=3, momentum_bars=4)


def test_ema_matches_definition():
    e = EMA(3)
    assert [e.update(D(x)) for x in [1, 2, 3]] == [None, None, D(2)]
    assert e.update(D(6)) == D(2) + D("0.5") * (D(6) - D(2))


def test_trend_entry_in_uptrend_only():
    s = TrendBasket(("BTC/USDT",), small_params())
    s.warmup([c4h(i, 100 + i) for i in range(20)])
    (sig,) = s.on_candle(c4h(20, 121), lambda _: False)
    assert isinstance(sig, Intent) and sig.order_type is OrderType.LIMIT
    assert sig.stop_price == D("121") * D("0.92")

    down = TrendBasket(("BTC/USDT",), small_params())
    down.warmup([c4h(i, 200 - i) for i in range(20)])
    assert down.on_candle(c4h(20, 179), lambda _: False) == []


def test_trend_no_signal_on_incomplete_or_unknown_or_short_history():
    s = TrendBasket(("BTC/USDT",), small_params())
    s.warmup([c4h(i, 100 + i) for i in range(20)])
    assert s.on_candle(c4h(20, 121, complete=False), lambda _: False) == []
    assert s.on_candle(c4h(21, 121, sym="DOGE/USDT"), lambda _: False) == []
    fresh = TrendBasket(("BTC/USDT",), small_params())
    assert fresh.on_candle(c4h(0, 100), lambda _: False) == []


def test_trend_exit_below_band():
    s = TrendBasket(("BTC/USDT",), small_params())
    s.warmup([c4h(i, 100 + i) for i in range(20)])
    assert s.on_candle(c4h(20, 118), lambda _: True) == []          # sopra la banda: resta
    (ex,) = s.on_candle(c4h(21, 90), lambda _: True)
    assert isinstance(ex, Exit)


# --- gemelli e metriche --------------------------------------------------------------

def hour(i, close, sym="BTC/USDT"):
    return Candle(sym, "1h", T0 + timedelta(hours=i), D(close), D(close), D(close), D(close), D(1), True)


def test_twin_is_deterministic_and_inside_window():
    tw = TwinTracker(FEE, FEE)
    for i in range(400):
        tw.add(hour(i, 100 + i))
    opened, closed = T0 + timedelta(hours=300), T0 + timedelta(hours=310)
    a = tw.twin("trend_basket", "BTC/USDT", opened, closed, D("1000"))
    b = tw.twin("trend_basket", "BTC/USDT", opened, closed, D("1000"))
    assert a == b
    assert opened - timedelta(days=7, hours=1) <= a.entry_time < opened
    assert a.exit_time - a.entry_time == timedelta(hours=10)
    expected = (a.exit_price * (1 - FEE)) / (a.entry_price * (1 + FEE)) - 1
    assert a.return_pct == expected and a.pnl == expected * D("1000")


def test_twin_needs_history():
    assert TwinTracker(FEE, FEE).twin("x", "BTC/USDT", T0, T0 + timedelta(hours=1), D(1)) is None


def test_permutation_detects_real_edge_and_not_noise():
    assert permutation_p_value([0.01] * 20) < 0.01
    assert permutation_p_value([0.01, -0.01] * 10) > 0.3
    assert permutation_p_value([0.01]) is None


def test_strategy_metrics():
    trades = [
        {"trade_id": "a", "pnl": "30", "return_pct": "0.03", "opened_at": "2026-12-01T10:00:00+00:00"},
        {"trade_id": "b", "pnl": "-10", "return_pct": "-0.01", "opened_at": "2026-12-08T10:00:00+00:00"},
        {"trade_id": "c", "pnl": "20", "return_pct": "0.02", "opened_at": "2026-12-08T11:00:00+00:00"},
    ]
    m = strategy_metrics(trades, {"a": 0.0, "b": 0.0})
    assert m.trades == 3 and m.net_pnl == 40 and m.profit_factor == 5
    assert m.paired == 2 and m.twin_edge == pytest.approx(0.01) and m.weeks == 2
    assert strategy_metrics([], {}).trades == 0


def test_sharpe_and_drawdown():
    assert daily_sharpe([100, 100]) is None
    assert daily_sharpe([100, 101, 102, 101.5, 103]) > 0
    assert max_drawdown([100, 120, 90, 130]) == pytest.approx(0.25)


def test_parse_klines_drops_open_candle():
    now = datetime.fromtimestamp(1765080000, tz=UTC)
    rows = [
        [1765065600000, "1", "2", "0.5", "1.5", "10", 1765079999999, "0", 0, "0", "0", "0"],
        [1765080000000, "1.5", "2", "1", "1.8", "3", 1765094399999, "0", 0, "0", "0", "0"],
    ]
    out = parse_klines("BTC/USDT", "4h", rows, now)
    assert len(out) == 1 and out[0].close == D("1.5")


# --- motore end-to-end -----------------------------------------------------------------

class OneShot:
    """Strategia finta: entra alla prima candela 1h, esce alla terza."""

    name = "trend_basket"
    version = "test"
    interval = "1h"
    symbols = ("BTC/USDT",)

    def __init__(self, stop="9000"):
        self.n = 0
        self.stop = D(stop)

    def warmup(self, candles):
        pass

    def on_candle(self, c, has_position):
        self.n += 1
        if self.n == 1:
            return [Intent("trend_basket", c.symbol, c.close, self.stop, OrderType.LIMIT, reason="prova")]
        if self.n == 3 and has_position(c.symbol):
            return [Exit("trend_basket", c.symbol, "uscita di prova")]
        return []


def minute_candle(i, close="10000"):
    return Candle("BTC/USDT", "1m", T0 + timedelta(minutes=i), D(close), D(close), D(close), D(close),
                  D(1), True)


@pytest.fixture
def make_engine(cfg, tmp_path):
    def _make(strategy):
        sent = []

        async def notify(t):
            sent.append(t)

        e = Engine(cfg, EventStore(tmp_path / "e.sqlite3"), ["BTC/USDT"], strategies=[strategy],
                   notify=notify, clock=lambda: T0)
        e.sent = sent
        for i in range(200):  # storico orario per i gemelli
            e.twins.add(Candle("BTC/USDT", "1h", T0 - timedelta(hours=200 - i), D("9500"), D("9500"),
                               D("9500"), D("9500"), D(1), True))
        return e
    return _make


async def feed_hour(e, h, close="10000", fresh_book=False):
    for m in range(60):
        if fresh_book and m == 59:  # book fresco alla chiusura: le uscite a mercato non usano prezzi vecchi
            t = T0 + timedelta(minutes=h * 60 + m, seconds=59)  # come dal vivo: pochi secondi prima
            await e.handle(book("BTC/USDT", str(D(close) - 1), str(D(close) + 1), t))
        await e.handle(minute_candle(h * 60 + m, close))


def test_full_trade_cycle_with_twin(make_engine):
    e = make_engine(OneShot())

    async def run():
        await e.handle(book("BTC/USDT", "9999", "10001"))
        await feed_hour(e, 0)                                   # segnale d'ingresso
        assert [m.purpose for m in e.orders.values()] == ["entry"]
        await e.handle(trade("BTC/USDT", "9990", "5", T0 + timedelta(hours=1)))  # limit attraversato
        assert ("trend_basket", "BTC/USDT") in e.portfolio.positions
        assert [m.purpose for m in e.orders.values()] == ["stop"]
        await e.handle(book("BTC/USDT", "10499", "10501", T0 + timedelta(hours=1, minutes=1)))
        await feed_hour(e, 1, "10500")
        await feed_hour(e, 2, "10500", fresh_book=True)         # segnale d'uscita
        assert e.portfolio.positions == {}
        assert e.orders == {}

    asyncio.run(run())
    types = [ev.type for ev in e.store.iter()]
    for t in ["signal", "risk_decision", "order_submitted", "fill", "exit_signal", "position_closed", "twin_closed"]:
        assert t in types, t
    (closed,) = [ev.payload for ev in e.store.iter("position_closed")]
    assert D(closed["pnl"]) > 0
    assert D(closed["pnl"]) == e.portfolio.cash - D("10000")
    assert any(s.startswith("Ingresso") for s in e.sent) and any(s.startswith("Uscita") for s in e.sent)
    assert e.store.verify() == (True, None)


def test_stop_loss_closes_position(make_engine):
    e = make_engine(OneShot(stop="9800"))

    async def run():
        await e.handle(book("BTC/USDT", "9999", "10001"))
        await feed_hour(e, 0)
        await e.handle(trade("BTC/USDT", "9990", "5", T0 + timedelta(hours=1)))
        await e.handle(book("BTC/USDT", "9700", "9701", T0 + timedelta(hours=1, minutes=2)))

    asyncio.run(run())
    (closed,) = [ev.payload for ev in e.store.iter("position_closed")]
    assert closed["exit_reason"] == "stop" and D(closed["exit_price"]) == D("9700")
    # Perdita entro il rischio pianificato piu lo slittamento del gap
    assert D(closed["pnl"]) < 0


def test_paused_engine_rejects_entries(make_engine):
    e = make_engine(OneShot())
    e.pause("prova")

    async def run():
        await e.handle(book("BTC/USDT", "9999", "10001"))
        await feed_hour(e, 0)

    asyncio.run(run())
    (d,) = [ev.payload for ev in e.store.iter("risk_decision")]
    assert d["approved"] is False and e.orders == {}


def test_emergency_stop_closes_everything(make_engine):
    e = make_engine(OneShot())

    async def run():
        await e.handle(book("BTC/USDT", "9999", "10001"))
        await feed_hour(e, 0)
        await e.handle(trade("BTC/USDT", "9990", "5", T0 + timedelta(hours=1)))
        await e.handle(book("BTC/USDT", "9999", "10001", T0 + timedelta(hours=1)))
        await e.stop("prova")

    asyncio.run(run())
    assert e.portfolio.positions == {} and e.state.stopped
    assert [ev.payload["exit_reason"] for ev in e.store.iter("position_closed")] == ["stop d'emergenza"]


def test_entry_reprices_after_five_minutes(make_engine):
    e = make_engine(OneShot())

    async def run():
        await e.handle(book("BTC/USDT", "9999", "10001"))
        await feed_hour(e, 0)
        (first,) = e.broker.open_orders()
        await e.handle(book("BTC/USDT", "10100", "10101", e.now() + timedelta(minutes=6)))
        (second,) = e.broker.open_orders()
        return first, second

    first, second = asyncio.run(run())
    assert second.price == D("10100") > first.price
    assert second.expires_at == first.expires_at


def test_panel_shows_positions_and_performance(make_engine):
    e = make_engine(OneShot())

    async def run():
        await e.handle(book("BTC/USDT", "9999", "10001"))
        await feed_hour(e, 0)
        await e.handle(trade("BTC/USDT", "9990", "5", T0 + timedelta(hours=1)))
        p = ControlPanel(e, 1, clock=lambda: T0 + timedelta(hours=3))
        pos = (await p.on_button(1, "private", "posizioni")).text
        await feed_hour(e, 1)
        await feed_hour(e, 2, fresh_book=True)
        perf = (await p.on_button(1, "private", "rendimento")).text
        hist = (await p.on_button(1, "private", "storico")).text
        return pos, perf, hist

    pos, perf, hist = asyncio.run(run())
    assert "BTC/USDT" in pos and "stop" in pos
    assert "1 trade" in perf and "gemelli" in perf
    assert "uscita di prova" in hist


def test_orders_start_at_the_candle_close(make_engine):
    """Rilievo Codex: la candela oraria si chiude alle 01:00, non alle 00:59 del suo ultimo minuto."""
    e = make_engine(OneShot())

    async def run():
        await e.handle(book("BTC/USDT", "9999", "10001"))
        await feed_hour(e, 0)
    asyncio.run(run())
    (meta,) = e.orders.values()
    (order,) = e.broker.open_orders()
    assert meta.placed_at == T0 + timedelta(hours=1)
    assert (order.expires_at - meta.placed_at).total_seconds() % 3600 == 0  # scadenza a ore intere dalla chiusura
