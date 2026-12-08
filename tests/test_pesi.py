"""Strategie a pesi e mandato del 70%: percorsi brevi, con numeri verificabili a mano.

Quasi tutti i casi usano fee a zero, bid = ask e patrimonio 10.000 USDT, cosi ogni quantita si
controlla con una divisione: peso x patrimonio / prezzo.
"""
import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.config import ConfigError, CostConfig, Mandate, StrategyConfig, parse_config
from agent.data.source import BookTop, Trade
from agent.engine import Engine
from agent.events import EventStore
from agent.models import Intent, OrderType, SymbolRules, Target
from agent.recovery import restore
from agent.weights import CLOSE, INCREASE, NONE, OPEN, REDUCE, Holding, apply_caps, plan

BTC, ETH, SOL = "BTC/USDT", "ETH/USDT", "SOL/USDT"
D1 = datetime(2026, 12, 7, tzinfo=UTC)  # lunedi
M = Mandate()
RULES = SymbolRules(lot_step=D("0.00001"), min_notional=D("5"))


def run(coro):
    return asyncio.run(coro)


# --- tetti del mandato (funzione pura) ------------------------------------------------------

def test_caps_per_coin_then_total_proportional():
    # BTC 50% -> 35%, ETH 50% -> 35%, SOL 50% -> 17,5%: totale 87,5% -> tutti x 0,8 (70/87,5)
    out = apply_caps({("a", BTC): D("0.5"), ("a", ETH): D("0.5"), ("a", SOL): D("0.5")}, M)
    assert out == {("a", BTC): D("0.28"), ("a", ETH): D("0.28"), ("a", SOL): D("0.14")}


def test_caps_sum_strategies_on_the_same_coin():
    # due strategie su BTC: 20% + 30% = 50% > 35% -> x 0,7
    out = apply_caps({("a", BTC): D("0.2"), ("b", BTC): D("0.3")}, M)
    assert out == {("a", BTC): D("0.14"), ("b", BTC): D("0.21")}


def test_caps_count_positions_that_cannot_be_reduced():
    # una strategia a stop stretti tiene gia il 10% di BTC e il 50% del totale
    out = apply_caps({("a", BTC): D("0.30"), ("a", ETH): D("0.30")}, M, fixed={BTC: D("0.10"), SOL: D("0.40")})
    # BTC: spazio 25% -> 0,25; poi totale: spazio 70-50 = 20% su 0,25+0,30 = 0,55
    assert out[("a", BTC)] == D("0.25") * D("0.20") / D("0.55")
    assert out[("a", ETH)] == D("0.30") * D("0.20") / D("0.55")


def test_caps_untouched_below_limits():
    shares = {("a", BTC): D("0.35"), ("a", SOL): D("0.175"), ("a", ETH): D("0.1")}
    assert apply_caps(shares, M) == shares


# --- dal peso agli ordini (funzione pura) -----------------------------------------------------

def _plan(holdings, cash=D("10000"), equity=D("10000"), blocked=lambda k, o: None, fee=D(0), **kw):
    return plan(holdings, {"a": equity}, equity, M, lambda s: RULES, cash, fee, fee, blocked=blocked, **kw)


def H(sym, wanted, qty="0", price="100"):
    return Holding("a", sym, None if wanted is None else D(wanted), D(qty), D(price), D(price))


def one(steps, sym=BTC):
    return next(s for s in steps if s.symbol == sym)


def test_threshold_is_strict_five_points():
    # posseduto 10 x 100 = 10% di 10.000
    assert one(_plan([H(BTC, "0.15", "10")])).action == NONE  # +5 punti esatti: non basta
    s = one(_plan([H(BTC, "0.1501", "10")]))
    assert (s.action, s.side, s.quantity) == (INCREASE, "buy", D("5.01"))  # 0,0501 x 10.000 / 100
    assert one(_plan([H(BTC, "0.05", "10")])).action == NONE  # -5 punti esatti
    s = one(_plan([H(BTC, "0.0499", "10")]))
    assert (s.action, s.side, s.quantity) == (REDUCE, "sell", D("5.01"))


def test_open_from_zero_and_close_to_zero_ignore_threshold():
    s = one(_plan([H(BTC, "0.03")]))
    assert (s.action, s.quantity, s.price) == (OPEN, D("3"), D("100"))  # 3% di 10.000 a 100
    s = one(_plan([H(BTC, "0", "2")]))  # 2% posseduto, peso voluto zero
    assert (s.action, s.quantity) == (CLOSE, D("2"))


def test_cap_imposed_reduction_ignores_threshold():
    # voluto 40% su BTC, tetto 35%; posseduto 37%: si scende a 35% anche se sono 2 punti
    s = one(_plan([H(BTC, "0.40", "37")]))
    assert (s.action, s.quantity, s.target) == (REDUCE, D("2"), D("0.35"))
    assert "tetto" in s.why


