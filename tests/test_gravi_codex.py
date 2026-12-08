"""Rilievi Codex gravi (G1, G3) e medi gia corretti (M6, M8, M9)."""
import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from agent.data.source import BookTop, Candle, Trade
from agent.engine import Engine
from agent.events import EventStore
from agent.models import AlertLevel, Intent, OrderType
from agent.recovery import restore
from agent.risk import RiskManager

T0 = datetime(2026, 12, 7, tzinfo=UTC)
SYM = "BTC/USDT"
KEY = ("trend_basket", SYM)


class Targeted:
    name = "trend_basket"
    version = "test"
    interval = "1h"
    symbols = (SYM,)

    def __init__(self, breakeven=True):
        self.n = 0
        self.breakeven = breakeven

    def warmup(self, candles):
        pass

    def on_candle(self, c, has_position):
        self.n += 1
        if self.n == 1:
            return [Intent(self.name, SYM, D("10000"), D("9800"), OrderType.LIMIT, target_price=D("10400"),
                           target_fraction=D("0.5"), breakeven_after_target=self.breakeven, reason="prova")]
        return []


async def notify(t):
    pass


def engine(cfg, path, now, strategy=None):
    return Engine(cfg, EventStore(path), [SYM], strategies=[strategy or Targeted()], notify=notify,
                  clock=lambda: now[0])


async def hour(e, h, close="10000"):
    for m in range(60):
        await e.handle(Candle(SYM, "1m", T0 + timedelta(minutes=h * 60 + m), D(close), D(close), D(close),
                              D(close), D(1), True))


def run(coro):
    return asyncio.run(coro)


async def placed(e, now):
    """Ingresso limit a 10000 piazzato (non ancora eseguito)."""
    await e.handle(BookTop(SYM, D("9999"), D("10"), D("10001"), D("10"), T0))
    await hour(e, 0)
    now[0] = T0 + timedelta(hours=1)


class Live:
    """Sorgente finta: storico piatto a 10000 per il ripasso, poi i libri dati dal test."""

    def __init__(self, books):
        self.books = books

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


# --- G1: stop d'emergenza non concluso e target parziale ------------------------------


def test_unfinished_emergency_stop_is_completed_after_a_restart(cfg, tmp_path):
    now = [T0]
    path = tmp_path / "e.sqlite3"
    e = engine(cfg, path, now)

    async def go():
        await placed(e, now)
        await e.handle(Trade(SYM, D("9990"), D("50"), False, now[0]))
    run(go())
    assert KEY in e.portfolio.positions
    e.record("stop", {"by": "telegram"})  # premuto, ma il PC si spegne prima della chiusura
    e.store.close()

    now[0] = T0 + timedelta(hours=1, minutes=30)
    e2 = engine(cfg, path, now)
    restore(e2)
    assert e2.pending_stop and e2.state.paused and not e2.state.stopped
    run(e2.run(Live([BookTop(SYM, D("9995"), D("10"), D("9997"), D("10"), now[0])])))
    assert e2.portfolio.positions == {}
    assert e2.state.stopped and not e2.pending_stop
    assert [o for o in e2.broker.open_orders()] == []
    e2.store.close()

    e3 = engine(cfg, path, now)
    restore(e3)  # chiuso tutto: al riavvio successivo si riparte in pausa, senza altro da chiudere
    assert e3.state.paused and not e3.pending_stop and e3.portfolio.positions == {}


def test_partial_target_before_a_restart_is_not_a_full_target(cfg, tmp_path):
    now = [T0]
    path = tmp_path / "e.sqlite3"
    e = engine(cfg, path, now)

    async def go():
        await placed(e, now)
        await e.handle(Trade(SYM, D("9990"), D("50"), False, now[0]))
        now[0] = T0 + timedelta(hours=2)
        await e.handle(BookTop(SYM, D("10399"), D("10"), D("10401"), D("10"), now[0]))
        await e.handle(Trade(SYM, D("10401"), D("0.01"), False, now[0]))  # solo un pezzetto al target
    run(go())
    total = e.target_total(*KEY)
    assert e.plans[KEY].target_filled == D("0.01") < total and not e.plans[KEY].target_hit
    e.store.close()

    e2 = engine(cfg, path, now)
    restore(e2)
    plan = e2.plans[KEY]
    assert plan.target_filled == D("0.01") and not plan.target_hit
    target = next(o for o in e2.broker.open_orders() if o.purpose == "target")
    assert target.quantity == total - D("0.01")  # rimette solo il resto, non meta di quanto resta
    stop = next(o for o in e2.broker.open_orders() if o.purpose == "stop")
    assert stop.price == D("9800")  # niente pareggio: il target non e ancora completo


# --- G3: limiti di perdita fino a fine periodo; la pausa cancella gli ingressi ---------


def test_daily_loss_lock_stays_on_until_midnight(cfg, state):
    from agent.portfolio import Portfolio

    pf = Portfolio(cfg)
    pf.roll(T0 + timedelta(hours=1))
    pf.cash -= D("350")  # -3,5%: oltre il limite giornaliero
    pf.roll(T0 + timedelta(hours=2))
    assert pf.day_locked
    pf.cash += D("350")  # il patrimonio risale
    pf.roll(T0 + timedelta(hours=3))
    assert pf.day_locked and pf.state(False, AlertLevel.GREEN).day_locked
    pf.roll(T0 + timedelta(days=1, minutes=1))
    assert not pf.day_locked


