"""Contratto delle strategie: ricevono candele chiuse, restituiscono intenti o uscite. Mai ordini.

Una strategia non conosce cassa, dimensioni o altri conti: sa solo se ha gia una posizione
su un simbolo. La dimensione la decide il Risk Manager; l'esecuzione il broker.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from ..data.source import Candle
from ..models import Exit, Intent

HasPosition = Callable[[str], bool]


class Strategy(Protocol):
    name: str
    version: str
    interval: str  # intervallo delle candele che la strategia usa per decidere

    def warmup(self, candles: list[Candle]) -> None:
        """Carica lo storico iniziale senza produrre segnali."""
        ...

    def on_candle(self, candle: Candle, has_position: HasPosition) -> list[Intent | Exit]:
        ...
