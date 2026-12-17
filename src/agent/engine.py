"""Motore: collega dati, strategie, Risk Manager, broker, portafoglio e registro eventi.

Ordine di ogni passaggio: evento di mercato -> broker (fill) -> portafoglio -> strategie
(sulle candele chiuse) -> Risk Manager -> ordini. Ogni fatto finisce nel registro prima di
produrre effetti, e lo stesso codice gira sullo storico e dal vivo.
"""

from __future__ import annotations

import asyncio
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
# Una riconnessione riuscita in pochi secondi non merita un messaggio: si avvisa se i dati mancano da
# piu di 3 minuti, o se le cadute sono tante (5 in 10 minuti), al massimo una volta all'ora.
DATA_ALERT_AFTER_S = 180
FLAP_COUNT = 5
FLAP_WINDOW = timedelta(minutes=10)
FLAP_QUIET = timedelta(hours=1)
DEFAULT_RULES = SymbolRules(lot_step=Decimal("0.00001"), min_notional=Decimal("5"))
PREPARE_AT = timedelta(minutes=1)  # strategie a paniere: dati di ieri e paniere dalle 00:01 UTC
DECISION_AT = timedelta(minutes=5)  # strategie a pesi: una decisione al giorno, alle 00:05 UTC
DECISION_LATE = timedelta(minutes=15)  # oltre: decisione "in ritardo" (PC spento a mezzanotte)
LIVE_GAP_MIN = timedelta(minutes=1)  # una caduta piu breve non lascia minuti interi da ripassare
WEIGHT_ENTRY_TTL = timedelta(minutes=60)  # il limit d'acquisto scade dopo un'ora; si riprova il giorno dopo
BID_FRESH = timedelta(minutes=2)  # un acquisto a pesi parte solo da un bid visto da poco
DAILY_RETRY = timedelta(minutes=5)   # storico giornaliero non ancora arrivato: si riprova ogni 5 minuti...
DAILY_GIVE_UP = timedelta(hours=6)   # ...fino alle 06:05 UTC, poi si decide con quello che c'e (Codex C1-4)
DECISION_WAIT = timedelta(minutes=15)  # la decisione aspetta i prezzi di tutte le monete, al massimo 15 minuti
# Versione del motore: entra nell'impronta dei backtest; si cambia quando cambia come si eseguono gli ordini.
ENGINE_VERSION = "2026-12-16-conti-separati"  # conti separati: tetti, pause e limiti per strategia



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
    target_value: Decimal | None = None  # acquisto a pesi: controvalore voluto della posizione intera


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
        self.risk.retired = {s.name for s in self.strategies if getattr(s, "exit_only", False)}
        if self.weight_names:
            # Con il mandato attivo vale una sola soglia di pausa del portafoglio, per tutte le strategie.
            self.risk.portfolio_drawdown = self.mandate.portfolio_drawdown
        self.decided: dict[str, date] = {}  # ultima decisione giornaliera per strategia (recovery.restore)
        # Azioni della decisione di oggi (vendite con le unita da tenere, acquisti con il controvalore voluto):
        # si eseguono man mano che arrivano i prezzi; le vendite si riprendono anche dopo un riavvio.
        self.session: dict[tuple[str, str], W.Step] = {}
        self.session_sent: set[tuple[str, str]] = set()
        self.buy_until: datetime | None = None
        # Acquisti a pesi di oggi cancellati da un silenzio della coppia: alla ripresa, se l'ora utile non e
        # finita, il residuo torna da inviare (Codex PR41-3).
        self._requeue: set[tuple[str, str]] = set()
        self._waiting_since: datetime | None = None  # da quando la decisione di oggi aspetta i prezzi
        self._daily_tried: dict[str, datetime] = {}  # ultimo tentativo di storico giornaliero per strategia
        self._queues: list[list] = []  # eventi del broker ricevuti e non ancora applicati
        self._history = None  # storico della sorgente (run): ricostruisce le serie giornaliere con buchi
        # Candele giornaliere chiuse e complete viste (storico iniziale, candele dal vivo, ricostruzioni):
        # una risposta corta dello storico si unisce a queste, non le sostituisce (Codex PR 22 N1).
        self._daily: dict[str, dict[date, Candle]] = {}
        # Messaggi dei fill: inviati solo dopo aver applicato tutto il gruppo di eventi del broker, cosi
        # nessun comando (/stop) entra fra due fill gia eseguiti dal broker (rilievo Codex PR 21 N2).
        self._applying = 0
        self._live_since: datetime | None = None  # primo book dal vivo (dopo storico e ripasso)
        self._notes: list[str] = []
        self.state = EngineState(started_at=clock(), markets={p: MarketView() for p in sorted(set(pairs))})
        # Coppie seguite: quelle di config.toml, piu (strategie a paniere, C3) il paniere del giorno, le monete con
        # uno stop attivo e quelle in portafoglio. `follow_pairs` (main.py) le passa alla sorgente dal vivo.
        self._base_pairs = frozenset(pairs)
        self._followed = frozenset(pairs)
        self.follow_pairs: Callable | None = None
        self._followed_at: dict[str, datetime] = {}  # quando una coppia e entrata fra le seguite
        self.paused_by_data: set[str] = set()
        self.data_alert_after_s: float = DATA_ALERT_AFTER_S
        self._data_lost: tuple[datetime, str] | None = None  # da quando e perche, finche non torna
        self._data_alerted = False
        self._data_alert_task: asyncio.Task | None = None
        self._drops: list[datetime] = []
        self._flap_warned: datetime | None = None
        # Coppie mute: gli ingressi si fermano subito, il messaggio parte solo se il silenzio dura (come per
        # la connessione); "dati ripresi" arriva solo dopo un avviso inviato.
        self._pair_alert_tasks: dict[str, asyncio.Task] = {}
        self._pair_alerted: set[str] = set()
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
        # Cadute di rete a programma acceso: il periodo senza dati si ripassa come quello a PC spento.
        self._live_gaps: set[datetime] = set()  # ripassi di cadute dal vivo (parole dei messaggi)
        self._live_gap_first: set[datetime] = set()  # al primo tentativo un errore si dice subito
        self._rolled_at: datetime | None = None  # ultimo istante con cui si sono girati giorno e settimana
        # _live_since, _live_marks e i campi dei mercati li scrive anche backtest/slow.py (run_one, sync) per i
        # minuti saltati: chi li rinomina o ne cambia il senso deve aggiornare anche quello.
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
        # L'ora del comando, non quella dell'ultimo evento: con i dati fermi il broker non deve vendere
        # a un bid vecchio, ma aspettare il primo book fresco.
        self._now = max(self._now, self.clock())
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
                    self._remember_daily(candles)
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
            if self._live_since is None and not self.reconstructing:
                self._live_since = ev.ts
            m = self.state.markets.get(ev.symbol)
            if m is not None:
                m.bid, m.ask, m.last_update = ev.bid, ev.ask, ev.ts
                m.healthy = True  # dati freschi appena arrivati; il watchdog segnala i silenzi
                self.portfolio.mark(ev.symbol, (ev.bid + ev.ask) / 2)
                self._live_marks[ev.symbol] = (ev.bid + ev.ask) / 2
                if ev.symbol in self.paused_by_data and not self.reconstructing:
                    # Un book nuovo vale gia come ripresa della coppia: la decisione del giorno non deve
                    # partire con la coppia ancora bloccata in attesa dello status del watchdog (Codex C1-5).
                    await self._on_status(MarketStatus(ev.symbol, True, "dati ripresi", ev.ts))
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
            if ev.interval == "1m":
                for c in self.aggregator.add(ev):
                    await self._on_closed_candle(c)
            elif ev.closed:  # candela gia aggregata (backtest delle strategie lente): va alle strategie com'e
                await self._on_closed_candle(ev)
        elif isinstance(ev, FundingInfo):
            m = self.state.markets.get(ev.symbol)
            if m is not None:
                m.funding_rate = ev.funding_rate
            await self._to_market_strategies(ev)
        elif isinstance(ev, MarketStatus):
            await self._on_status(ev)
        await self._broker_events([])  # esegue i fill immediati degli ordini inviati qui
        await self._check_drawdowns()
        if isinstance(ev, BookTop) and self.weight_names:
            await self.maybe_decide()
            await self._execute()
            await self._broker_events([])

    async def _check_drawdowns(self) -> None:
        """Drawdown del portafoglio e di ogni strategia, a ogni evento, per tutte le strategie.

        Non dipende da chi sta per comprare: una strategia a pesi in perdita del 10% si ferma come una a
        stop stretti, e la pausa del portafoglio scatta alla stessa soglia per tutti."""
        if self.reconstructing:
            return  # nel ripasso i prezzi sono storici: si controlla al primo prezzo dal vivo
        pf = self.portfolio
        separate = self.cfg.separate_accounts
        # Conti separati: nessuna pausa sul totale (una strategia non ferma l'altra); ogni conto ha la sua,
        # alla soglia piu stretta fra quella della strategia e quella del portafoglio.
        if (not separate and not self.state.paused
                and pf.equity() <= pf.peak_equity * (1 - self.risk.portfolio_drawdown)):
            await self._apply_actions(frozenset({PAUSE_PORTFOLIO}), "")
        limit = self.cfg.risk.strategy_drawdown
        if separate:
            limit = min(limit, self.risk.portfolio_drawdown)
        for name in self.cfg.strategies:
            if name in pf.strategy_paused:
                continue
            # Una strategia spenta (solo uscite) o a budget zero non apre nulla: la pausa non serve, e con budget
            # zero il suo patrimonio e il solo realizzato, sempre "in drawdown" (revisione PR 35, M2).
            if name in self.risk.retired or pf.budget(name) <= 0:
                continue
            if pf.strategy_equity(name) <= pf.strategy_peaks.get(name, Decimal(0)) * (1 - limit):
                await self._apply_actions(frozenset({PAUSE_STRATEGY}), name)

    def _roll(self, now: datetime) -> None:
        # Il tempo non torna indietro: una candela si gira alla chiusura, un book arrivato dopo puo avere
        # un istante di poco precedente, e non deve riaprire il giorno prima (azzerandone i limiti).
        if self._rolled_at is not None and now < self._rolled_at:
            now = self._rolled_at
        self._rolled_at = now
        pf = self.portfolio
        before = (pf.day_locked, pf.week_locked)
        before_own = (set(pf.strategy_day_locked), set(pf.strategy_week_locked))
        pf.roll(now)
        iso = now.isocalendar()
        for period, was, is_ in (("day", before[0], pf.day_locked), ("week", before[1], pf.week_locked)):
            if is_ and not was:  # limite appena toccato: resta acceso fino a mezzanotte o lunedi
                self.record("loss_limit", {"period": period, "equity": pf.equity(),
                                           "day": now.date().isoformat(), "week": f"{iso[0]}-W{iso[1]:02d}"})
                if not self.cfg.separate_accounts:
                    self._cancel_entries()
        if self.cfg.separate_accounts:
            for period, was, is_ in (("day", before_own[0], pf.strategy_day_locked),
                                     ("week", before_own[1], pf.strategy_week_locked)):
                for name in sorted(is_ - was):
                    self.record("loss_limit", {"period": period, "strategy": name,
                                               "equity": pf.strategy_equity(name), "day": now.date().isoformat(),
                                               "week": f"{iso[0]}-W{iso[1]:02d}"})
                    self._cancel_entries(name)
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

    def _remember_daily(self, candles) -> None:
        for c in candles:
            if c.interval == "1d" and c.closed and c.complete:
                days = self._daily.setdefault(c.symbol, {})
                days[c.open_time.date()] = c
                if len(days) > WARMUP_CANDLES + 60:
                    for d in sorted(days)[:len(days) - WARMUP_CANDLES - 60]:
                        del days[d]

    async def _on_closed_candle(self, c: Candle) -> None:
        self._remember_daily([c])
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
            if isinstance(sig, Intent) and getattr(strat, "exit_only", False):
                continue  # strategia spenta: le sue uscite valgono, gli ingressi no (il Risk Manager li rifiuta)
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
        quantity = self._mandate_clip(intent.symbol, decision.quantity, intent.entry_price)
        if quantity <= 0:
            self.record("risk_decision", {"strategy": intent.strategy, "symbol": intent.symbol,
                                          "approved": False, "reasons": ["tetti del mandato del 70% pieni"]})
            return
        params = getattr(strat, "p", None)
        ttl = getattr(params, "entry_ttl_minutes", 60)
        expires = intent.expires_at or self._now + timedelta(minutes=ttl)
        self._submit(OrderRequest(
            client_id=self._new_id("entry"), strategy=intent.strategy, symbol=intent.symbol, side="buy",
            quantity=quantity, order_type=intent.order_type,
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
            await self.notify(f"Drawdown del portafoglio oltre il {self.risk.portfolio_drawdown:.0%}: agente "
                              "in pausa, niente acquisti. Uscite, riduzioni e stop restano attivi; "
                              "/riprendi per ripartire.")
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
            quantity = self._mandate_clip(meta.symbol, min(remaining, decision.quantity), book.bid)
            if quantity <= 0:
                self.record("entry_not_filled", {"strategy": meta.strategy, "symbol": meta.symbol,
                                                 "reason": "tetti del mandato del 70% pieni"})
                continue
            self._submit(OrderRequest(
                client_id=self._new_id("entry"), strategy=req.strategy, symbol=req.symbol, side="buy",
                quantity=quantity, order_type=OrderType.LIMIT, price=book.bid,
                expires_at=req.expires_at, purpose="entry",
            ), _OrderMeta(meta.strategy, meta.symbol, "entry", meta.stop_price, meta.reason,
                          self._now, meta.expires_at, meta.target_price, meta.target_fraction,
                          meta.breakeven_after_target, meta.chase, book.bid))

    def _reprice_weight(self, cid: str, meta: _OrderMeta, req: OrderRequest | None, book: BookTop) -> None:
        """Acquisto di una strategia a pesi: il resto non eseguito insegue il bid.

        La quantita si ricalcola al nuovo prezzo dal controvalore voluto, meno quanto e gia posseduto e in
        attesa, nei tetti del mandato, nel capitale libero della strategia e nella cassa: a un bid piu alto
        si comprano meno unita, mai lo stesso numero."""
        if req is None or req.order_type is not OrderType.LIMIT or book.bid <= req.price:
            meta.placed_at = self._now
            return
        self._cancel(cid)
        if meta.target_value is None:
            return
        qty, why = self._buy_room(meta.strategy, meta.symbol, meta.target_value, book.bid)
        if why is not None:
            self.record("entry_not_filled", {"strategy": meta.strategy, "symbol": meta.symbol, "reason": why})
            return
        self._submit(OrderRequest(
            client_id=self._new_id("entry"), strategy=req.strategy, symbol=req.symbol, side="buy",
            quantity=qty, order_type=OrderType.LIMIT, price=book.bid, expires_at=req.expires_at,
            purpose="entry",
        ), replace(meta, placed_at=self._now, entry_price=book.bid))

    # --- spazio per comprare: ordini in attesa, tetti, capitale ----------------------

    def _reserved(self) -> dict[tuple[str, str], Decimal]:
        """Controvalore ancora da eseguire degli ingressi in attesa, per strategia e moneta."""
        working = {o.client_id: o for o in self.broker.open_orders()}
        remaining = getattr(self.broker, "remaining", None)
        out: dict[tuple[str, str], Decimal] = {}
        for cid, meta in self.orders.items():
            req = working.get(cid)
            if meta.purpose != "entry" or req is None:
                continue
            price = req.price or meta.entry_price or self.portfolio.marks.get(meta.symbol)
            mark = self.portfolio.marks.get(meta.symbol)
            if price is not None and mark is not None and mark > price:
                price = mark  # dopo il fill vale al medio: si riserva quel valore
            qty = remaining(cid) if remaining is not None else req.quantity
            if price is None or qty <= 0:
                continue
            key = (meta.strategy, meta.symbol)
            out[key] = out.get(key, Decimal(0)) + qty * price
        return out

    def _mandate_room(self, symbol: str, reserved: dict | None = None, strategy: str | None = None) -> Decimal:
        """Controvalore che si puo ancora aggiungere su una moneta: tetto della moneta e tetto totale,
        contando posizioni di tutte le strategie e ingressi in attesa. Con i conti separati e una strategia,
        solo le sue posizioni e i suoi ingressi, sul suo patrimonio."""
        pf = self.portfolio
        reserved = self._reserved() if reserved is None else reserved
        equity = pf.equity()
        positions = list(pf.positions.values())
        if self.cfg.separate_accounts and strategy is not None:
            equity = pf.strategy_equity(strategy)
            positions = [p for p in positions if p.strategy == strategy]
            reserved = {k: v for k, v in reserved.items() if k[0] == strategy}
        coin = sum((pf.position_value(p) for p in positions if p.symbol == symbol), Decimal(0))
        coin += sum((v for (_, sym), v in reserved.items() if sym == symbol), Decimal(0))
        total = sum((pf.position_value(p) for p in positions), Decimal(0))
        total += sum(reserved.values(), Decimal(0))
        return min(self.mandate.coin_cap(symbol) * equity - coin, self.mandate.total * equity - total)

    def _mandate_clip(self, symbol: str, quantity: Decimal, price: Decimal) -> Decimal:
        """Ingresso di una strategia a stop stretti dentro i tetti del mandato (quando c'e una strategia a
        pesi): 0 se non resta spazio sopra il minimo dell'exchange. Tetti sul totale anche con i conti separati:
        oggi nessuna strategia a stop stretti apre (tutte spente); per riaccenderne una con i conti separati,
        passare qui la strategia a `_mandate_room`."""
        if not self.weight_names:
            return quantity
        rules = self.rules.get(symbol, DEFAULT_RULES)
        room = self._mandate_room(symbol)
        qty = min(quantity, W._floor(max(room, Decimal(0)) / price, rules.lot_step))
        return qty if qty > 0 and qty * price >= rules.min_notional else Decimal(0)

    def _buy_room(self, strategy: str, symbol: str, value: Decimal, bid: Decimal) -> tuple[Decimal, str | None]:
        """Quanto comprare adesso per portare la posizione al controvalore voluto, e se no perche.

        Si controlla tutto all'invio, dopo l'ultima attesa: blocchi (pausa, stop, limiti di perdita,
        strategia in pausa, dati fermi), numero di posizioni, tetti del mandato con gli ordini in attesa,
        capitale libero della strategia e cassa libera, fee comprese."""
        pf = self.portfolio
        key = (strategy, symbol)
        why = self._buy_block() or self._account_block(strategy)
        if why is None and strategy in pf.strategy_paused:
            why = f"strategia {strategy} in pausa"
        if why is None and symbol in self.paused_by_data:
            why = "dati della coppia non freschi"
        if why is None and (self._orders_for(*key, "exit") or self._orders_for(*key, "reduce")):
            why = "vendita ancora in corso"
        if why is not None:
            return Decimal(0), why
        reserved = self._reserved()
        pos = pf.positions.get(key)
        if pos is None:
            limit = self.cfg.strategies[strategy].max_positions
            own = {sym for (n, sym) in pf.positions if n == strategy} | {sym for (n, sym) in reserved if n == strategy}
            if len(own) >= limit:
                return Decimal(0), f"gia {limit} posizioni"
        fee = self.cfg.costs.maker_fee
        want = value - (pf.position_value(pos) if pos is not None else Decimal(0)) - reserved.get(key, Decimal(0))
        notional = min(want, self._mandate_room(symbol, reserved, strategy))
        own_reserved = sum((v for (n, _), v in reserved.items() if n == strategy), Decimal(0))
        strategy_free = (pf.budget(strategy) + pf.realized.get(strategy, Decimal(0))
                         - sum((p.cost for p in pf.positions.values() if p.strategy == strategy), Decimal(0))
                         - own_reserved * (1 + fee))
        cash_free = pf.cash - sum(reserved.values(), Decimal(0)) * (1 + fee)
        rules = self.rules.get(symbol, DEFAULT_RULES)
        # Peso e tetti si misurano al prezzo medio (come le posizioni), e la fee abbassa il patrimonio:
        # ogni unita occupa nei tetti il suo valore al medio piu la fee pagata al bid.
        mark = max(pf.marks.get(symbol) or bid, bid)
        qty = min(notional / (mark + bid * fee),
                  max(min(strategy_free, cash_free), Decimal(0)) / (bid * (1 + fee)))
        qty = W._floor(max(qty, Decimal(0)), rules.lot_step)
        if qty <= 0 or qty * bid < rules.min_notional:
            return Decimal(0), "sotto il minimo dell'exchange (peso gia raggiunto, tetti, capitale o cassa)"
        return qty, None

    def _exec_now(self) -> datetime:
        """L'ora vera per eseguire (orologio del motore: reale dal vivo, simulato nel backtest), mai prima
        dell'evento in corso: con il motore indietro sulla coda l'evento e vecchio, l'ordine no."""
        return max(self._now, self.clock()) if self._now is not None else self.clock()

    def _fresh_bid(self, symbol: str) -> Decimal | None:
        """Bid visto da poco rispetto all'ora vera, non solo rispetto all'evento in corso: un book rimasto
        in coda non e fresco."""
        m = self.state.markets.get(symbol)
        now = self._exec_now()
        if m is None or m.bid is None or m.last_update is None or now - m.last_update > BID_FRESH:
            return None
        return m.bid

    # --- strategie a pesi ---------------------------------------------------------

    async def maybe_decide(self) -> None:
        """Una decisione al giorno per le strategie a pesi, dalle 00:05 UTC sulle candele chiuse.

        Si decide quando tutte le monete coinvolte hanno un prezzo fresco (al massimo si aspetta 15
        minuti, poi si decide con quello che c'e). Se il PC era spento alle 00:05 si decide al primo
        momento utile del giorno (in ritardo). Le decisioni dei giorni passati a PC spento non si
        ricostruiscono: nel ripasso valgono solo gli stop."""
        if self.reconstructing or not self.weight_names:
            return
        now = self._now
        day = now.date()
        midnight = datetime(day.year, day.month, day.day, tzinfo=now.tzinfo or UTC)
        due = midnight + DECISION_AT
        if now >= midnight + PREPARE_AT:
            # Strategie a paniere: candele di ieri e passo di ieri prima delle 00:05, cosi le monete nuove del
            # paniere hanno gia un prezzo dal vivo quando si decide.
            for strat in self.strategies:
                prepare = getattr(strat, "prepare", None)
                if prepare is not None and strat.name in self.weight_names and self.decided.get(strat.name) != day:
                    prepare(day)
        await self.follow()
        if now < due:
            return
        todo = [s for s in self.strategies
                if s.name in self.weight_names and s.name in self.cfg.strategies and self.decided.get(s.name) != day]
        if not todo:
            self._waiting_since = None
            return
        names = {s.name for s in todo}
        need = {sym for s in todo for sym in self._universe(s)}
        need |= {sym for (n, sym) in self.portfolio.positions if n in names}
        # Si aspetta una moneta senza prezzo fresco; una mai vista (non ancora quotata) solo nei primi
        # 15 minuti dal primo prezzo dal vivo (non dall'avvio: storico e ripasso possono durare di piu),
        # cosi una moneta che non esiste ancora non ritarda ogni decisione.
        markets = self.state.markets
        since = self._live_since or now
        # Una moneta entrata oggi fra le seguite (paniere di C3) si aspetta anche se non ha ancora un prezzo: senza,
        # l'acquisto del giorno andrebbe perso (revisione PR 50, M2). L'attesa resta di 15 minuti al massimo.
        missing = [sym for sym in need if sym in markets and self._fresh_bid(sym) is None
                   and (markets[sym].last_update is not None or now - since < DECISION_WAIT
                        or (sym in self._followed_at and self._followed_at[sym].date() == day))]
        if missing:
            if self._waiting_since is None or self._waiting_since.date() != day:
                self._waiting_since = now
            if now - self._waiting_since < DECISION_WAIT:
                return
        if self._history is not None and now - due < DAILY_GIVE_UP:
            # Senza la chiusura completa di ieri (storico non arrivato, rete giu) la decisione non si
            # consuma: si riprova ogni 5 minuti e si decide appena la serie e completa. Dopo le 06:05 UTC
            # si decide con quello che c'e (la moneta senza dati resta com'e).
            ready = []
            for strat in todo:
                stale = getattr(strat, "stale", None)
                if stale is None or not stale(day):
                    ready.append(strat)
                    continue
                tried = self._daily_tried.get(strat.name)
                if tried is not None and now - tried < DAILY_RETRY:
                    continue
                self._daily_tried[strat.name] = now
                await self._refresh_daily(strat, day)
                if not stale(day):
                    ready.append(strat)
                elif tried is None:
                    log.warning("%s: chiusura di ieri non ancora disponibile per %s, riprovo ogni 5 minuti",
                                strat.name, ", ".join(sorted(stale(day))))
            todo = ready
            if not todo:
                return  # l'attesa dei prezzi resta quella di prima: i tentativi seguono i 5 minuti (Codex PR41-2)
        self._waiting_since = None
        await self._decide(todo, day, late=now - due > DECISION_LATE)

    def _buy_block(self) -> str | None:
        """Perche oggi non si puo comprare (aperture e aumenti), oppure None. Riduzioni e chiusure si fanno."""
        pf = self.portfolio
        if self.state.stopped or self.pending_stop:
            return "stop d'emergenza"
        if self.state.paused:
            return "agente in pausa"
        if pf.week_locked and not self.cfg.separate_accounts:
            return f"perdita settimanale oltre il {self.cfg.risk.weekly_loss:.0%}"
        if pf.day_locked and not self.cfg.separate_accounts:
            return f"perdita giornaliera oltre il {self.cfg.risk.daily_loss:.0%}"
        if self.state.alert is AlertLevel.RED:
            return "allerta rossa"
        if self._catch_up_retry:
            # Un nuovo tentativo del ripasso mostrerebbe ai prezzi passati anche le unita comprate adesso.
            return "periodo a PC spento ancora da ricostruire"
        return None

    def _account_block(self, strategy: str) -> str | None:
        """Conti separati: limiti di perdita del conto della strategia (giorno e settimana)."""
        pf = self.portfolio
        if not self.cfg.separate_accounts:
            return None
        if strategy in pf.strategy_week_locked:
            return f"{strategy}: perdita settimanale del suo conto oltre il {self.cfg.risk.weekly_loss:.0%}"
        if strategy in pf.strategy_day_locked:
            return f"{strategy}: perdita giornaliera del suo conto oltre il {self.cfg.risk.daily_loss:.0%}"
        return None

    def _universe(self, strat) -> tuple[str, ...]:
        """Monete su cui la strategia decide: quelle di config.toml, o (C3) il paniere del giorno, le monete con
        uno stop attivo e quelle che la strategia tiene: una moneta uscita dal paniere che perde l'ultimo stop
        deve ricevere il suo peso zero e essere venduta (revisione PR 50, B1)."""
        live = getattr(strat, "live_symbols", None)
        if live is None:
            return self.cfg.strategies[strat.name].symbols
        held = {sym for (n, sym) in self.portfolio.positions if n == strat.name}
        return tuple(sorted(set(live()) | held))

    async def follow(self) -> None:
        """Aggiorna le coppie seguite: config.toml, paniere e stop attivi di C3, posizioni aperte.

        Una coppia nuova entra nei mercati (prezzi, controllo dei dati); una che non serve piu ne esce se non ha
        posizioni ne ordini. La sorgente dal vivo cambia le sottoscrizioni senza chiudere la connessione."""
        wanted = set(self._base_pairs) | {sym for (_, sym) in self.portfolio.positions}
        wanted |= {m.symbol for m in self.orders.values()}
        for strat in self.strategies:
            live = getattr(strat, "live_symbols", None)
            if live is not None:
                wanted |= set(live())
        if wanted == self._followed:
            return
        added, removed = sorted(wanted - self._followed), sorted(self._followed - wanted)
        self._followed = frozenset(wanted)
        for sym in added:
            self.state.markets.setdefault(sym, MarketView())
            self._followed_at[sym] = self._now
        for sym in removed:
            self.state.markets.pop(sym, None)
            self._followed_at.pop(sym, None)
            self.paused_by_data.discard(sym)
        self.record("follow", {"added": added, "removed": removed})
        if self.follow_pairs is not None:
            await self.follow_pairs(sorted(wanted))

    def weight_of(self, strategy: str, symbol: str) -> Decimal:
        """Peso attuale di una moneta nel capitale di una strategia (0 se non c'e la posizione)."""
        pos = self.portfolio.positions.get((strategy, symbol))
        eq = self.portfolio.strategy_equity(strategy)
        if pos is None or eq <= 0:
            return Decimal(0)
        return self.portfolio.position_value(pos) / eq

    async def _decide(self, strats: list, day: date, late: bool) -> None:
        """Pesi voluti -> azioni del giorno, scritte nel registro prima di eseguirle (`decision`)."""
        pf = self.portfolio
        names = {s.name for s in strats}
        for name in sorted(names):
            self._cancel_entries(name)  # una decisione nuova sostituisce gli acquisti non eseguiti
        await self._check_drawdowns()
        equity = pf.equity()
        block = self._buy_block()
        # Quanto occupa cio che questa decisione non tocca: posizioni e ingressi in attesa delle altre.
        fixed: dict[str, Decimal] = {}
        if equity > 0:
            for (strategy, symbol), pos in pf.positions.items():
                if strategy not in names:
                    fixed[symbol] = fixed.get(symbol, Decimal(0)) + pf.position_value(pos) / equity
            for (strategy, symbol), v in self._reserved().items():
                if strategy not in names:
                    fixed[symbol] = fixed.get(symbol, Decimal(0)) + v / equity
        for strat in strats:
            await self._refresh_daily(strat, day)
        holdings: list[W.Holding] = []
        wanted_all: dict[tuple[str, str], tuple[Decimal, str]] = {}
        for strat in strats:
            universe = self._universe(strat)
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
            if (own := self._account_block(key[0])) is not None:
                return own
            if key[0] in pf.strategy_paused:
                return f"strategia {key[0]} in pausa"
            if key[1] in self.paused_by_data:
                return "dati della coppia non freschi"
            if self._orders_for(*key, "exit") or self._orders_for(*key, "reduce"):
                return "vendita ancora in corso"
            return None

        rules = lambda sym: self.rules.get(sym, DEFAULT_RULES)  # noqa: E731
        limits = {n: self.cfg.strategies[n].max_positions for n in names}
        if self.cfg.separate_accounts:
            # Ogni strategia e un conto a se: tetti sul suo patrimonio, senza le posizioni delle altre.
            steps = []
            for n in sorted(names):
                eq = pf.strategy_equity(n)
                steps += W.plan([h for h in holdings if h.strategy == n], {n: eq}, eq, self.mandate, rules, {},
                                blocked, {n: limits[n]})
        else:
            steps = W.plan(holdings, {n: pf.strategy_equity(n) for n in names}, equity, self.mandate, rules,
                           fixed, blocked, limits)
        for strat in strats:
            self.decided[strat.name] = day
            own = [st for st in steps if st.strategy == strat.name]
            symbols = {st.symbol: {**st.as_record(), "reason": wanted_all.get((strat.name, st.symbol), (None, ""))[1]}
                       for st in own}
            # Anche le monete senza niente da fare (peso voluto zero e niente in mano): senza, il messaggio delle 8
            # diceva solo "nessuna moneta" e non si capiva se la strategia aveva deciso o no.
            for (name, sym), (w, why) in wanted_all.items():
                if name == strat.name and sym not in symbols:
                    symbols[sym] = {"action": W.NONE, "current": self.weight_of(name, sym), "wanted": w, "target": w,
                                    "side": None, "why": "niente da fare", "reason": why}
            self.record("decision", {
                "format": 2,  # dal formato 2 ogni vendita dice le unita da tenere (keep)
                "strategy": strat.name, "version": strat.version, "day": day.isoformat(), "late": late,
                "equity": pf.strategy_equity(strat.name), "symbols": symbols,
            })
        # Solo le strategie decise ora: le vendite ancora da finire delle altre (riprese dal registro) restano.
        self.session = {k: v for k, v in self.session.items() if k[0] not in names}
        self.session.update({(st.strategy, st.symbol): st for st in steps if st.side is not None})
        self.session_sent = {k for k in self.session_sent if k[0] not in names}
        self._requeue = {k for k in self._requeue if k[0] not in names}
        self.buy_until = self._now + WEIGHT_ENTRY_TTL
        acted = [st for st in steps if st.action != W.NONE]
        await self._execute()
        if acted:
            lines = [f"Decisione giornaliera{' (in ritardo: PC spento alle 00:05 UTC)' if late else ''}:"]
            for st in acted:
                how = "limit al bid, dopo le vendite" if st.side == "buy" else "a mercato"
                lines.append(f"{st.strategy} {st.symbol}: {_pct(st.current)} -> {_pct(st.target)} "
                             f"({st.action}, {how})")
            await self.notify("\n".join(lines))

    async def _refresh_daily(self, strat, day: date) -> None:
        """Serie giornaliere senza la chiusura completa di ieri o con un buco (PC spento a mezzanotte,
        acceso a meta giornata): si rifanno dallo storico dell'exchange prima di decidere. Se lo storico
        non arriva fino a ieri la serie resta com'e e la strategia lascia la moneta com'e."""
        prepare = getattr(strat, "prepare", None)
        if prepare is not None:
            prepare(day)  # strategia a paniere: scarica da se, in un compito a parte
            return
        stale, rebuild = getattr(strat, "stale", None), getattr(strat, "rebuild", None)
        if self._history is None or stale is None or rebuild is None:
            return
        asked = False
        for sym in sorted(stale(day)):
            asked = True
            try:
                candles = [c for c in await self._history(sym, "1d", WARMUP_CANDLES) if c.open_time.date() < day]
            except Exception as exc:
                log.warning("storico giornaliero %s non disponibile: %s", sym, type(exc).__name__)
                self.record("error", {"where": "daily_refresh", "strategy": strat.name, "symbol": sym})
                continue
            good = [c for c in candles if c.closed and c.complete]
            if not good or max(c.open_time for c in good).date() != day - timedelta(days=1):
                continue  # lo storico non ha ancora ieri: non si sostituisce una serie con una piu vecchia
            # Le righe nuove si uniscono a quelle gia note per data: una risposta di una riga sola non
            # cancella le 200 chiusure di prima. Se resta un buco, la strategia lascia la moneta com'e.
            self._remember_daily(good)
            merged = [c for _, c in sorted(self._daily.get(sym, {}).items()) if c.open_time.date() < day]
            rebuild(sym, merged)
            self.record("daily_refresh", {"strategy": strat.name, "symbol": sym, "candles": len(good),
                                          "series": len(merged)})
        if asked:
            # Lo storico ha richiesto tempo: ordini e prezzi si giudicano all'ora vera, non a quella del book
            # che ha fatto partire la decisione (un book vecchio non si usa per vendere o comprare).
            self._now = max(self._now, self.clock())

    def _sells_open(self) -> bool:
        """Una vendita della decisione di oggi non e ancora conclusa (da inviare o in attesa di fill)."""
        for key, st in self.session.items():
            if st.side != "sell":
                continue
            if self._orders_for(*key, "exit") or self._orders_for(*key, "reduce"):
                return True
            pos = self.portfolio.positions.get(key)
            if key not in self.session_sent and pos is not None and pos.quantity > st.keep:
                return True
        return False

    async def _execute(self) -> None:
        """Esegue le azioni della decisione di oggi, a ogni book.

        Prima tutte le vendite. Gli acquisti partono solo quando nessuna vendita e piu in attesa, cosi si
        compra con la cassa e con le posizioni vere, non con incassi previsti; ciascuno si dimensiona
        all'invio (`_buy_room`), con un bid fresco, entro un'ora dalla decisione. Una vendita guarda le
        unita da tenere: dopo un riavvio si riprende da sola, senza rifare la decisione."""
        if self.reconstructing or not self.session:
            return
        if self._catch_up_retry:
            # Periodo a PC spento ancora da ricostruire: le vendite e gli acquisti della decisione aspettano,
            # cosi il ripasso vede posizioni e stop com'erano e nessuna vendita dal vivo va a un prezzo passato.
            return
        pf = self.portfolio
        for key, st in sorted(self.session.items()):
            if st.side != "sell" or key in self.session_sent:
                continue
            pos = pf.positions.get(key)
            if pos is None or pos.quantity <= st.keep:
                self.session_sent.add(key)
                continue
            if self._orders_for(*key, "exit") or self._orders_for(*key, "reduce"):
                continue  # una vendita e gia in corso (uscita di regola o stop d'emergenza)
            self.session_sent.add(key)
            rules = self.rules.get(key[1], DEFAULT_RULES)
            m = self.state.markets.get(key[1])
            px = (m.bid if m is not None and m.bid else None) or pf.marks.get(key[1])
            qty = W._floor(pos.quantity - st.keep, rules.lot_step)
            if st.keep <= 0 or (px is not None and (pos.quantity - qty) * px < rules.min_notional):
                await self._exit(Exit(key[0], key[1], f"decisione giornaliera: {st.why}"))
            elif qty <= 0 or (px is not None and qty * px < rules.min_notional):
                self.record("weight_skipped", {"strategy": key[0], "symbol": key[1],
                                               "reason": "vendita sotto il minimo dell'exchange"})
            else:
                self._reduce(key[0], key[1], qty, st.why)
        await self._broker_events([])
        if self._sells_open() or self.buy_until is None:
            return
        # Le vendite appena eseguite (fee, prezzo) possono far scattare un limite: si ricontrolla prima
        # di ogni acquisto, sul patrimonio che ne risulta.
        self._roll(self._now)
        await self._check_drawdowns()
        for key, st in sorted(self.session.items()):
            if st.side != "buy" or key in self.session_sent:
                continue
            if self._now >= self.buy_until:
                self.session_sent.add(key)
                self.record("weight_skipped", {"strategy": key[0], "symbol": key[1],
                                               "reason": "nessun bid fresco entro un'ora dalla decisione"})
                continue
            bid = self._fresh_bid(key[1])
            if bid is None:
                continue  # si aspetta il primo prezzo fresco della moneta
            self.session_sent.add(key)
            qty, why = self._buy_room(key[0], key[1], st.value, bid)
            if why is not None:
                self.record("weight_skipped", {"strategy": key[0], "symbol": key[1], "reason": why})
                continue
            self._buy_weight(st, qty, bid)

    def _reduce(self, strategy: str, symbol: str, quantity: Decimal, why: str) -> None:
        """Vende a mercato una parte; lo stop resta sul resto, cosi insieme non superano la posizione."""
        pos = self.portfolio.positions.get((strategy, symbol))
        if pos is None or self._orders_for(strategy, symbol, "exit") or self._orders_for(strategy, symbol, "reduce"):
            return
        qty = min(quantity, pos.quantity)
        self._submit(OrderRequest(
            client_id=self._new_id("reduce"), strategy=strategy, symbol=symbol, side="sell",
            quantity=qty, order_type=OrderType.MARKET, purpose="reduce",
        ), _OrderMeta(strategy, symbol, "reduce", reason=f"decisione giornaliera: {why}"))
        self._place_stop(strategy, symbol)  # sul resto: la vendita in corso e gia tolta

    def _buy_weight(self, st: W.Step, quantity: Decimal, bid: Decimal) -> None:
        """Acquisto di un peso: limit al bid, inseguito ogni 5 minuti, scade un'ora dopo la decisione."""
        pos = self.portfolio.positions.get((st.strategy, st.symbol))
        stop = pos.stop_price if pos is not None else bid * (1 - self.mandate.emergency_stop)
        expires = self.buy_until or self._now + WEIGHT_ENTRY_TTL
        self._submit(OrderRequest(
            client_id=self._new_id("entry"), strategy=st.strategy, symbol=st.symbol, side="buy",
            quantity=quantity, order_type=OrderType.LIMIT, price=bid, expires_at=expires,
            purpose="entry",
        ), _OrderMeta(st.strategy, st.symbol, "entry", stop, f"decisione giornaliera: {st.why}",
                      self._now, expires, entry_price=bid, weight=True, target_value=st.value))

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

    def _selling(self, strategy: str, symbol: str) -> Decimal:
        """Unita gia in vendita: vendite a mercato (riduzioni, uscite) ancora nel broker e fill di vendita
        ricevuti ma non ancora applicati. Uno stop nuovo copre solo il resto, cosi due ordini non vendono
        le stesse unita."""
        key = (strategy, symbol)
        total = Decimal(0)
        for q in (*self._queues, self._pending_fills):
            for ev in q:
                if isinstance(ev, Fill) and ev.side == "sell" and (ev.strategy, ev.symbol) == key:
                    total += ev.quantity
        remaining = getattr(self.broker, "remaining", None)
        for o in self.broker.open_orders():
            if o.side == "sell" and o.purpose in ("reduce", "exit") and (o.strategy, o.symbol) == key:
                total += remaining(o.client_id) if remaining is not None else o.quantity
        return total

    def _place_stop(self, strategy: str, symbol: str) -> None:
        """Stop di vendita sulla posizione, meno le unita gia in vendita."""
        pos = self.portfolio.positions.get((strategy, symbol))
        for cid in self._orders_for(strategy, symbol, "stop"):
            self._cancel(cid)
        if pos is None or pos.quantity <= 0:
            return
        qty = pos.quantity - self._selling(strategy, symbol)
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
        # All'ora vera: un book rimasto in coda da prima dell'invio non esegue un market (revisione PR 21, M2).
        # Nel ripasso del periodo a PC spento l'ora e quella degli eventi ripassati.
        at = self._now if self.reconstructing and self._now is not None else self._exec_now()
        self._pending_fills += self.broker.submit(req, at)

    def _cancel(self, cid: str) -> OrderClosed | None:
        closed = self.broker.cancel(cid, self._now)
        if not self._queued_fill(cid):  # un fill gia eseguito e non ancora applicato tiene i suoi dati
            self.orders.pop(cid, None)
        if closed is not None:
            self.record("order_closed", {"client_id": cid, "reason": closed.reason, "filled": closed.filled})
        return closed

    async def _say(self, text: str) -> None:
        if self._applying:
            self._notes.append(text)
        else:
            await self.notify(text)

    def _queued_fill(self, cid: str) -> bool:
        return any(isinstance(ev, Fill) and ev.client_id == cid for q in (*self._queues, self._pending_fills)
                   for ev in q)

    async def _broker_events(self, events: list) -> None:
        """Applica gli eventi del broker senza attese in mezzo: i messaggi partono alla fine."""
        self._applying += 1
        try:
            self._apply_events(events)
        finally:
            self._applying -= 1
        if not self._applying:
            notes, self._notes = self._notes, []
            for text in notes:
                await self.notify(text)

    def _apply_events(self, events: list) -> None:
        queue = list(events)
        self._queues.append(queue)  # visibile a _selling finche non e tutto applicato
        try:
            while queue or self._pending_fills:
                if not queue:
                    queue.extend(self._pending_fills)
                    self._pending_fills = []
                ev = queue.pop(0)
                if isinstance(ev, Fill):
                    self._on_fill(ev)
                elif isinstance(ev, OrderClosed):
                    self.orders.pop(ev.client_id, None)
                    self.record("order_closed", {"client_id": ev.client_id, "reason": ev.reason,
                                                 "filled": ev.filled})
                    if ev.purpose == "entry" and ev.filled == 0:
                        self.record("entry_not_filled", {"strategy": ev.strategy, "symbol": ev.symbol})
        finally:
            self._queues = [q for q in self._queues if q is not queue]

    def _on_fill(self, f: Fill) -> None:
        meta = self.orders.get(f.client_id)
        if meta is None:
            meta = _OrderMeta(f.strategy, f.symbol, f.purpose)
        if f.client_id not in {o.client_id for o in self.broker.open_orders()}:
            self.orders.pop(f.client_id, None)
        held = self.portfolio.positions.get((f.strategy, f.symbol))
        if f.side == "sell" and (held is None or f.quantity > held.quantity):
            # Non deve succedere (_selling lo impedisce): una vendita oltre la posizione non entra nel
            # registro, altrimenti la ripresa troverebbe una vendita senza posizione.
            log.error("vendita oltre la posizione ignorata: %s %s", f.strategy, f.symbol)
            self.record("error", {"where": "fill oltre la posizione", "client_id": f.client_id,
                                  "quantity": f.quantity, "held": held.quantity if held else Decimal(0)})
            return
        weight_buy = f.side == "buy" and f.strategy in self.weight_names
        self.record("fill", {
            "client_id": f.client_id, "strategy": f.strategy, "symbol": f.symbol, "side": f.side,
            "quantity": f.quantity, "price": f.price, "fee": f.fee, "liquidity": f.liquidity,
            "purpose": f.purpose, "at": f.ts, **({"reconstructed": True} if self.reconstructing else {}),
            # lo stop d'emergenza applicato: la ripresa usa questo, non il mandato del giorno del riavvio
            **({"emergency_stop": self.mandate.emergency_stop} if weight_buy else {}),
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
                self._notes.append(
                    f"Ingresso {f.strategy} su {f.symbol}: {f.quantity} a {_q(f.price)} {q}, "
                    f"stop {_q(self.portfolio.positions[(f.strategy, f.symbol)].stop_price)}. {meta.reason}"
                )
            return
        reason = "stop" if f.purpose == "stop" else (meta.reason or f.purpose)
        if self.reconstructing:
            reason += " (ricostruito)"
        trade = self.portfolio.apply(f, exit_reason=reason)
        if trade is not None:
            self._on_closed(trade)
            return
        # Posizione ancora aperta dopo una vendita parziale: riallinea stop e target.
        key = (f.strategy, f.symbol)
        plan = self.plans.get(key)
        if f.purpose == "target" and plan is not None:
            plan.target_filled += f.quantity
        if f.purpose == "target" and self.complete_target(*key):
            pos = self.portfolio.positions[key]
            self._notes.append(f"Target raggiunto {f.strategy} su {f.symbol}: venduta una parte a "
                              f"{_q(f.price)}, stop della restante a {_q(pos.stop_price)}")
        if f.purpose in ("target", "exit", "reduce") or not self._orders_for(*key, "stop"):
            self._place_stop(*key)

    def _on_closed(self, t: ClosedTrade) -> None:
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
        # Strategie a pesi: niente gemello (la posizione cresce e cala nel tempo, un ingresso e un'uscita a
        # caso non la rappresentano); si giudicano contro il benchmark passivo del backtest lento.
        twin = None if t.strategy in self.weight_names else self.twins.twin(
            t.strategy, t.symbol, t.opened_at, t.closed_at, t.entry_price * t.quantity)
        if twin is not None:
            self.record("twin_closed", {
                "trade_id": trade_id, "strategy": t.strategy, "symbol": t.symbol, "seed": twin.seed,
                "entry_time": twin.entry_time, "exit_time": twin.exit_time, "entry_price": twin.entry_price,
                "exit_price": twin.exit_price, "return_pct": twin.return_pct, "pnl": twin.pnl,
            })
        sign = "+" if t.pnl >= 0 else ""
        self._notes.append(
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
        what = "periodo senza dati della caduta di rete" if since in self._live_gaps else "periodo a PC spento"
        try:
            summary = await catch_up(self, source, since, until, accept=self._accepted_gap(since))
            self._catch_up_retry.pop(since, None)
            self._catch_up_gaps.pop(since, None)
            self._quiet_retry.discard(since)
            covered = summary.get("covered_until")
            if covered is not None and covered < until:  # nel registro: catch_up con covered_until
                self._catch_up_retry[covered] = (until, self.clock() + TAIL_RETRY)
                self._quiet_retry.add(covered)
                if since in self._live_gaps:
                    self._live_gaps.add(covered)
            self._live_gaps.discard(since)
            if not first and not quiet:
                await self.notify(f"{what[0].upper()}{what[1:]} ricostruito al nuovo tentativo.")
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
                await self.notify(f"Non sono riuscito a ricostruire il {what}: riprovo ogni 15 "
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
            self.state.connected = ev.healthy  # pannello e dashboard; gli ingressi li ferma il silenzio per coppia
            if not ev.healthy:
                if was or self._data_lost is None:
                    await self._data_dropped(ev)
                return
            lost, alerted = self._data_lost, self._data_alerted
            self._data_lost, self._data_alerted = None, False
            if lost is not None:
                self._schedule_live_gap(lost[0], ev.ts)
            if self._data_alert_task is not None:
                self._data_alert_task.cancel()
                self._data_alert_task = None
            if alerted and lost is not None:
                minutes = max(1, round((ev.ts - lost[0]).total_seconds() / 60))
                await self.notify(f"Connessione ai dati ripristinata dopo circa {minutes} minuti.")
            return
        m = self.state.markets.get(ev.symbol)
        if m is None:
            return
        if not ev.healthy and m.last_update is not None and m.last_update > ev.ts:
            return  # status rimasto in coda, piu vecchio di un book gia applicato: la coppia e viva (Codex PR41-3)
        m.healthy = ev.healthy
        if not ev.healthy:
            self.paused_by_data.add(ev.symbol)
            for om in self.orders.values():
                key = (om.strategy, om.symbol)
                if om.purpose == "entry" and om.weight and om.symbol == ev.symbol and key in self.session:
                    self._requeue.add(key)
            self._cancel_entries(symbol=ev.symbol)  # un ingresso in attesa non si esegue su dati fermi
            if ev.symbol not in self._pair_alert_tasks and ev.symbol not in self._pair_alerted:
                self._pair_alert_tasks[ev.symbol] = asyncio.create_task(self._alert_pair_if_still_silent(ev))
        elif ev.symbol in self.paused_by_data:
            self.paused_by_data.discard(ev.symbol)
            for key in sorted(k for k in self._requeue if k[1] == ev.symbol):
                self._requeue.discard(key)
                st = self.session.get(key)
                if st is not None and st.side == "buy" and self.buy_until is not None and ev.ts < self.buy_until:
                    # Solo il residuo: _buy_room conta la parte gia eseguita, che e diventata posizione.
                    self.session_sent.discard(key)
                    self.record("weight_requeued", {"strategy": key[0], "symbol": key[1],
                                                    "reason": "dati ripresi entro l'ora utile"})
            task = self._pair_alert_tasks.pop(ev.symbol, None)
            if task is not None:
                task.cancel()
            if ev.symbol in self._pair_alerted:
                self._pair_alerted.discard(ev.symbol)
                await self.notify(f"{ev.symbol}: dati ripresi")

    def _schedule_live_gap(self, lost_at: datetime, back_at: datetime) -> None:
        """Dopo una caduta di rete a programma acceso, i minuti persi si ripassano per le posizioni aperte.

        Senza ripasso uno stop toccato e poi riattraversato durante la caduta non scatterebbe mai. Si parte
        dall'ultimo prezzo visto delle monete in posizione (prima dell'avviso del watchdog) e si arriva alla
        riconnessione; il ripasso parte prima del primo evento dal vivo successivo, con le regole del
        periodo a PC spento (stop e target sui minuti, gli acquisti della decisione aspettano)."""
        if self.reconstructing or not self.portfolio.positions:
            return
        seen = [m.last_update for (_, sym) in self.portfolio.positions
                if (m := self.state.markets.get(sym)) is not None and m.last_update is not None]
        since = min([lost_at, *seen])
        if back_at - since < LIVE_GAP_MIN or since in self._catch_up_retry:
            return
        self._catch_up_retry[since] = (back_at, self.clock())
        self._live_gaps.add(since)
        self._live_gap_first.add(since)
        self.record("live_gap", {"since": since, "until": back_at})

    async def _alert_pair_if_still_silent(self, ev: MarketStatus) -> None:
        try:
            await asyncio.sleep(self.data_alert_after_s)
            if ev.symbol in self.paused_by_data:
                self._pair_alerted.add(ev.symbol)
                minutes = max(1, round(self.data_alert_after_s / 60))
                await self.notify(f"{ev.symbol}: nessun dato da oltre {minutes} minuti. "
                                  "Nessun nuovo ingresso su questa coppia finche non tornano.")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - Telegram giu: resta nel log
            log.exception("avviso di coppia muta non inviato")
        finally:
            self._pair_alert_tasks.pop(ev.symbol, None)

    async def _data_dropped(self, ev: MarketStatus) -> None:
        if self._data_lost is None:
            self._data_lost = (ev.ts, ev.detail)
            self._data_alert_task = asyncio.create_task(self._alert_if_still_down(self._data_lost))
        self._drops = [t for t in self._drops if ev.ts - t < FLAP_WINDOW] + [ev.ts]
        quiet = self._flap_warned is None or ev.ts - self._flap_warned >= FLAP_QUIET
        if len(self._drops) >= FLAP_COUNT and quiet:
            self._flap_warned = ev.ts
            await self.notify(f"Connessione ai dati instabile: {len(self._drops)} cadute negli ultimi "
                              f"{int(FLAP_WINDOW.total_seconds() // 60)} minuti ({ev.detail}). Mi riconnetto da "
                              "solo; ti riscrivo se i dati mancano per piu di qualche minuto.")

    async def _alert_if_still_down(self, lost: tuple[datetime, str]) -> None:
        await asyncio.sleep(self.data_alert_after_s)
        if self._data_lost is lost and not self.state.connected:
            self._data_alerted = True
            minutes = max(1, round(self.data_alert_after_s / 60))
            try:
                await self.notify(f"Connessione ai dati persa da oltre {minutes} minuti ({lost[1]}). "
                                  "Le coppie senza dati restano senza nuovi ingressi finche non tornano.")
            except Exception:  # noqa: BLE001 - Telegram giu: resta nel log
                log.exception("avviso di connessione persa non inviato")

    async def run(self, source: DataSource) -> None:
        self.record("engine_started", {
            "exchange": self.cfg.exchange, "quote": self.cfg.quote,
            "strategies": {s.name: s.version for s in self.strategies},
        })
        self._history = getattr(source, "history", None)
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
                    first = since in self._live_gap_first
                    self._live_gap_first.discard(since)
                    await self._try_catch_up(source, since, until, first=first)
            if self.state.stopped and not self.portfolio.positions:
                break  # dopo lo stop d'emergenza si resta in ascolto finche le uscite non sono eseguite
            try:
                await self.handle(ev)
            except Exception:
                log.exception("errore nella gestione di un evento di mercato")
                self.record("error", {"where": "engine.handle", "event": type(ev).__name__})
