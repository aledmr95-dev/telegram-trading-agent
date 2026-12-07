"""Revisione indipendente: tentativi concreti di rompere l'agente.

Ogni test descrive un attacco. Quelli segnati `xfail(strict=True)` affermano il comportamento
CORRETTO e oggi falliscono: sono i difetti trovati. Quando un difetto viene corretto il test
passa, `strict=True` lo fa notare e il marcatore va tolto. I test senza marcatore sono attacchi
a cui il sistema ha resistito, tenuti come protezione contro regressioni.

Solo dati sintetici: nessuna rete.
"""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.data.candles import CandleAggregator
from agent.data.source import BookTop, Candle, FundingInfo, MarketStatus, Trade
from agent.engine import Engine
from agent.events import EventStore
from agent.instance_lock import AlreadyRunning, InstanceLock
from agent.models import Intent, OrderType, SymbolRules
from agent.recovery import RecoveryError, restore
from agent.strategies.funding_squeeze import FundingSqueeze
from agent.strategies.trend_basket import TrendBasket, TrendBasketParams
from agent.telegram.panel import ControlPanel

T0 = datetime(2026, 12, 7, 12, tzinfo=UTC)
A = "trend_basket"
A_SYMBOLS = ["BTC/USDT", "ETH/USDT", "SOL/USDT", "BNB/USDT", "XRP/USDT", "LINK/USDT"]


def run(coro):
    return asyncio.run(coro)


class Stub:
    """Strategia minima: serve solo a passare nome, versione e parametri al motore."""

    def __init__(self, name=A, interval="4h", ttl=60, chase=True):
        self.name, self.version, self.interval, self.symbols = name, "test", interval, ()
        self.p = type("P", (), {"entry_ttl_minutes": ttl, "chase_bid": chase})()

    def warmup(self, candles):
        pass

    def on_candle(self, c, has_position):
        return []


def book(sym, bid, ask=None, t=T0):
    ask = ask if ask is not None else str(D(bid) + D("0.01"))
    return BookTop(sym, D(bid), D(1000), D(ask), D(1000), t)


def trade(sym, price, qty="1000", t=T0):
    return Trade(sym, D(price), D(qty), False, t)


def make(cfg, path, pairs=("BTC/USDT",), clock=T0, strategies=None):
    sent: list[str] = []

    async def notify(t):
        sent.append(t)

    e = Engine(cfg, EventStore(path), list(pairs), strategies=strategies or [], notify=notify,
               clock=lambda: clock)
    e.sent = sent
    return e


def open_risk_pct(e) -> D:
    state = e.portfolio.state(False, e.state.alert)
    return e.risk.open_risk(state) / state.equity


# --- 1. Rischio aggirato con piu ingressi in attesa --------------------------------------

@pytest.mark.xfail(strict=True, reason="Gli ingressi in attesa non contano per max_positions, rischio "
                   "aperto e capitale: sei limit approvati insieme diventano sei posizioni.")
def test_1_pending_entries_bypass_position_risk_and_budget_limits(cfg, tmp_path):
    e = make(cfg, tmp_path / "e.sqlite3", A_SYMBOLS)
    strat = Stub()

    async def go():
        for s in A_SYMBOLS:
            await e.handle(book(s, "100"))
        for s in A_SYMBOLS:  # sei segnali sulla stessa chiusura 4h, prima che qualcosa si esegua
            await e._enter(Intent(A, s, D(100), D(92), OrderType.LIMIT, reason="t"), strat)
        for s in A_SYMBOLS:
            await e.handle(trade(s, "99.9"))

    run(go())
    pos = [p for p in e.portfolio.positions.values() if p.strategy == A]
    notional = sum(p.quantity * p.entry_price for p in pos)
    assert len(pos) <= cfg.strategies[A].max_positions          # oggi 6 contro un massimo di 4
    assert open_risk_pct(e) <= cfg.risk.max_open_risk            # oggi ~4,5% contro 4%
    assert notional <= e.portfolio.budget(A)                     # oggi ~5.500 contro 4.000


@pytest.mark.xfail(strict=True, reason="Stesso difetto del test 1 con stop stretti: ogni ingresso in attesa "
                   "si dimensiona sulla cassa intera e la cassa finisce sotto zero (leva non prevista).")
