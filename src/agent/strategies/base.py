"""Contratto delle strategie: ricevono candele chiuse, restituiscono intenti o uscite. Mai ordini.

Una strategia non conosce cassa, dimensioni o altri conti: sa solo se ha gia una posizione
su un simbolo. La dimensione la decide il Risk Manager; l'esecuzione il broker.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from ..data.source import Candle, MarketEvent
from ..models import Exit, Intent

# Candele di storico all'avvio per ogni strategia: abbastanza perche la media di 180 candele 4h
# dimentichi da dove e partita (test del warm-up in tests/test_storico_iniziale.py). Con 400 la
# media dal vivo differiva da quella con anni di storia; 1000 e anche il massimo di una richiesta Binance.
WARMUP_CANDLES = 1000
# Giorni di funding regolato da dare alle strategie all'avvio e nel ripasso (B-v2 guarda 30 giorni).
FUNDING_DAYS = 31

# Restituisce la posizione aperta della strategia sul simbolo (con entry_price, stop_price,
# quantity, opened_at), oppure None. Si puo usare anche come vero/falso.
HasPosition = Callable[[str], Any]


class Strategy(Protocol):
    name: str
    version: str
    interval: str  # intervallo delle candele che la strategia usa per decidere

    def warmup(self, candles: list[Candle]) -> None:
        """Carica lo storico iniziale senza produrre segnali."""
        ...

    def on_candle(self, candle: Candle, has_position: HasPosition) -> list[Intent | Exit]:
        ...


class MarketAware(Protocol):
    """Facoltativo: strategie che usano anche funding, open interest o scambi."""

    def warmup_market(self, events: list[MarketEvent]) -> None: ...

    def on_market(self, event: MarketEvent, has_position: HasPosition) -> list[Intent | Exit]: ...
