"""Rilievi Codex gravi (G1, G3) e medi collegati (M6, M8, M9), sui percorsi veri del motore."""
import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from agent import catchup
from agent.data.source import BookTop, Candle, Trade
from agent.engine import Engine
from agent.events import EventStore
from agent.models import Exit, Intent, OrderType
from agent.recovery import restore
from agent.risk import PAUSE_STRATEGY

T0 = datetime(2026, 12, 7, tzinfo=UTC)
BTC, ETH = "BTC/USDT", "ETH/USDT"
KEY = ("trend_basket", BTC)


class Targeted:
    """Alla prima candela 1h chiusa: ingresso limit a 10000, stop 9800, meta al target 10400."""
    interval = "1h"
    version = "test"

    def __init__(self, name="trend_basket", symbol=BTC, breakeven=True, skip=0):
        self.name, self.symbols, self.breakeven = name, (symbol,), breakeven
        self.n = -skip

    def warmup(self, candles):
        pass

    def on_candle(self, c, has_position):
        self.n += 1
        if self.n == 1:
            return [Intent(self.name, self.symbols[0], D("10000"), D("9800"), OrderType.LIMIT,
                           target_price=D("10400"), target_fraction=D("0.5"),
                           breakeven_after_target=self.breakeven, reason="prova")]
        return []


def engine(cfg, path, now, *strategies, sent=None):
    async def note(t):
        if sent is not None:
            sent.append(t)
    strategies = strategies or (Targeted(),)
    symbols = sorted({s.symbols[0] for s in strategies})
    return Engine(cfg, EventStore(path), symbols, strategies=list(strategies), notify=note, clock=lambda: now[0])


def run(coro):
    return asyncio.run(coro)


def book(sym, mid, t):
    return BookTop(sym, D(mid) - 1, D("10"), D(mid) + 1, D("10"), t)


async def place(e, now, sym=BTC):
    """Prima ora: book e candele piatte a 10000; alla chiusura la strategia piazza l'ingresso."""
    await e.handle(book(sym, "10000", now[0]))
    for m in range(60):
        await e.handle(Candle(sym, "1m", now[0] + timedelta(minutes=m), D("10000"), D("10000"), D("10000"),
                              D("10000"), D(1), True))
    now[0] += timedelta(hours=1)


def entry_qty(e, sym=BTC):
    return next(o for o in e.broker.open_orders() if o.purpose == "entry" and o.symbol == sym).quantity


def orders(e, sym=BTC, strategy=None):
    return sorted((o.purpose, o.price) for o in e.broker.open_orders()
                  if o.symbol == sym and (strategy is None or o.strategy == strategy))


# --- G1: stop d'emergenza e riavvio ------------------------------------------------------


class Live:
    """Sorgente finta: storico piatto a 10000 per il ripasso, poi i libri dati dal test."""

    def __init__(self, books=()):
        self.books = list(books)

    async def candles_between(self, pair, interval, start, end):
        out, t = [], start
        while t < end:
            out.append(Candle(pair, "1m", t, D("10000"), D("10000"), D("10000"), D("10000"), D(1), True))
            t += timedelta(minutes=1)
        return out

    async def candles_before(self, pair, interval, end, limit):
        return []

    async def events(self):
        for b in self.books:
            yield b


def test_stop_without_fresh_prices_is_finished_after_a_restart(cfg, tmp_path):
    now, path = [T0], tmp_path / "e.sqlite3"
    e = engine(cfg, path, now)

    async def first_life():
        await place(e, now)
        await e.handle(Trade(BTC, D("9990"), D("50"), False, now[0]))
        now[0] += timedelta(minutes=5)          # book vecchio: le uscite aspettano il primo prezzo
        await e.stop("telegram")
    run(first_life())
    assert KEY in e.portfolio.positions          # il PC si spegne prima del prezzo
    e.store.close()

    now[0] += timedelta(minutes=30)
    e2 = engine(cfg, path, now)
    restore(e2)
    assert e2.pending_stop == {KEY} and e2.state.paused and not e2.state.stopped
    assert not e2.resume("telegram")              # /riprendi rifiutato finche lo stop non e concluso
    run(e2.run(Live([book(BTC, "9996", now[0])])))
    assert e2.portfolio.positions == {} and e2.state.stopped and not e2.pending_stop
    e2.store.close()

    e3 = engine(cfg, path, now)
    restore(e3)
    assert e3.state.paused and not e3.pending_stop and e3.resume("telegram")