def test_1b_pending_entries_drive_cash_negative(cfg, tmp_path):
    syms = ["BTC/USDT", "ETH/USDT", "SOL/USDT"]
    e = make(cfg, tmp_path / "e.sqlite3", syms)

    async def go():
        for s in syms:
            await e.handle(book(s, "100"))
        for name in ("funding_squeeze", "flow_divergence"):
            for s in syms:
                await e._enter(Intent(name, s, D(100), D(99), OrderType.LIMIT, target_price=D(110),
                                      reason="t"), Stub(name, chase=False))
        for s in syms:
            await e.handle(trade(s, "99.9"))

    run(go())
    assert e.portfolio.cash >= 0   # oggi circa -8.000 USDT


# --- 2. Il limit che insegue il bid fa crescere il rischio oltre lo 0,75% ----------------

@pytest.mark.xfail(strict=True, reason="Il riprezzamento al bid tiene quantita e stop fissi: il rischio "
                   "allo stop sale oltre lo 0,75% del patrimonio.")
def test_2_chasing_the_bid_raises_risk_above_limit(cfg, tmp_path):
    e = make(cfg, tmp_path / "e.sqlite3")
    strat = Stub()

    async def go():
        await e.handle(book("BTC/USDT", "100", t=T0))
        await e._enter(Intent(A, "BTC/USDT", D(100), D(92), OrderType.LIMIT, reason="t"), strat)
        # Il prezzo sale del 4% in 6 minuti: il motore sposta il limit a 104, stessa quantita.
        await e.handle(book("BTC/USDT", "104", t=T0 + timedelta(minutes=6)))
        await e.handle(trade("BTC/USDT", "103.9", t=T0 + timedelta(minutes=7)))

    run(go())
    (p,) = e.portfolio.positions.values()
    assert p.entry_price == D(104)
    risk = p.quantity * (p.entry_price - p.stop_price) + p.cost - p.quantity * p.entry_price \
        + p.quantity * p.stop_price * cfg.costs.taker_fee
    assert risk <= D(10000) * cfg.risk.risk_per_trade * D("1.01")   # oggi ~112 contro 75


# --- 3. Ricostruzione a PC spento persa per sempre dopo un tentativo fallito -------------

class FailingPast:
    async def events(self):
        return
        yield

    async def candles_between(self, *a):
        raise ConnectionError("rete assente")

    async def candles_before(self, *a):
        return []


class GoodPast(FailingPast):
    def __init__(self, minutes):
        self.minutes = minutes

    async def candles_between(self, pair, interval, start, end):
        return [m for m in self.minutes if m.symbol == pair and start <= m.open_time < end]


def minute(t, o, h, low, c, sym="BTC/USDT"):
    return Candle(sym, "1m", t, D(o), D(h), D(low), D(c), D(1), True)


@pytest.mark.xfail(strict=True, reason="Se la ricostruzione fallisce (rete assente all'avvio), al "
                   "riavvio successivo riparte dall'ultimo evento del tentativo fallito: lo stop scattato "
                   "a PC spento non viene mai visto.")
def test_3_failed_catch_up_loses_the_offline_window(cfg, tmp_path):
    path = tmp_path / "e.sqlite3"
    e1 = make(cfg, path, clock=T0)

    async def open_position():
        await e1.handle(book("BTC/USDT", "100"))
        await e1._enter(Intent(A, "BTC/USDT", D(100), D(92), OrderType.LIMIT, reason="t"), Stub())
        await e1.handle(trade("BTC/USDT", "99.9"))

    run(open_position())
    assert e1.portfolio.positions
    e1.store.close()

    # Riavvio dopo 2 ore senza rete: la ricostruzione fallisce.
    e2 = make(cfg, path, clock=T0 + timedelta(hours=2))
    restore(e2)
    run(e2.run(FailingPast()))
    e2.store.close()

    # Riavvio dopo 3 ore con la rete: il crollo e avvenuto mezz'ora dopo lo spegnimento.
    minutes = [minute(T0 + timedelta(minutes=i), "100", "100", "100", "100") for i in range(180)]
    minutes[30] = minute(T0 + timedelta(minutes=30), "100", "100", "85", "86")
    e3 = make(cfg, path, clock=T0 + timedelta(hours=3))
    restore(e3)
    run(e3.run(GoodPast(minutes)))
    assert not e3.portfolio.positions, "lo stop a 92 doveva essere ricostruito"


