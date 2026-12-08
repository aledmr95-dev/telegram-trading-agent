"""Adattatore Binance: dati di mercato pubblici in tempo reale, sola lettura.

Usato per validare strategie e motore. Nessuna chiave, nessun endpoint privato: ogni URL
passa da una lista di indirizzi ammessi. Per un altro exchange si scrive un adattatore
gemello che produce gli stessi eventi neutri (vedi source.py).

Flussi: per ogni coppia bookTicker, aggTrade e kline_1m via WebSocket combinato; funding e
open interest del future perpetuo USDT corrispondente via REST pubblico, ogni 5 minuti
(solo informazione: si opera sempre spot).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from .source import BookTop, Candle, FundingInfo, MarketEvent, MarketStatus, Trade

log = logging.getLogger(__name__)

WS_BASE = "wss://stream.binance.com:9443/stream"
API_BASE = "https://api.binance.com"
FAPI_BASE = "https://fapi.binance.com"
ALLOWED_URL_PREFIXES = (
    WS_BASE + "?streams=",
    API_BASE + "/api/v3/klines?symbol=",
    API_BASE + "/api/v3/ticker/24hr?type=MINI",  # volumi delle ultime 24 ore (paniere dell'ombra)
    FAPI_BASE + "/fapi/v1/premiumIndex?symbol=",
    FAPI_BASE + "/fapi/v1/openInterest?symbol=",
    FAPI_BASE + "/fapi/v1/fundingRate?symbol=",
    FAPI_BASE + "/futures/data/openInterestHist?symbol=",
)

STALE_AFTER_S = 60
FUNDING_EVERY_S = 300
MAX_BACKOFF_S = 60


class UrlNotAllowed(RuntimeError):
    pass


def check_url(url: str) -> str:
    if not url.startswith(ALLOWED_URL_PREFIXES):
        raise UrlNotAllowed(url)
    return url


def to_exchange(pair: str) -> str:
    base, quote = pair.split("/")
    return f"{base}{quote}"


def perp_symbol(pair: str) -> str:
    """Future perpetuo USDT della stessa moneta, qualunque sia la valuta spot."""
    return f"{pair.split('/')[0]}USDT"


def stream_url(pairs: list[str]) -> str:
    streams = []
    for p in pairs:
        s = to_exchange(p).lower()
        streams += [f"{s}@bookTicker", f"{s}@aggTrade", f"{s}@kline_1m"]
    return check_url(WS_BASE + "?streams=" + "/".join(streams))


def _ms(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def _to_ms(t: datetime) -> int:
    return int(t.timestamp() * 1000)


_INTERVAL_MS = {"1m": 60_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}


def parse_message(msg: dict, symbols: dict[str, str], now: datetime | None = None) -> list[MarketEvent]:
    """Traduce un messaggio del WebSocket combinato in eventi neutri.

    `symbols` mappa il simbolo Binance (es. "BTCUSDT") alla coppia neutra ("BTC/USDT").
    Messaggi sconosciuti o malformati producono una lista vuota, mai un'eccezione.
    """
    data = msg.get("data")
    stream = msg.get("stream", "")
    if not isinstance(data, dict):
        return []
    try:
        pair = symbols.get(str(data.get("s", "")).upper())
        if pair is None:
            return []
        if stream.endswith("@bookTicker"):
            return [
                BookTop(
                    symbol=pair,
                    bid=Decimal(data["b"]),
                    bid_qty=Decimal(data["B"]),
                    ask=Decimal(data["a"]),
                    ask_qty=Decimal(data["A"]),
                    ts=now or datetime.now(UTC),
                )
            ]
        if data.get("e") == "aggTrade":
            return [
                Trade(
                    symbol=pair,
                    price=Decimal(data["p"]),
                    quantity=Decimal(data["q"]),
                    buyer_is_maker=bool(data["m"]),
                    ts=_ms(int(data["T"])),
                )
            ]
        if data.get("e") == "kline":
            k = data["k"]
            return [
                Candle(
                    symbol=pair,
                    interval=k["i"],
                    open_time=_ms(int(k["t"])),
                    open=Decimal(k["o"]),
                    high=Decimal(k["h"]),
                    low=Decimal(k["l"]),
                    close=Decimal(k["c"]),
                    volume=Decimal(k["v"]),
                    closed=bool(k["x"]),
                    taker_buy_volume=Decimal(k["V"]) if "V" in k else None,
                )
            ]
    except (KeyError, ValueError, ArithmeticError, TypeError):
        log.warning("messaggio Binance malformato su %s", stream)
    return []


def parse_klines(pair: str, interval: str, rows: list, now: datetime) -> list[Candle]:
    """Candele storiche dal REST; l'ultima, se ancora aperta, viene scartata."""
    out = []
    for r in rows:
        open_t, close_t = _ms(int(r[0])), _ms(int(r[6]))
        if close_t >= now:
            continue
        out.append(Candle(pair, interval, open_t, Decimal(r[1]), Decimal(r[2]), Decimal(r[3]),
                          Decimal(r[4]), Decimal(r[5]), True,
                          taker_buy_volume=Decimal(r[9]) if len(r) > 9 else None))
    return out


