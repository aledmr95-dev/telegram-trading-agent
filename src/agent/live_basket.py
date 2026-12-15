"""C3-v1 dal vivo: il paniere a rotazione e le rotture dei massimi sulle candele giornaliere di Binance.

La logica e quella congelata (`strategies/breakout_basket.py` e `strategies/rotating_basket.py`, nell'impronta del
registro prove): questo modulo le da solo i dati, come faceva il backtest, e non decide nulla.

- I dati sono le candele giornaliere ufficiali di tutte le coppie spot in USDT (non quelle costruite dal flusso a
  1 minuto): il paniere guarda il volume di tutte le monete, non solo di quelle seguite.
- All'avvio si scaricano gli ultimi HISTORY_DAYS giorni di ogni coppia e la data di quotazione (per la regola dei
  365 giorni; le date restano in un file in data/, cosi ai riavvii servono solo quelle nuove). Poi si ripercorrono
  i giorni in ordine, come nel backtest: candele del giorno a tutte le monete, poi il passo della strategia.
  Si comincia a fare passi dopo STEP_AFTER giorni (servono 121 chiusure ai sotto-sistemi); gli stop attivi da
  piu di HISTORY_DAYS - STEP_AFTER giorni (circa 13 mesi) non si ricostruiscono, ma una rottura nuova li rifa.
- Ogni giorno, dopo la mezzanotte UTC, si scarica la candela di ieri di ogni coppia e si fa il passo di ieri:
  paniere e stop sono pronti prima della decisione delle 00:05, e il motore segue in tempo le monete nuove.
- Una coppia che non risponde dopo ROUNDS giri si salta quel giorno (come una moneta senza la candela: niente
  paniere, stop fermi). Finche il passo di ieri non e fatto la strategia non da pesi: le posizioni restano.

Il lavoro di rete gira in un compito a parte: il motore non si ferma mentre scarica.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .data.source import Candle
from .strategies.breakout_basket import BreakoutBasket
from .strategies.rotating_basket import excluded

log = logging.getLogger("agent.paniere")

HISTORY_DAYS = 520
STEP_AFTER = 125
ROUNDS = 3
ROUND_WAIT_S = 20
RETRY_AFTER_S = 300  # dopo un caricamento fallito si riprova al massimo ogni 5 minuti (niente raffiche all'exchange)
PARALLEL = 4
FIRST_DAYS_FILE = Path("data") / "paniere_quotazioni.json"

Row = tuple[datetime, Decimal, Decimal, Decimal, Decimal, Decimal]


def _midnight(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


class LiveBasket:
    """Adattatore dal vivo di BreakoutBasket (C3-v1). Il motore lo tratta come una strategia a pesi."""

    interval = "1d"
    rotating = True  # monete seguite decise dal paniere, non da config.toml

    def __init__(self, inner: BreakoutBasket | None = None, fetcher=None, quote: str = "USDT",
                 first_days_file: Path | None = FIRST_DAYS_FILE, sleep: Callable = asyncio.sleep,
                 monotonic: Callable[[], float] = time.monotonic):
        self.inner = inner or BreakoutBasket()
        self.name, self.version = self.inner.name, self.inner.version
        self.symbols: tuple[str, ...] = ()  # nessuno storico dal motore: i dati li porta questo modulo
        self.fetcher = fetcher
        self.quote = quote
        self._file = first_days_file
        self._sleep = sleep
        self.first: dict[str, date] = self._load_first()
        self.fed: dict[str, date] = {}       # ultimo giorno dato alla strategia, per coppia
        self.dropped: set[str] = set()        # coppie rifiutate dall'exchange (simbolo non valido)
        self.skipped: dict[date, list[str]] = {}  # coppie saltate perche non rispondevano, per giorno
        self._task: asyncio.Task | None = None
        self._task_day: date | None = None
        self._monotonic = monotonic
        self._failed_at: float | None = None

    # --- contratto della strategia ---------------------------------------------------

    def warmup(self, candles) -> None:
        pass

    def on_candle(self, candle, has_position) -> list:
        return []  # le candele costruite dal flusso dal vivo non entrano: si usano quelle ufficiali

    def ready(self, day: date) -> bool:
        return self.inner.stepped == day - timedelta(days=1)

    def stale(self, day: date) -> set[str]:
        return set() if self.ready(day) else {"paniere"}

    def live_symbols(self) -> tuple[str, ...]:
        """Monete da seguire dal vivo: il paniere dell'ultimo passo e quelle con un sotto-sistema attivo."""
        return tuple(sorted(set(self.inner.basket) | set(self.inner.stops)))

    def targets(self, day: date, current: dict[str, Decimal]):
        if not self.ready(day):
            return []  # passo di ieri non fatto: nessun peso, le posizioni restano come sono
        return self.inner.targets(day, current)

    def prepare(self, day: date) -> None:
        """Avvia (se serve) lo scarico delle candele fino a ieri e il passo di ieri. Non aspetta."""
        if self.ready(day) or self.fetcher is None:
            return
        if self._task is not None and not self._task.done():
            return
        if self._failed_at is not None and self._monotonic() - self._failed_at < RETRY_AFTER_S:
            return  # ultimo tentativo fallito da poco (rete, 429/5xx): si aspetta prima di riprovare
        self._task_day = day
        self._task = asyncio.create_task(self._guarded(day), name="paniere-c3")

    async def _guarded(self, day: date) -> None:
        try:
            await self.load(day)
            self._failed_at = None
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - un errore di rete non deve fermare il motore: si riprova
            self._failed_at = self._monotonic()
            log.exception("paniere C3: dati del %s non pronti, riprovo", day - timedelta(days=1))

    # --- dati ----------------------------------------------------------------------

    async def load(self, day: date) -> None:
        """Candele giornaliere fino a ieri (t) di tutte le coppie, poi i passi della strategia fino a t."""
        t = day - timedelta(days=1)
        pairs = sorted(p for p in await self.fetcher.tickers(self.quote) if p not in self.dropped)
        start = t - timedelta(days=HISTORY_DAYS - 1)
        await self._first_days([p for p in pairs if p not in self.first])
        rows: dict[str, list[Row]] = {}
        todo = [p for p in pairs if self.fed.get(p, start - timedelta(days=1)) < t]
        for attempt in range(ROUNDS):
            failed = await self._fetch_all(todo, start, t, rows)
            if not failed:
                break
            todo = failed
            if attempt + 1 < ROUNDS:
                await self._sleep(ROUND_WAIT_S)
        else:
            self.skipped[t] = sorted(todo)
            log.warning("paniere C3: %d coppie senza la candela del %s (saltate): %s", len(todo), t,
                        ", ".join(sorted(todo)[:20]))
        first_load = self.inner.stepped is None
        self._feed(rows, start, t)
        if first_load:
            known = {x.split("/")[0] for x in self.inner.book.rows}
            out = sorted(x for x in self.inner.book.rows if excluded(x, known))
            log.info("paniere C3: %d coppie, escluse per regola (stable, avvolte, a leva) %d: %s",
                     len(self.inner.book.rows), len(out), ", ".join(out))

    async def _first_days(self, pairs: list[str]) -> None:
        if not pairs:
            return
        sem = asyncio.Semaphore(PARALLEL)

        async def one(pair: str) -> None:
            async with sem:
                try:
                    first = await self.fetcher.first_day(pair, "1d")
                except Exception as exc:  # noqa: BLE001
                    if _bad_symbol(exc):
                        self.dropped.add(pair)
                    return
            if first is not None:
                self.first[pair] = first

        await asyncio.gather(*(one(p) for p in pairs))
        self._save_first()

    async def _fetch_all(self, pairs: list[str], start: date, t: date, rows: dict[str, list[Row]]) -> list[str]:
        sem = asyncio.Semaphore(PARALLEL)
        failed: list[str] = []

        async def one(pair: str) -> None:
            since = max(start, self.fed.get(pair, start - timedelta(days=1)) + timedelta(days=1))
            async with sem:
                try:
                    got = await self.fetcher.candles_between(pair, "1d", _midnight(since),
                                                             _midnight(t + timedelta(days=1)))
                except Exception as exc:  # noqa: BLE001
                    if _bad_symbol(exc):
                        self.dropped.add(pair)
                    else:
                        failed.append(pair)
                    return
            rows[pair] = [(c.open_time, c.open, c.high, c.low, c.close, c.volume)
                          for c in got if c.closed and c.open_time.date() <= t]

        await asyncio.gather(*(one(p) for p in pairs))
        return sorted(failed)

    def _feed(self, rows: dict[str, list[Row]], start: date, t: date) -> None:
        """Giorno per giorno, in ordine: candele del giorno a tutte le monete, poi il passo (come il backtest)."""
        book = self.inner.book
        for pair, first in self.first.items():
            book.first.setdefault(pair, first)  # data di quotazione vera, non il primo giorno scaricato
        by_day: dict[date, list[tuple[str, Row]]] = {}
        for pair, rs in rows.items():
            for r in rs:
                by_day.setdefault(r[0].date(), []).append((pair, r))
        rows.clear()
        step_from = start + timedelta(days=STEP_AFTER)
        d = min(by_day, default=t)
        if self.inner.stepped is not None:
            d = min(d, self.inner.stepped + timedelta(days=1))
        while d <= t:
            for pair, (ot, o, h, lo, c, v) in sorted(by_day.pop(d, []), key=lambda x: x[0]):
                if pair not in book.first:
                    book.first[pair] = d  # data di quotazione non arrivata: il primo giorno visto
                self.inner.on_candle(Candle(pair, "1d", ot, o, h, lo, c, v, closed=True), None)
                self.fed[pair] = max(self.fed.get(pair, d), d)
            if d >= step_from and (self.inner.stepped is None or d > self.inner.stepped):
                self.inner.step(d)
            d += timedelta(days=1)

    # --- date di quotazione su disco ------------------------------------------------------

    def _load_first(self) -> dict[str, date]:
        if self._file is None or not self._file.exists():
            return {}
        try:
            raw = json.loads(self._file.read_text("utf-8"))
            return {str(k): date.fromisoformat(v) for k, v in raw.items()}
        except (ValueError, OSError, AttributeError):
            log.warning("paniere C3: %s illeggibile, riscarico le date di quotazione", self._file)
            return {}

    def _save_first(self) -> None:
        if self._file is None:
            return
        try:
            self._file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._file.with_suffix(".tmp")
            tmp.write_text(json.dumps({k: v.isoformat() for k, v in sorted(self.first.items())}), "utf-8")
            tmp.replace(self._file)
        except OSError:
            log.warning("paniere C3: date di quotazione non salvate in %s", self._file)


def _bad_symbol(exc: Exception) -> bool:
    """Risposta 400 dell'exchange: simbolo non valido (coppia tolta), inutile riprovare."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status == 400