def test_an_old_stop_or_a_position_opened_after_it_closes_nothing(cfg, tmp_path):
    """Registri vecchi: lo stop non diceva quali posizioni chiudere, e dopo si ripartiva attivi."""
    now, path = [T0], tmp_path / "e.sqlite3"
    e = engine(cfg, path, now)
    e.record("stop", {"by": "telegram"})          # stop di un registro vecchio, senza posizioni
    run(place(e, now))
    run(e.handle(Trade(BTC, D("9990"), D("50"), False, now[0])))  # posizione aperta dopo lo stop
    e.store.close()
    e2 = engine(cfg, path, now)
    restore(e2)
    assert KEY in e2.portfolio.positions and e2.pending_stop == set()


def test_breakeven_is_restored_if_the_pc_died_after_the_last_target_fill(cfg, tmp_path):
    now, path = [T0], tmp_path / "e.sqlite3"
    e = engine(cfg, path, now)

    async def first_life():
        await place(e, now)
        await e.handle(Trade(BTC, D("9990"), D("50"), False, now[0]))
        e._place_stop = lambda *a: None          # il PC muore prima di spostare lo stop
        await e.handle(Trade(BTC, D("10401"), D("50"), False, now[0] + timedelta(minutes=1)))
    run(first_life())
    stops = [ev.payload["price"] for ev in e.store.iter("order_submitted") if ev.payload["purpose"] == "stop"]
    assert stops == ["9800"]                      # nel registro c'e solo lo stop iniziale
    e.store.close()
    e2 = engine(cfg, path, now)
    restore(e2)
    pos = e2.portfolio.positions[KEY]
    assert e2.plans[KEY].target_hit and pos.stop_price > pos.entry_price
    assert orders(e2) == [("stop", pos.stop_price)]


def test_partial_target_before_a_restart_puts_back_only_the_rest(cfg, tmp_path):
    now, path = [T0], tmp_path / "e.sqlite3"
    e = engine(cfg, path, now)

    async def go():
        await place(e, now)
        await e.handle(Trade(BTC, D("9990"), D("50"), False, now[0]))
        await e.handle(Trade(BTC, D("10401"), D("0.01"), False, now[0] + timedelta(minutes=1)))
    run(go())
    total = e.target_total(*KEY)
    e.store.close()
    e2 = engine(cfg, path, now)
    restore(e2)
    assert e2.plans[KEY].target_filled == D("0.01") and not e2.plans[KEY].target_hit
    assert orders(e2) == [("stop", D("9800")), ("target", D("10400"))]
    target = next(o for o in e2.broker.open_orders() if o.purpose == "target")
    assert target.quantity == total - D("0.01")


# --- G3: limiti di perdita fino a fine periodo; la pausa cancella gli ingressi --------------


def test_daily_loss_lock_from_real_events_survives_a_restart_and_ends_at_midnight(cfg, tmp_path):
    now, path = [T0], tmp_path / "e.sqlite3"
    strategies = (Targeted(), Targeted("funding_squeeze", ETH))
    e = engine(cfg, path, now, *strategies)

    async def go():
        await e.handle(book(ETH, "10000", now[0]))
        for m in range(60):
            await e.handle(Candle(ETH, "1m", now[0] + timedelta(minutes=m), D("10000"), D("10000"),
                                  D("10000"), D("10000"), D(1), True))
        await place(e, now)                       # A su BTC e B su ETH piazzano gli ingressi
        await e.handle(Trade(BTC, D("9990"), D("50"), False, now[0]))   # solo A entra
        assert KEY in e.portfolio.positions and [p for p, _ in orders(e, ETH)] == ["entry"]
        await e.handle(book(BTC, "9000", now[0] + timedelta(minutes=1)))  # crollo oltre lo stop
    run(go())
    assert KEY not in e.portfolio.positions and e.portfolio.day_locked
    assert orders(e, ETH) == []                   # l'ingresso di B in attesa e cancellato
    (limit,) = [ev.payload for ev in e.store.iter("loss_limit")]
    assert limit["period"] == "day" and limit["day"] == "2026-12-07"
    e.store.close()

    now[0] = T0 + timedelta(hours=5)
    e2 = engine(cfg, path, now, Targeted(), Targeted("funding_squeeze", ETH))
    restore(e2)
    assert e2.portfolio.day_locked
    run(e2.handle(book(BTC, "10000", now[0])))
    assert e2.portfolio.day_locked                 # resta acceso fino a mezzanotte
    # A mezzanotte arriva prima una candela, senza book: il giorno si gira prima di ogni decisione.
    run(e2.handle(Candle(BTC, "1m", datetime(2026, 12, 7, 23, 59, tzinfo=UTC), D("10000"), D("10000"),
                         D("10000"), D("10000"), D(1), True)))
    assert not e2.portfolio.day_locked


