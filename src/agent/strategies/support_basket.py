"""Candidato 5 · paniere mensile (fa parte della prova C5-v1, nell'impronta del registro prove).

Le regole che scelgono le monete: usate dall'ombra (`shadow.py`) e, piu avanti, dal backtest del
candidato 5. Cambiarle cambia la prova (impronta nuova).

- candidate: le 50 monete in valuta con piu volume nelle ultime 24 ore, senza WBTC, WBETH, BETH, PAXG e
  token a leva;
- paniere: fra le candidate, le 10 con piu volume (chiusura x volume, somma delle candele giornaliere
  complete) nel mese solare prima, con almeno 61 candele giornaliere complete e almeno il 5% fra minimo
  e massimo nel mese (sotto: agganciata a una valuta o a un bene). Spareggio alfabetico.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal

from ..data.source import Candle

BASKET_SIZE = 10
PREFILTER = 50
MIN_DAYS = 61
EXCLUDED = {"WBTC", "WBETH", "BETH", "PAXG"}
LEVERAGED = re.compile(r".+(UP|DOWN|BULL|BEAR)$")
PEG_RANGE = Decimal("1.05")


def month_of(d: date) -> date:
    return d.replace(day=1)


def prev_month(d: date) -> date:
    m = month_of(d) - timedelta(days=1)
    return m.replace(day=1)


def excluded(pair: str) -> bool:
    base = pair.split("/")[0]
    return base in EXCLUDED or bool(LEVERAGED.match(base))


def candidates(volumes_24h: dict[str, Decimal], quote: str) -> list[str]:
    """Le prime PREFILTER monete in `quote` per volume a 24 ore, senza le escluse."""
    pairs = sorted((s for s in volumes_24h if s.endswith("/" + quote)), key=lambda s: (-volumes_24h[s], s))
    return [s for s in pairs if not excluded(s)][:PREFILTER]


def choose_basket(day: date, tickers: dict[str, Decimal], daily: dict[str, list[Candle]],
                  size: int = BASKET_SIZE) -> list[dict]:
    """Le `size` monete con piu volume nel mese prima di `day`, con le esclusioni. Funzione pura."""
    prev = prev_month(day)
    rows = []
    for pair, candles in daily.items():
        if excluded(pair):
            continue
        done = [c for c in candles if c.complete and c.open_time.date() < day]
        month = [c for c in done if month_of(c.open_time.date()) == prev]
        if len(done) < MIN_DAYS or not month:
            continue
        hi, lo = max(c.high for c in month), min(c.low for c in month)
        if lo <= 0 or hi / lo < PEG_RANGE:
            continue  # agganciata a una valuta o a un bene
        rows.append({"pair": pair, "volume": sum((c.close * c.volume for c in month), Decimal(0))})
    rows.sort(key=lambda r: (-r["volume"], r["pair"]))
    return rows[:size]