def test_risk_rejects_while_the_lock_is_on(cfg, state, rules):
    from dataclasses import replace

    intent = Intent("trend_basket", SYM, D("10000"), D("9800"), OrderType.LIMIT, reason="prova")
    rm = RiskManager(cfg)
    assert rm.evaluate(intent, state, rules).approved
    d = rm.evaluate(intent, replace(state, day_locked=True), rules)
    assert not d.approved and "giornaliera" in " ".join(d.reasons)
    d = rm.evaluate(intent, replace(state, week_locked=True), rules)
    assert not d.approved and "settimanale" in " ".join(d.reasons)


def test_loss_limit_is_recorded_cancels_entries_and_survives_a_restart(cfg, tmp_path):
    now = [T0]
    path = tmp_path / "e.sqlite3"
    e = engine(cfg, path, now)
    run(placed(e, now))
    assert any(o.purpose == "entry" for o in e.broker.open_orders())
    e.portfolio.cash -= D("400")
    e._roll(now[0])
    assert e.portfolio.day_locked
    assert not any(o.purpose == "entry" for o in e.broker.open_orders())
    assert [ev.payload["period"] for ev in e.store.iter("loss_limit")] == ["day"]
    e.store.close()

    now[0] = T0 + timedelta(hours=3)
    e2 = engine(cfg, path, now)
    restore(e2)
    assert e2.portfolio.day_locked
    e2.store.close()
    now[0] = T0 + timedelta(days=1, hours=1)
    e3 = engine(cfg, path, now)
    restore(e3)
    assert not e3.portfolio.day_locked  # il giorno dopo si ricomincia


def test_pause_cancels_pending_entries_but_keeps_stops(cfg, tmp_path):
    now = [T0]
    e = engine(cfg, tmp_path / "e.sqlite3", now)
    run(placed(e, now))
    assert [o.purpose for o in e.broker.open_orders()] == ["entry"]
    e.pause("telegram")
    assert e.broker.open_orders() == []


def test_strategy_pause_cancels_only_its_entries(cfg, tmp_path):
    from agent.risk import PAUSE_STRATEGY

    now = [T0]
    e = engine(cfg, tmp_path / "e.sqlite3", now)
    run(placed(e, now))
    run(e._apply_actions(frozenset({PAUSE_STRATEGY}), "flow_divergence"))
    assert [o.purpose for o in e.broker.open_orders()] == ["entry"]
    run(e._apply_actions(frozenset({PAUSE_STRATEGY}), "trend_basket"))
    assert e.broker.open_orders() == []


# --- M6: target calcolato su tutto l'ingresso ----------------------------------------


def test_target_follows_the_whole_entry_and_a_full_target_cancels_the_rest(cfg, tmp_path):
    now = [T0]
    e = engine(cfg, tmp_path / "e.sqlite3", now, Targeted(breakeven=False))

    async def go():
        await placed(e, now)
        full = next(o for o in e.broker.open_orders() if o.purpose == "entry").quantity
        quarter = (full / 4).quantize(D("0.00001"))
        await e.handle(Trade(SYM, D("9990"), quarter, False, now[0]))      # un quarto entra
        first_target = next(o for o in e.broker.open_orders() if o.purpose == "target").quantity
        now[0] = T0 + timedelta(hours=1, minutes=1)
        await e.handle(Trade(SYM, D("9990"), quarter, False, now[0]))      # un altro quarto
        second_target = next(o for o in e.broker.open_orders() if o.purpose == "target").quantity
        now[0] = T0 + timedelta(hours=1, minutes=2)
        await e.handle(Trade(SYM, D("10401"), D("50"), False, now[0]))     # target eseguito
        now[0] = T0 + timedelta(hours=1, minutes=3)
        await e.handle(Trade(SYM, D("9990"), D("50"), False, now[0]))      # il resto non entra piu
        return quarter, first_target, second_target
    quarter, first_target, second_target = run(go())
    assert second_target > first_target                       # il target segue l'ingresso
    pos = e.portfolio.positions[KEY]
    plan = e.plans[KEY]
    assert pos.max_quantity == 2 * quarter
    assert plan.target_hit and plan.target_filled == e.target_total(*KEY) == second_target
    assert not any(o.purpose in ("entry", "target") for o in e.broker.open_orders())


# --- M8: il massimo visto dentro l'ora sopravvive al riavvio --------------------------


def test_peak_inside_the_hour_survives_a_restart(cfg, tmp_path):
    path = tmp_path / "e.sqlite3"
    store = EventStore(path)
    strategies = {"trend_basket": "4000", "funding_squeeze": "3000", "flow_divergence": "3000"}
    store.append("equity", {"equity": "10000", "cash": "10000", "strategies": strategies,
                            "peak_equity": "10500", "strategy_peaks": {"trend_basket": "4500"}}, ts=T0)
    store.close()
    e = engine(cfg, path, [T0 + timedelta(minutes=30)])
    restore(e)
    assert e.portfolio.peak_equity == D("10500")
    assert e.portfolio.strategy_peaks["trend_basket"] == D("4500")


# --- M9: nel ripasso un ingresso in attesa non si esegue --------------------------------


def test_catch_up_does_not_fill_a_pending_entry(cfg, tmp_path):
    from agent.catchup import catch_up

    now = [T0]
    e = engine(cfg, tmp_path / "e.sqlite3", now)
    run(placed(e, now))
    assert [o.purpose for o in e.broker.open_orders()] == ["entry"]

    class Dip(Live):
        async def candles_between(self, pair, interval, start, end):
            out = await super().candles_between(pair, interval, start, end)
            return [Candle(pair, "1m", c.open_time, D("10000"), D("10000"), D("9950"), D("9990"), D(1), True)
                    for c in out]

    run(catch_up(e, Dip([]), now[0], now[0] + timedelta(minutes=30)))
    assert e.portfolio.positions == {}
    assert [o.purpose for o in e.broker.open_orders()] == ["entry"]  # resta in attesa, dal vivo