def test_missing_target_keeps_current_weight():
    s = one(_plan([H(BTC, None, "30")]))
    assert (s.action, s.target) == (NONE, D("0.3"))


def test_blocks_stop_buys_never_sells():
    lock = lambda key, opening: "perdita giornaliera oltre il 3%"
    steps = _plan([H(BTC, "0.10", "30"), H(ETH, "0.20")], blocked=lock)
    assert (one(steps).action, one(steps).quantity) == (REDUCE, D("20"))
    assert one(steps, ETH).action == NONE and "bloccato" in one(steps, ETH).why


def test_sells_first_and_buys_limited_by_cash():
    # cassa 500; la vendita di ETH (20 x 100 = 2.000) libera cassa per comprare BTC
    steps = _plan([H(BTC, "0.25"), H(ETH, "0", "20")], cash=D("500"))
    assert [s.action for s in steps[:2]] == [CLOSE, OPEN]
    assert one(steps).quantity == D("25")
    steps = _plan([H(BTC, "0.25")], cash=D("500"))
    assert one(steps).quantity == D("5") and "cassa" in one(steps).why


def test_below_min_notional_nothing():
    steps = _plan([H(BTC, "0.0004")])  # 4 USDT < 5
    assert one(steps).action == NONE and "minimo" in one(steps).why


def test_max_positions_blocks_extra_openings():
    steps = _plan([H(BTC, "0.1"), H(ETH, "0.1"), H(SOL, "0.1", "5")], max_positions={"a": 2})
    assert [one(steps, s).action for s in (BTC, ETH)] == [OPEN, NONE]
    assert "2 posizioni" in one(steps, ETH).why


# --- configurazione ---------------------------------------------------------------------------

def _raw():
    import tomllib
    from pathlib import Path
    return tomllib.loads((Path(__file__).resolve().parents[1] / "config" / "config.example.toml").read_text())


def test_mandate_section_is_optional():
    raw = _raw()
    raw.pop("mandate", None)
    assert parse_config(raw).mandate == Mandate()  # la config.toml di oggi continua a funzionare


def test_mandate_section_parsed_and_checked():
    raw = _raw()
    raw["mandate"] = {"total": "0.5", "major": "0.3", "majors": ["btc"]}
    m = parse_config(raw).mandate
    assert (m.total, m.major, m.other, m.majors) == (D("0.5"), D("0.3"), D("0.175"), ("BTC",))
    raw["mandate"] = {"total": "0.3", "major": "0.35"}
    with pytest.raises(ConfigError):
        parse_config(raw)


# --- motore: percorsi veri --------------------------------------------------------------------

class Pesi:
    """Strategia a pesi di prova: per ogni giorno di decisione, i pesi scritti nel test."""
    interval = "1d"
    version = "test"

    def __init__(self, weights: dict[date, dict[str, str]], name="pesi"):
        self.name, self.weights, self.symbols = name, weights, (BTC, ETH, SOL)
        self.calls: list[tuple[date, dict]] = []

    def warmup(self, candles):
        pass

    def on_candle(self, c, has_position):
        return []

    def targets(self, day, current):
        self.calls.append((day, dict(current)))
        return [Target(self.name, s, D(w), "prova") for s, w in self.weights.get(day, {}).items()]


def config(cfg, fee="0", extra=()):
    strategies = {"pesi": StrategyConfig("pesi", D(1) - sum((s.budget for s in extra), D(0)), 4, (BTC, ETH, SOL))}
    strategies.update({s.name: s for s in extra})
    return replace(cfg, costs=CostConfig(D(fee), D(fee)), strategies=strategies)


def make(cfg, tmp_path, strat, now, sent=None, extra=()):
    async def note(t):
        if sent is not None:
            sent.append(t)
    strategies = [strat] + list(extra)
    return Engine(cfg, EventStore(tmp_path / "ev.sqlite3"), [BTC, ETH, SOL], strategies=strategies,
                  notify=note, clock=lambda: now[0])


def bk(sym, price, t):
    return BookTop(sym, D(price), D("1000"), D(price), D("1000"), t)


async def prices(e, t, btc="100", eth="100", sol="100"):
    """Book di tutte le monete un secondo prima e poi all'istante t (la decisione parte dal primo book)."""
    for when in (t - timedelta(seconds=1), t):
        for sym, p in ((ETH, eth), (SOL, sol), (BTC, btc)):
            await e.handle(bk(sym, p, when))


async def fill_buys(e, t):
    """Uno scambio appena sotto il limit per ogni acquisto in attesa: si esegue tutto al limit."""
    for o in [o for o in e.broker.open_orders() if o.side == "buy"]:
        await e.handle(Trade(o.symbol, o.price - D("0.01"), D("100000"), False, t))


