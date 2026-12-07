"""Indicatori incrementali, in Decimal, senza dipendenze esterne."""

from __future__ import annotations

from collections import deque
from decimal import Decimal


class EMA:
    """Media mobile esponenziale; avviata con la media semplice dei primi `period` valori."""

    def __init__(self, period: int):
        if period < 1:
            raise ValueError("periodo non valido")
        self.period = period
        self.alpha = Decimal(2) / Decimal(period + 1)
        self.value: Decimal | None = None
        self._seed: list[Decimal] = []

    def update(self, x: Decimal) -> Decimal | None:
        if self.value is None:
            self._seed.append(x)
            if len(self._seed) == self.period:
                self.value = sum(self._seed, Decimal(0)) / self.period
                self._seed = []
            return self.value
        self.value = self.value + self.alpha * (x - self.value)
        return self.value


class Window:
    """Ultimi N valori, per confronti del tipo 'adesso contro N periodi fa'."""

    def __init__(self, size: int):
        self._d: deque[Decimal | None] = deque(maxlen=size + 1)

    def push(self, x: Decimal | None) -> None:
        self._d.append(x)

    def ago(self, n: int) -> Decimal | None:
        """Valore di n periodi fa (0 = ultimo); None se non disponibile."""
        if n >= len(self._d):
            return None
        return self._d[-1 - n]
