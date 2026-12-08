"""Motore: collega dati, strategie, Risk Manager, broker, portafoglio e registro eventi.

Ordine di ogni passaggio: evento di mercato -> broker (fill) -> portafoglio -> strategie
(sulle candele chiuse) -> Risk Manager -> ordini. Ogni fatto finisce nel registro prima di
produrre effetti, e lo stesso codice gira sullo storico e dal vivo.
"""

from __future__ import annotations

import itertools
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from .broker.base import Broker, Fill, OrderClosed, OrderRequest
from .config import Config
from .data.candles import CandleAggregator
from .data.source import BookTop, Candle, DataSource, FundingInfo, MarketEvent, MarketStatus, Trade
from .events import EventStore
from .metrics import TwinTracker
from .strategies.base import WARMUP_CANDLES
from .models import AlertLevel, Exit, Intent, OpenPosition, OrderType, PortfolioState, SymbolRules, Target
from .portfolio import ClosedTrade, Portfolio
from .risk import PAUSE_PORTFOLIO, PAUSE_STRATEGY, RiskManager
from .strategies.base import Strategy
from . import weights as W

log = logging.getLogger(__name__)

Notifier = Callable[[str], Awaitable[None]]
REPRICE_EVERY = timedelta(minutes=5)
CATCH_UP_RETRY = timedelta(minutes=15)
TAIL_RETRY = timedelta(minutes=2)  # ultimi minuti del periodo a PC spento non ancora pubblicati
DEFAULT_RULES = SymbolRules(lot_step=Decimal("0.00001"), min_notional=Decimal("5"))
DECISION_AT = timedelta(minutes=5)  # strategie a pesi: una decisione al giorno, alle 00:05 UTC
DECISION_LATE = timedelta(minutes=15)  # oltre: decisione "in ritardo" (PC spento a mezzanotte)
WEIGHT_ENTRY_TTL = timedelta(minutes=60)  # il limit d'acquisto scade dopo un'ora; si riprova il giorno dopo



async def _no_notify(_: str) -> None:
    return None


def _q(d: Decimal, places: int = 2) -> str:
    return str(d.quantize(Decimal(1).scaleb(-places)))


@dataclass
class MarketView:
    bid: Decimal | None = None
    ask: Decimal | None = None
    last_update: datetime | None = None
    funding_rate: Decimal | None = None
    healthy: bool = False


@dataclass
class EngineState:
    started_at: datetime
    paused: bool = False
    stopped: bool = False
    alert: AlertLevel = AlertLevel.GREEN
    connected: bool = False
    markets: dict[str, MarketView] = field(default_factory=dict)


@dataclass
class _OrderMeta:
    strategy: str
    symbol: str
    purpose: str  # entry | stop | exit
    stop_price: Decimal | None = None
    reason: str = ""
    placed_at: datetime | None = None
    expires_at: datetime | None = None
    target_price: Decimal | None = None
    target_fraction: Decimal = Decimal("1")
    breakeven_after_target: bool = False
    chase: bool = True  # se False il limit d'ingresso resta al suo prezzo (niente inseguimento del bid)
    entry_price: Decimal | None = None  # prezzo dell'ingresso, per contarlo nel rischio finche e in attesa
    weight: bool = False  # acquisto di una strategia a pesi (dimensione dal peso, non dal rischio)


@dataclass
class _PositionPlan:
    """Cosa fare dopo l'ingresso: target eventuale e regola del pareggio."""

    target_price: Decimal | None
    target_fraction: Decimal
    breakeven_after_target: bool
    target_hit: bool = False
    target_filled: Decimal = Decimal(0)  # quantita gia venduta al target


_INTERVAL = {"1m": timedelta(minutes=1), "1h": timedelta(hours=1), "4h": timedelta(hours=4),
             "1d": timedelta(days=1)}


def _pct(d: Decimal) -> str:
    return f"{d * 100:.1f}".replace(".", ",") + "%"


def is_weight_strategy(strat) -> bool:
    """Strategia a pesi: oltre a ricevere le candele, risponde a targets(giorno, pesi attuali)."""
    return callable(getattr(strat, "targets", None))


_SPAN = {"1m": timedelta(minutes=1), "1h": timedelta(hours=1), "4h": timedelta(hours=4),
         "1d": timedelta(days=1)}