def parse_tickers(rows: list, quote: str = "USDT") -> dict[str, Decimal]:
    """Da ticker/24hr: {"BTC/USDT": volume in USDT}, solo le coppie in `quote`."""
    out = {}
    for r in rows:
        sym = str(r.get("symbol", ""))
        if sym.endswith(quote) and len(sym) > len(quote) and r.get("quoteVolume") is not None:
            out[f"{sym[:-len(quote)]}/{quote}"] = Decimal(str(r["quoteVolume"]))
    return out


def parse_funding(pair: str, premium: dict, oi: dict, settled: list | None = None) -> FundingInfo:
    last = settled[-1] if settled else None
    return FundingInfo(
        symbol=pair,
        funding_rate=Decimal(premium["lastFundingRate"]),
        open_interest=Decimal(oi["openInterest"]),
        ts=_ms(int(oi.get("time") or premium["time"])),
        settled_rate=Decimal(last["fundingRate"]) if last else None,
        settled_time=_ms(int(last["fundingTime"])) if last else None,
    )


def parse_funding_history(pair: str, rates: list, oi_hist: list) -> list[FundingInfo]:
    """Storico per il warm-up: un evento per ogni ora di open interest, con l'ultimo regolamento noto."""
    rates = sorted(rates, key=lambda r: int(r["fundingTime"]))
    out = []
    for row in sorted(oi_hist, key=lambda r: int(r["timestamp"])):
        t = int(row["timestamp"])
        known = [r for r in rates if int(r["fundingTime"]) <= t]
        last = known[-1] if known else None
        out.append(FundingInfo(
            symbol=pair,
            funding_rate=Decimal(last["fundingRate"]) if last else Decimal("0"),
            open_interest=Decimal(row["sumOpenInterest"]),
            ts=_ms(t),
            settled_rate=Decimal(last["fundingRate"]) if last else None,
            settled_time=_ms(int(last["fundingTime"])) if last else None,
        ))
    # I regolamenti piu vecchi del primo dato di open interest servono comunque alla strategia.
    first = int(oi_hist[0]["timestamp"]) if oi_hist else None
    for r in rates:
        if first is None or int(r["fundingTime"]) < first:
            out.insert(0, FundingInfo(pair, Decimal(r["fundingRate"]), None, _ms(int(r["fundingTime"])),
                                      Decimal(r["fundingRate"]), _ms(int(r["fundingTime"]))))
    return sorted(out, key=lambda f: f.ts)


def parse_funding_settlements(pair: str, rates: list) -> list[FundingInfo]:
    out = []
    for r in sorted(rates, key=lambda r: int(r["fundingTime"])):
        t, rate = _ms(int(r["fundingTime"])), Decimal(r["fundingRate"])
        out.append(FundingInfo(pair, rate, None, t, rate, t))
    return out


