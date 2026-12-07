"""Contratto delle strategie: ricevono dati, restituiscono intenti. Mai ordini.

Strategie A, B, C: tappe 2 e 3 (SPEC.md, modulo strategies).
"""

from __future__ import annotations

from typing import Protocol

from ..data.source import MarketEvent
from ..models import Intent


class Strategy(Protocol):
    name: str

    def on_event(self, event: MarketEvent) -> list[Intent]:
        """Aggiorna lo stato interno e restituisce zero o piu intenti di ingresso."""
        ...

    def exit_signals(self, event: MarketEvent) -> list[str]:
        """Simboli da chiudere secondo le regole di uscita della strategia."""
        ...