def test_risk_rejects_while_the_lock_is_on(cfg, state, rules):
    from dataclasses import replace

    from agent.risk import RiskManager

    intent = Intent("trend_basket", BTC, D("10000"), D("9800"), OrderType.LIMIT, reason="prova")
    rm = RiskManager(cfg)
    assert rm.evaluate(intent, state, rules).approved
    d = rm.evaluate(intent, replace(state, day_locked=True), rules)
    assert not d.approved and "giornaliera" in " ".join(d.reasons)
    d = rm.evaluate(intent, replace(state, week_locked=True), rules)
    assert not d.approved and "settimanale" in " ".join(d.reasons)


def test_pause_cancels_the_rest_of_an_entry_but_keeps_stop_and_target(cfg, tmp_path):
    now = [T0]
    e = engine(cfg, tmp_path / "e.sqlite3", now)

    async def go():
        await place(e, now)
        quarter = (entry_qty(e) / 4).quantize(D("0.00001"))
        await e.handle(Trade(BTC, D("9990"), quarter, False, now[0]))   # entra un quarto
    run(go())
    assert [p for p, _ in orders(e)] == ["entry", "stop", "target"]
    e.pause("telegram")
    assert [p for p, _ in orders(e)] == ["stop", "target"]


def test_strategy_pause_cancels_only_its_entries(cfg, tmp_path):
    now = [T0]
    e = engine(cfg, tmp_path / "e.sqlite3", now, Targeted(), Targeted("funding_squeeze", BTC))
    run(place(e, now))
    assert len(orders(e)) == 2
    run(e._apply_actions(frozenset({PAUSE_STRATEGY}), "funding_squeeze"))
    assert orders(e, strategy="funding_squeeze") == [] and [p for p, _ in orders(e, strategy="trend_basket")] == ["entry"]


# --- M6: target sull'intero ingresso, un solo completamento ----------------------------------


def test_entry_then_partial_target_then_more_entry(cfg, tmp_path):
    now = [T0]
    e = engine(cfg, tmp_path / "e.sqlite3", now, Targeted(breakeven=False))

    def target_qty():
        return next(o for o in e.broker.open_orders() if o.purpose == "target").quantity

    async def go():
        await place(e, now)
        quarter = (entry_qty(e) / 4).quantize(D("0.00001"))
        await e.handle(Trade(BTC, D("9990"), quarter, False, now[0]))           # 1/4 entra
        assert target_qty() == e.target_total(*KEY)
        await e.handle(Trade(BTC, D("10401"), D("0.01"), False, now[0] + timedelta(minutes=1)))  # target parziale
        await e.handle(Trade(BTC, D("9990"), quarter, False, now[0] + timedelta(minutes=2)))      # altro 1/4
        plan = e.plans[KEY]
        assert not plan.target_hit and plan.target_filled == D("0.01")
        assert target_qty() == quarter - D("0.01")  # meta di due quarti, meno il gia venduto
        await e.handle(Trade(BTC, D("10401"), D("50"), False, now[0] + timedelta(minutes=3)))     # target completo
        assert plan.target_hit and plan.target_filled == quarter
        await e.handle(Trade(BTC, D("9990"), D("50"), False, now[0] + timedelta(minutes=4)))      # il resto no
        return quarter
    quarter = run(go())
    assert e.portfolio.positions[KEY].max_quantity == 2 * quarter
    assert [p for p, _ in orders(e)] == ["stop"]


