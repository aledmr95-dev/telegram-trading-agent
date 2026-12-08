"""Serie di chiusure giornaliere per le strategie a pesi, con le regole comuni del documento.

- Solo candele giornaliere chiuse; quella del giorno t (chiusa alle 00:00 UTC del giorno dopo) e inclusa.
- SMA_N: media semplice delle ultime N chiusure, C_t inclusa.
- EMA_N: fattore 2/(N+1), partendo dalla SMA delle prime N chiusure.
- sigma_N: deviazione standard campionaria (divisore N-1) degli ultimi N rendimenti logaritmici
  giornalieri ln(C_t / C_t-1), per la radice di 365. Con meno di N rendimenti: None (peso zero).

Una candela di un giorno gia visto si ignora (lo storico iniziale e il ripasso possono ripeterla).
Una candela incompleta (minuti mancanti, per esempio PC acceso a meta giornata) non entra e non segna il
giorno come visto: la chiusura vera puo ancora arrivare dallo storico dell'exchange. Se manca un giorno
intero, `gap(n)` lo dice per le finestre che lo attraversano: le strategie lasciano la moneta com'e
finche la finestra non e di nuovo continua (o finche il motore non ricostruisce la serie dallo storico).
Dopo un giorno mancante le EMA ripartono da zero (di nuovo dalla SMA delle prime N chiusure): un'EMA che
salta una chiusura si porterebbe dietro l'errore anche dopo che la finestra e tornata continua.
"""

from __future__ import annotations

from collections import deque
from datetime import date, timedelta
from decimal import Decimal

from ..data.source import Candle
from .indicators import EMA, Window

ZERO = Decimal(0)
SQRT_365 = Decimal(365).sqrt()


class DailySeries:
    def __init__(self, keep: int = 400, ema_periods: tuple[int, ...] = (), ema_lookback: int = 10):
        self.closes: deque[Decimal] = deque(maxlen=keep)
        self.days: deque[date] = deque(maxlen=keep)  # giorno di ogni chiusura, per vedere i buchi
        self.last_day: date | None = None   # giorno dell'ultima candela (data di apertura)
        self.first_day: date | None = None  # primo giorno visto (quotazione, se lo storico parte da li)
        self._ema_periods, self._ema_lookback = ema_periods, ema_lookback
        self._reset_ema()

    def _reset_ema(self) -> None:
        self._ema = {n: EMA(n) for n in self._ema_periods}
        self._ema_hist = {n: Window(self._ema_lookback) for n in self._ema_periods}

    def add(self, c: Candle) -> bool:
        day = c.open_time.date()
        if not c.closed or not c.complete:
            return False  # giornata con minuti mancanti: non e la chiusura vera
        if self.last_day is not None and day <= self.last_day:
            return False
        if self.first_day is None:
            self.first_day = day
        if self.last_day is not None and day != self.last_day + timedelta(days=1):
            self._reset_ema()  # buco: l'EMA riparte dalle chiusure dopo
        self.last_day = day
        self.days.append(day)
        self.closes.append(c.close)
        for n, e in self._ema.items():
            self._ema_hist[n].push(e.update(c.close))
        return True

    def gap(self, n: int) -> bool:
        """C'e un giorno mancante fra le ultime n chiusure (n = chiusure che servono: 200 per la SMA200,
        31 per 30 rendimenti). Un buco subito prima di quelle n non conta."""
        k = min(n, len(self.days))
        return k > 1 and self.days[-1] - self.days[-k] != timedelta(days=k - 1)

    def close(self, ago: int = 0) -> Decimal | None:
        return self.closes[-1 - ago] if ago < len(self.closes) else None

    def sma(self, n: int) -> Decimal | None:
        if len(self.closes) < n:
            return None
        return sum((self.closes[-1 - i] for i in range(n)), ZERO) / n

    def ema(self, n: int, ago: int = 0) -> Decimal | None:
        return self._ema_hist[n].ago(ago)

    def sigma(self, n: int) -> Decimal | None:
        """Volatilita annua dagli ultimi n rendimenti logaritmici (servono n+1 chiusure)."""
        if len(self.closes) < n + 1:
            return None
        cl = [self.closes[-1 - i] for i in range(n + 1)][::-1]
        rets = [(cl[i] / cl[i - 1]).ln() for i in range(1, n + 1)]
        mean = sum(rets, ZERO) / n
        var = sum(((r - mean) ** 2 for r in rets), ZERO) / (n - 1)
        return var.sqrt() * SQRT_365
