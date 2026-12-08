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
from agent.data.source import BookTop, MarketStatus, Trade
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

def _plan(holdings, equity=D("10000"), blocked=lambda k, o: None, **kw):
    return plan(holdings, {"a": equity}, equity, M, lambda s: RULES, blocked=blocked, **kw)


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


def test_sells_first_and_buys_say_the_value_not_a_quantity_from_projected_cash():
    # la vendita di ETH viene prima; l'acquisto di BTC porta solo il controvalore voluto (2.500): la
    # quantita la decide il motore all'invio, con la cassa vera dopo le vendite
    steps = _plan([H(BTC, "0.25"), H(ETH, "0", "20")])
    assert [s.action for s in steps[:2]] == [CLOSE, OPEN]
    assert (one(steps).value, one(steps, ETH).keep) == (D("2500"), D("0"))


def test_reduce_says_how_many_units_to_keep():
    s = one(_plan([H(BTC, "0.10", "30")]))
    assert (s.action, s.quantity, s.keep) == (REDUCE, D("20"), D("10"))


def test_weights_of_one_strategy_cannot_exceed_its_capital():
    # 80% BTC + 80% ETH della stessa strategia: scendono al 50% ciascuno, poi i tetti (35%)
    steps = _plan([H(BTC, "0.8"), H(ETH, "0.8")], max_positions={"a": 4})
    assert [one(steps, x).wanted for x in (BTC, ETH)] == [D("0.5"), D("0.5")]
    assert sum((s.value for s in steps), D(0)) <= D("10000")


def test_skipped_reduction_leaves_no_room_above_70():
    # 35% BTC e 35% ETH posseduti; voluti 31% BTC (-4 punti: sotto soglia, non si vende), 35% ETH e 4% SOL
    steps = _plan([H(BTC, "0.31", "35"), H(ETH, "0.35", "35"), H(SOL, "0.04")])
    assert one(steps).action == NONE
    assert one(steps, SOL).action == NONE and "tetti" in one(steps, SOL).why  # niente 74%


def test_below_min_notional_nothing():
    steps = _plan([H(BTC, "0.0004")])  # 4 USDT < 5
    assert one(steps).action == NONE and "minimo" in one(steps).why


def test_sell_checks_the_minimum_at_the_bid_and_leaves_dust():
    # resto da 4 USDT con peso zero: non vendibile, nessun ordine
    steps = _plan([Holding("a", BTC, D(0), D("0.04"), D("100"), D("100"))])
    assert one(steps).action == NONE and "non vendibile" in one(steps).why
    # riduzione imposta dal tetto: 0,0501 unita, 5,01 USDT al prezzo medio ma 4,96 al bid: sotto il minimo
    s = one(_plan([Holding("a", BTC, D("0.40"), D("35.0501"), D("100"), D("99"))]))
    assert s.action == NONE and "minimo" in s.why
    s = one(_plan([Holding("a", BTC, D("0.40"), D("35.0501"), D("100"), D("100"))]))
    assert (s.action, s.quantity) == (REDUCE, D("0.0501"))  # al bid di 100 si fa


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
    for key in ("emergency_stop", "portfolio_drawdown", "threshold"):  # 1 = stop a zero, posizione scoperta
        raw["mandate"] = {key: "1"}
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
    s = Pesi({D1.date(): {BTC: "0.4", ETH: "0.4", SOL: "0.2"}})
    e = make(config(cfg), tmp_path, s, now)

    async def go():
        await prices(e, D1 + timedelta(minutes=4, seconds=59))
        assert s.calls == []  # prima delle 00:05 nessuna decisione
        await prices(e, D1 + timedelta(minutes=5))
        assert len(s.calls) == 1
        # tetti: 40/40/20 -> 35/35/17,5 = 87,5% -> x 0,8 = 28/28/14% di 10.000 a 100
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
    assert list(e.store.iter("twin_closed")) == []  # niente gemello per le posizioni ribilanciate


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
        e.broker._book[BTC] = bk(BTC, "100", t2 - timedelta(minutes=10))  # book BTC vecchio nel broker
        e.state.markets[BTC].last_update = t2  # (il motore lo crede fresco: decide subito)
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
        # quantita ricalcolata dal controvalore voluto (2.000) al nuovo bid, mai la stessa: 2.000 / 101
        assert (o.price, o.quantity) == (D("101"), D("19.80198"))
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


