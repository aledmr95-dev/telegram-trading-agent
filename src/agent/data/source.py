"""Sorgente dati: stessa interfaccia per live e storico, e per qualunque exchange.

I simboli sono sempre nel formato neutro "BASE/QUOTE" (es. "BTC/USDT", "BTC/EUR"):
ogni adattatore traduce da e verso il formato del proprio exchange.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol


@dataclass(frozen=True)
class Candle:
    symbol: str
    interval: str  # "1m", "1h", "4h", ...
    open_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    closed: bool
    complete: bool = True  # False se mancano minuti nella candela aggregata


@dataclass(frozen=True)
class BookTop:
    symbol: str
    bid: Decimal
    bid_qty: Decimal
    ask: Decimal
    ask_qty: Decimal
    ts: datetime


@dataclass(frozen=True)
class Trade:
    symbol: str
    price: Decimal
    quantity: Decimal
    buyer_is_maker: bool  # True = l'aggressore ha venduto
    ts: datetime


@dataclass(frozen=True)
class FundingInfo:
    symbol: str
    funding_rate: Decimal
    open_interest: Decimal
    ts: datetime


@dataclass(frozen=True)
class MarketStatus:
    """Salute del flusso dati per un simbolo (o "*" per la connessione intera)."""

    symbol: str
    healthy: bool
    detail: str
    ts: datetime


MarketEvent = Candle | BookTop | Trade | FundingInfo | MarketStatus


class DataSource(Protocol):
    def events(self) -> AsyncIterator[MarketEvent]: ...