def test_3b_control_catch_up_works_when_the_first_restart_has_network(cfg, tmp_path):
    """Controllo del test 3: con gli stessi dati, senza il tentativo fallito, lo stop si ricostruisce."""
    path = tmp_path / "e.sqlite3"
    e1 = make(cfg, path, clock=T0)

    async def open_position():
        await e1.handle(book("BTC/USDT", "100"))
        await e1._enter(Intent(A, "BTC/USDT", D(100), D(92), OrderType.LIMIT, reason="t"), Stub())
        await e1.handle(trade("BTC/USDT", "99.9"))

    run(open_position())
    e1.store.close()
    minutes = [minute(T0 + timedelta(minutes=i), "100", "100", "100", "100") for i in range(180)]
    minutes[30] = minute(T0 + timedelta(minutes=30), "100", "100", "85", "86")
    e3 = make(cfg, path, clock=T0 + timedelta(hours=3))
    restore(e3)
    run(e3.run(GoodPast(minutes)))
    assert not e3.portfolio.positions
    (closed,) = [ev.payload for ev in e3.store.iter("position_closed")]
    assert D(closed["exit_price"]) == D(92) and closed["reconstructed"] is True


class FailingPastButLive(FailingPast):
    """Lo storico REST fallisce (errore temporaneo), ma il WebSocket funziona e manda prezzi."""

    def __init__(self, t):
        self.t = t

    async def events(self):
        for i in range(3):
            yield book("BTC/USDT", "95", t=self.t + timedelta(minutes=i))


@pytest.mark.xfail(strict=True, reason="Variante del test 3, ancora aperta dopo la PR 12: se la "
                   "ricostruzione fallisce ma i prezzi dal vivo arrivano, gli eventi equity/candle spostano "
                   "l'inizio del periodo e la finestra a PC spento si perde comunque.")
def test_3c_transient_catch_up_failure_with_live_data_still_loses_the_window(cfg, tmp_path):
    path = tmp_path / "e.sqlite3"
    e1 = make(cfg, path, clock=T0)

    async def open_position():
        await e1.handle(book("BTC/USDT", "100"))
        await e1._enter(Intent(A, "BTC/USDT", D(100), D(92), OrderType.LIMIT, reason="t"), Stub())
        await e1.handle(trade("BTC/USDT", "99.9"))

    run(open_position())
    e1.store.close()
    t2 = T0 + timedelta(hours=2)
    e2 = make(cfg, path, clock=t2)
    restore(e2)
    run(e2.run(FailingPastButLive(t2)))
    e2.store.close()
    minutes = [minute(T0 + timedelta(minutes=i), "100", "100", "100", "100") for i in range(180)]
    minutes[30] = minute(T0 + timedelta(minutes=30), "100", "100", "85", "86")
    e3 = make(cfg, path, clock=T0 + timedelta(hours=3))
    restore(e3)
    run(e3.run(GoodPast(minutes)))
    assert not e3.portfolio.positions, "lo stop a 92 toccato a PC spento non e mai ricostruito"


# --- 4. Stop d'emergenza senza prezzi: dice "posizioni chiuse" ma non lo sono ------------

@pytest.mark.xfail(strict=True, reason="Subito dopo un riavvio (nessun prezzo ancora arrivato) lo stop "
                   "d'emergenza risponde 'posizioni chiuse', ma l'uscita a mercato resta in attesa e il "
                   "ciclo dei dati si ferma: le posizioni restano aperte.")
def test_4_emergency_stop_before_first_price_leaves_positions_open(cfg, tmp_path):
    path = tmp_path / "e.sqlite3"
    e1 = make(cfg, path)

    async def open_position():
        await e1.handle(book("BTC/USDT", "100"))
        await e1._enter(Intent(A, "BTC/USDT", D(100), D(92), OrderType.LIMIT, reason="t"), Stub())
        await e1.handle(trade("BTC/USDT", "99.9"))

    run(open_position())
    e1.store.close()

    e2 = make(cfg, path, clock=T0 + timedelta(hours=1))
    restore(e2)
    panel = ControlPanel(e2, owner_id=42, clock=lambda: T0 + timedelta(hours=1))

    async def stop():
        r = await panel.on_text(42, "private", "/stop")
        token = r.buttons[0][0][1]
        return await panel.on_button(42, "private", token)

    reply = run(stop())
    assert "posizioni chiuse" in reply.text
    assert not e2.portfolio.positions


# --- 5. Registro troncato: la catena di hash non se ne accorge ---------------------------

@pytest.mark.xfail(strict=True, reason="verify() controlla solo la coerenza interna: un registro a cui "
                   "mancano gli ultimi eventi (backup vecchio, coda tagliata) risulta valido.")
