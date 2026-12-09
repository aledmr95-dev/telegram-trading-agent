import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.data.binance_live import parse_funding_history, parse_klines, parse_message
from agent.data.candles import CandleAggregator
from agent.data.source import BookTop, Candle, FundingInfo, Trade
from agent.engine import Engine
from agent.events import EventStore
from agent.main import build_strategies
from agent.models import Intent, OrderType, SymbolRules
from agent.secrets_store import validate
from agent.strategies.flow_divergence import FlowDivergence, Setup
from agent.strategies.funding_squeeze import FundingSqueeze

T0 = datetime(2026, 12, 7, tzinfo=UTC)
SYM = "BTC/USDT"


def book(bid, ask, t):
    return BookTop(SYM, D(bid), D("10"), D(ask), D("10"), t)


def trade(price, qty, t):
    return Trade(SYM, D(price), D(qty), False, t)


@dataclass
class Pos:
    opened_at: datetime


def no_pos(symbol):
    return None


# --- dati -------------------------------------------------------------------------------

def test_taker_buy_volume_from_klines_and_websocket():
    row = [1765065600000, "1", "2", "0.5", "1.5", "10", 1765069199999, "0", 0, "4", "0", "0"]
    (c,) = parse_klines(SYM, "1h", [row], datetime.fromtimestamp(1765080000, tz=UTC))
    assert c.taker_buy_volume == D("4") and c.flow_delta == D("-2")
    msg = {"stream": "btcusdt@kline_1m", "data": {"e": "kline", "s": "BTCUSDT", "k": {
        "t": 1765065600000, "i": "1m", "o": "1", "h": "2", "l": "0.5", "c": "1.5", "v": "10",
        "V": "7", "x": True}}}
    (k,) = parse_message(msg, {"BTCUSDT": SYM})
    assert k.taker_buy_volume == D("7") and k.flow_delta == D("4")


def minute(i, taker="1"):
    return Candle(SYM, "1m", T0 + timedelta(minutes=i), D(1), D(1), D(1), D(1), D(2), True,
                  taker_buy_volume=None if taker is None else D(taker))


def test_aggregator_sums_taker_buy_and_marks_unknown():
    agg = CandleAggregator(("1h",))
    out = [c for i in range(61) for c in agg.add(minute(i))]
    assert out[0].taker_buy_volume == D(60) and out[0].flow_delta == D(0)
    agg = CandleAggregator(("1h",))
    out = [c for i in range(61) for c in agg.add(minute(i, None if i == 5 else "1"))]
    assert out[0].taker_buy_volume is None and out[0].flow_delta is None


def test_funding_history_merges_settlements_and_open_interest():
    h = 3_600_000
    t = int(T0.timestamp() * 1000)
    rates = [{"fundingTime": t - 16 * h, "fundingRate": "-0.0002"},
             {"fundingTime": t - 8 * h, "fundingRate": "-0.00015"},
             {"fundingTime": t - 40 * h, "fundingRate": "0.0001"}]
    oi = [{"timestamp": t - 10 * h, "sumOpenInterest": "1000"}, {"timestamp": t - 2 * h, "sumOpenInterest": "1100"}]
    out = parse_funding_history(SYM, rates, oi)
    assert [f.ts for f in out] == sorted(f.ts for f in out)
    assert out[0].settled_rate == D("0.0001") and out[0].open_interest is None
    last = out[-1]
    assert last.open_interest == D("1100") and last.settled_rate == D("-0.00015")


def test_token_paste_with_invisible_characters_is_cleaned():
    s = validate("\x16 123456789:ABCdefGHIjklMNOpqrSTUvwxYZ_123456789 \r", " 42 ")
    assert s.token == "123456789:ABCdefGHIjklMNOpqrSTUvwxYZ_123456789" and s.owner_id == 42


def test_all_three_strategies_are_built(cfg):
    names = {s.name for s in build_strategies(cfg, retired=frozenset())}
    assert names == {"trend_basket", "funding_squeeze", "flow_divergence"}