# --- M8: i massimi nuovi finiscono nel registro dentro l'ora ---------------------------------


def test_new_peak_inside_the_hour_survives_a_restart(cfg, tmp_path):
    now, path = [T0], tmp_path / "e.sqlite3"
    e = engine(cfg, path, now)

    async def go():
        await place(e, now)
        await e.handle(Trade(BTC, D("9990"), D("50"), False, now[0]))
        for mid in ("10100", "10300", "10200"):   # massimo a 10300, dentro la stessa ora
            now[0] += timedelta(minutes=2)
            await e.handle(book(BTC, mid, now[0]))
    run(go())
    peak = e.portfolio.peak_equity
    assert peak > e.portfolio.equity() and list(e.store.iter("peak"))
    e.store.close()
    e2 = engine(cfg, path, now)
    restore(e2)
    assert e2.portfolio.peak_equity == peak


# --- M9: ripasso a PC spento con un ingresso in attesa sulla stessa moneta --------------------


class _Exits:
    """Copia di strategia che esce alla candela 1h (per provare le uscite di regola del ripasso)."""
    name, interval = "trend_basket", "1h"

    def on_candle(self, c, lookup):
        return [Exit(self.name, c.symbol, "regola")] if lookup(c.symbol) else []


def _with_pending_entry(cfg, tmp_path):
    """A ha una posizione su BTC; B ha poi piazzato un ingresso limit a 10000 sulla stessa moneta."""
    now = [T0]
    e = engine(cfg, tmp_path / "e.sqlite3", now, Targeted(), Targeted("funding_squeeze", BTC, skip=1))
    run(place(e, now))
    run(e.handle(Trade(BTC, D("9990"), D("50"), False, now[0])))
    assert KEY in e.portfolio.positions
    run(e._on_closed_candle(Candle(BTC, "1h", now[0], D("10000"), D("10000"), D("10000"), D("10000"),
                                   D(1), True)))
    assert [p for p, _ in orders(e, strategy="funding_squeeze")] == ["entry"]
    return e, now


def test_catch_up_minutes_do_not_fill_a_pending_entry(cfg, tmp_path):
    e, now = _with_pending_entry(cfg, tmp_path)

    class Dip(Live):
        async def candles_between(self, pair, interval, start, end):
            out = await super().candles_between(pair, interval, start, end)
            # tutta sotto il limit d'ingresso (e sopra lo stop di A): dal vivo l'ingresso di B si eseguirebbe
            return [Candle(pair, "1m", c.open_time, D("9900"), D("9910"), D("9890"), D("9900"), D(1), True)
                    for c in out]
    s = run(catchup.catch_up(e, Dip(), now[0], now[0] + timedelta(minutes=30)))
    assert s["minutes"] == 30                     # il ripasso c'e stato davvero, sulla posizione di A
    assert ("funding_squeeze", BTC) not in e.portfolio.positions
    assert [p for p, _ in orders(e, strategy="funding_squeeze")] == ["entry"]


def test_rule_exit_book_does_not_fill_a_pending_entry(cfg, tmp_path):
    e, now = _with_pending_entry(cfg, tmp_path)
    c = Candle(BTC, "1h", now[0], D("9950"), D("9960"), D("9940"), D("9950"), D(1), True)
    run(catchup._rule_exits(e, [_Exits()], c, now[0] + timedelta(hours=1)))
    assert KEY not in e.portfolio.positions       # A esce alla chiusura della candela
    assert ("funding_squeeze", BTC) not in e.portfolio.positions
    assert [p for p, _ in orders(e, strategy="funding_squeeze")] == ["entry"]


def test_an_order_cancelled_while_hidden_is_not_put_back(cfg, tmp_path):
    e, now = _with_pending_entry(cfg, tmp_path)
    cid = next(cid for cid, m in e.orders.items() if m.strategy == "funding_squeeze")

    async def go():
        async with catchup._hidden(e, BTC, now[0]):
            e._cancel(cid)
    run(go())
    assert orders(e, strategy="funding_squeeze") == []