def test_5_truncated_registry_passes_verify(tmp_path):
    path = tmp_path / "e.sqlite3"
    s = EventStore(path)
    for i in range(5):
        s.append("fill", {"n": i}, ts=T0 + timedelta(minutes=i))
    s.close()
    raw = sqlite3.connect(path)
    raw.execute("DROP TRIGGER events_no_delete")
    raw.execute("DELETE FROM events WHERE seq > 3")
    raw.commit()
    raw.close()
    ok, _ = EventStore(path).verify()
    assert not ok


def test_5b_edit_in_the_middle_is_detected(tmp_path):
    path = tmp_path / "e.sqlite3"
    s = EventStore(path)
    for i in range(5):
        s.append("fill", {"n": i}, ts=T0)
    s.close()
    raw = sqlite3.connect(path)
    raw.execute("DROP TRIGGER events_no_update")
    raw.execute("UPDATE events SET payload='{\"n\":99}' WHERE seq = 2")
    raw.commit()
    raw.close()
    assert EventStore(path).verify() == (False, 2)


# --- 6. Registro corrotto: messaggio chiaro o traceback? ---------------------------------

@pytest.mark.xfail(strict=True, reason="Un file del registro danneggiato fa uscire un errore SQLite grezzo "
                   "invece di un messaggio in italiano con le istruzioni.")
def test_6_corrupted_registry_file_gives_clear_message(tmp_path):
    path = tmp_path / "e.sqlite3"
    path.write_bytes(b"questo non e un database" * 100)
    with pytest.raises(RuntimeError, match="registro"):
        EventStore(path)


# --- 7. Telegram non autorizzato -------------------------------------------------------

def test_7_telegram_strangers_groups_and_replayed_confirmations(cfg, tmp_path):
    e = make(cfg, tmp_path / "e.sqlite3")
    now = [T0]
    panel = ControlPanel(e, owner_id=42, clock=lambda: now[0])

    async def go():
        assert await panel.on_text(7, "private", "/stop") is None          # estraneo
        assert await panel.on_text(42, "group", "/stop") is None           # proprietario ma in gruppo
        assert await panel.on_button(7, "private", "conferma:abcd") is None
        r = await panel.on_text(42, "private", "/stop")
        token = r.buttons[0][0][1]
        assert await panel.on_button(7, "private", token) is None          # estraneo col token giusto
        now[0] = T0 + timedelta(seconds=31)
        late = await panel.on_button(42, "private", token)                 # scaduto
        assert "scaduta" in late.text
        assert await panel.on_button(42, "private", token) is not None     # riuso: nessuna azione
        assert not e.state.stopped

    run(go())


def test_7b_unauthorized_flood_is_written_to_the_registry_without_limit(cfg, tmp_path):
    """Documenta: ogni messaggio di un estraneo diventa un evento. Nessun limite di frequenza."""
    e = make(cfg, tmp_path / "e.sqlite3")
    panel = ControlPanel(e, owner_id=42)
    for _ in range(2000):
        run(panel.on_text(666, "private", "spam"))
    assert len(list(e.store.iter("unauthorized"))) == 2000


# --- 8. Fill parziali: briciole sotto il minimo dell'exchange ----------------------------

@pytest.mark.xfail(strict=True, reason="Un fill parziale lascia una posizione e uno stop sotto il "
                   "controvalore minimo e fuori dal passo di quantita: un exchange vero rifiuterebbe lo stop.")
def test_8_partial_fill_leaves_unsellable_dust(cfg, tmp_path):
    rules = SymbolRules(lot_step=D("0.001"), min_notional=D(5))
    e = make(cfg, tmp_path / "e.sqlite3")
    e.rules = {"BTC/USDT": rules}

    async def go():
        await e.handle(book("BTC/USDT", "100"))
        await e._enter(Intent(A, "BTC/USDT", D(100), D(92), OrderType.LIMIT, reason="t"), Stub())
        await e.handle(trade("BTC/USDT", "99.9", qty="0.0123"))           # solo 1,23 USDT eseguiti
        await e.handle(book("BTC/USDT", "100", t=T0 + timedelta(hours=2)))  # l'ingresso scade

    run(go())
    assert len(e.portfolio.positions) == 1
    stops = [o for o in e.broker.open_orders() if o.purpose == "stop"]
    assert stops[0].quantity * stops[0].price >= rules.min_notional
    assert stops[0].quantity % rules.lot_step == 0