# --- rilievi Codex sulla PR 21 ----------------------------------------------------------------

DAY2 = D1 + timedelta(days=1, minutes=5)


async def _day1(e, **px):
    t = D1 + timedelta(minutes=5)
    await prices(e, t, **px)
    await fill_buys(e, t)


async def _decide_with_stale_book(e, t, *stale):
    """Decide a t con il book di `stale` vecchio nel broker: le vendite a mercato restano in attesa."""
    for sym in (BTC, ETH, SOL):
        await e.handle(bk(sym, "100", t - timedelta(seconds=1)))
    for sym in stale:
        e.broker._book[sym] = bk(sym, "100", t - timedelta(minutes=10))
    e._now = t
    await e.maybe_decide()


def _no_oversell(e):
    assert not [x for x in e.store.iter("error") if x.payload.get("where") == "fill oltre la posizione"]


@pytest.mark.parametrize("stop_first", [True, False])
def test_reduction_and_stop_filling_on_the_same_book_never_sell_twice(cfg, tmp_path, stop_first):
    """H1: riduzione di 25 in attesa e stop sui 10 restanti; arriva un bid sotto lo stop: si vendono 35."""
    now = [D1]
    days = {D1.date(): {BTC: "0.35"}, DAY2.date(): {BTC: "0.10"}}
    c = config(cfg)
    e = make(c, tmp_path, Pesi(days), now)

    async def go():
        await _day1(e)
        await _decide_with_stale_book(e, DAY2, BTC)
        assert [o.quantity for o in orders(e, "reduce")] == [D("25")]
        assert [o.quantity for o in orders(e, "stop")] == [D("10")]
        if stop_first:  # lo stop davanti nella coda del broker, come nel caso di Codex
            e.broker._orders = dict(sorted(e.broker._orders.items(), key=lambda kv: kv[1].req.purpose != "stop"))
        await e.handle(bk(BTC, "70", DAY2 + timedelta(seconds=30)))
    run(go())
    assert ("pesi", BTC) not in e.portfolio.positions
    sold = sum((D(x.payload["quantity"]) for x in e.store.iter("fill") if x.payload["side"] == "sell"), D(0))
    assert sold == D("35")
    _no_oversell(e)
    e.store.close()
    restore(make(c, tmp_path, Pesi(days), now))  # il registro si rilegge senza errori


def test_buys_wait_for_the_sales_and_use_real_cash_and_slots(cfg, tmp_path):
    """H2: con la vendita di ETH in attesa non si apre SOL (cassa e posti presi dalle vendite non eseguite)."""
    now = [D1]
    days = {D1.date(): {BTC: "0.35", ETH: "0.35"}, DAY2.date(): {ETH: "0", SOL: "0.175"}}
    c = config(cfg)
    c = replace(c, strategies={"pesi": replace(c.strategies["pesi"], max_positions=2)})
    e = make(c, tmp_path, Pesi(days), now)

    async def go():
        await _day1(e)
        await _decide_with_stale_book(e, DAY2, ETH)
        assert orders(e, "exit", ETH) and orders(e, "entry", SOL) == []  # vendita in attesa: niente acquisti
        await e.handle(bk(SOL, "100", DAY2 + timedelta(seconds=20)))
        assert orders(e, "entry", SOL) == []
        await e.handle(bk(ETH, "100", DAY2 + timedelta(seconds=30)))  # la vendita si esegue
        assert ("pesi", ETH) not in e.portfolio.positions
        assert [o.quantity for o in orders(e, "entry", SOL)] == [D("17.5")]
    run(go())