def test_b_and_c_are_switched_off_even_if_config_lists_them(cfg):
    # la config.toml di Alessandro elenca ancora B e C (e dal 9/12/2026 la vecchia A): nel backtest non si costruiscono
    assert {s.name for s in build_strategies(cfg)} == set()


def test_live_b_and_c_keep_only_their_exits(cfg, tmp_path):
    """Dal vivo B e C girano solo uscite: una posizione aperta prima dell'aggiornamento esce con le loro
    regole, ogni nuovo ingresso e rifiutato anche dal Risk Manager."""
    from agent.engine import Engine
    from agent.events import EventStore

    built = build_strategies(cfg, live=True)
    retired = {s.name for s in built if getattr(s, "exit_only", False)}
    assert retired == {"funding_squeeze", "flow_divergence", "trend_basket"}
    e = Engine(cfg, EventStore(tmp_path / "ev.sqlite3"), [SYM], strategies=built)
    assert e.risk.retired == retired
    intent = Intent("flow_divergence", SYM, D("100"), D("98"), OrderType.LIMIT, reason="prova")
    d = e.risk.evaluate(intent, e.risk_state(), SymbolRules(D("0.00001"), D("5")))
    assert not d.approved and "solo uscite" in d.reasons[0]


def test_candidates_need_promotion_and_their_registered_coins(cfg):
    from dataclasses import replace

    from agent.config import ConfigError, StrategyConfig
    from agent.strategies.trend_cash import TrendCash

    c = replace(cfg, strategies={**cfg.strategies,
                                 "trend_cassa": StrategyConfig("trend_cassa", D("0.1"), 2, TrendCash.universe)})
    assert "trend_cassa" in {s.name for s in build_strategies(c)}  # backtest: si
    assert "trend_cassa" in {s.name for s in build_strategies(c, live=True)}  # dal vivo: promosso il 9/12/2026
    from agent.strategies.trend_basket_v2 import TrendBasketV2
    v2 = replace(cfg, strategies={**cfg.strategies, "trend_basket_v2": StrategyConfig(
        "trend_basket_v2", D("0.1"), 4, tuple(TrendBasketV2.universe))})
    assert "trend_basket_v2" in {s.name for s in build_strategies(v2)}
    assert "trend_basket_v2" not in {s.name for s in build_strategies(v2, live=True)}  # A-v2 scartata
    c = replace(cfg, strategies={**cfg.strategies,
                                 "trend_cassa": StrategyConfig("trend_cassa", D("0.1"), 2, ("BTC/USDT",))})
    with pytest.raises(ConfigError):
        build_strategies(c)


def test_legacy_backtest_refuses_weight_strategies(cfg):
    from dataclasses import replace

    from agent.backtest.run import legacy_refusal
    from agent.config import StrategyConfig
    from agent.strategies.trend_cash import TrendCash

    assert "spente" in legacy_refusal(cfg)  # dal 9/12/2026 anche la vecchia A: niente da provare a trade
    c = replace(cfg, strategies={**cfg.strategies,
                                 "trend_cassa": StrategyConfig("trend_cassa", D("0.1"), 2, TrendCash.universe)})
    assert "backtest_lenti" in legacy_refusal(c)


# --- strategia B ------------------------------------------------------------------------

def c4h(close_time, o, h, l, c, complete=True):
    return Candle(SYM, "4h", close_time - timedelta(hours=4), D(o), D(h), D(l), D(c), D(10), True, complete)