def orders(e, purpose, sym=BTC):
    return [o for o in e.broker.open_orders() if o.purpose == purpose and o.symbol == sym]


def test_engine_decides_once_at_0005_and_applies_caps(cfg, tmp_path):
    now = [D1]
    s = Pesi({D1.date(): {BTC: "0.5", ETH: "0.5", SOL: "0.5"}})
    e = make(config(cfg), tmp_path, s, now)

    async def go():
        await prices(e, D1 + timedelta(minutes=4, seconds=59))
        assert s.calls == []  # prima delle 00:05 nessuna decisione
        await prices(e, D1 + timedelta(minutes=5))
        assert len(s.calls) == 1
        # tetti: 35/35/17,5 = 87,5% -> x 0,8 = 28/28/14% di 10.000 a 100
        assert [orders(e, "entry", x)[0].quantity for x in (BTC, ETH, SOL)] == [D("28"), D("28"), D("14")]
        assert all(o.price == D("100") for o in e.broker.open_orders())
        await prices(e, D1 + timedelta(minutes=6))
        assert len(s.calls) == 1  # una sola decisione al giorno
    run(go())
    (dec,) = list(e.store.iter("decision"))
    assert dec.payload["day"] == "2026-12-07" and dec.payload["late"] is False
    assert dec.payload["symbols"]["SOL/USDT"]["action"] == OPEN


def test_emergency_stop_at_average_cost_recomputed_after_increase(cfg, tmp_path):
    now = [D1]
    days = {D1.date(): {BTC: "0.35"}, (D1 + timedelta(days=1)).date(): {BTC: "0.10"},
            (D1 + timedelta(days=2)).date(): {BTC: "0.30"}}
    e = make(config(cfg), tmp_path, Pesi(days), now)
    key = ("pesi", BTC)

    async def go():
        t = D1 + timedelta(minutes=5)
        await prices(e, t)
        await fill_buys(e, t)
        pos = e.portfolio.positions[key]
        assert (pos.quantity, pos.stop_price) == (D("35"), D("75"))  # 35% di 10.000 a 100; stop 100 x 0,75
        assert orders(e, "stop")[0].price == D("75")

        # giorno 2: peso 10% -> vendita a mercato di 25, stop sul resto
        t = D1 + timedelta(days=1, minutes=5)
        await prices(e, t)
        pos = e.portfolio.positions[key]
        assert pos.quantity == D("10")
        (stop,) = orders(e, "stop")
        assert (stop.quantity, stop.price) == (D("10"), D("75"))

        # giorno 3 a 200: 10 x 200 = 2.000 su 11.000 (18,18%); voluto 30% -> compra (3.300-2.000)/200 = 6,5
        t = D1 + timedelta(days=2, minutes=5)
        await prices(e, t, btc="200")
        assert orders(e, "entry")[0].quantity == D("6.5")
        await fill_buys(e, t)
        pos = e.portfolio.positions[key]
        assert pos.quantity == D("16.5")
        # costo medio: (1.000 rimasti + 1.300) / 16,5; stop 25% sotto
        assert pos.stop_price == D("2300") / D("16.5") * D("0.75")
        assert orders(e, "stop")[0].price == pos.stop_price

        # il prezzo crolla sotto lo stop: vendita a mercato di tutto
        await e.handle(bk(BTC, "100", t + timedelta(hours=1)))
        assert key not in e.portfolio.positions
    run(go())
    (closed,) = list(e.store.iter("position_closed"))
    assert closed.payload["exit_reason"] == "stop"


def test_reduction_keeps_stop_and_sell_within_position(cfg, tmp_path):
    """Durante la riduzione stop e vendita insieme non superano la posizione (book vecchio: il market aspetta)."""
    now = [D1]
    days = {D1.date(): {BTC: "0.35"}, (D1 + timedelta(days=1)).date(): {BTC: "0.10"}}
    e = make(config(cfg), tmp_path, Pesi(days), now)

    async def go():
        t = D1 + timedelta(minutes=5)
        await prices(e, t)
        await fill_buys(e, t)
        t2 = D1 + timedelta(days=1, minutes=5)
        await e.handle(bk(ETH, "100", t2 - timedelta(seconds=1)))
        await e.handle(bk(SOL, "100", t2 - timedelta(seconds=1)))
        assert len(list(e.store.iter("decision"))) == 1  # prima delle 00:05 nessuna decisione
        e.broker._book[BTC] = bk(BTC, "100", t2 - timedelta(minutes=10))  # book BTC vecchio
        e._now = t2
        await e.maybe_decide()
        (red,) = orders(e, "reduce")
        (stop,) = orders(e, "stop")
        assert (red.quantity, stop.quantity) == (D("25"), D("10"))
        # arriva il book: si vende, lo stop torna su tutta la posizione rimasta
        await e.handle(bk(BTC, "100", t2 + timedelta(seconds=1)))
        assert e.portfolio.positions[("pesi", BTC)].quantity == D("10")
        assert [o.quantity for o in orders(e, "stop")] == [D("10")]
    run(go())


