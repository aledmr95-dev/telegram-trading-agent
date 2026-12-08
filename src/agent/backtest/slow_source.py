"""Sorgente storica per le strategie lente (a pesi, una decisione al giorno).

Stessi eventi del live, ma solo quando servono, cosi sei anni di minuti girano in pochi minuti:

- alle 00:00 UTC la candela giornaliera chiusa di ieri, costruita dai minuti (complete se li ha
  tutti e 1440, come fa l'aggregatore dal vivo): e quella che le strategie usano per decidere;
- il minuto 00:04 con il book alla chiusura per ogni moneta (prezzi freschi per la decisione) e il
  minuto 00:05 con il percorso completo: da li parte la decisione delle 00:05;
- un minuto con il percorso completo (apertura, poi minimo e massimo nell'ordine peggiore, poi
  chiusura, con un book e uno scambio a ogni punto), per TUTTE le monete del minuto, quando su una
  moneta c'e qualcosa da eseguire (un acquisto o una vendita in attesa, oppure uno stop raggiunto dal
  bid al minimo del minuto: minimo x (1 - meta spread), lo stesso bid con cui il broker lo esegue)
  o quando i prezzi del minuto cambiano i conti del rischio (un nuovo massimo del patrimonio o di una
  strategia, oppure un limite di perdita toccato, contando insieme minimi e massimi di tutte le monete
  e la chiusura del minuto prima);
- negli altri minuti nulla, tranne il book alla chiusura dell'ultimo minuto di ogni ora, che
  valorizza il portafoglio.

Prima di ogni evento mandato (e a mezzanotte e a ogni ora) il motore riceve in silenzio la chiusura
dell'ultimo minuto letto delle monete saltate (`sync`): come nella corsa completa, patrimonio, quantita,
massimi e inizio del giorno non usano mai prezzi vecchi di ore.

Saltare gli altri minuti non cambia ne gli ordini ne i limiti ne i massimi: `full=True` manda ogni minuto
con il percorso completo, per verificarlo (tests/test_backtest_lenti.py). I minuti saltati si contano nel
report, e cosi le giornate incomplete.

Lo storico (`history`) fa la parte dello storico giornaliero dell'exchange: una candela per ogni giorno finito
con almeno un minuto nell'archivio, anche se ne mancano alcuni, come la candela di 1 giorno che Binance da per
quel giorno. Dal vivo, quando la candela fatta dai minuti e incompleta, il motore rifa la serie da li prima di
decidere (`_refresh_daily`); qui succede lo stesso. Prima (corsa 1 dell'8/12/2026) lo storico dava solo il
riscaldamento e voleva tutti i 1440 minuti: un solo minuto mancante nell'archivio fermava la moneta per 200
giorni, mentre l'agente vero l'avrebbe rifatta subito.
"""

from __future__ import annotations

import heapq
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from ..data.source import BookTop, Candle, MarketEvent, Trade
from .data import Minute
from .source import Clock, _tagged, default_spread

# Versione della sorgente, scritta in ogni report: la corsa 1 dell'8/12/2026 girava con la versione prima
# (storico senza i giorni della corsa e senza i giorni con minuti mancanti).
SOURCE_VERSION = "2026-12-08-storico-giornaliero"

DAY_MS = 86_400_000
HOUR_MS = 3_600_000
MIN_MS = 60_000
PRE_DECISION, DECISION = 4 * MIN_MS, 5 * MIN_MS  # minuti 00:04 e 00:05 del giorno


def _dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


@dataclass
class _Day:
    start: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal = Decimal(0)
    minutes: int = 0

    def add(self, m: Minute) -> None:
        self.high, self.low, self.close = max(self.high, m.high), min(self.low, m.low), m.close
        self.volume += m.volume
        self.minutes += 1

    def candle(self, pair: str, exchange: bool = False) -> Candle:
        """Candela del giorno: dai minuti (completa se li ha tutti) o come nello storico dell'exchange, che
        da la candela di un giorno finito anche se nell'archivio mancano dei minuti."""
        return Candle(pair, "1d", _dt(self.start), self.open, self.high, self.low, self.close, self.volume,
                      True, complete=exchange or self.minutes == 1440)


