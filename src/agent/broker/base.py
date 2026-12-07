"""Interfaccia unica del broker: oggi simulatore paper, domani conto Binance Demo.

Strategie e Risk Manager non sanno quale implementazione c'e sotto.
Implementazione paper: tappa 2 (SPEC.md, modulo broker).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from ..models import OrderType


@dataclass(frozen=True)
class OrderRequest:
    client_id: str
    strategy: str
    symbol: str
    side: str  # "buy" | "sell"
    quantity: Decimal
    order_type: OrderType
    limit_price: Decimal | None
    expires_at: datetime | None


@dataclass(frozen=True)
class Fill:
    client_id: str
    symbol: str
    side: str
    quantity: Decimal
    price: Decimal
    fee: Decimal
    liquidity: str  # "maker" | "taker"
    ts: datetime


class Broker(Protocol):
    async def submit(self, order: OrderRequest) -> None: ...

    async def cancel(self, client_id: str) -> None: ...

    async def open_orders(self) -> list[OrderRequest]: ...
