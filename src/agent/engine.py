"""Motore: consuma gli eventi di mercato, tiene lo stato e lo registra.

Tappa 1: prezzi live, candele aggregate, salute dei dati, pausa e arresto.
Le strategie, il broker paper e le posizioni si innestano qui dalla tappa 2.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from .config import Config
from .data.candles import CandleAggregator
from .data.source import BookTop, Candle, DataSource, FundingInfo, MarketEvent, MarketStatus
from .events import EventStore
from .models import AlertLevel

log = logging.getLogger(__name__)

Notifier = Callable[[str], Awaitable[None]]


async def _no_notify(_: str) -> None:
    return None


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
    equity: Decimal = Decimal("0")
    markets: dict[str, MarketView] = field(default_factory=dict)


class Engine:
    def __init__(
        self,
        config: Config,
        store: EventStore,
        pairs: list[str],
        notify: Notifier = _no_notify,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.cfg = config
        self.store = store
        self.notify = notify
        self.clock = clock
        self.aggregator = CandleAggregator(("1h", "4h"))
        self.state = EngineState(
            started_at=clock(),
            equity=config.initial_equity,
            markets={p: MarketView() for p in sorted(set(pairs))},
        )
        self.paused_by_data: set[str] = set()

    # --- comandi (da Telegram) -------------------------------------------------------

    def record(self, type_: str, payload: dict) -> int:
        return self.store.append(type_, payload, ts=self.clock())

    def pause(self, by: str) -> bool:
        if self.state.paused:
            return False
        self.state.paused = True
        self.record("pause", {"by": by})
        return True

    def resume(self, by: str) -> bool:
        if not self.state.paused or self.state.stopped:
            return False
        self.state.paused = False
        self.record("resume", {"by": by})
        return True

    def stop(self, by: str) -> None:
        """Arresto d'emergenza. Dalla tappa 2 chiude anche tutte le posizioni."""
        self.state.paused = True
        self.state.stopped = True
        self.record("stop", {"by": by})

    # --- eventi di mercato -----------------------------------------------------------

    async def handle(self, ev: MarketEvent) -> None:
        if isinstance(ev, BookTop):
            m = self.state.markets.get(ev.symbol)
            if m is not None:
                m.bid, m.ask, m.last_update = ev.bid, ev.ask, ev.ts
        elif isinstance(ev, Candle):
            for c in self.aggregator.add(ev):
                self.record(
                    "candle",
                    {
                        "symbol": c.symbol, "interval": c.interval, "open_time": c.open_time,
                        "open": c.open, "high": c.high, "low": c.low, "close": c.close,
                        "volume": c.volume, "complete": c.complete,
                    },
                )
        elif isinstance(ev, FundingInfo):
            m = self.state.markets.get(ev.symbol)
            if m is not None:
                m.funding_rate = ev.funding_rate
        elif isinstance(ev, MarketStatus):
            await self._on_status(ev)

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
        self.record("engine_started", {"exchange": self.cfg.exchange, "quote": self.cfg.quote})
        async for ev in source.events():
            if self.state.stopped:
                break
            try:
                await self.handle(ev)
            except Exception:
                log.exception("errore nella gestione di un evento di mercato")
                self.record("error", {"where": "engine.handle", "event": type(ev).__name__})
