"""Dati storici pubblici per il backtest: archivio di Binance, senza chiavi.

Si scaricano una volta in data/storico/ (escluso da Git) e si controllano con i CHECKSUM
pubblicati dall'archivio. Servono:
- candele spot da 1 minuto (con il volume comprato dagli aggressori), per mese o per giorno;
- regolamenti del funding del perpetuo USDT, per mese; il mese in corso dal REST pubblico;
- open interest del perpetuo ogni 5 minuti (file "metrics" giornalieri).

Formato delle candele: dal 2025 l'archivio spot scrive gli istanti in microsecondi invece
che in millisecondi; il lettore li riconosce dalla grandezza.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import logging
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

log = logging.getLogger(__name__)

ARCHIVE = "https://data.binance.vision/data"
# Stesso archivio pubblico di Binance, servito direttamente dal suo contenitore: si usa solo se
# l'indirizzo principale non risponde (rete che lo blocca), con lo stesso controllo CHECKSUM.
MIRROR = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision/data"
FAPI = "https://fapi.binance.com/fapi/v1/fundingRate?symbol="
LISTING = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision?delimiter=/&prefix=data/spot/monthly/klines/"
ALLOWED = (ARCHIVE + "/spot/", ARCHIVE + "/futures/um/", MIRROR + "/spot/", MIRROR + "/futures/um/", FAPI, LISTING)
_SOURCE = {"base": ARCHIVE}  # dopo il primo rifiuto dell'indirizzo principale si resta sulla copia S3


def check_url(url: str) -> str:
    if not url.startswith(ALLOWED):
        raise ValueError(f"indirizzo non ammesso: {url}")
    return url


def spot(pair: str) -> str:
    base, quote = pair.split("/")
    return f"{base}{quote}"


def perp(pair: str) -> str:
    return f"{pair.split('/')[0]}USDT"


def _ms(x: str) -> int:
    v = int(x)
    return v // 1000 if v > 10**14 else v  # microsecondi -> millisecondi


def _to_dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def months(start: date, end: date) -> list[date]:
    """Primo giorno di ogni mese che tocca [start, end)."""
    out, d = [], date(start.year, start.month, 1)
    while d < end:
        out.append(d)
        d = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return out


def days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days)]


@dataclass(frozen=True)
class Remote:
    url: str
    path: Path
    optional: bool = False  # se manca (404) si ripiega su un'altra forma


# --- piano dei file ------------------------------------------------------------------------


class Archive:
    def __init__(self, root: Path, today: date):
        self.root = root
        self.today = today  # i file giornalieri esistono fino a ieri

    def _local(self, url: str) -> Path:
        return self.root / url.removeprefix(ARCHIVE + "/")

    def kline_month(self, pair: str, m: date) -> Remote:
        s = spot(pair)
        url = f"{ARCHIVE}/spot/monthly/klines/{s}/1m/{s}-1m-{m:%Y-%m}.zip"
        return Remote(url, self._local(url), optional=True)

    def kline_day(self, pair: str, d: date) -> Remote:
        s = spot(pair)
        url = f"{ARCHIVE}/spot/daily/klines/{s}/1m/{s}-1m-{d:%Y-%m-%d}.zip"
        return Remote(url, self._local(url))

    def funding_month(self, pair: str, m: date) -> Remote:
        p = perp(pair)
        url = f"{ARCHIVE}/futures/um/monthly/fundingRate/{p}/{p}-fundingRate-{m:%Y-%m}.zip"
        return Remote(url, self._local(url), optional=True)

    def metrics_day(self, pair: str, d: date) -> Remote:
        p = perp(pair)
        url = f"{ARCHIVE}/futures/um/daily/metrics/{p}/{p}-metrics-{d:%Y-%m-%d}.zip"
        return Remote(url, self._local(url), optional=True)

    def complete_month(self, m: date) -> bool:
        nxt = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
        return nxt <= self.today

    def kline_files(self, pair: str, start: date, end: date) -> list[list[Remote]]:
        """Per ogni mese: il file mensile, oppure (mese in corso) i giornalieri. In ordine."""
        out = []
        for m in months(start, end):
            if self.complete_month(m):
                out.append([self.kline_month(pair, m)])
            else:
                last = min(end, self.today)
                out.append([self.kline_day(pair, d) for d in days(max(m, start), last)])
        return out


# --- scaricamento --------------------------------------------------------------------------


async def download(files: list[Remote], progress: Callable[[int, int], None] = lambda a, b: None,
                   client=None, concurrency: int = 8) -> list[Remote]:
    """Scarica i file mancanti e ne verifica il CHECKSUM. Restituisce quelli assenti (404)."""
    import httpx

    own = client is None
    client = client or httpx.AsyncClient(timeout=60, follow_redirects=False)
    sem = asyncio.Semaphore(concurrency)
    missing: list[Remote] = []
    done = 0

    async def get(url: str):
        """Dall'indirizzo principale; se non risponde (rete bloccata), dallo stesso archivio su S3."""
        if _SOURCE["base"] == ARCHIVE:
            try:
                r = await client.get(check_url(url))
                if r.status_code not in (403, 451):
                    return r
            except httpx.TransportError:
                pass
            if _SOURCE["base"] == ARCHIVE:
                _SOURCE["base"] = MIRROR
                log.warning("archivio Binance non raggiungibile: uso la copia ufficiale su S3")
        return await client.get(check_url(MIRROR + url.removeprefix(ARCHIVE)))

    async def one(f: Remote) -> None:
        nonlocal done
        async with sem:
            if not f.path.exists():
                r = await get(f.url)
                if r.status_code in (403, 404):  # S3 risponde 403 ai file che non esistono
                    missing.append(f)
                    done += 1
                    progress(done, len(files))
                    return
                r.raise_for_status()
                data = r.content
                c = await get(f.url + ".CHECKSUM")
                if c.status_code == 200:
                    expected = c.text.split()[0].strip().lower()
                    if hashlib.sha256(data).hexdigest() != expected:
                        raise ValueError(f"file corrotto (CHECKSUM diverso): {f.url}")
                f.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = f.path.with_suffix(".part")
                tmp.write_bytes(data)
                tmp.replace(f.path)
            done += 1
            progress(done, len(files))

    try:
        await asyncio.gather(*(one(f) for f in files))
    finally:
        if own:
            await client.aclose()
    return missing


