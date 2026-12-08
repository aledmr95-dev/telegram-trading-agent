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
METRIC = "gemelli-v2: minuto a caso su tutto il periodo, stessa durata"
MINUTE_MS = 60_000
MAX_DRAWS = 50   # estrazioni ripetute se entrata o uscita cadono in un minuto mancante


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
        """Prezzo d'apertura esattamente al minuto i (None se manca): niente salti oltre i bordi."""
        a = self.opens.get(pair)
        if a is None or not 0 <= i < len(a) or math.isnan(a[i]):
            return None
        return a[i]

    def time(self, pair: str, i: int) -> datetime:
        from datetime import UTC

        return datetime.fromtimestamp((self.base[pair] + i * MINUTE_MS) / 1000, tz=UTC)


def _dt(d: date) -> datetime:
    from datetime import UTC

    return datetime(d.year, d.month, d.day, tzinfo=UTC)


def twin_return(prices: MinutePrices, trade: dict, start: datetime, end: datetime,
                maker_fee: float, taker_fee: float, seed: str = SEED) -> dict | None:
    """Gemello di un trade, con entrata a caso nel periodo [start, end): entrata e uscita sono minuti
    presenti nei dati e dentro il periodo (l'uscita cade prima di `end`)."""
    pair = trade["symbol"]
    opened, closed = datetime.fromisoformat(trade["opened_at"]), datetime.fromisoformat(trade["closed_at"])
    minutes = max(1, math.ceil((closed - opened) / timedelta(minutes=1)))
    lo, hi = prices.index(pair, start), prices.index(pair, end)
    if lo is None or hi is None:
        return None
    lo = max(lo, 0)
    hi -= minutes  # l'uscita (i + minutes) resta prima di `end`
    if hi <= lo:
        return None
    key = f"{seed}|{trade['trade_id']}"
    rng = random.Random(key)
    for _ in range(MAX_DRAWS):
        i = rng.randrange(lo, hi)
        entry, exit_ = prices.price(pair, i), prices.price(pair, i + minutes)
        if entry and exit_:
            ret = exit_ * (1 - taker_fee) / (entry * (1 + maker_fee)) - 1
            return {"trade_id": trade["trade_id"], "symbol": pair, "seed": key, "metric": METRIC,
                    "entry_time": prices.time(pair, i).isoformat(),
                    "exit_time": prices.time(pair, i + minutes).isoformat(),
                    "entry_price": entry, "exit_price": exit_, "return_pct": ret}
    return None


def full_period_twins(trades: list[dict], prices: MinutePrices, start: date, end: date, holdout: date,
                      maker_fee: Decimal, taker_fee: Decimal) -> dict[str, dict]:
    """trade_id -> gemello (istanti, prezzi, seme, rendimento). I trade senza gemello restano senza
    (non contano nei minimi)."""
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


def calibrate(prices: MinutePrices, trades: list[dict], start: date, end: date, maker_fee: Decimal,
              taker_fee: Decimal, n: int = 200, n_perm: int = 1000, p_max: float = 0.10) -> dict | None:
    """Prova del p-value a blocchi settimanali su strategie finte senza vantaggio.

    Ogni strategia finta ha gli stessi trade della vera (monete, durate, distanza fra un trade e
    l'altro), spostati tutti insieme di un tempo a caso dentro il periodo: tengono gli ammassi della
    strategia vera ma non le sue scelte di tempo. Ognuno ha il suo gemello come quelli veri. Se il test
    fosse ben tarato, p < 10% uscirebbe in circa il 10% delle prove. `threshold` e il 10° percentile dei
    p delle prove: la soglia che sui dati di questo lancio da davvero il 10% di falsi positivi.
    """
    from ..metrics import block_permutation_p_value, week_of

    if len(trades) < 2:
        return None
    a, b = _dt(start), _dt(end)
    span = int((b - a) / timedelta(minutes=1))
    first = min(datetime.fromisoformat(t["opened_at"]) for t in trades)
    mk, tk = float(maker_fee), float(taker_fee)
    pvals = []
    for k in range(n):
        rng = random.Random(f"calibrazione|{k}")
        offset = timedelta(minutes=rng.randrange(span))
        weeks: dict[tuple[int, int], list[float]] = {}
        for t in trades:
            opened = datetime.fromisoformat(t["opened_at"])
            closed = datetime.fromisoformat(t["closed_at"])
            fake_open = a + (opened - first + offset) % (b - a)  # spostato e riavvolto dentro il periodo
            minutes = max(1, math.ceil((closed - opened) / timedelta(minutes=1)))
            i = prices.index(t["symbol"], fake_open)
            if i is None:
                continue
            entry, exit_ = prices.price(t["symbol"], i), prices.price(t["symbol"], i + minutes)
            if not entry or not exit_ or fake_open + timedelta(minutes=minutes) >= b:
                continue
            fake_ret = exit_ * (1 - tk) / (entry * (1 + mk)) - 1
            fake = {**t, "trade_id": f"{t['trade_id']}|finta{k}", "opened_at": fake_open.isoformat(),
                    "closed_at": (fake_open + timedelta(minutes=minutes)).isoformat()}
            twin = twin_return(prices, fake, a, b, mk, tk)
            if twin is None:
                continue
            weeks.setdefault(week_of(fake["opened_at"]), []).append(fake_ret - twin["return_pct"])
        p = block_permutation_p_value(list(weeks.values()), n_perm=n_perm, seed=k)
        if p is not None:
            pvals.append(p)
    if len(pvals) < 20:
        return None
    pvals.sort()
    return {"tests": len(pvals), "false_positive": sum(1 for p in pvals if p < p_max) / len(pvals),
            "threshold": pvals[int(len(pvals) * p_max)]}
