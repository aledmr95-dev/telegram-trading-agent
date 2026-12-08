"""Gemelli casuali del backtest, calcolati a fine lancio su tutto il periodo, al minuto.

Il metro e cambiato dopo il primo risultato (8/12/2026), e il report lo dichiara. Prima il gemello
entrava a caso nei 7 giorni prima del trade, con chiusure orarie: sfavoriva le strategie di momentum
(entravano dopo un rialzo, il gemello prima) e per i trade sotto l'ora misurava solo le fee.
Ora ogni trade ha un gemello che entra in un minuto a caso di tutto il periodo, sulla stessa moneta,
e resta dentro per la stessa durata, arrotondata al minuto. Fee: maker all'entrata, taker all'uscita.

I trade aperti prima del periodo tenuto da parte prendono il gemello solo da prima (cosi il verdetto
finale ripete esattamente i numeri del lancio normale); quelli aperti dopo, solo da dopo.
"""

from __future__ import annotations

import math
import random
from array import array
from datetime import date, datetime, timedelta
from decimal import Decimal

SEED = "gemelli-v2"
MINUTE_MS = 60_000
MAX_SKIP = 5     # minuti mancanti scavalcati per trovare un prezzo
MAX_DRAWS = 20   # estrazioni ripetute se entrata o uscita cadono in un buco


class MinutePrices:
    """Prezzo d'apertura di ogni minuto per moneta, raccolto durante la simulazione (circa 10 MB per moneta
    ogni due anni e mezzo)."""

    def __init__(self) -> None:
        self.base: dict[str, int] = {}
        self.opens: dict[str, array] = {}

    def add(self, pair: str, t_ms: int, price: float) -> None:
        base = self.base.setdefault(pair, t_ms)
        a = self.opens.setdefault(pair, array("d"))
        i = (t_ms - base) // MINUTE_MS
        if i < 0:
            return
        if i < len(a):
            a[i] = price
            return
        if i > len(a):
            a.extend([math.nan] * (i - len(a)))
        a.append(price)

    def index(self, pair: str, t: datetime) -> int | None:
        if pair not in self.base:
            return None
        return (int(t.timestamp() * 1000) - self.base[pair]) // MINUTE_MS

    def price(self, pair: str, i: int) -> float | None:
        """Prezzo al minuto i, o al primo minuto valido entro MAX_SKIP."""
        a = self.opens.get(pair)
        if a is None:
            return None
        for j in range(max(i, 0), min(i + MAX_SKIP + 1, len(a))):
            if not math.isnan(a[j]):
                return a[j]
        return None


def _dt(d: date) -> datetime:
    from datetime import UTC

    return datetime(d.year, d.month, d.day, tzinfo=UTC)


def twin_return(prices: MinutePrices, trade: dict, start: datetime, end: datetime,
                maker_fee: float, taker_fee: float, seed: str = SEED) -> float | None:
    """Rendimento netto del gemello di un trade, con entrata a caso nel periodo [start, end)."""
    pair = trade["symbol"]
    opened, closed = datetime.fromisoformat(trade["opened_at"]), datetime.fromisoformat(trade["closed_at"])
    minutes = max(1, math.ceil((closed - opened) / timedelta(minutes=1)))
    lo, hi = prices.index(pair, start), prices.index(pair, end)
    if lo is None or hi is None:
        return None
    lo = max(lo, 0)
    hi -= minutes
    if hi <= lo:
        return None
    rng = random.Random(f"{seed}|{trade['trade_id']}")
    for _ in range(MAX_DRAWS):
        i = rng.randrange(lo, hi)
        entry, exit_ = prices.price(pair, i), prices.price(pair, i + minutes)
        if entry and exit_:
            return exit_ * (1 - taker_fee) / (entry * (1 + maker_fee)) - 1
    return None


def full_period_twins(trades: list[dict], prices: MinutePrices, start: date, end: date, holdout: date,
                      maker_fee: Decimal, taker_fee: Decimal) -> dict[str, float]:
    """trade_id -> rendimento del gemello. I trade senza gemello restano senza (non contano nei minimi)."""
    cut = holdout.isoformat()
    out = {}
    for t in trades:
        if t["opened_at"] < cut:
            a, b = _dt(start), _dt(min(end, holdout))
        else:
            a, b = _dt(holdout), _dt(end)
        r = twin_return(prices, t, a, b, float(maker_fee), float(taker_fee))
        if r is not None:
            out[t["trade_id"]] = r
    return out
