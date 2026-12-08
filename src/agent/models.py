"""Tipi di dominio condivisi. Importi e prezzi sempre in Decimal."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum


class OrderType(str, Enum):
    LIMIT = "limit"
    MARKET = "market"
    STOP = "stop"  # diventa a mercato quando il bid tocca il prezzo di stop (solo vendite)


class AlertLevel(str, Enum):
    GREEN = "verde"
    YELLOW = "giallo"
    RED = "rosso"


@dataclass(frozen=True)
class Intent:
    """Cio che una strategia vorrebbe fare. Non e un ordine: la dimensione la decide il rischio."""

    strategy: str
    symbol: str
    entry_price: Decimal
    stop_price: Decimal
    order_type: OrderType
    target_price: Decimal | None = None
    reason: str = ""
    target_fraction: Decimal = Decimal("1")  # quota della posizione venduta al target
    breakeven_after_target: bool = False  # dopo il target, stop della parte restante a pareggio
    expires_at: datetime | None = None  # scadenza dell'ingresso; None = quella della strategia


@dataclass(frozen=True)
class Exit:
    """Una strategia chiede di chiudere una sua posizione."""

    strategy: str
    symbol: str
    reason: str


@dataclass(frozen=True)
class Target:
    """Una strategia a pesi dice quanta parte del suo capitale vuole su una moneta (0 = niente).

    Non e un ordine: tetti del mandato, soglia di ribilanciamento e blocchi li applica il motore."""

    strategy: str
    symbol: str
    weight: Decimal
    reason: str = ""


@dataclass(frozen=True)
class OpenPosition:
    strategy: str
    symbol: str
    quantity: Decimal
    entry_price: Decimal
    stop_price: Decimal

    @property
    def notional(self) -> Decimal:
        return self.quantity * self.entry_price

    def risk_at_stop(self, fee: Decimal) -> Decimal:
        """Perdita se lo stop scatta ora, fee di uscita incluse (minimo zero se lo stop e in utile)."""
        loss = (self.entry_price - self.stop_price) * self.quantity + self.stop_price * self.quantity * fee
        return max(loss, Decimal("0"))


@dataclass(frozen=True)
class StrategyBook:
    """Stato di una strategia: quanto vale il suo budget ora e il suo massimo storico."""

    equity: Decimal
    peak_equity: Decimal
    paused: bool = False
    # budget + profitti realizzati, senza i guadagni non realizzati: il capitale che si puo impegnare
    capital: Decimal | None = None


@dataclass(frozen=True)
class PortfolioState:
    equity: Decimal
    cash: Decimal
    peak_equity: Decimal
    day_start_equity: Decimal
    week_start_equity: Decimal
    positions: tuple[OpenPosition, ...] = ()
    strategies: dict[str, StrategyBook] = field(default_factory=dict)
    paused: bool = False
    alert: AlertLevel = AlertLevel.GREEN
    day_locked: bool = False   # perdita giornaliera toccata: niente ingressi fino a mezzanotte UTC
    week_locked: bool = False  # perdita settimanale toccata: niente ingressi fino a lunedi


@dataclass(frozen=True)
class SymbolRules:
    """Filtri dell'exchange per un simbolo (passo della quantita e controvalore minimo)."""

    lot_step: Decimal
    min_notional: Decimal