def test_pause_during_the_sales_blocks_the_buys(cfg, tmp_path):
    """H3: /pausa mentre la vendita aspetta: a vendita eseguita nessun acquisto parte."""
    now = [D1]
    days = {D1.date(): {BTC: "0.35", ETH: "0.35"}, DAY2.date(): {ETH: "0", SOL: "0.175"}}
    e = make(config(cfg), tmp_path, Pesi(days), now)

    async def go():
        await _day1(e)
        await _decide_with_stale_book(e, DAY2, ETH)
        e.pause("telegram")
        await e.handle(bk(ETH, "100", DAY2 + timedelta(seconds=30)))
        await e.handle(bk(SOL, "100", DAY2 + timedelta(seconds=40)))
    run(go())
    assert ("pesi", ETH) not in e.portfolio.positions  # la vendita si fa comunque
    assert orders(e, "entry", SOL) == []
    assert any("pausa" in x.payload["reason"] for x in e.store.iter("weight_skipped"))


def test_pending_intraday_entry_uses_mandate_room_both_ways(cfg, tmp_path):
    """H5: l'ingresso intraday in attesa occupa il tetto di BTC, e un ingresso intraday sta nel tetto."""
    now = [D1]
    other = StrategyConfig("trend_basket", D("0.5"), 4, (BTC,))
    e = make(config(cfg, extra=(other,)), tmp_path, Pesi({D1.date(): {BTC: "0.35"}}), now)

    class Intraday:
        name, version, interval, symbols = "trend_basket", "t", "1h", (BTC,)

    async def go():
        await prices(e, D1 + timedelta(minutes=4))
        # 0,75% di 10.000 / 2 di rischio a unita = 37,5 unita (37,5% di BTC): il tetto la porta a 35
        await e._enter(Intent("trend_basket", BTC, D("100"), D("98"), OrderType.LIMIT, reason="prova"), Intraday())
        assert [o.quantity for o in orders(e, "entry")] == [D("35")]
        # all'invio un acquisto a pesi trova il tetto di BTC gia occupato dall'ingresso in attesa
        assert e._buy_room("pesi", BTC, D("1750"), D("100"))[1] is not None
        await prices(e, D1 + timedelta(minutes=5))
    run(go())
    assert [o.strategy for o in orders(e, "entry")] == ["trend_basket"]  # nessun acquisto a pesi in piu


def test_weight_strategy_drawdown_pauses_its_buys(cfg, tmp_path):
    """H8: il 10% di drawdown della strategia vale anche per quelle a pesi; una sola soglia di portafoglio."""
    now = [D1]
    sent = []
    e = make(config(cfg), tmp_path, Pesi({D1.date(): {BTC: "0.2"}}), now, sent)
    assert e.risk.portfolio_drawdown == M.portfolio_drawdown
    e.portfolio.strategy_peaks["pesi"] = D("11200")  # 10.000 e oltre il 10% sotto

    async def go():
        await prices(e, D1 + timedelta(minutes=5))
    run(go())
    assert "pesi" in e.portfolio.strategy_paused and orders(e, "entry") == []
    dec = list(e.store.iter("decision"))[-1].payload
    assert "in pausa" in dec["symbols"]["BTC/USDT"]["why"]


def test_strategy_drawdown_is_checked_on_every_price_not_only_at_decisions(cfg, tmp_path):
    now = [D1]
    e = make(config(cfg), tmp_path, Pesi({D1.date(): {BTC: "0.35"}}), now)

    async def go():
        await _day1(e)
        e.portfolio.strategy_peaks["pesi"] = D("11200")
        await e.handle(bk(BTC, "100", D1 + timedelta(hours=3)))
    run(go())
    assert "pesi" in e.portfolio.strategy_paused
    assert any(x.payload.get("strategy") == "pesi" for x in e.store.iter("pause"))


def test_unfinished_sale_is_completed_after_a_restart(cfg, tmp_path):
    """H9: decisione scritta, riduzione in attesa, PC spento: al riavvio la vendita si porta a termine."""
    now = [D1]
    days = {D1.date(): {BTC: "0.35"}, DAY2.date(): {BTC: "0.10"}}
    c = config(cfg)
    e = make(c, tmp_path, Pesi(days), now)

    async def go(engine, steps):
        await steps(engine)
    run(go(e, _day1))
    run(go(e, lambda x: _decide_with_stale_book(x, DAY2, BTC)))
    assert orders(e, "reduce")
    e.store.close()
    now[0] = DAY2 + timedelta(minutes=3)
    s2 = Pesi(days)
    e2 = make(c, tmp_path, s2, now)
    restore(e2)
    assert e2.portfolio.positions[("pesi", BTC)].quantity == D("35")

    async def after(x):
        await prices(x, now[0])
    run(go(e2, after))
    assert s2.calls == []  # la decisione non si rifa
    assert e2.portfolio.positions[("pesi", BTC)].quantity == D("10")
    assert [o.quantity for o in orders(e2, "stop")] == [D("10")]