class BinanceLiveSource:
    """Sorgente live con riconnessione automatica e controllo dei flussi fermi."""

    def __init__(
        self,
        pairs: list[str],
        ws_connect: Callable | None = None,
        http_client=None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable = asyncio.sleep,
    ):
        if not pairs:
            raise ValueError("nessuna coppia configurata")
        self.pairs = sorted(set(pairs))
        self.symbols = {to_exchange(p): p for p in self.pairs}
        self._ws_connect = ws_connect
        self._http = http_client
        self._clock = clock
        self._sleep = sleep
        self._queue: asyncio.Queue[MarketEvent] = asyncio.Queue(maxsize=10_000)
        self._last_seen: dict[str, datetime] = {}
        self._stale: set[str] = set()
        self._started = clock()

    def _client(self):
        if self._http is None:
            import httpx

            self._http = httpx.AsyncClient(timeout=10, follow_redirects=False)
        return self._http

    async def history(self, pair: str, interval: str, limit: int) -> list[Candle]:
        url = check_url(
            f"{API_BASE}/api/v3/klines?symbol={to_exchange(pair)}&interval={interval}&limit={min(limit, 1000)}"
        )
        r = await self._client().get(url)
        r.raise_for_status()
        return parse_klines(pair, interval, r.json(), self._clock())

    async def tickers(self, quote: str = "USDT") -> dict[str, Decimal]:
        """Volume in valuta di quotazione delle ultime 24 ore di ogni coppia spot in `quote`."""
        r = await self._client().get(check_url(f"{API_BASE}/api/v3/ticker/24hr?type=MINI"))
        r.raise_for_status()
        return parse_tickers(r.json(), quote)

    async def candles_between(self, pair: str, interval: str, start: datetime, end: datetime) -> list[Candle]:
        """Candele chiuse con apertura fra start (incluso) ed end (escluso), a pagine da 1000."""
        out: list[Candle] = []
        cursor = start
        step = _INTERVAL_MS[interval]
        while cursor < end:
            url = check_url(
                f"{API_BASE}/api/v3/klines?symbol={to_exchange(pair)}&interval={interval}"
                f"&startTime={_to_ms(cursor)}&endTime={_to_ms(end) - 1}&limit=1000"
            )
            r = await self._client().get(url)
            r.raise_for_status()
            rows = r.json()
            out += [c for c in parse_klines(pair, interval, rows, self._clock()) if c.open_time < end]
            if len(rows) < 1000:
                break
            cursor = _ms(int(rows[-1][0]) + step)
        return out

    async def candles_before(self, pair: str, interval: str, end: datetime, limit: int) -> list[Candle]:
        """Le ultime `limit` candele chiuse prima di end."""
        url = check_url(
            f"{API_BASE}/api/v3/klines?symbol={to_exchange(pair)}&interval={interval}"
            f"&endTime={_to_ms(end) - 1}&limit={min(limit, 1000)}"
        )
        r = await self._client().get(url)
        r.raise_for_status()
        return [c for c in parse_klines(pair, interval, r.json(), self._clock())
                if c.open_time + timedelta(milliseconds=_INTERVAL_MS[interval]) <= end]

    async def funding_between(self, pair: str, start: datetime, end: datetime) -> list[FundingInfo]:
        """Regolamenti del funding fra start ed end (il tasso previsto non ha storico: si usa il regolato)."""
        sym = perp_symbol(pair)
        url = check_url(f"{FAPI_BASE}/fapi/v1/fundingRate?symbol={sym}"
                        f"&startTime={_to_ms(start)}&endTime={_to_ms(end)}&limit=1000")
        r = await self._client().get(url)
        r.raise_for_status()
        return parse_funding_settlements(pair, r.json())

    async def funding_history(self, pair: str) -> list[FundingInfo]:
        sym = perp_symbol(pair)
        r = await self._client().get(check_url(f"{FAPI_BASE}/fapi/v1/fundingRate?symbol={sym}&limit=200"))  # 30 giorni anche con regolamenti ogni 4 ore
        o = await self._client().get(
            check_url(f"{FAPI_BASE}/futures/data/openInterestHist?symbol={sym}&period=1h&limit=30")
        )
        r.raise_for_status()
        o.raise_for_status()
        return parse_funding_history(pair, r.json(), o.json())

    async def events(self) -> AsyncIterator[MarketEvent]:
        self._started = self._clock()
        tasks = [
            asyncio.create_task(self._ws_loop(), name="binance-ws"),
            asyncio.create_task(self._funding_loop(), name="binance-funding"),
            asyncio.create_task(self._watchdog(), name="binance-watchdog"),
        ]
        try:
            while True:
                yield await self._queue.get()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _put(self, ev: MarketEvent) -> None:
        if self._queue.full():
            log.error("coda eventi piena: evento scartato")
            return
        await self._queue.put(ev)

    async def _ws_loop(self) -> None:
        if self._ws_connect is None:
            import websockets

            self._ws_connect = websockets.connect
        url = stream_url(self.pairs)
        backoff = 1
        while True:
            try:
                async with self._ws_connect(url, ping_interval=20, ping_timeout=20) as ws:
                    backoff = 1
                    await self._put(MarketStatus("*", True, "connesso", self._clock()))
                    async for raw in ws:
                        for ev in parse_message(json.loads(raw), self.symbols, self._clock()):
                            self._last_seen[ev.symbol] = self._clock()
                            await self._put(ev)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # rete, chiusura dopo 24h, JSON
                log.warning("WebSocket Binance interrotto: %s", type(exc).__name__)
            await self._put(MarketStatus("*", False, f"riconnessione tra {backoff}s", self._clock()))
            await self._sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_S)

    async def _funding_loop(self) -> None:
        self._client()
        while True:
            for pair in self.pairs:
                sym = perp_symbol(pair)
                try:
                    p = await self._http.get(check_url(f"{FAPI_BASE}/fapi/v1/premiumIndex?symbol={sym}"))
                    o = await self._http.get(check_url(f"{FAPI_BASE}/fapi/v1/openInterest?symbol={sym}"))
                    f = await self._http.get(check_url(f"{FAPI_BASE}/fapi/v1/fundingRate?symbol={sym}&limit=1"))
                    for resp in (p, o, f):
                        resp.raise_for_status()
                    await self._put(parse_funding(pair, p.json(), o.json(), f.json()))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("funding %s non disponibile: %s", sym, type(exc).__name__)
            await self._sleep(FUNDING_EVERY_S)

    async def _watchdog(self, every_s: float = 15) -> None:
        while True:
            await self._sleep(every_s)
            for ev in self.check_stale():
                await self._put(ev)

    def check_stale(self) -> list[MarketStatus]:
        """Segnala i simboli muti da oltre STALE_AFTER_S e quelli tornati attivi."""
        now = self._clock()
        out = []
        for pair in self.pairs:
            seen = self._last_seen.get(pair, self._started)  # periodo di grazia all'avvio
            silent = (now - seen).total_seconds() > STALE_AFTER_S
            if silent and pair not in self._stale:
                self._stale.add(pair)
                out.append(MarketStatus(pair, False, f"nessun dato da oltre {STALE_AFTER_S}s", now))
            elif not silent and pair in self._stale:
                self._stale.discard(pair)
                out.append(MarketStatus(pair, True, "dati ripresi", now))
        return out
