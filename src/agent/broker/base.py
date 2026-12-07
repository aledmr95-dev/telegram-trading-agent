"""Interfaccia unica del broker: oggi simulatore paper, domani un exchange reale o demo.

Motore, strategie e Risk Manager non sanno quale implementazione c'e sotto.
Il broker riceve gli stessi eventi di mercato del motore e restituisce i fill.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from ..data.source import MarketEvent
from ..models import OrderType


@dataclass(frozen=True)
class OrderRequest:
    client_id: str
    strategy: str
    symbol: str
    side: str  # "buy" | "sell"
    quantity: Decimal
    order_type: OrderType
    price: Decimal | None = None  # limite per LIMIT, innesco per STOP
    expires_at: datetime | None = None
    purpose: str = ""  # "entry", "stop", "exit", "target"


@dataclass(frozen=True)
class Fill:
    client_id: str
    strategy: str
    symbol: str
    side: str
    quantity: Decimal
    price: Decimal
    fee: Decimal  # nella valuta di quotazione
    liquidity: str  # "maker" | "taker"
    ts: datetime
    purpose: str = ""


@dataclass(frozen=True)
class OrderClosed:
    """Ordine uscito dal libro senza (ulteriori) esecuzioni: scaduto o cancellato."""

    client_id: str
    strategy: str
    symbol: str
    reason: str  # "expired" | "cancelled"
    filled: Decimal
    ts: datetime
    purpose: str = ""


class Broker(Protocol):
    def submit(self, order: OrderRequest, now: datetime) -> list[Fill]: ...

    def cancel(self, client_id: str, now: datetime) -> OrderClosed | None: ...

    def on_market(self, event: MarketEvent) -> list[Fill | OrderClosed]: ...

    def open_orders(self) -> list[OrderRequest]: ...
