"""Candidato 3 · paniere a rotazione (fa parte della prova C3-v1, nell'impronta del registro prove).

Ogni giorno, sulla chiusura del giorno t, le 10 monete spot in USDT con il volume mediano a 30 giorni piu alto,
come erano a quella data (comprese quelle tolte dopo dal listino):

- volume di un giorno = chiusura x volume della candela giornaliera (in USDT);
- volume mediano a 30 giorni = mediana dei volumi dei giorni presenti fra t-29 e t; serve la candela di t
  (una moneta che oggi non scambia non entra);
- escluse: stablecoin e monete agganciate a una valuta o a un bene (elenco qui sotto, e comunque ogni moneta
  con meno del 5% fra il massimo e il minimo dei 30 giorni), WBTC, WBETH, BETH, PAXG, XAUT, e i token a leva
  (base che finisce per UP, DOWN, BULL o BEAR e il cui resto e un'altra moneta in USDT: BTCUP si, JUP no);
- escluse le monete con meno di 365 giorni di storia (dal primo giorno visto a t compreso);
- spareggio alfabetico.

Una moneta che esce dal paniere non apre nuove posizioni; quelle aperte seguono le loro regole d'uscita (lo
decide la strategia). Cambiare queste regole cambia la prova (impronta nuova).
"""

from __future__ import annotations

import re
from collections import deque
from datetime import date, timedelta
from decimal import Decimal
from statistics import median

from ..data.source import Candle

BASKET_SIZE = 10
VOLUME_DAYS = 30
MIN_HISTORY_DAYS = 365
PEG_RANGE = Decimal("1.05")
EXCLUDED = {"WBTC", "WBETH", "BETH", "PAXG", "XAUT"}
STABLES = {"USDC", "BUSD", "TUSD", "USDP", "PAX", "DAI", "FDUSD", "UST", "USTC", "SUSD", "EUR", "GBP", "AEUR",
           "EURI", "USDE", "XUSD", "BKRW", "IDRT", "BIDR", "USD1", "RLUSD", "PYUSD", "USDS", "BFUSD"}
LEVERED = re.compile(r"(.+)(UP|DOWN|BULL|BEAR)$")


def excluded(pair: str, known: set[str]) -> bool:
    base = pair.split("/")[0]
    if base in EXCLUDED or base in STABLES:
        return True
    m = LEVERED.fullmatch(base)
    return m is not None and m.group(1) in known


class VolumeBook:
    """Gli ultimi 30 giorni di ogni moneta (volume in USDT, massimo, minimo) e il primo giorno visto."""

    def __init__(self) -> None:
        self.rows: dict[str, deque[tuple[date, float, Decimal, Decimal]]] = {}
        self.first: dict[str, date] = {}

    def add(self, c: Candle) -> None:
        if c.interval != "1d" or not c.closed or not c.complete:
            return
        day = c.open_time.date()
        rows = self.rows.setdefault(c.symbol, deque(maxlen=VOLUME_DAYS))
        self.first.setdefault(c.symbol, day)
        if rows and day <= rows[-1][0]:
            return
        rows.append((day, float(c.close * c.volume), c.high, c.low))


def ranking(book: VolumeBook, t: date, size: int = BASKET_SIZE) -> list[str]:
    """Le `size` monete per volume mediano a 30 giorni alla chiusura di t, con le esclusioni. Funzione pura."""
    known = {p.split("/")[0] for p in book.rows}
    since = t - timedelta(days=VOLUME_DAYS - 1)
    rows = []
    for pair, days in book.rows.items():
        if not days or days[-1][0] != t or excluded(pair, known):
            continue
        if (t - book.first[pair]).days + 1 < MIN_HISTORY_DAYS:
            continue
        window = [r for r in days if r[0] >= since]
        hi, lo = max(r[2] for r in window), min(r[3] for r in window)
        if lo <= 0 or hi / lo < PEG_RANGE:
            continue  # agganciata a una valuta o a un bene
        rows.append((-median(r[1] for r in window), pair))
    rows.sort()
    return [p for _, p in rows[:size]]