def test_weekly_lock_from_real_events_and_an_open_candle_on_sunday_night(cfg, tmp_path):
    """Crollo dell'8% di domenica: blocchi giornaliero e settimanale. La candela ancora aperta delle 23:59
    di domenica non gira la settimana; quella chiusa si."""
    sunday = datetime(2026, 12, 13, 20, tzinfo=UTC)
    now, path = [sunday], tmp_path / "e.sqlite3"
    e = engine(cfg, path, now)

    async def go():
        await place(e, now)
        await e.handle(Trade(BTC, D("9990"), D("50"), False, now[0]))
        await e.handle(book(BTC, "8000", now[0] + timedelta(minutes=1)))
    run(go())
    assert e.portfolio.week_locked and e.portfolio.day_locked
    late = datetime(2026, 12, 13, 23, 59, tzinfo=UTC)
    open_candle = Candle(BTC, "1m", late, D("8000"), D("8000"), D("8000"), D("8000"), D(1), False)
    run(e.handle(open_candle))
    assert e.portfolio.week_locked
    run(e.handle(Candle(BTC, "1m", late, D("8000"), D("8000"), D("8000"), D("8000"), D(1), True)))
    assert not e.portfolio.week_locked and not e.portfolio.day_locked


def test_a_buy_that_completes_the_target_moves_the_stop_before_placing_it(cfg, tmp_path):
    """Caso del minimo nozionale (revisione Codex): compri 9 con target a 1, frazione 0,5 e minimo 5. Meta
    (4,5) vale meno di 5, quindi il target e tutto: ne vende 6. Ne compri altri 3: ora meta di 12 (6)
    vale piu di 5, il target e 6 e i 6 venduti lo completano. Lo stop nel broker deve essere gia il
    pareggio, non quello vecchio."""
    from agent.broker.base import Fill
    from agent.engine import _OrderMeta
    from agent.models import SymbolRules

    now = [T0]
    sym = "PEPE/USDT"
    e = Engine(cfg, EventStore(tmp_path / "e.sqlite3"), [sym], strategies=[], notify=lambda t: asyncio.sleep(0),
               clock=lambda: now[0], rules={sym: SymbolRules(lot_step=D("0.5"), min_notional=D("5"))})
    key = ("trend_basket", sym)

    def meta(cid):
        e.orders[cid] = _OrderMeta("trend_basket", sym, "entry", D("0.8"), "prova", target_price=D("1"),
                                   target_fraction=D("0.5"), breakeven_after_target=True)

    async def go():
        await e.handle(BookTop(sym, D("0.949"), D("100"), D("0.951"), D("100"), T0))  # sopra il pareggio
        meta("b1")
        e._on_fill(Fill("b1", "trend_basket", sym, "buy", D("9"), D("0.9"), D("0.0081"), "maker", T0, "entry"))
        assert e.target_total(*key) == D("9")
        e._on_fill(Fill("t1", "trend_basket", sym, "sell", D("6"), D("1"), D("0.006"), "maker", T0, "target"))
        assert not e.plans[key].target_hit
        meta("b2")
        e._on_fill(Fill("b2", "trend_basket", sym, "buy", D("3"), D("0.9"), D("0.0027"), "maker", T0, "entry"))
    run(go())
    pos = e.portfolio.positions[key]
    assert e.target_total(*key) == D("6") and e.plans[key].target_hit
    assert pos.stop_price > pos.entry_price
    (stop,) = [o for o in e.broker.open_orders() if o.purpose == "stop"]
    assert stop.price == pos.stop_price  # nel broker gia al pareggio
    assert not [o for o in e.broker.open_orders() if o.purpose == "target"]


# --- Codex PR 21 N2: /stop mentre parte il messaggio del primo di due fill gia eseguiti ---------