async def funding_rest(pair: str, start: datetime, end: datetime, client=None) -> list[tuple[int, Decimal]]:
    """Regolamenti del funding dal REST pubblico (per il mese non ancora in archivio)."""
    import httpx

    own = client is None
    client = client or httpx.AsyncClient(timeout=30, follow_redirects=False)
    out: list[tuple[int, Decimal]] = []
    cursor = int(start.timestamp() * 1000)
    stop = int(end.timestamp() * 1000)  # fine esclusa: un regolamento proprio a quell'istante resta fuori
    try:
        while cursor < stop:
            r = await client.get(check_url(f"{FAPI}{perp(pair)}&startTime={cursor}&endTime={stop - 1}&limit=1000"))
            r.raise_for_status()
            rows = r.json()
            out += [(int(x["fundingTime"]), Decimal(x["fundingRate"])) for x in rows
                    if cursor <= int(x["fundingTime"]) < stop]
            if len(rows) < 1000:
                break
            cursor = int(rows[-1]["fundingTime"]) + 1
    finally:
        if own:
            await client.aclose()
    return out


# --- lettura -------------------------------------------------------------------------------


def _rows(path: Path) -> Iterator[list[str]]:
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            with z.open(name) as fh:
                for row in csv.reader(io.TextIOWrapper(fh, encoding="utf-8")):
                    if row and row[0][:1].isdigit():  # salta l'intestazione, se c'e
                        yield row


@dataclass(frozen=True, slots=True)
class Minute:
    t: int  # apertura, millisecondi UTC
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    taker_buy: Decimal


def read_klines(path: Path) -> Iterator[Minute]:
    for r in _rows(path):
        yield Minute(_ms(r[0]), Decimal(r[1]), Decimal(r[2]), Decimal(r[3]), Decimal(r[4]), Decimal(r[5]),
                     Decimal(r[9]))


def read_funding(path: Path) -> list[tuple[int, Decimal]]:
    """calc_time, funding_interval_hours, last_funding_rate."""
    return [(_ms(r[0]), Decimal(r[2])) for r in _rows(path)]


def read_metrics(path: Path) -> list[tuple[int, Decimal]]:
    """create_time ("2024-07-01 00:05:00"), symbol, sum_open_interest, ..."""
    out = []
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            with z.open(name) as fh:
                for row in csv.reader(io.TextIOWrapper(fh, encoding="utf-8")):
                    if not row or not row[0][:1].isdigit():
                        continue
                    t = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
                    out.append((int(t.timestamp() * 1000), Decimal(row[2])))
    return out


def file_span(f: Remote) -> tuple[date, date] | None:
    """Giorni coperti da un file di minuti (dal nome): mensile ...-AAAA-MM.zip, giornaliero ...-AAAA-MM-GG.zip.

    Il nome dell'indirizzo e quello del file locale (quello che si apre davvero) devono dire gli stessi
    giorni: se no None, cioe "non si sa", e il file conta come se coprisse tutto (Codex PR 23 H1)."""
    a, b = _name_span(f.url.rsplit("/", 1)[-1]), _name_span(Path(f.path).name)
    return a if a == b else None


def _name_span(name: str) -> tuple[date, date] | None:
    stem = name.removesuffix(".zip")
    parts = stem.split("-")
    try:
        if len(parts) >= 5 and len(parts[-1]) == 2 and len(parts[-3]) == 4:  # giornaliero
            d = date(int(parts[-3]), int(parts[-2]), int(parts[-1]))
            return d, d + timedelta(days=1)
        y, m = int(parts[-2]), int(parts[-1])
        return date(y, m, 1), date(y + (m == 12), m % 12 + 1, 1)
    except (ValueError, IndexError):
        return None


def files_from(groups: list[list[Remote]], first: date) -> list[Remote]:
    """File che contengono minuti dal giorno `first` in poi (per tenere chiuso un periodo)."""
    out = []
    for group in groups:
        for f in group:
            span = file_span(f)
            if span is None or span[1] > first:
                out.append(f)
    return out


def minutes(groups: list[list[Remote]], start_ms: int, end_ms: int) -> Iterator[Minute]:
    """Minuti di una coppia in ordine, fra start ed end, dai file gia scaricati.

    I file che stanno tutti fuori dall'intervallo non si aprono nemmeno."""
    last = -1
    lo = datetime.fromtimestamp(start_ms / 1000, tz=UTC).date()
    hi = datetime.fromtimestamp((end_ms - 1) / 1000, tz=UTC).date() if end_ms > start_ms else lo
    for group in groups:
        for f in group:
            span = file_span(f)
            if span is None:
                raise ValueError(f"file senza giorni certi (nome locale diverso dall'indirizzo?): {f.path}")
            if span[1] <= lo or span[0] > hi:
                continue
            if not f.path.exists():
                continue
            for m in read_klines(f.path):
                if start_ms <= m.t < end_ms and m.t > last:
                    last = m.t
                    yield m


def _to_minute_dt(m: Minute) -> datetime:
    return _to_dt(m.t)