def daily_candles(pair: str, stream: Iterable[Minute], until: int | None = None) -> list[Candle]:
    """Storico giornaliero da una sequenza di minuti, come lo darebbe l'exchange: una candela chiusa e
    completa per ogni giorno finito (seguito da un altro giorno, o finito entro `until`) con almeno un minuto.
    L'ultimo giorno, se non si sa che e finito, conta solo con tutti i 1440 minuti."""
    out, day = [], None
    for m in stream:
        start = m.t - m.t % DAY_MS
        if day is not None and day.start != start:
            out.append(day.candle(pair, exchange=True))
            day = None
        if day is None:
            day = _Day(start, m.open, m.high, m.low, m.close)
        day.add(m)
    if day is not None and (day.minutes == 1440 or (until is not None and day.start + DAY_MS <= until)):
        out.append(day.candle(pair, exchange=True))
    return out


@dataclass
class Stats:
    minutes: int = 0       # minuti letti
    detailed: int = 0      # minuti con il percorso completo
    first: int | None = None
    last: int | None = None
    days: dict[str, int] = field(default_factory=dict)  # giorni con candela, per moneta
    per_pair: dict[str, int] = field(default_factory=dict)  # minuti letti, per moneta
    risk: int = 0          # minuti mandati per i conti del rischio (massimi, limiti di perdita)
    incomplete: dict[str, int] = field(default_factory=dict)  # giornate con minuti mancanti, per moneta