class Engine:
    def __init__(
        self,
        config: Config,
        store: EventStore,
        pairs: list[str],
        strategies: list[Strategy] | None = None,
        broker: Broker | None = None,
        notify: Notifier = _no_notify,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        rules: dict[str, SymbolRules] | None = None,
    ):
        from .broker.paper import PaperBroker

        self.cfg = config
        self.store = store
        self.notify = notify
        self.clock = clock
        self.strategies = strategies or []
        self.broker = broker or PaperBroker(config.costs.maker_fee, config.costs.taker_fee)
        self.risk = RiskManager(config)
        self.portfolio = Portfolio(config)
        self.twins = TwinTracker(config.costs.maker_fee, config.costs.taker_fee)
        self.rules = rules or {}
        self.aggregator = CandleAggregator(("1h", "4h", "1d"))
        self.mandate = config.mandate
        # Strategie a pesi: niente regola dello 0,75% per operazione, ne rischio aperto del 4%.
        self.weight_names = {s.name for s in self.strategies if is_weight_strategy(s)}
        self.risk.exempt = set(self.weight_names)
        self.decided: dict[str, date] = {}  # ultima decisione giornaliera per strategia (recovery.restore)
        self.state = EngineState(started_at=clock(), markets={p: MarketView() for p in sorted(set(pairs))})
        self.paused_by_data: set[str] = set()
        self.orders: dict[str, _OrderMeta] = {}
        self.plans: dict[tuple[str, str], _PositionPlan] = {}
        self._ids = itertools.count(1)
        self._trade_ids = itertools.count(1)
        self._last_hour: datetime | None = None
        self._now: datetime = clock()
        self._pending_fills: list[Fill] = []  # fill immediati di ordini appena inviati
        # Ripresa: ultimo istante registrato prima dello spegnimento (lo imposta recovery.restore)
        # e segnale che i fill in corso sono ricostruiti dalle candele perse, non visti dal vivo.
        self.resume_from: datetime | None = None
        self.reconstructing = False
        self.resume_windows: list[tuple[datetime, datetime]] = []  # periodi non ricostruiti (da, fino a)
        self._catch_up_retry: dict[datetime, tuple[datetime, datetime]] = {}  # da -> (fino a, prossimo tentativo)
        # da -> (impronta dei minuti mancanti, tentativi di fila con gli stessi, piccolo)
        self._catch_up_gaps: dict[datetime, tuple[str, int, bool]] = {}
        self._quiet_retry: set[datetime] = set()  # code di pochi minuti non ancora pubblicati
        self._rolled_at: datetime | None = None  # ultimo istante con cui si sono girati giorno e settimana
        self._live_marks: dict[str, Decimal] = {}  # ultimi prezzi visti dal vivo (book), non dal ripasso
        # posizioni che uno stop d'emergenza di prima del riavvio non aveva ancora chiuso (recovery.restore)
        self.pending_stop: set[tuple[str, str]] = set()
        self._peak_recorded: tuple[Decimal, dict] | None = None  # ultimi massimi scritti nel registro
        self._peak_recorded_at: datetime | None = None
        self.daily = None  # messaggio quotidiano "sono vivo" (daily.py): acceso solo dal vivo, in main.py
        self._record_capital()

    # --- utilita ---------------------------------------------------------------------

    def skip_trade_ids(self, n: int) -> None:
        """Dopo un riavvio i nuovi trade continuano la numerazione."""
        self._trade_ids = itertools.count(n + 1)

    def now(self) -> datetime:
        return self._now

    def _record_capital(self) -> None:
        """Il capitale iniziale entra nel registro una volta: la ripresa lo confronta con la configurazione."""
        if next(self.store.iter("capital"), None) is None:
            self.record("capital", {
                "initial_equity": self.cfg.initial_equity, "quote": self.cfg.quote,
                "budgets": {n: s.budget for n, s in self.cfg.strategies.items()},
            })

    def record(self, type_: str, payload: dict) -> int:
        return self.store.append(type_, payload, ts=self.clock())

    def _new_id(self, purpose: str) -> str:
        return f"{purpose}-{self._now.strftime('%Y%m%d%H%M%S')}-{next(self._ids)}"

    def has_position(self, strategy: str, symbol: str) -> bool:
        return (strategy, symbol) in self.portfolio.positions

    def _orders_for(self, strategy: str, symbol: str, purpose: str | None = None) -> list[str]:
        return [
            cid for cid, m in self.orders.items()
            if m.strategy == strategy and m.symbol == symbol and (purpose is None or m.purpose == purpose)
        ]

    # --- comandi (da Telegram) -------------------------------------------------------

    def pause(self, by: str) -> bool:
        if self.state.paused:
            return False
        self.state.paused = True
        self.record("pause", {"by": by})
        self._cancel_entries()  # in pausa niente ingressi, nemmeno quelli gia piazzati; stop e uscite restano
        return True

    def _cancel_entries(self, strategy: str | None = None, symbol: str | None = None) -> None:
        """Cancella i limit d'ingresso in attesa (di una strategia o di tutte, eventualmente di una
        sola moneta). Una parte gia eseguita resta una posizione, con il suo stop."""
        for cid, m in list(self.orders.items()):
            if (m.purpose == "entry" and (strategy is None or m.strategy == strategy)
                    and (symbol is None or m.symbol == symbol)):
                self._cancel(cid)

    def resume(self, by: str) -> bool:
        """Toglie la pausa dell'agente e quelle delle singole strategie.

        Chi riprende accetta la perdita fatta: il drawdown si misura di nuovo da qui. Senza
        azzerare i massimi la regola che ha messo in pausa scatterebbe subito di nuovo.
        """
        pf = self.portfolio
        if self.state.stopped or self.pending_stop or not (self.state.paused or pf.strategy_paused):
            return False
        self.state.paused = False
        pf.strategy_paused.clear()
        pf.peak_equity = pf.equity()
        for name in pf.strategy_peaks:
            pf.strategy_peaks[name] = pf.strategy_equity(name)
        self.record("resume", {"by": by, "peak_equity": str(pf.peak_equity),
                               "strategy_peaks": {k: str(v) for k, v in pf.strategy_peaks.items()}})
        return True

    async def stop(self, by: str, only: set[tuple[str, str]] | None = None) -> None:
        """Arresto d'emergenza: cancella gli ordini, chiude a mercato le posizioni (tutte, o `only`).

        Il registro tiene le posizioni aperte in quel momento: se il PC si spegne prima che siano
        chiuse, al riavvio si chiudono quelle, e non altre aperte dopo."""
        self.state.paused = True
        self.state.stopped = True
        keys = [k for k in self.portfolio.positions if only is None or k in only]
        self.record("stop", {"by": by, "positions": [f"{s}|{sym}" for s, sym in keys]})
        await self.close_all("stop d'emergenza", keys)

    async def close_all(self, reason: str, keys: list[tuple[str, str]] | None = None) -> None:
        for strategy, symbol in (list(self.portfolio.positions) if keys is None else keys):
            await self._exit(Exit(strategy, symbol, reason))
        for cid, m in list(self.orders.items()):
            if m.purpose == "entry":
                self._cancel(cid)
        await self._broker_events([])

    # --- storico iniziale --------------------------------------------------------------

    async def warmup(self, source) -> None:
        history = getattr(source, "history", None)
        if history is None:
            return
        for strat in self.strategies:
            for pair in getattr(strat, "symbols", ()):
                try:
                    candles = await history(pair, strat.interval, WARMUP_CANDLES)
                    strat.warmup(candles)
                    self.record("warmup", {"strategy": strat.name, "symbol": pair, "candles": len(candles)})
                except Exception as exc:
                    log.warning("storico %s %s non disponibile: %s", strat.name, pair, type(exc).__name__)
                    self.record("error", {"where": "warmup", "strategy": strat.name, "symbol": pair})
        funding_history = getattr(source, "funding_history", None)
        for strat in self.strategies:
            warm = getattr(strat, "warmup_market", None)
            if warm is None or funding_history is None:
                continue
            for pair in getattr(strat, "symbols", ()):
                try:
                    events = await funding_history(pair)
                    warm(events)
                    self.record("warmup", {"strategy": strat.name, "symbol": pair, "funding_events": len(events)})
                except Exception as exc:
                    log.warning("storico funding %s non disponibile: %s", pair, type(exc).__name__)
                    self.record("error", {"where": "warmup_funding", "strategy": strat.name, "symbol": pair})
        for pair in self.state.markets:
            try:
                for c in await history(pair, "1h", 1000):
                    self.twins.add(c)
            except Exception as exc:
                log.warning("storico orario %s non disponibile: %s", pair, type(exc).__name__)

    # --- eventi di mercato -----------------------------------------------------------

    async def handle(self, ev: MarketEvent) -> None:
        self._now = getattr(ev, "ts", None) or getattr(ev, "open_time", None) or self.clock()
        if isinstance(ev, BookTop):
            m = self.state.markets.get(ev.symbol)
            if m is not None:
                m.bid, m.ask, m.last_update = ev.bid, ev.ask, ev.ts
                m.healthy = True  # dati freschi appena arrivati; il watchdog segnala i silenzi
                self.portfolio.mark(ev.symbol, (ev.bid + ev.ask) / 2)
                self._live_marks[ev.symbol] = (ev.bid + ev.ask) / 2
            await self._broker_events(self.broker.on_market(ev))
            self._roll(ev.ts)
            await self._reprice(ev)
            if self.daily is not None:
                await self.daily.maybe_send(ev.ts)
        elif isinstance(ev, Trade):
            self._roll(ev.ts)  # giorno, settimana e limiti di perdita prima di ogni decisione
            await self._broker_events(self.broker.on_market(ev))
            self._roll(ev.ts)
            await self._to_market_strategies(ev)
        elif isinstance(ev, Candle):
            if ev.closed:  # una candela si conosce alla chiusura; quelle ancora aperte non girano il giorno
                self._roll(ev.open_time + _INTERVAL.get(ev.interval, timedelta(0)))
            for c in self.aggregator.add(ev):
                await self._on_closed_candle(c)
        elif isinstance(ev, FundingInfo):
            m = self.state.markets.get(ev.symbol)
            if m is not None:
                m.funding_rate = ev.funding_rate
            await self._to_market_strategies(ev)
        elif isinstance(ev, MarketStatus):
            await self._on_status(ev)
        await self._broker_events([])  # esegue i fill immediati degli ordini inviati qui
        if isinstance(ev, BookTop) and self.weight_names:
            await self.maybe_decide()
            await self._broker_events([])

    def _roll(self, now: datetime) -> None:
        # Il tempo non torna indietro: una candela si gira alla chiusura, un book arrivato dopo puo avere
        # un istante di poco precedente, e non deve riaprire il giorno prima (azzerandone i limiti).
        if self._rolled_at is not None and now < self._rolled_at:
            now = self._rolled_at
        self._rolled_at = now
        pf = self.portfolio
        before = (pf.day_locked, pf.week_locked)
        pf.roll(now)
        for period, was, is_ in (("day", before[0], pf.day_locked), ("week", before[1], pf.week_locked)):
            if is_ and not was:  # limite appena toccato: resta acceso fino a mezzanotte o lunedi
                iso = now.isocalendar()
                self.record("loss_limit", {"period": period, "equity": pf.equity(),
                                           "day": now.date().isoformat(), "week": f"{iso[0]}-W{iso[1]:02d}"})
                self._cancel_entries()
        hour = now.replace(minute=0, second=0, microsecond=0)
        if self._last_hour != hour:
            self._last_hour = hour
            self.record("equity", {
                "equity": self.portfolio.equity(), "cash": self.portfolio.cash,
                "strategies": {n: self.portfolio.strategy_equity(n) for n in self.cfg.strategies},
                "peak_equity": pf.peak_equity, "strategy_peaks": dict(pf.strategy_peaks),
            })
            self._peak_recorded, self._peak_recorded_at = (pf.peak_equity, dict(pf.strategy_peaks)), now
        self._record_peak(now)

    def _record_peak(self, now: datetime) -> None:
        """Massimi nuovi: nel registro al massimo una volta al minuto, cosi un riavvio non li perde."""
        pf = self.portfolio
        current = (pf.peak_equity, dict(pf.strategy_peaks))
        if self._peak_recorded == current:
            return
        if self._peak_recorded_at is not None and now - self._peak_recorded_at < timedelta(minutes=1):
            return
        self.record("peak", {"peak_equity": pf.peak_equity, "strategy_peaks": current[1]})
        self._peak_recorded, self._peak_recorded_at = current, now

    async def _on_closed_candle(self, c: Candle) -> None:
        self.record("candle", {
            "symbol": c.symbol, "interval": c.interval, "open_time": c.open_time, "open": c.open,
            "high": c.high, "low": c.low, "close": c.close, "volume": c.volume, "complete": c.complete,
        })
        self.twins.add(c)
        # Le decisioni sulla candela si prendono alla sua chiusura: ordini, istanti e scadenze partono da li
        # (l'evento che la chiude e la candela da 1 minuto, che porta l'istante della sua apertura).
        close = c.open_time + _SPAN.get(c.interval, timedelta(0))
        if self._now is None or close > self._now:
            self._now = close
        for strat in self.strategies:
            if strat.interval != c.interval:
                continue
            await self._signals(strat, strat.on_candle(c, self._lookup(strat.name)))

    def _lookup(self, strategy: str):
        return lambda symbol: self.portfolio.positions.get((strategy, symbol))

    async def _signals(self, strat: Strategy, signals: list) -> None:
        for sig in signals:
            if isinstance(sig, Intent):
                await self._enter(sig, strat)
            elif isinstance(sig, Exit):
                await self._exit(sig)

    async def _to_market_strategies(self, ev: MarketEvent) -> None:
        for strat in self.strategies:
            on_market = getattr(strat, "on_market", None)
            if on_market is not None:
                await self._signals(strat, on_market(ev, self._lookup(strat.name)))

    # --- ingressi -----------------------------------------------------------------

    async def _enter(self, intent: Intent, strat: Strategy) -> None:
        self.record("signal", {
            "strategy": intent.strategy, "version": strat.version, "symbol": intent.symbol,
            "entry": intent.entry_price, "stop": intent.stop_price, "reason": intent.reason,
        })
        if intent.symbol in self.paused_by_data:
            self.record("risk_decision", {"strategy": intent.strategy, "symbol": intent.symbol,
                                          "approved": False, "reasons": ["dati della coppia non freschi"]})
            return
        if self._orders_for(intent.strategy, intent.symbol, "entry"):
            return  # c'e gia un ingresso in attesa
        m = self.state.markets.get(intent.symbol)
        if intent.order_type is OrderType.LIMIT and m is not None and m.bid is not None:
            # Limit al bid corrente (mai sopra il prezzo della strategia): si entra aspettando.
            intent = replace(intent, entry_price=min(m.bid, intent.entry_price))
        state = self.risk_state()
        decision = self.risk.evaluate(intent, state, self.rules.get(intent.symbol, DEFAULT_RULES))
        self.record("risk_decision", {
            "strategy": intent.strategy, "symbol": intent.symbol, "approved": decision.approved,
            "quantity": decision.quantity, "notional": decision.notional, "risk": decision.risk_amount,
            "reasons": list(decision.reasons),
        })
        await self._apply_actions(decision.actions, intent.strategy)
        if not decision.approved:
            return
        params = getattr(strat, "p", None)
        ttl = getattr(params, "entry_ttl_minutes", 60)
        expires = intent.expires_at or self._now + timedelta(minutes=ttl)
        self._submit(OrderRequest(
            client_id=self._new_id("entry"), strategy=intent.strategy, symbol=intent.symbol, side="buy",
            quantity=decision.quantity, order_type=intent.order_type,
            price=intent.entry_price if intent.order_type is OrderType.LIMIT else None,
            expires_at=expires, purpose="entry",
        ), _OrderMeta(intent.strategy, intent.symbol, "entry", intent.stop_price, intent.reason,
                      self._now, expires, intent.target_price, intent.target_fraction,
                      intent.breakeven_after_target, getattr(params, "chase_bid", True), intent.entry_price))

    def risk_state(self) -> PortfolioState:
        """Stato per il Risk Manager: le posizioni aperte piu gli ingressi ancora in attesa.

        Un limit in attesa e una posizione potenziale: conta per il numero di posizioni, per il
        rischio aperto, per il capitale della strategia e per la cassa, cosi piu segnali sulla
        stessa candela non superano insieme i limiti che ciascuno rispetta da solo.
        """
        state = self.portfolio.state(self.state.paused, self.state.alert)
        working = {o.client_id: o for o in self.broker.open_orders()}
        remaining = getattr(self.broker, "remaining", None)
        fee = self.cfg.costs.maker_fee
        pending, cost = [], Decimal(0)
        for cid, meta in self.orders.items():
            req = working.get(cid)
            if meta.purpose != "entry" or req is None or meta.stop_price is None:
                continue
            price = req.price or meta.entry_price
            if price is None:
                continue
            qty = remaining(cid) if remaining is not None else req.quantity
            if qty <= 0:
                continue
            pending.append(OpenPosition(meta.strategy, meta.symbol, qty, price, meta.stop_price))
            cost += qty * price * (1 + fee)
        if not pending:
            return state
        return replace(state, positions=state.positions + tuple(pending), cash=state.cash - cost)

    async def _apply_actions(self, actions: frozenset[str], strategy: str) -> None:
        if PAUSE_PORTFOLIO in actions and self.pause("risk"):
            await self.notify("Drawdown del portafoglio oltre il limite: agente in pausa. "
                              "Le uscite restano attive; /riprendi per ripartire.")
        if PAUSE_STRATEGY in actions and strategy not in self.portfolio.strategy_paused:
            self.portfolio.strategy_paused.add(strategy)
            self.record("pause", {"by": "risk", "strategy": strategy})
            self._cancel_entries(strategy)
            await self.notify(f"{strategy}: drawdown oltre il limite del suo budget, strategia in pausa.")

    async def _reprice(self, book: BookTop) -> None:
        """Insegue il bid con i limit d'ingresso non eseguiti, al massimo ogni 5 minuti."""
        for cid, meta in list(self.orders.items()):
            if (meta.purpose != "entry" or meta.symbol != book.symbol or meta.placed_at is None
                    or not meta.chase):
                continue
            if self._now - meta.placed_at < REPRICE_EVERY:
                continue
            req = next((o for o in self.broker.open_orders() if o.client_id == cid), None)
            if meta.weight:
                self._reprice_weight(cid, meta, req, book)
                continue
            if (req is None or req.order_type is not OrderType.LIMIT or book.bid <= req.price
                    or (meta.strategy, meta.symbol) in self.portfolio.positions):
                meta.placed_at = self._now  # gia in parte eseguito: il resto resta al suo prezzo
                continue
            closed = self._cancel(cid)
            remaining = req.quantity - (closed.filled if closed else Decimal(0))
            if remaining <= 0 or meta.stop_price is None:
                continue
            # Prezzo piu alto, stesso stop: la quantita si ricalcola, il rischio resta nei limiti.
            intent = Intent(meta.strategy, meta.symbol, book.bid, meta.stop_price, OrderType.LIMIT,
                            target_price=meta.target_price, reason=meta.reason,
                            target_fraction=meta.target_fraction,
                            breakeven_after_target=meta.breakeven_after_target, expires_at=meta.expires_at)
            decision = self.risk.evaluate(intent, self.risk_state(),
                                          self.rules.get(meta.symbol, DEFAULT_RULES))
            if not decision.approved:
                self.record("risk_decision", {"strategy": meta.strategy, "symbol": meta.symbol,
                                              "approved": False, "reprice": True,
                                              "reasons": list(decision.reasons)})
                self.record("entry_not_filled", {"strategy": meta.strategy, "symbol": meta.symbol})
                continue
            self._submit(OrderRequest(
                client_id=self._new_id("entry"), strategy=req.strategy, symbol=req.symbol, side="buy",
                quantity=min(remaining, decision.quantity), order_type=OrderType.LIMIT, price=book.bid,
                expires_at=req.expires_at, purpose="entry",
            ), _OrderMeta(meta.strategy, meta.symbol, "entry", meta.stop_price, meta.reason,
                          self._now, meta.expires_at, meta.target_price, meta.target_fraction,
                          meta.breakeven_after_target, meta.chase, book.bid))

    def _reprice_weight(self, cid: str, meta: _OrderMeta, req: OrderRequest | None, book: BookTop) -> None:
        """Acquisto di una strategia a pesi: il resto non eseguito insegue il bid, nei limiti della cassa.

        La dimensione l'ha gia decisa il peso; qui si controlla solo che la cassa basti."""
        if req is None or req.order_type is not OrderType.LIMIT or book.bid <= req.price:
            meta.placed_at = self._now
            return
        closed = self._cancel(cid)
        remaining = req.quantity - (closed.filled if closed else Decimal(0))
        if remaining <= 0:
            return
        rules = self.rules.get(meta.symbol, DEFAULT_RULES)
        fee = self.cfg.costs.maker_fee
        cash = self.risk_state().cash
        qty = min(remaining, W._floor(max(cash, Decimal(0)) / (book.bid * (1 + fee)), rules.lot_step))
        if qty <= 0 or qty * book.bid < rules.min_notional:
            self.record("entry_not_filled", {"strategy": meta.strategy, "symbol": meta.symbol,
                                             "reason": "cassa o controvalore insufficiente al nuovo prezzo"})
            return
        self._submit(OrderRequest(
            client_id=self._new_id("entry"), strategy=req.strategy, symbol=req.symbol, side="buy",
            quantity=qty, order_type=OrderType.LIMIT, price=book.bid, expires_at=req.expires_at,
            purpose="entry",
        ), replace(meta, placed_at=self._now, entry_price=book.bid))

    # --- strategie a pesi ---------------------------------------------------------

    async def maybe_decide(self) -> None:
        """Una decisione al giorno per le strategie a pesi, dalle 00:05 UTC sulle candele chiuse.

        Se il PC era spento alle 00:05 si decide al primo prezzo del giorno (in ritardo). Le decisioni
        dei giorni passati a PC spento non si ricostruiscono: nel ripasso valgono solo gli stop."""
        if self.reconstructing or not self.weight_names:
            return
        now = self._now
        day = now.date()
        due = datetime(day.year, day.month, day.day, tzinfo=now.tzinfo or UTC) + DECISION_AT
        if now < due:
            return
        todo = [s for s in self.strategies
                if s.name in self.weight_names and s.name in self.cfg.strategies and self.decided.get(s.name) != day]
        if todo:
            await self._decide(todo, day, late=now - due > DECISION_LATE)

    def _buy_block(self) -> str | None:
        """Perche oggi non si puo comprare (aperture e aumenti), oppure None. Riduzioni e chiusure si fanno."""
        pf = self.portfolio
        if self.state.stopped or self.pending_stop:
            return "stop d'emergenza"
        if self.state.paused:
            return "agente in pausa"
        if pf.week_locked:
            return f"perdita settimanale oltre il {self.cfg.risk.weekly_loss:.0%}"
        if pf.day_locked:
            return f"perdita giornaliera oltre il {self.cfg.risk.daily_loss:.0%}"
        if self.state.alert is AlertLevel.RED:
            return "allerta rossa"
        return None

    def weight_of(self, strategy: str, symbol: str) -> Decimal:
        """Peso attuale di una moneta nel capitale di una strategia (0 se non c'e la posizione)."""
        pos = self.portfolio.positions.get((strategy, symbol))
        eq = self.portfolio.strategy_equity(strategy)
        if pos is None or eq <= 0:
            return Decimal(0)
        return self.portfolio.position_value(pos) / eq

    async def _decide(self, strats: list, day: date, late: bool) -> None:
        pf = self.portfolio
        names = {s.name for s in strats}
        for name in sorted(names):
            self._cancel_entries(name)  # una decisione nuova sostituisce gli acquisti non eseguiti
        equity = pf.equity()
        if equity <= pf.peak_equity * (1 - self.mandate.portfolio_drawdown) and self.pause("risk"):
            await self.notify(f"Drawdown del portafoglio oltre il {self.mandate.portfolio_drawdown:.0%}: "
                              "agente in pausa, niente acquisti. Riduzioni, chiusure e stop restano "
                              "attivi; /riprendi per ripartire.")
        block = self._buy_block()
        fixed: dict[str, Decimal] = {}
        for (strategy, symbol), pos in pf.positions.items():
            if strategy not in names and equity > 0:  # posizioni che questa decisione non tocca
                fixed[symbol] = fixed.get(symbol, Decimal(0)) + pf.position_value(pos) / equity
        holdings: list[W.Holding] = []
        wanted_all: dict[tuple[str, str], tuple[Decimal, str]] = {}
        for strat in strats:
            universe = self.cfg.strategies[strat.name].symbols
            current = {sym: self.weight_of(strat.name, sym) for sym in universe}
            for t in strat.targets(day, current) or ():
                if isinstance(t, Target) and t.strategy == strat.name and t.symbol in universe:
                    wanted_all[(strat.name, t.symbol)] = (t.weight, t.reason)
            held = {sym for (s, sym) in pf.positions if s == strat.name}
            for sym in sorted(set(universe) | held):
                m = self.state.markets.get(sym)
                pos = pf.positions.get((strat.name, sym))
                w = wanted_all.get((strat.name, sym))
                holdings.append(W.Holding(strat.name, sym, None if w is None else w[0],
                                          pos.quantity if pos else Decimal(0), pf.marks.get(sym),
                                          m.bid if m is not None else None))

        def blocked(key: tuple[str, str], opening: bool) -> str | None:
            if block is not None:
                return block
            if key[0] in pf.strategy_paused:
                return f"strategia {key[0]} in pausa"
            if key[1] in self.paused_by_data:
                return "dati della coppia non freschi"
            if self._orders_for(*key, "exit") or self._orders_for(*key, "reduce"):
                return "vendita ancora in corso"
            return None

        steps = W.plan(
            holdings, {n: pf.strategy_equity(n) for n in names}, equity, self.mandate,
            lambda sym: self.rules.get(sym, DEFAULT_RULES), self.risk_state().cash,
            self.cfg.costs.maker_fee, self.cfg.costs.taker_fee, fixed, blocked,
            {n: self.cfg.strategies[n].max_positions for n in names},
        )
        for strat in strats:
            self.decided[strat.name] = day
            own = [st for st in steps if st.strategy == strat.name]
            self.record("decision", {
                "strategy": strat.name, "version": strat.version, "day": day.isoformat(), "late": late,
                "equity": pf.strategy_equity(strat.name),
                "symbols": {st.symbol: {**st.as_record(), "reason": wanted_all.get((strat.name, st.symbol),
                                                                                    (None, ""))[1]}
                            for st in own},
            })
        for st in steps:
            if st.action == W.CLOSE:
                await self._exit(Exit(st.strategy, st.symbol, f"decisione giornaliera: {st.why}"))
            elif st.action == W.REDUCE:
                self._reduce(st.strategy, st.symbol, st.quantity, st.why)
        await self._broker_events([])  # le vendite prima degli acquisti
        for st in steps:
            if st.action in (W.OPEN, W.INCREASE):
                self._buy_weight(st)
        acted = [st for st in steps if st.action != W.NONE]
        if acted:
            lines = [f"Decisione giornaliera{' (in ritardo: PC spento alle 00:05 UTC)' if late else ''}:"]
            for st in acted:
                how = "limit al bid" if st.side == "buy" else "a mercato"
                lines.append(f"{st.strategy} {st.symbol}: {_pct(st.current)} -> {_pct(st.target)} "
                             f"({st.action}, {how})")
            await self.notify("\n".join(lines))

    def _reduce(self, strategy: str, symbol: str, quantity: Decimal, why: str) -> None:
        """Vende a mercato una parte; lo stop resta sul resto, cosi insieme non superano la posizione."""
        pos = self.portfolio.positions.get((strategy, symbol))
        if pos is None or self._orders_for(strategy, symbol, "exit") or self._orders_for(strategy, symbol, "reduce"):
            return
        qty = min(quantity, pos.quantity)
        self._place_stop(strategy, symbol, quantity=pos.quantity - qty)
        self._submit(OrderRequest(
            client_id=self._new_id("reduce"), strategy=strategy, symbol=symbol, side="sell",
            quantity=qty, order_type=OrderType.MARKET, purpose="reduce",
        ), _OrderMeta(strategy, symbol, "reduce", reason=f"decisione giornaliera: {why}"))

    def _buy_weight(self, st: W.Step) -> None:
        """Acquisto di un peso: limit al bid, inseguito ogni 5 minuti, scade dopo un'ora."""
        pos = self.portfolio.positions.get((st.strategy, st.symbol))
        stop = pos.stop_price if pos is not None else st.price * (1 - self.mandate.emergency_stop)
        expires = self._now + WEIGHT_ENTRY_TTL
        self._submit(OrderRequest(
            client_id=self._new_id("entry"), strategy=st.strategy, symbol=st.symbol, side="buy",
            quantity=st.quantity, order_type=OrderType.LIMIT, price=st.price, expires_at=expires,
            purpose="entry",
        ), _OrderMeta(st.strategy, st.symbol, "entry", stop, f"decisione giornaliera: {st.why}",
                      self._now, expires, entry_price=st.price, weight=True))

    # --- uscite -------------------------------------------------------------------

    async def _exit(self, ex: Exit) -> None:
        pos = self.portfolio.positions.get((ex.strategy, ex.symbol))
        if pos is None or self._orders_for(ex.strategy, ex.symbol, "exit"):
            return
        self.record("exit_signal", {"strategy": ex.strategy, "symbol": ex.symbol, "reason": ex.reason})
        for purpose in ("stop", "target", "reduce"):
            for cid in self._orders_for(ex.strategy, ex.symbol, purpose):
                self._cancel(cid)
        self._submit(OrderRequest(
            client_id=self._new_id("exit"), strategy=ex.strategy, symbol=ex.symbol, side="sell",
            quantity=pos.quantity, order_type=OrderType.MARKET, purpose="exit",
        ), _OrderMeta(ex.strategy, ex.symbol, "exit", reason=ex.reason))

    def _place_stop(self, strategy: str, symbol: str, quantity: Decimal | None = None) -> None:
        """Stop di vendita su tutta la posizione, o su `quantity` se una parte e gia in vendita."""
        pos = self.portfolio.positions.get((strategy, symbol))
        for cid in self._orders_for(strategy, symbol, "stop"):
            self._cancel(cid)
        if pos is None or pos.quantity <= 0:
            return
        qty = pos.quantity if quantity is None else min(quantity, pos.quantity)
        if qty <= 0:
            return
        self._submit(OrderRequest(
            client_id=self._new_id("stop"), strategy=strategy, symbol=symbol, side="sell",
            quantity=qty, order_type=OrderType.STOP, price=pos.stop_price, purpose="stop",
        ), _OrderMeta(strategy, symbol, "stop", pos.stop_price, "stop iniziale"))

    def target_total(self, strategy: str, symbol: str) -> Decimal:
        """Quantita da vendere al target in tutto: la frazione prevista di quanto e entrato finora.

        Si calcola su tutto l'ingresso, non sulla quantita del momento: se l'ingresso si completa dopo
        una vendita parziale al target, il target resta la meta prevista e non di piu (ne di meno).
        """
        plan = self.plans[(strategy, symbol)]
        pos = self.portfolio.positions[(strategy, symbol)]
        rules = self.rules.get(symbol, DEFAULT_RULES)
        entered = pos.max_quantity or pos.quantity
        qty = (entered * plan.target_fraction / rules.lot_step).to_integral_value(rounding="ROUND_DOWN")
        qty *= rules.lot_step
        if qty <= 0 or plan.target_price is None or qty * plan.target_price < rules.min_notional:
            qty = entered  # troppo piccola da dividere: tutto al target
        return qty

    def complete_target(self, strategy: str, symbol: str) -> bool:
        """Unico punto in cui un target diventa completo (dal vivo e nella ripresa dal registro).

        Vero se lo e appena diventato: niente piu target, il resto dell'ingresso in attesa si cancella
        (il prezzo e gia arrivato al target, cosi la quota venduta resta quella prevista) e, se previsto,
        lo stop della parte restante va al pareggio vero, il prezzo che copre le fee pagate."""
        key = (strategy, symbol)
        plan, pos = self.plans.get(key), self.portfolio.positions.get(key)
        if plan is None or pos is None or plan.target_hit or plan.target_price is None:
            return False
        if plan.target_filled < self.target_total(strategy, symbol):
            return False
        plan.target_hit = True
        self._cancel_entries(strategy, symbol)
        for cid in self._orders_for(strategy, symbol, "target"):  # un resto di target ancora in attesa
            self._cancel(cid)
        if plan.breakeven_after_target:
            fee = self.cfg.costs.taker_fee
            pos.stop_price = max(pos.stop_price, pos.entry_price * (1 + fee) / (1 - fee))
        return True

    def _place_target(self, strategy: str, symbol: str) -> None:
        plan = self.plans.get((strategy, symbol))
        pos = self.portfolio.positions.get((strategy, symbol))
        if plan is None or plan.target_price is None or plan.target_hit or pos is None:
            return
        for cid in self._orders_for(strategy, symbol, "target"):
            self._cancel(cid)
        qty = min(self.target_total(strategy, symbol) - plan.target_filled, pos.quantity)
        if qty <= 0:
            return
        self._submit(OrderRequest(
            client_id=self._new_id("target"), strategy=strategy, symbol=symbol, side="sell",
            quantity=qty, order_type=OrderType.LIMIT, price=plan.target_price, purpose="target",
        ), _OrderMeta(strategy, symbol, "target", reason="target"))

    # --- ordini e fill ------------------------------------------------------------

    def _submit(self, req: OrderRequest, meta: _OrderMeta) -> None:
        self.orders[req.client_id] = meta
        self.record("order_submitted", {
            "client_id": req.client_id, "strategy": req.strategy, "symbol": req.symbol, "side": req.side,
            "type": req.order_type.value, "quantity": req.quantity, "price": req.price,
            "expires_at": req.expires_at, "purpose": req.purpose,
            # Il piano della posizione, per poterla ricostruire dopo un riavvio.
            "stop": meta.stop_price, "target": meta.target_price,
            "target_fraction": meta.target_fraction, "breakeven": meta.breakeven_after_target,
            "reason": meta.reason,
        })
        self._pending_fills += self.broker.submit(req, self._now)

    def _cancel(self, cid: str) -> OrderClosed | None:
        closed = self.broker.cancel(cid, self._now)
        self.orders.pop(cid, None)
        if closed is not None:
            self.record("order_closed", {"client_id": cid, "reason": closed.reason, "filled": closed.filled})
        return closed

    async def _broker_events(self, events: list) -> None:
        queue = list(events)
        while queue or self._pending_fills:
            if not queue:
                queue, self._pending_fills = self._pending_fills, []
            ev = queue.pop(0)
            if isinstance(ev, Fill):
                await self._on_fill(ev)
            elif isinstance(ev, OrderClosed):
                self.orders.pop(ev.client_id, None)
                self.record("order_closed", {"client_id": ev.client_id, "reason": ev.reason, "filled": ev.filled})
                if ev.purpose == "entry" and ev.filled == 0:
                    self.record("entry_not_filled", {"strategy": ev.strategy, "symbol": ev.symbol})

    async def _on_fill(self, f: Fill) -> None:
        meta = self.orders.get(f.client_id)
        if meta is None:
            meta = _OrderMeta(f.strategy, f.symbol, f.purpose)
        if f.client_id not in {o.client_id for o in self.broker.open_orders()}:
            self.orders.pop(f.client_id, None)
        self.record("fill", {
            "client_id": f.client_id, "strategy": f.strategy, "symbol": f.symbol, "side": f.side,
            "quantity": f.quantity, "price": f.price, "fee": f.fee, "liquidity": f.liquidity,
            "purpose": f.purpose, "at": f.ts, **({"reconstructed": True} if self.reconstructing else {}),
        })
        if f.side == "buy":
            is_new = not self.has_position(f.strategy, f.symbol)
            self.portfolio.apply(f, stop_price=meta.stop_price)
            if f.strategy in self.weight_names:
                # Stop d'emergenza 25% sotto il costo medio (fee comprese), ricalcolato a ogni acquisto.
                pos = self.portfolio.positions[(f.strategy, f.symbol)]
                pos.stop_price = pos.cost / pos.quantity * (1 - self.mandate.emergency_stop)
            if is_new:
                self.plans[(f.strategy, f.symbol)] = _PositionPlan(
                    meta.target_price, meta.target_fraction, meta.breakeven_after_target)
            self.complete_target(f.strategy, f.symbol)  # prima di stop e target, come nella ripresa
            self._place_stop(f.strategy, f.symbol)
            self._place_target(f.strategy, f.symbol)
            if is_new:
                q = self.cfg.quote
                await self.notify(
                    f"Ingresso {f.strategy} su {f.symbol}: {f.quantity} a {_q(f.price)} {q}, "
                    f"stop {_q(self.portfolio.positions[(f.strategy, f.symbol)].stop_price)}. {meta.reason}"
                )
            return
        reason = "stop" if f.purpose == "stop" else (meta.reason or f.purpose)
        if self.reconstructing:
            reason += " (ricostruito)"
        trade = self.portfolio.apply(f, exit_reason=reason)
        if trade is not None:
            await self._on_closed(trade)
            return
        # Posizione ancora aperta dopo una vendita parziale: riallinea stop e target.
        key = (f.strategy, f.symbol)
        plan = self.plans.get(key)
        if f.purpose == "target" and plan is not None:
            plan.target_filled += f.quantity
        if f.purpose == "target" and self.complete_target(*key):
            pos = self.portfolio.positions[key]
            await self.notify(f"Target raggiunto {f.strategy} su {f.symbol}: venduta una parte a "
                              f"{_q(f.price)}, stop della restante a {_q(pos.stop_price)}")
        if f.purpose in ("target", "exit", "reduce") or not self._orders_for(*key, "stop"):
            self._place_stop(*key)

    async def _on_closed(self, t: ClosedTrade) -> None:
        for cid in self._orders_for(t.strategy, t.symbol):
            self._cancel(cid)
        self.plans.pop((t.strategy, t.symbol), None)
        trade_id = f"T{next(self._trade_ids)}-{t.closed_at.strftime('%Y%m%d%H%M%S')}"
        self.record("position_closed", {
            "trade_id": trade_id, "strategy": t.strategy, "symbol": t.symbol, "opened_at": t.opened_at,
            "closed_at": t.closed_at, "quantity": t.quantity, "entry_price": t.entry_price,
            "exit_price": t.exit_price, "fees": t.fees, "pnl": t.pnl, "return_pct": t.return_pct,
            "exit_reason": t.exit_reason, **({"reconstructed": True} if self.reconstructing else {}),
        })
        twin = self.twins.twin(t.strategy, t.symbol, t.opened_at, t.closed_at, t.entry_price * t.quantity)
        if twin is not None:
            self.record("twin_closed", {
                "trade_id": trade_id, "strategy": t.strategy, "symbol": t.symbol, "seed": twin.seed,
                "entry_time": twin.entry_time, "exit_time": twin.exit_time, "entry_price": twin.entry_price,
                "exit_price": twin.exit_price, "return_pct": twin.return_pct, "pnl": twin.pnl,
            })
        sign = "+" if t.pnl >= 0 else ""
        await self.notify(
            f"Uscita {t.strategy} su {t.symbol} ({t.exit_reason}): {sign}{_q(t.pnl)} {self.cfg.quote} "
            f"({sign}{_q(t.return_pct * 100)}%) netto"
        )

    def _accepted_gap(self, since: datetime) -> str | None:
        """Impronta del buco da accettare: solo se l'exchange ha dato gli stessi minuti mancanti per 3
        tentativi di fila, senza errori in mezzo, e il buco e piccolo (al massimo l'1% dei minuti a PC
        spento di ogni moneta): e un vuoto vero nei suoi dati, non una risposta incompleta."""
        gap = self._catch_up_gaps.get(since)
        if gap is None:
            return None
        key, repeats, small = gap
        return key if repeats >= 3 and small else None

    async def _try_catch_up(self, source, since: datetime, until: datetime, first: bool) -> None:
        """Ripasso del periodo a PC spento; se fallisce lo si registra e lo si ritenta ogni 15 minuti.

        Il periodo resta "da ricostruire" nel registro (catch_up_failed) finche un ripasso riesce:
        un riavvio successivo riparte da li, anche se intanto sono arrivati prezzi dal vivo. Gli ultimi
        minuti non ancora pubblicati dall'exchange restano da ricontrollare: si ritentano dopo 2 minuti,
        senza avvisi.
        """
        from .catchup import IncompleteData, catch_up

        books = getattr(self.broker, "_book", None)
        saved_books, saved_now = (dict(books) if books is not None else None), self._now
        quiet = since in self._quiet_retry
        try:
            summary = await catch_up(self, source, since, until, accept=self._accepted_gap(since))
            self._catch_up_retry.pop(since, None)
            self._catch_up_gaps.pop(since, None)
            self._quiet_retry.discard(since)
            covered = summary.get("covered_until")
            if covered is not None and covered < until:  # nel registro: catch_up con covered_until
                self._catch_up_retry[covered] = (until, self.clock() + TAIL_RETRY)
                self._quiet_retry.add(covered)
            if not first and not quiet:
                await self.notify("Periodo a PC spento ricostruito al nuovo tentativo.")
        except Exception as exc:
            gap = None
            if isinstance(exc, IncompleteData):
                last = self._catch_up_gaps.get(since)
                same = last is not None and last[0] == exc.key
                gap = (exc.key, (last[1] + 1) if same else 1, exc.small)
                self._catch_up_gaps[since] = gap
            # un errore in mezzo: il conteggio dei buchi riparte, anche nel registro
            reset = gap is None and self._catch_up_gaps.pop(since, None) is not None
            log.exception("ripasso del periodo a PC spento non riuscito")
            if quiet:  # anche gli ultimi minuti mancano davvero: diventa un ripasso fallito come gli altri
                self._quiet_retry.discard(since)
                first = True
            self._catch_up_retry[since] = (until, self.clock() + CATCH_UP_RETRY)
            if first or gap is not None or reset:
                payload = {"since": since, "until": until, "error": type(exc).__name__}
                if reset:
                    payload["gap_reset"] = True
                if gap is not None:  # nel registro, cosi un riavvio non azzera i tentativi
                    payload["gap"] = {"key": gap[0], "repeats": gap[1], "small": gap[2],
                                      "missing": len(exc.holes)}
                self.record("catch_up_failed", payload)
            if first:
                await self.notify("Non sono riuscito a ricostruire il periodo a PC spento: riprovo ogni 15 "
                                  "minuti; intanto le posizioni aperte seguono i prezzi da adesso.")
        finally:
            # Il ripasso lascia nel broker book storici: si torna agli ultimi prezzi dal vivo.
            if books is not None and saved_books is not None:
                books.clear()
                books.update(saved_books)
            # Prezzi di valutazione: il ripasso li segna con le chiusure storiche; tornano quelli dal vivo,
            # dove ce ne sono (le monete senza prezzo dal vivo tengono l'ultimo del ripasso).
            self.portfolio.marks.update(self._live_marks)
            self._now = saved_now

    # --- stato dei dati -------------------------------------------------------------

    async def _on_status(self, ev: MarketStatus) -> None:
        self.record("market_status", {"symbol": ev.symbol, "healthy": ev.healthy, "detail": ev.detail})
        if ev.symbol == "*":
            was = self.state.connected
            self.state.connected = ev.healthy
            if was and not ev.healthy:
                await self.notify(f"Connessione ai dati persa: {ev.detail}")
            elif not was and ev.healthy and self.paused_by_data:
                await self.notify("Connessione ai dati ripristinata")
            return
        m = self.state.markets.get(ev.symbol)
        if m is None:
            return
        m.healthy = ev.healthy
        if not ev.healthy:
            self.paused_by_data.add(ev.symbol)
            await self.notify(f"{ev.symbol}: {ev.detail}. Nessun nuovo ingresso su questa coppia.")
        elif ev.symbol in self.paused_by_data:
            self.paused_by_data.discard(ev.symbol)
            await self.notify(f"{ev.symbol}: dati ripresi")

    async def run(self, source: DataSource) -> None:
        self.record("engine_started", {
            "exchange": self.cfg.exchange, "quote": self.cfg.quote,
            "strategies": {s.name: s.version for s in self.strategies},
        })
        await self.warmup(source)
        if self.portfolio.positions:
            for since, until in self.resume_windows:
                await self._try_catch_up(source, since, until, first=True)
            if self.resume_from is not None:
                await self._try_catch_up(source, self.resume_from, self.clock(), first=True)
        pending = {k for k in self.pending_stop if k in self.portfolio.positions}
        if pending:
            # Lo stop d'emergenza premuto prima del riavvio non aveva chiuso tutto: lo si porta a termine,
            # solo sulle posizioni che c'erano allora.
            names = ", ".join(f"{s} {sym}" for s, sym in sorted(pending))
            await self.notify(f"Stop d'emergenza non concluso prima del riavvio: chiudo al primo prezzo {names}. "
                              "L'agente resta fermo; dopo un nuovo riavvio ripartira in pausa.")
            await self.stop("riavvio: stop d'emergenza non concluso", only=pending)
        self.pending_stop = set()
        async for ev in source.events():
            for since, (until, due) in list(self._catch_up_retry.items()):
                if self.clock() >= due:
                    await self._try_catch_up(source, since, until, first=False)
            if self.state.stopped and not self.portfolio.positions:
                break  # dopo lo stop d'emergenza si resta in ascolto finche le uscite non sono eseguite
            try:
                await self.handle(ev)
            except Exception:
                log.exception("errore nella gestione di un evento di mercato")
                self.record("error", {"where": "engine.handle", "event": type(ev).__name__})