def test_restart_after_an_increase_fill_recomputes_the_weight_stop(cfg, tmp_path):
    """H10: PC spento fra il fill dell'aumento e il nuovo stop: la ripresa ricalcola lo stop dal costo medio."""
    now = [D1]
    days = {D1.date(): {BTC: "0.10"}, DAY2.date(): {BTC: "0.30"}}
    c = config(cfg)
    e = make(c, tmp_path, Pesi(days), now)

    async def go():
        await _day1(e)
        await prices(e, DAY2, btc="200")

        def crash(*a, **k):
            raise RuntimeError("PC spento")
        e._place_stop = crash
        with pytest.raises(RuntimeError):
            await fill_buys(e, DAY2)
    run(go())
    e.store.close()
    e2 = make(c, tmp_path, Pesi(days), now)
    restore(e2)
    pos = e2.portfolio.positions[("pesi", BTC)]
    assert pos.quantity == D("16.5")
    assert pos.stop_price == D("2300") / D("16.5") * D("0.75")  # non 75, lo stop del primo acquisto


def test_no_weight_buys_while_the_switched_off_period_is_not_rebuilt(cfg, tmp_path):
    """H11: con un ripasso ancora da rifare non si aumentano posizioni che il ripasso vedrebbe."""
    now = [D1]
    e = make(config(cfg), tmp_path, Pesi({D1.date(): {BTC: "0.2"}}), now)
    e._catch_up_retry[D1 - timedelta(hours=5)] = (D1 - timedelta(hours=1), D1 + timedelta(minutes=15))

    async def go():
        await prices(e, D1 + timedelta(minutes=5))
    run(go())
    assert orders(e, "entry") == []
    assert "ricostruire" in list(e.store.iter("decision"))[-1].payload["symbols"]["BTC/USDT"]["why"]


def test_catch_up_hides_live_reductions_from_historical_prices(cfg, tmp_path):
    from agent.catchup import _hidden
    now = [D1]
    days = {D1.date(): {BTC: "0.35"}, DAY2.date(): {BTC: "0.10"}}
    e = make(config(cfg), tmp_path, Pesi(days), now)

    async def go():
        await _day1(e)
        await _decide_with_stale_book(e, DAY2, BTC)
        async with _hidden(e, BTC, D1):
            assert orders(e, "reduce") == []
        assert orders(e, "reduce")
    run(go())


def test_late_start_waits_for_every_price_before_deciding(cfg, tmp_path):
    """M1: alle 14 arrivano ETH e SOL; si decide quando c'e anche BTC, e l'apertura di BTC non si perde."""
    now = [D1 + timedelta(hours=14)]
    s = Pesi({D1.date(): {BTC: "0.2", ETH: "0.1"}})
    e = make(config(cfg), tmp_path, s, now)
    t = now[0]

    async def go():
        await e.handle(bk(ETH, "100", t))
        await e.handle(bk(SOL, "100", t))
        assert s.calls == []
        await e.handle(bk(BTC, "100", t + timedelta(seconds=30)))
        assert len(s.calls) == 1
        assert [o.quantity for o in orders(e, "entry")] == [D("20")]
    run(go())


def test_decision_does_not_wait_forever_for_a_silent_coin(cfg, tmp_path):
    now = [D1]
    s = Pesi({D1.date(): {ETH: "0.1"}})
    e = make(config(cfg), tmp_path, s, now)

    async def go():
        t = D1 + timedelta(minutes=5)
        for k in range(0, 16):
            await e.handle(bk(ETH, "100", t + timedelta(minutes=k)))
            await e.handle(bk(SOL, "100", t + timedelta(minutes=k)))
        assert len(s.calls) == 1  # dopo 15 minuti senza BTC si decide con quello che c'e
    run(go())