def squeeze(last="-0.0002", oi_then="1000", oi_now="1040", predicted="-0.0001", history=60, base="0.0001"):
    """B-v2: 30 giorni di regolamenti allo 0,01% (la norma), poi l'ultimo come indicato."""
    s = FundingSqueeze((SYM,))
    s.warmup([c4h(T0 - timedelta(hours=8), "100", "103", "101", "102"),
              c4h(T0 - timedelta(hours=4), "102", "103", "102", "102.5")])
    times = [T0 - timedelta(hours=8 * (history - i)) for i in range(history)]
    rates = [D(base)] * (history - 1) + [D(last)]
    events = [FundingInfo(SYM, r, None, t, r, t) for t, r in zip(times, rates, strict=True)]
    events.append(FundingInfo(SYM, D(predicted), D(oi_then), T0 - timedelta(hours=24, minutes=30)))
    s.warmup_market(events)
    s.on_market(FundingInfo(SYM, D(predicted), D(oi_now), T0 - timedelta(minutes=5)), no_pos)
    return s


def test_squeeze_enters_with_half_target_and_breakeven():
    s = squeeze()
    (i,) = s.on_candle(c4h(T0, "100", "104.5", "101.5", "104"), no_pos)
    assert isinstance(i, Intent) and i.order_type is OrderType.LIMIT
    assert s.version == "B-v2"
    assert i.entry_price == D("104")
    assert i.stop_price == D("101") * D("0.999")          # 0,1% sotto il minimo di 12 ore
    assert i.target_price == i.entry_price + 2 * (i.entry_price - i.stop_price)
    assert i.target_fraction == D("0.5") and i.breakeven_after_target


def test_squeeze_stop_is_capped_at_four_percent():
    s = squeeze()
    s._lows[SYM].push(D("80"))  # minimo lontanissimo
    s._lows[SYM].push(D("101"))
    (i,) = s.on_candle(c4h(T0, "100", "104.5", "101.5", "104"), no_pos)
    assert i.stop_price == D("104") * D("0.96")


@pytest.mark.parametrize("kwargs,candle", [
    ({"last": "0.0001"}, ("100", "104.5", "101.5", "104")),           # funding alla norma, non sotto
    ({"last": "0.00012", "base": "0.0003"}, ("100", "104.5", "101.5", "104")),  # basso per la moneta ma non sotto 0,01%
    ({"history": 30}, ("100", "104.5", "101.5", "104")),              # meno di 20 giorni di storia
    ({"oi_now": "1020"}, ("100", "104.5", "101.5", "104")),           # open interest solo +2%
    ({}, ("104", "104.5", "101.5", "103")),                            # candela in ribasso
    ({}, ("102", "103", "101.5", "102.8")),                            # verde ma sotto il massimo precedente (103)
])
def test_squeeze_needs_every_condition(kwargs, candle):
    assert squeeze(**kwargs).on_candle(c4h(T0, *candle), no_pos) == []


def test_squeeze_funding_must_be_among_the_lowest_fifth_of_its_month():
    """Un funding a -0,005% non basta se nel mese la moneta e stata spesso piu negativa."""
    s = FundingSqueeze((SYM,))
    s.warmup([c4h(T0 - timedelta(hours=4), "102", "103", "102", "102.5")])
    rates = [D("-0.0003")] * 30 + [D("0.0001")] * 29 + [D("-0.00005")]
    events = [FundingInfo(SYM, r, None, T0 - timedelta(hours=8 * (60 - i)), r, T0 - timedelta(hours=8 * (60 - i)))
              for i, r in enumerate(rates)]
    events.append(FundingInfo(SYM, D(0), D(1000), T0 - timedelta(hours=24, minutes=30)))
    s.warmup_market(events)
    s.on_market(FundingInfo(SYM, D(0), D(1100), T0 - timedelta(minutes=5)), no_pos)
    assert s.on_candle(c4h(T0, "100", "104.5", "101.5", "104"), no_pos) == []


def test_squeeze_ignores_stale_open_interest_and_incomplete_candles():
    s = squeeze()
    assert s.on_candle(c4h(T0 + timedelta(hours=4), "100", "104.5", "101.5", "104"), no_pos) == []  # oi vecchio
    s = squeeze()
    assert s.on_candle(c4h(T0, "100", "104.5", "101.5", "104", complete=False), no_pos) == []