# --- 9. Uscita della strategia A saltata su una candela incompleta -----------------------

@pytest.mark.xfail(strict=True, reason="Con un minuto mancante nella candela 4h la strategia A non "
                   "decide nulla, nemmeno l'uscita: la prudenza sugli ingressi diventa imprudenza sulle uscite.")
def test_9_trend_exit_is_skipped_on_incomplete_candle():
    p = TrendBasketParams(ema_bars=3, slope_bars=1, momentum_bars=1)
    s = TrendBasket(("BTC/USDT",), p)

    def c(i, close, complete=True):
        return Candle("BTC/USDT", "4h", T0 + timedelta(hours=4 * i), D(close), D(close), D(close),
                      D(close), D(1), True, complete)

    s.warmup([c(i, "100") for i in range(5)])
    out = s.on_candle(c(5, "70", complete=False), has_position=lambda _: True)  # crollo del 30%
    assert out, "atteso un Exit: la chiusura e ben sotto la media"


# --- 10. Prezzo vecchio usato per un'uscita a mercato -----------------------------------

@pytest.mark.xfail(strict=True, reason="Con i dati fermi, un'uscita a mercato (stop d'emergenza, uscita a "
                   "tempo) si esegue subito all'ultimo bid noto, anche se vecchio di un'ora.")
def test_10_market_exit_fills_on_hour_old_book(cfg, tmp_path):
    e = make(cfg, tmp_path / "e.sqlite3")

    async def go():
        await e.handle(book("BTC/USDT", "100", t=T0))
        await e._enter(Intent(A, "BTC/USDT", D(100), D(92), OrderType.LIMIT, reason="t"), Stub())
        await e.handle(trade("BTC/USDT", "99.9", t=T0))
        await e.handle(MarketStatus("BTC/USDT", False, "nessun dato", T0 + timedelta(minutes=2)))
        e._now = T0 + timedelta(hours=1)
        await e.close_all("prova")

    run(go())
    fills = [ev.payload for ev in e.store.iter("fill") if ev.payload["side"] == "sell"]
    assert not fills, f"venduto a {fills[0]['price']} con un prezzo vecchio di un'ora"


# --- 11. Capitale iniziale cambiato in configurazione dopo i primi trade -----------------

@pytest.mark.xfail(strict=True, reason="Il capitale iniziale non e scritto nel registro: cambiandolo nella "
                   "configurazione dopo i primi trade, la ripresa ricalcola cassa e risultati senza avvisare.")
def test_11_changed_initial_equity_is_not_detected(cfg, tmp_path):
    path = tmp_path / "e.sqlite3"
    e1 = make(cfg, path)

    async def trade_once():
        await e1.handle(book("BTC/USDT", "100"))
        await e1._enter(Intent(A, "BTC/USDT", D(100), D(92), OrderType.LIMIT, reason="t"), Stub())
        await e1.handle(trade("BTC/USDT", "99.9"))

    run(trade_once())
    e1.store.close()
    e2 = make(replace(cfg, initial_equity=D(20000)), path)
    with pytest.raises(RecoveryError):
        restore(e2)


# --- 12. Look-ahead del funding regolato: storico e dal vivo divergono -------------------

def _squeeze_ready(order: str) -> bool:
    """B sulla chiusura 4h delle 08:00, con il regolamento delle 08:00 noto prima o dopo la candela."""
    s = FundingSqueeze(("BTC/USDT",))
    close = datetime(2026, 12, 7, 8, tzinfo=UTC)
    # Regolamenti: 16 ore prima neutro, 8 ore prima negativo; quello delle 08:00 sara negativo.
    events = [FundingInfo("BTC/USDT", D(0), None, close - timedelta(hours=16), D(0),
                          close - timedelta(hours=16)),
              FundingInfo("BTC/USDT", D("-0.0002"), None, close - timedelta(hours=8), D("-0.0002"),
                          close - timedelta(hours=8))]
    for h in range(26, 0, -1):  # open interest +10% nelle ultime 24 ore
        events.append(FundingInfo("BTC/USDT", D("-0.0002"), D(100) if h >= 24 else D(110),
                                  close - timedelta(hours=h)))
    s.warmup_market(events)
    s.warmup([Candle("BTC/USDT", "4h", close - timedelta(hours=4 * (i + 2)), D(100), D(101), D(99),
                     D(100), D(1), True) for i in range(3)])
    settlement = FundingInfo("BTC/USDT", D("-0.0002"), D(110), close, D("-0.0002"), close)
    candle = Candle("BTC/USDT", "4h", close - timedelta(hours=4), D(100), D(102), D(99), D(101), D(1), True)
    if order == "storico":  # come in catchup.py: funding (chiave 0) prima del minuto (chiave 1)
        s.on_market(settlement, lambda _: None)
        return bool(s.on_candle(candle, lambda _: None))
    out = s.on_candle(candle, lambda _: None)  # dal vivo: il regolamento arriva col polling, minuti dopo
    s.on_market(replace(settlement, ts=close + timedelta(minutes=5)), lambda _: None)
    return bool(out)