def test_daily_lock_blocks_increase_but_not_reduction(cfg, tmp_path):
    now = [D1]
    days = {D1.date(): {BTC: "0.35"}, (D1 + timedelta(days=1)).date(): {BTC: "0.10", ETH: "0.20"}}
    e = make(config(cfg), tmp_path, Pesi(days), now)

    async def go():
        t = D1 + timedelta(minutes=5)
        await prices(e, t)
        await fill_buys(e, t)
        t2 = D1 + timedelta(days=1, minutes=5)
        await e.handle(bk(ETH, "100", t2 - timedelta(seconds=1)))
        await e.handle(bk(SOL, "100", t2 - timedelta(seconds=1)))
        e.portfolio.day_locked = True  # come se la perdita del 3% fosse appena scattata oggi
        e.portfolio._day = (t2.year, t2.month, t2.day)
        await e.handle(bk(BTC, "100", t2))
        assert e.portfolio.positions[("pesi", BTC)].quantity == D("10")  # ridotta comunque
        assert orders(e, "entry", ETH) == []  # niente apertura
    run(go())
    dec = list(e.store.iter("decision"))[-1].payload
    assert "bloccato" in dec["symbols"]["ETH/USDT"]["why"]


def test_portfolio_drawdown_25_pauses_buys(cfg, tmp_path):
    now = [D1]
    sent = []
    e = make(config(cfg), tmp_path, Pesi({D1.date(): {BTC: "0.2"}}), now, sent)
    e.portfolio.peak_equity = D("13334")  # 10.000 e oltre il 25% sotto 13.334

    async def go():
        await prices(e, D1 + timedelta(minutes=5))
    run(go())
    assert e.state.paused and orders(e, "entry") == []
    assert any("25%" in m for m in sent)


def test_late_decision_and_no_second_decision_after_restart(cfg, tmp_path):
    now = [D1 + timedelta(hours=14)]
    c = config(cfg)
    s = Pesi({D1.date(): {BTC: "0.2"}})
    e = make(c, tmp_path, s, now)

    async def go(engine, t):
        await prices(engine, t)
    run(go(e, now[0]))
    (dec,) = list(e.store.iter("decision"))
    assert dec.payload["late"] is True
    e.store.close()
    s2 = Pesi({D1.date(): {BTC: "0.2"}})
    e2 = make(c, tmp_path, s2, now)
    restore(e2)
    run(go(e2, now[0] + timedelta(minutes=1)))
    assert s2.calls == []  # gia deciso oggi: dopo il riavvio non si ripete
    assert e2.decided == {"pesi": D1.date()}


def test_weight_entry_chases_bid_every_5_minutes(cfg, tmp_path):
    now = [D1]
    e = make(config(cfg), tmp_path, Pesi({D1.date(): {BTC: "0.2"}}), now)

    async def go():
        t = D1 + timedelta(minutes=5)
        await prices(e, t)
        assert orders(e, "entry")[0].price == D("100")
        await e.handle(bk(BTC, "101", t + timedelta(minutes=4)))
        assert orders(e, "entry")[0].price == D("100")  # meno di 5 minuti: resta
        await e.handle(bk(BTC, "101", t + timedelta(minutes=5)))
        (o,) = orders(e, "entry")
        assert (o.price, o.quantity) == (D("101"), D("20"))  # stessa quantita, nuovo bid
        await e.handle(bk(BTC, "101", t + timedelta(minutes=61)))
        assert orders(e, "entry") == []  # scaduto dopo un'ora: si riprova alla prossima decisione
    run(go())


def test_weight_stop_does_not_use_tight_stop_risk_budget(cfg, tmp_path):
    """Lo stop al 25% di una posizione a pesi non consuma il 4% di rischio aperto delle altre strategie."""
    now = [D1]
    other = StrategyConfig("trend_basket", D("0.5"), 4, (ETH,))
    e = make(config(cfg, fee="0.001", extra=(other,)), tmp_path, Pesi({D1.date(): {BTC: "0.7"}}), now)

    async def go():
        t = D1 + timedelta(minutes=5)
        await prices(e, t)
        await fill_buys(e, t)
    run(go())
    assert ("pesi", BTC) in e.portfolio.positions
    intent = Intent("trend_basket", ETH, D("100"), D("98"), OrderType.LIMIT, reason="prova")
    decision = e.risk.evaluate(intent, e.risk_state(), RULES)
    assert decision.approved, decision.reasons