def test_squeeze_exits_when_funding_is_back_to_its_median_or_after_72_hours():
    s = squeeze()
    def held(sym):
        return Pos(T0 - timedelta(hours=8))

    assert s.on_candle(c4h(T0, "100", "104.5", "101.5", "104"), held) == []  # previsto ancora sotto la mediana
    s.on_market(FundingInfo(SYM, D("0.0001"), D("1000"), T0), held)       # tornato alla norma
    (ex,) = s.on_candle(c4h(T0 + timedelta(hours=4), "104", "105", "103", "104"), held)
    assert "mediana" in ex.reason
    s = squeeze()
    (ex,) = s.on_candle(c4h(T0, "104", "105", "103", "104"), lambda sym: Pos(T0 - timedelta(hours=72)))
    assert "72 ore" in ex.reason


def test_squeeze_keeps_only_thirty_days_of_settlements():
    s = squeeze(history=200)
    assert s.snapshot(SYM, T0)["settlements"] <= 91


# --- strategia C ------------------------------------------------------------------------

def h1(i, low, delta, high="101", taker=True):
    vol = D(100)
    tb = (vol + D(delta)) / 2 if taker else None
    return Candle(SYM, "1h", T0 + timedelta(hours=i), D(100), D(high), D(low), D(100), vol, True,
                  taker_buy_volume=tb)


def history(after_min_delta, gap_at=None):
    """47 ore: minimo precedente a 95 all'ora 10, poi flusso a seconda del caso."""
    return [h1(i, "95" if i == 10 else "100", -5 if i <= 10 else after_min_delta, taker=(i != gap_at))
            for i in range(47)]


def armed():
    s = FlowDivergence((SYM,))
    s.warmup(history(1))
    assert s.on_candle(h1(47, "94", -10, high="96"), no_pos) == []
    return s


def test_flow_arms_on_new_low_with_stronger_buying():
    s = armed()
    st = s.setups[SYM]
    assert st.high == D("96") and st.low == D("94")
    assert st.cvd_now > st.cvd_before
    assert st.expires_at == T0 + timedelta(hours=48 + 4)


def test_flow_no_setup_without_divergence_or_after_a_data_gap():
    s = FlowDivergence((SYM,))
    s.warmup(history(-2))
    s.on_candle(h1(47, "94", -10, high="96"), no_pos)
    assert s.setups == {}
    s = FlowDivergence((SYM,))
    s.warmup(history(1, gap_at=30))  # il CVD prima del buco non e confrontabile
    s.on_candle(h1(47, "94", -10, high="96"), no_pos)
    assert s.setups == {}


def test_flow_enters_once_when_price_breaks_the_high():
    s = armed()
    t = T0 + timedelta(hours=49)
    assert s.on_market(trade("95.9", "1", t), no_pos) == []
    (i,) = s.on_market(trade("96.1", "1", t), no_pos)
    assert i.entry_price == D("96") and i.stop_price == D("94") * D("0.998")
    assert i.target_price == D("96") + D("2.5") * (D("96") - i.stop_price)
    assert i.expires_at == T0 + timedelta(hours=52)
    assert s.on_market(trade("96.5", "1", t), no_pos) == []  # un solo tentativo


def test_flow_setup_expires_or_breaks():
    s = armed()
    assert s.on_market(trade("97", "1", T0 + timedelta(hours=52)), no_pos) == []
    s = armed()
    s.on_candle(h1(48, "93.5", 5, high="95"), no_pos)  # minimo rotto: e un nuovo setup o niente
    st = s.setups.get(SYM)
    assert st is None or st.low == D("93.5")


def test_flow_times_out_after_36_hours():
    s = armed()
    (ex,) = s.on_candle(h1(48, "95", 1), lambda sym: Pos(T0 + timedelta(hours=13)))
    assert "36 ore" in ex.reason


# --- motore: target parziale, pareggio, ingressi senza inseguimento ----------------------

