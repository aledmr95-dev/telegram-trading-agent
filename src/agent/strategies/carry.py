"""Candidato 8 (C8-v1): carry su BTC ed ETH, spot comprato e perpetuo venduto per incassare il funding.

Fonte: documento "Strategie piu profittevoli", sezione "Dopo C7" (15/12/2026); evidenze dal lavoro BIS di Schmeling,
Schrimpf e Todorov sul carry crypto. Scelta di Alessandro del 15/12/2026 (budget da 6 a 8, prima C9 poi C8).

Regole, fissate prima di guardare qualsiasi dato:

- per BTC e per ETH, separatamente, al massimo il 35% del patrimonio della strategia: meta compra spot e meta fa da
  margine del perpetuo in USDT, venduto per la stessa quantita dello spot (leva 1 sulla gamba corta);
- controllo a ogni regolamento del funding di Binance (ogni 8 ore), con i tassi pubblicati fino a quel regolamento
  compreso;
- apre quando la somma dei tassi degli ultimi 7 giorni, annualizzata (x 365/7), supera il 10%; serve la storia
  completa dei 7 giorni;
- chiude entrambe le gambe quando la somma dei tassi degli ultimi 3 giorni diventa negativa; se nessuna delle due
  cose succede, la posizione resta com'e;
- ribilanciamento: se il margine della gamba corta (margine piu profitto aperto) scende sotto la meta del valore dello
  short, a quel controllo le due gambe si riportano uguali (stessa quantita, margine pari al valore dello spot);
- all'apertura il funding del regolamento in corso non si incassa (si entra subito dopo); la posizione aperta incassa
  (o paga) ogni regolamento successivo.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal


@dataclass(frozen=True)
class CarryParams:
    coins: tuple[str, ...] = field(default=("BTC", "ETH"))
    max_weight: Decimal = Decimal("0.35")      # per moneta: meta spot, meta margine
    open_days: int = 7
    open_annual: Decimal = Decimal("0.10")     # somma dei 7 giorni x 365/7 > 10%
    close_days: int = 3                        # somma dei 3 giorni < 0
    rebalance_margin: Decimal = Decimal("0.5")  # margine sotto il 50% del valore dello short
    max_leverage: Decimal = Decimal("1")


class Carry:
    name = "carry"
    version = "C8-v1"
    interval = "8h"
    side = "both"

    def __init__(self, pairs: tuple[str, ...] = ("BTC/USDT", "ETH/USDT"), params: CarryParams | None = None):
        self.pairs = tuple(pairs)
        self.p = params or CarryParams()

    @staticmethod
    def window_sum(rates: list[tuple[datetime, Decimal]], at: datetime, days: int) -> Decimal | None:
        """Somma dei tassi con orario in (at - days, at]; None se la storia non copre tutta la finestra."""
        start = at - timedelta(days=days)
        if not rates or rates[0][0] > start + timedelta(hours=8):
            return None
        return sum((r for t, r in rates if start < t <= at), Decimal(0))

    @staticmethod
    def recent(rates: list[tuple[datetime, Decimal]], times: list[datetime], at: datetime) -> list:
        """I tassi fino ad `at` compreso, dagli ultimi 8 giorni (o dall'inizio della storia)."""
        return rates[bisect.bisect_left(times, at - timedelta(days=8)):bisect.bisect_right(times, at)]

    def decide(self, rates: list[tuple[datetime, Decimal]], at: datetime, is_open: bool) -> str:
        """"apri", "chiudi" o "resta"."""
        p = self.p
        if is_open:
            s3 = self.window_sum(rates, at, p.close_days)
            return "chiudi" if s3 is not None and s3 < 0 else "resta"
        s7 = self.window_sum(rates, at, p.open_days)
        if s7 is not None and s7 * Decimal(365) / p.open_days > p.open_annual:
            return "apri"
        return "resta"