def test_stop_during_the_first_entry_message_sees_both_fills(cfg, tmp_path):
    now = [T0]
    sent = []
    e = engine(cfg, tmp_path / "e.sqlite3", now, Targeted(), Targeted("funding_squeeze", BTC), sent=sent)
    run(place(e, now))
    assert len(orders(e)) == 2

    async def note(text):
        sent.append(text)
        if text.startswith("Ingresso") and not e.state.stopped:
            await e.stop("prova")  # il comando arriva mentre si notifica il primo ingresso
    e.notify = note

    async def go():
        await e.handle(book(BTC, "10000", now[0]))
        await e.handle(Trade(BTC, D("9990"), D("1000"), True, now[0]))  # riempie entrambi gli acquisti
    run(go())
    fills = [ev.payload for ev in e.store.iter("fill")]
    buys = [f for f in fills if f["side"] == "buy"]
    assert {f["strategy"] for f in buys} == {"trend_basket", "funding_squeeze"}
    assert not list(e.store.iter("error"))
    stop = next(ev.payload for ev in e.store.iter("stop"))
    assert sorted(stop["positions"]) == [f"funding_squeeze|{BTC}", f"trend_basket|{BTC}"]  # nessuno perso
    assert e.portfolio.positions == {}
    closed = [ev.payload for ev in e.store.iter("position_closed")]
    assert len(closed) == 2
    assert e.portfolio.cash == cfg.initial_equity + sum(D(str(c["pnl"])) for c in closed)


def test_telegram_stop_uses_command_time_not_last_event(cfg, tmp_path):
    """Revisione Codex (PR 17, H2): book alle 12:00, stop confermato alle 12:10 con i dati fermi. Il broker
    non deve vendere al bid delle 12:00: aspetta il primo book fresco."""
    now, path = [T0], tmp_path / "e.sqlite3"
    e = engine(cfg, path, now)

    async def go():
        await place(e, now)
        await e.handle(Trade(BTC, D("9990"), D("50"), False, now[0]))
        assert KEY in e.portfolio.positions
        last_book = now[0]
        await e.handle(book(BTC, "10000", last_book))
        now[0] = last_book + timedelta(minutes=10)  # solo l'orologio avanza: nessun evento nuovo
        await e.stop("telegram")
        assert KEY in e.portfolio.positions  # niente vendita al bid di 10 minuti fa
        await e.handle(book(BTC, "10200", last_book + timedelta(seconds=1)))  # in coda da prima del comando
        assert KEY in e.portfolio.positions  # non vende a un prezzo di prima dell'ordine (Codex 17-H2)
        await e.handle(book(BTC, "9500", now[0]))
    run(go())
    assert KEY not in e.portfolio.positions
    (closed,) = list(e.store.iter("position_closed"))
    assert D(closed.payload["exit_price"]) == D("9499")  # al bid fresco


def test_buy_completing_target_leaves_only_breakeven_stop_on_real_fills(cfg, tmp_path):
    """Revisione Codex (PR 17, H1), sequenza del minimo nozionale sui fill veri del broker:
    compra 0,0009 (meta = 4,68 USDT < 5: tutto al target), vende 0,0005 al target, compra 0,0001
    (meta di 0,001 = 5,20 USDT: target completo). Deve restare solo lo stop di 0,0005 al pareggio."""
    now = [T0]
    e = engine(cfg, tmp_path / "e.sqlite3", now)

    async def go():
        await place(e, now)
        await e.handle(Trade(BTC, D("9990"), D("0.0009"), False, now[0]))
        assert e.target_total(*KEY) == D("0.0009")
        await e.handle(Trade(BTC, D("10401"), D("0.0005"), False, now[0]))
        assert not e.plans[KEY].target_hit
        await e.handle(Trade(BTC, D("9990"), D("0.0001"), False, now[0]))
        pos = e.portfolio.positions[KEY]
        assert pos.quantity == D("0.0005") and e.plans[KEY].target_hit
        working = [(o.purpose, o.quantity, o.price) for o in e.broker.open_orders() if o.symbol == BTC]
        assert working == [("stop", D("0.0005"), pos.stop_price)]
        assert pos.stop_price > pos.entry_price  # pareggio, fee comprese
        await e.handle(Trade(BTC, D("10500"), D("1"), False, now[0]))  # un target rimasto venderebbe qui
        assert e.portfolio.positions[KEY].quantity == D("0.0005")
    run(go())