class Targeted:
    name = "trend_basket"
    version = "test"
    interval = "1h"
    symbols = (SYM,)

    def __init__(self, chase=True):
        self.n = 0
        self.p = type("P", (), {"chase_bid": chase, "entry_ttl_minutes": 120})()

    def warmup(self, candles):
        pass

    def on_candle(self, c, has_position):
        self.n += 1
        if self.n == 1:
            return [Intent(self.name, SYM, D("10000"), D("9800"), OrderType.LIMIT, target_price=D("10400"),
                           target_fraction=D("0.5"), breakeven_after_target=True, reason="prova")]
        return []


@pytest.fixture
def engine(cfg, tmp_path):
    def _make(strategy):
        sent = []

        async def notify(t):
            sent.append(t)

        e = Engine(cfg, EventStore(tmp_path / "e.sqlite3"), [SYM], strategies=[strategy],
                   notify=notify, clock=lambda: T0)
        e.sent = sent
        return e
    return _make


async def hour_of_minutes(e, h, close="10000"):
    for m in range(60):
        await e.handle(Candle(SYM, "1m", T0 + timedelta(minutes=h * 60 + m), D(close), D(close), D(close),
                              D(close), D(1), True))


def test_half_at_target_then_breakeven_stop(engine):
    e = engine(Targeted())
    key = ("trend_basket", SYM)

    async def run():
        await e.handle(book("9999", "10001", T0))
        await hour_of_minutes(e, 0)
        await e.handle(trade("9990", "50", T0 + timedelta(hours=1)))
        pos = e.portfolio.positions[key]
        full = pos.quantity
        assert sorted(m.purpose for m in e.orders.values()) == ["stop", "target"]
        await e.handle(book("10399", "10401", T0 + timedelta(hours=2)))
        await e.handle(trade("10401", "50", T0 + timedelta(hours=2)))
        pos = e.portfolio.positions[key]
        assert pos.quantity == full - (full / 2).quantize(D("0.00001"), rounding="ROUND_DOWN")
        fee = D("0.001")
        assert pos.stop_price == pos.entry_price * (1 + fee) / (1 - fee)
        assert [m.purpose for m in e.orders.values()] == ["stop"]
        stop_order = next(o for o in e.broker.open_orders() if o.purpose == "stop")
        assert stop_order.quantity == pos.quantity
        assert any(s.startswith("Target raggiunto") for s in e.sent)
        await e.handle(book("10000", "10002", T0 + timedelta(hours=3)))
        assert e.portfolio.positions == {} and e.orders == {}

    asyncio.run(run())
    (closed,) = [ev.payload for ev in e.store.iter("position_closed")]
    assert D(closed["pnl"]) > 0
    assert e.store.verify() == (True, None)


def test_entry_without_chase_keeps_its_price(engine):
    e = engine(Targeted(chase=False))

    async def run():
        await e.handle(book("9999", "10001", T0))
        await hour_of_minutes(e, 0)
        (o,) = e.broker.open_orders()
        await e.handle(book("10100", "10102", T0 + timedelta(hours=1, minutes=10)))
        (o2,) = e.broker.open_orders()
        assert o2.client_id == o.client_id and o2.price == D("9999")

    asyncio.run(run())


def test_trades_reach_strategy_c_and_open_a_limit_at_the_high(engine):
    strat = FlowDivergence((SYM,))
    e = engine(strat)
    strat.setups[SYM] = Setup(D("10000"), D("9900"), T0, T0 + timedelta(hours=4), D(5), D(-5))

    async def run():
        await e.handle(book("10019", "10021", T0 + timedelta(minutes=1)))
        await e.handle(trade("10020", "0.001", T0 + timedelta(minutes=1)))
        (o,) = e.broker.open_orders()
        assert o.purpose == "entry" and o.price == D("10000")
        assert o.expires_at == T0 + timedelta(hours=4)

    asyncio.run(run())