def test_12_settled_funding_order_changes_the_signal():
    """Documenta: se il regolamento delle 08:00 arriva prima della candela delle 08:00 la strategia B
    entra, dal vivo no. Il backtest deve rendere disponibile ogni regolamento DOPO la chiusura della
    candela che coincide con il suo orario (00, 08, 16 UTC), come succede dal vivo."""
    assert _squeeze_ready("storico") is True
    assert _squeeze_ready("vivo") is False


# --- 13. Doppia istanza e scritture concorrenti nel registro -----------------------------

def test_13_second_instance_is_refused_and_chain_survives_two_writers(tmp_path):
    lock = InstanceLock(tmp_path / "agente.lock").acquire()
    with pytest.raises(AlreadyRunning):
        InstanceLock(tmp_path / "agente.lock").acquire()
    lock.release()
    InstanceLock(tmp_path / "agente.lock").acquire().release()

    path = tmp_path / "e.sqlite3"
    a, b = EventStore(path), EventStore(path)
    for i in range(50):
        (a if i % 2 else b).append("x", {"i": i})
    assert a.verify() == (True, None)


# --- 14. Dati 1m duplicati, corretti, fuori ordine e buchi -------------------------------

def test_14_duplicate_late_and_missing_minutes():
    agg = CandleAggregator(("1h",))
    out = []
    for i in range(60):
        m = minute(T0 + timedelta(minutes=i), "100", "101", "99", "100")
        out += agg.add(m)
        out += agg.add(m)                                                    # duplicato
        if i == 30:
            out += agg.add(minute(T0 + timedelta(minutes=29), "1", "999", "1", "1"))  # tardivo, assurdo
    (h,) = out
    assert (h.high, h.low, h.complete) == (D(101), D(99), True)

    agg = CandleAggregator(("1h",))
    out = [c for i in range(120) if i != 75 for c in agg.add(minute(T0 + timedelta(minutes=i), "100",
                                                                      "100", "100", "100"))]
    assert [c.complete for c in out] == [True, False]


# --- 15. Contabilita: P&L riconciliato a mano su un giro con target parziale e pareggio ---

def test_15_pnl_reconciles_by_hand_with_partial_target(cfg, tmp_path):
    e = make(cfg, tmp_path / "e.sqlite3")

    async def go():
        await e.handle(book("BTC/USDT", "100"))
        await e._enter(Intent(A, "BTC/USDT", D(100), D(95), OrderType.LIMIT, target_price=D(110),
                              target_fraction=D("0.5"), breakeven_after_target=True, reason="t"), Stub())
        await e.handle(trade("BTC/USDT", "99.9"))
        await e.handle(trade("BTC/USDT", "110.1", t=T0 + timedelta(minutes=10)))
        await e.handle(book("BTC/USDT", "100.1", "100.2", t=T0 + timedelta(minutes=20)))

    run(go())
    assert not e.portfolio.positions
    fills = [ev.payload for ev in e.store.iter("fill")]
    buy = sum(D(f["quantity"]) * D(f["price"]) + D(f["fee"]) for f in fills if f["side"] == "buy")
    sell = sum(D(f["quantity"]) * D(f["price"]) - D(f["fee"]) for f in fills if f["side"] == "sell")
    (closed,) = [ev.payload for ev in e.store.iter("position_closed")]
    assert D(closed["pnl"]) == sell - buy
    assert e.portfolio.cash == cfg.initial_equity + sell - buy
    # Dopo il target lo stop della meta restante va al pareggio che copre le fee.
    stops = [ev.payload for ev in e.store.iter("order_submitted") if ev.payload["purpose"] == "stop"]
    assert D(stops[-1]["price"]) == D(100) * D("1.001") / D("0.999")