def test_stale_coin_cancels_its_weight_entry(cfg, tmp_path):
    """M2: dati della moneta fermi: il suo acquisto in attesa si cancella."""
    now = [D1]
    e = make(config(cfg), tmp_path, Pesi({D1.date(): {BTC: "0.2"}}), now)

    async def go():
        t = D1 + timedelta(minutes=5)
        await prices(e, t)
        assert orders(e, "entry")
        await e.handle(MarketStatus(BTC, False, "nessun dato da 60 s", t + timedelta(minutes=1)))
        assert orders(e, "entry") == []
    run(go())


# --- secondo giro Codex sulla PR 21 -------------------------------------------------------------


def test_cap_already_breached_is_cut_even_when_the_wish_equals_the_cap():
    """H7: BTC al 37%, peso voluto 35% esatto (= tetto): si vendono i 2 punti in piu."""
    s = one(_plan([H(BTC, "0.35", "37")]))
    assert (s.action, s.quantity, s.keep) == (REDUCE, D("2"), D("35"))
    assert "tetto" in s.why
    assert one(_plan([H(BTC, "0.33", "34")])).action == NONE  # sotto il tetto la soglia vale ancora


def test_zero_weight_sale_waits_while_the_switched_off_period_is_rebuilt(cfg, tmp_path):
    """H11: con un ripasso da rifare la vendita a peso zero non parte (lo stop resta per il ripasso)."""
    now = [D1]
    days = {D1.date(): {BTC: "0.35"}, DAY2.date(): {BTC: "0"}}
    e = make(config(cfg), tmp_path, Pesi(days), now)

    async def go():
        await _day1(e)
        e._catch_up_retry[DAY2 - timedelta(hours=5)] = (DAY2 - timedelta(hours=1), DAY2 + timedelta(minutes=15))
        await prices(e, DAY2)
        assert orders(e, "exit") == [] and [o.quantity for o in orders(e, "stop")] == [D("35")]
        assert e.portfolio.positions[("pesi", BTC)].quantity == D("35")
        e._catch_up_retry.clear()  # ripasso riuscito: la vendita della decisione riparte
        await prices(e, DAY2 + timedelta(minutes=1))
    run(go())
    assert ("pesi", BTC) not in e.portfolio.positions


def test_buys_recheck_drawdown_after_the_sales(cfg, tmp_path):
    """H8: la vendita (fee) porta la strategia oltre il 10% di drawdown: l'acquisto dopo non parte."""
    now = [D1]
    days = {D1.date(): {BTC: "0.35"}, DAY2.date(): {BTC: "0", ETH: "0.30"}}
    e = make(config(cfg), tmp_path, Pesi(days), now)

    async def go():
        await _day1(e)
        e.broker.taker_fee = D("0.30")  # 30% di fee sulla vendita di 3.500: la strategia perde 1.050
        await prices(e, DAY2)
    run(go())
    assert ("pesi", BTC) not in e.portfolio.positions
    assert "pesi" in e.portfolio.strategy_paused
    sent = [x.payload for x in e.store.iter("order_submitted")]
    assert not [o for o in sent if o["symbol"] == ETH and o["purpose"] == "entry"]  # nemmeno inviato


def test_cap_sizing_uses_the_marked_value_and_the_fee(cfg, tmp_path):
    """N3: book 100/102, tetto BTC 35%: dopo il fill (fee comprese) BTC non supera il 35% al prezzo medio."""
    now = [D1]
    e = make(config(cfg, fee="0.001"), tmp_path, Pesi({D1.date(): {BTC: "0.5"}}), now)
    t = D1 + timedelta(minutes=5)

    async def go():
        for when in (t - timedelta(seconds=1), t):
            for sym in (ETH, SOL):
                await e.handle(bk(sym, "100", when))
            await e.handle(BookTop(BTC, D("100"), D("1000"), D("102"), D("1000"), when))
        await fill_buys(e, t)
    run(go())
    pf = e.portfolio
    pos = pf.positions[("pesi", BTC)]
    assert pf.position_value(pos) / pf.equity() <= D("0.35")