class SlowSource:
    def __init__(
        self,
        streams: dict[str, Callable[[], Iterator[Minute]]],
        warm: dict[str, Callable[[], Iterable[Minute]]],
        clock: Clock,
        busy: Callable[[str], bool] = lambda pair: False,
        stop_at_risk: Callable[[str, Decimal], bool] = lambda pair, low: False,
        on_day: Callable[[date], None] = lambda d: None,
        on_hour: Callable[[datetime], None] = lambda t: None,
        spread: dict[str, Decimal] | None = None,
        risk: Callable[[dict[str, Decimal], dict[str, Decimal]], tuple[bool, bool]] = lambda lows, highs: (False, False),
        full: bool = False,
        waiting: Callable[[], bool] = lambda: False,
        sync: Callable[[list[BookTop]], None] = lambda books: None,
        warm_until: int | None = None,
    ):
        self.pairs = sorted(streams)
        self.waiting = waiting  # la decisione di oggi (o un suo acquisto) aspetta un prezzo fresco
        # Prezzi dei minuti saltati, messi al motore in silenzio prima di ogni evento: nella corsa completa le
        # monete hanno sempre la chiusura del minuto prima, e cosi patrimonio, quantita, massimi e inizio del
        # giorno non usano mai prezzi vecchi di ore. Silenzio sicuro: in quei minuti il conto del rischio
        # (minimi e massimi di tutte le monete insieme) non tocca nulla e non c'e niente da eseguire.
        self.sync = sync
        self.streams, self.warm, self.clock = streams, warm, clock
        self.warm_until = warm_until  # fine del riscaldamento (ms): i giorni prima sono finiti
        self.busy, self.stop_at_risk, self.on_day, self.on_hour = busy, stop_at_risk, on_day, on_hour
        self.risk, self.full = risk, full
        self.spread = {p: (spread or {}).get(p, default_spread(p)) for p in self.pairs}
        self.stats = Stats()
        # chiusure giornaliere dello storico, per data di apertura della candela (nota alle 00:00 del giorno dopo)
        self.closes: dict[str, dict[date, Decimal]] = {p: {} for p in self.pairs}
        self._warm_cache: dict[str, list[Candle]] = {}
        self._past: dict[str, list[Candle]] = {p: [] for p in self.pairs}  # giorni della corsa gia finiti
        self._last_close: dict[str, tuple[int, Decimal]] = {}  # ultimo minuto letto (inizio, chiusura), anche se non mandato
        self._synced: dict[str, tuple[int, Decimal]] = {}  # ultimo prezzo che il motore conosce, per moneta

    # --- storico iniziale ---------------------------------------------------------------

    async def history(self, pair: str, interval: str, limit: int) -> list[Candle]:
        """Storico giornaliero dell'exchange fino a ieri: riscaldamento piu i giorni della corsa gia finiti."""
        if interval != "1d":
            return []
        if pair not in self._warm_cache:
            self._warm_cache[pair] = daily_candles(pair, self.warm[pair]() if pair in self.warm else (),
                                                   self.warm_until)
            for c in self._warm_cache[pair]:
                self.closes[pair][c.open_time.date()] = c.close
        return (self._warm_cache[pair] + self._past.get(pair, []))[-limit:]

    # --- eventi -------------------------------------------------------------------------

    def _book(self, pair: str, p: Decimal, ts: datetime) -> BookTop:
        size, half = Decimal("1000000"), self.spread[pair] / 2
        return BookTop(pair, p * (1 - half), size, p * (1 + half), size, ts)

    def low_bid(self, pair: str, m: Minute) -> Decimal:
        """Bid al minimo del minuto, come nel book simulato: e quello che fa scattare uno stop."""
        return m.low * (1 - self.spread[pair] / 2)

    def _full(self, pair: str, m: Minute) -> list[MarketEvent]:
        t = _dt(m.t)
        mid = (m.low, m.high) if self.stop_at_risk(pair, self.low_bid(pair, m)) else (m.high, m.low)
        qty, out = m.volume / 4, []
        for i, p in enumerate((m.open, *mid, m.close)):
            ts = t + timedelta(seconds=(0, 20, 40, 59)[i])
            out += [self._book(pair, p, ts), Trade(pair, p, qty, False, ts)]
        return out

    def _sync(self) -> None:
        if self.full:
            return
        books = [self._book(p, c, _dt(t + MIN_MS) - timedelta(seconds=1)) for p, (t, c) in sorted(self._last_close.items())
                 if self._synced.get(p) != (t, c)]
        if books:
            self._synced.update({p: self._last_close[p] for p in (b.symbol for b in books)})
            self.sync(books)

    def _flush(self, batch: list[MarketEvent]) -> Iterator[MarketEvent]:
        """Gli eventi di tutte le monete nello stesso minuto, in ordine di tempo (stabile per moneta)."""
        for ev in sorted(batch, key=lambda e: e.ts):
            self.clock.t = ev.ts
            yield ev

    async def events(self) -> AsyncIterator[MarketEvent]:
        merged = heapq.merge(*(_tagged(p, self.streams[p]()) for p in self.pairs), key=lambda x: (x[0], x[1]))
        days: dict[str, _Day] = {}
        current_day: int | None = None
        last_hour: int | None = None
        batch: list[tuple[str, Minute]] = []
        batch_t: int | None = None
        st = self.stats
        for t_ms, pair, m in merged:
            if t_ms != batch_t:
                for ev in self._flush(self._plan(batch, batch_t, current_day)):
                    yield ev
                batch, batch_t = [], t_ms
                day_start = t_ms - t_ms % DAY_MS
                if day_start != current_day:
                    # Mezzanotte: prima le candele chiuse di ieri, poi la fotografia del giorno.
                    self._sync()
                    self.clock.t = _dt(day_start)
                    for c in self._close_days(days, day_start):
                        yield c
                    current_day = day_start
                    self.on_day(_dt(day_start).date())
                hour = t_ms - t_ms % HOUR_MS
                if hour != last_hour:
                    last_hour = hour
                    self._sync()
                    self.clock.t = _dt(hour)
                    self.on_hour(_dt(hour))
            d = days.get(pair)
            if d is None:
                days[pair] = d = _Day(current_day, m.open, m.high, m.low, m.close)
            d.add(m)
            st.minutes += 1
            st.per_pair[pair] = st.per_pair.get(pair, 0) + 1
            st.first = t_ms if st.first is None else st.first
            st.last = t_ms
            batch.append((pair, m))
        for ev in self._flush(self._plan(batch, batch_t, current_day)):
            yield ev
        if current_day is not None:
            self.clock.t = _dt(current_day + DAY_MS)
            for c in self._close_days(days, current_day + DAY_MS):
                yield c

    def _plan(self, batch: list[tuple[str, Minute]], t_ms: int | None, day: int | None) -> list[MarketEvent]:
        """Eventi dei minuti dello stesso istante, decisi dopo che il motore ha visto quelli prima."""
        if not batch or t_ms is None or day is None:
            return []
        out = self._plan_minute(batch, t_ms, t_ms - day)
        if out:
            self._sync()  # prima degli eventi di questo minuto, i prezzi del minuto prima
            for ev in out:
                if isinstance(ev, BookTop):
                    self._synced.pop(ev.symbol, None)  # il motore vedra questo prezzo, non quello sincronizzato
        for pair, m in batch:
            self._last_close[pair] = (m.t, m.close)
        return out

    def _plan_minute(self, batch: list[tuple[str, Minute]], t_ms: int, in_day: int) -> list[MarketEvent]:
        st, out = self.stats, []
        t = _dt(t_ms)
        # Se mancano i minuti delle 00:04 e 00:05, la decisione aspetta: si manda il primo minuto che arriva,
        # come farebbe la corsa completa (non quello di fine ora). Codex PR 23 N2.
        wait = in_day > DECISION and self.waiting()
        detailed = self.full or in_day == DECISION or wait or any(
            self.busy(pair) or self.stop_at_risk(pair, self.low_bid(pair, m)) for pair, m in batch)
        risky = False
        if not detailed:
            # tutte le monete del minuto insieme: il conto del rischio e congiunto
            # con anche la chiusura del minuto prima: il motore passa da li ai prezzi di questo minuto
            prev = {p: self._last_close[p][1] for p, _ in batch if p in self._last_close}
            low_hit, high_hit = self.risk({p: min(m.low, prev.get(p, m.low)) for p, m in batch},
                                          {p: max(m.high, prev.get(p, m.high)) for p, m in batch})
            risky = low_hit or high_hit
        if detailed or risky:
            # Un minuto che conta si manda per intero per TUTTE le monete, come nella corsa completa: patrimonio,
            # quantita e massimi usano anche i prezzi delle altre monete. Revisore PR 23 (B).
            for pair, m in batch:
                st.detailed += 1
                st.risk += risky
                out += self._full(pair, m)
            return out
        if in_day == PRE_DECISION or (t_ms + MIN_MS) % HOUR_MS == 0:
            out += [self._book(pair, m.close, t + timedelta(seconds=59)) for pair, m in batch]
        return out

    def _close_days(self, days: dict[str, _Day], before: int) -> list[Candle]:
        out = []
        for p in sorted(days):
            if days[p].start < before:
                day = days.pop(p)
                c = day.candle(p)
                # Il giorno e finito: lo storico dell'exchange ne ha la candela anche se nell'archivio mancano
                # dei minuti, e il benchmark usa la stessa chiusura che la strategia trova dopo la ricostruzione.
                self._past.setdefault(p, []).append(day.candle(p, exchange=True))
                self.closes[p][c.open_time.date()] = c.close
                if not c.complete:
                    self.stats.incomplete[p] = self.stats.incomplete.get(p, 0) + 1
                self.stats.days[p] = self.stats.days.get(p, 0) + 1
                out.append(c)
        return out