def test_sale_pending_at_midnight_is_finished_after_a_restart_the_next_day(cfg, tmp_path):
    """H9: riduzione in attesa alle 23:59, riavvio alle 00:01: si porta a termine (la decisione nuova
    delle 00:05 la sostituirebbe)."""
    now = [D1]
    days = {D1.date(): {BTC: "0.35"}, DAY2.date(): {BTC: "0.10"}}
    c = config(cfg)
    e = make(c, tmp_path, Pesi(days), now)

    async def go(engine, steps):
        await steps(engine)
    run(go(e, _day1))
    run(go(e, lambda x: _decide_with_stale_book(x, DAY2, BTC)))
    e.store.close()
    now[0] = DAY2 + timedelta(days=1) - timedelta(minutes=4)  # 00:01 del giorno dopo
    s2 = Pesi(days)
    e2 = make(c, tmp_path, s2, now)
    restore(e2)

    async def after(x):
        await prices(x, now[0])
    run(go(e2, after))
    assert e2.portfolio.positions[("pesi", BTC)].quantity == D("10")


def test_old_sale_records_without_keep_are_not_resumed_as_full_exits(cfg, tmp_path):
    """N1: una vendita registrata dalla versione vecchia (senza unita da tenere) non diventa "vendi tutto"."""
    from agent.recovery import _unfinished_sells
    rec = {"side": "sell", "action": REDUCE, "quantity": "25", "current": "0.35", "wanted": "0.1",
           "target": "0.1", "why": "x"}
    assert _unfinished_sells({"pesi": {"day": "2026-12-08", "symbols": {BTC: rec}}}, date(2026, 12, 8)) == {}
    out = _unfinished_sells({"pesi": {"day": "2026-12-08", "symbols": {BTC: rec | {"keep": "10"}}}},
                            date(2026, 12, 8))
    assert out[("pesi", BTC)].keep == D("10")


def test_restart_uses_the_emergency_stop_recorded_with_the_fill(cfg, tmp_path):
    """H10: PC spento fra il fill dell'aumento e il nuovo stop, e il mandato cambia (25% -> 40%) prima del
    riavvio: lo stop ricostruito usa il 25% registrato con il fill."""
    now = [D1]
    days = {D1.date(): {BTC: "0.10"}, DAY2.date(): {BTC: "0.30"}}
    c = config(cfg)
    e = make(c, tmp_path, Pesi(days), now)

    async def go():
        await _day1(e)
        await prices(e, DAY2, btc="200")

        def crash(*a, **k):
            raise RuntimeError("PC spento")
        e._place_stop = crash
        with pytest.raises(RuntimeError):
            await fill_buys(e, DAY2)
    run(go())
    e.store.close()
    c2 = replace(c, mandate=replace(c.mandate, emergency_stop=D("0.40")))
    e2 = make(c2, tmp_path, Pesi(days), now)
    restore(e2)
    pos = e2.portfolio.positions[("pesi", BTC)]
    assert pos.stop_price == D("2300") / D("16.5") * D("0.75")


def test_a_new_decision_keeps_the_other_strategy_unfinished_sales(cfg, tmp_path):
    """H9: le vendite riprese di una strategia non spariscono quando un'altra decide."""
    from agent.weights import Step
    now = [D1]
    e = make(config(cfg), tmp_path, Pesi({}), now)
    e.session = {("altra", BTC): Step("altra", BTC, REDUCE, D(0), D(0), D(0), side="sell", keep=D("1"))}
    run(e._decide([e.strategies[0]], D1.date(), late=False))
    assert ("altra", BTC) in e.session


def test_never_seen_coin_grace_starts_at_the_first_live_price_not_at_construction(cfg, tmp_path):
    """M1: storico e ripasso durano 20 minuti dopo l'avvio; il primo book di ETH non decide senza BTC."""
    now = [D1 + timedelta(hours=14)]
    s = Pesi({D1.date(): {BTC: "0.2", ETH: "0.1"}})
    e = make(config(cfg), tmp_path, s, now)
    t = now[0] + timedelta(minutes=20)

    async def go():
        await e.handle(bk(ETH, "100", t))
        await e.handle(bk(SOL, "100", t))
        assert s.calls == []
        await e.handle(bk(BTC, "100", t + timedelta(seconds=30)))
        assert [o.quantity for o in orders(e, "entry")] == [D("20")]
    run(go())
