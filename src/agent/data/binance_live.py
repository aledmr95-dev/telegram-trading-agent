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
import itertools
import json
import logging
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from .source import BookTop, Candle, FundingInfo, MarketEvent, MarketStatus, Trade

log = logging.getLogger(__name__)

# Porta 443 (quella dell'HTTPS): su alcune reti la 9443 viene rallentata fino a far cadere la connessione
# ogni minuto (caso visto l'8/12/2026). Se un indirizzo cade si prova il successivo: data-stream.binance.vision
# da gli stessi dati di mercato pubblici.
WS_BASES = ("wss://stream.binance.com:443/stream", "wss://data-stream.binance.vision/stream")
WS_BASE = WS_BASES[0]
API_BASE = "https://api.binance.com"
FAPI_BASE = "https://fapi.binance.com"
ALLOWED_URL_PREFIXES = (
    *(base + "?streams=" for base in WS_BASES),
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
# Binance manda un ping ogni 20 s e chiude lui se il pong manca per un minuto. I nostri ping tengono viva la
# connessione (router, Wi-Fi) ma non la chiudono piu se la risposta tarda: su una rete di casa lenta per un
# attimo facevano cadere tutto ("1011 keepalive ping timeout") con i dati che stavano arrivando. Una
# connessione morta davvero la riconosce il controllo dei dati (candele da 1 minuto ferme sulla maggioranza
# delle coppie per CANDLES_LATE_S: si riapre).
PING_INTERVAL_S = 20
PING_TIMEOUT_S = None
LAG_WARN_S = 5  # eventi rimasti in coda piu di cosi: il motore non sta al passo (avviso nel log, al minuto)
CANDLES_LATE_S = 150  # nessuna candela da 1 minuto chiusa da cosi tanto, con la connessione su: flusso a gocce
STAY_AFTER_S = 600  # una connessione durata almeno 10 minuti era buona: dopo la caduta si riprova lo stesso indirizzo
STATUS_RESERVE = 256  # posti della coda tenuti per gli status: i dati si scartano prima
SLEEP_GAP_S = 90   # il controllo ogni 15 s non e partito per oltre 90 s: PC in sospensione
CLOSE_WAIT_S = 15  # chiusura di una connessione a gocce: oltre, il trasporto si taglia
YIELD_EVERY = 100  # ogni tanto si cede il turno, anche con la coda piena: la lettura del WebSocket non si ferma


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


def _streams(pairs: list[str]) -> list[str]:
    out = []
    for p in pairs:
        s = to_exchange(p).lower()
        out += [f"{s}@bookTicker", f"{s}@aggTrade", f"{s}@kline_1m"]
    return out


def stream_url(pairs: list[str], base: str = WS_BASE) -> str:
    return check_url(base + "?streams=" + "/".join(_streams(pairs)))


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
        self._funding_pairs = list(self.pairs)  # funding solo per le coppie di config.toml, non per il paniere
        self._sub_ids = itertools.count(1)
        self._ws_connect = ws_connect
        self._http = http_client
        self._clock = clock
        self._sleep = sleep
        self._queue: asyncio.Queue[tuple[datetime, object]] = asyncio.Queue(maxsize=10_000)
        # Book e candele ancora aperte sono stati, non fatti: se il motore resta indietro conta solo l'ultimo.
        # La coda tiene la chiave, qui c'e la versione piu recente non ancora consegnata.
        self._latest: dict[tuple, MarketEvent] = {}
        self._lag_warned: datetime | None = None
        self._ws = None  # connessione aperta, per poterla chiudere se il flusso arriva a gocce
        self._connected_at: datetime | None = None
        self._last_closed: dict[str, datetime] = {}  # ultimo arrivo di una candela da 1 minuto chiusa
        self._kick_reason = ""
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

    async def first_day(self, pair: str, interval: str = "1d") -> date | None:
        """Giorno della prima candela della coppia (quotazione), None se non ce ne sono."""
        url = check_url(f"{API_BASE}/api/v3/klines?symbol={to_exchange(pair)}&interval={interval}&startTime=0&limit=1")
        r = await self._client().get(url)
        r.raise_for_status()
        rows = r.json()
        return _ms(int(rows[0][0])).date() if rows else None

    async def follow(self, pairs: list[str]) -> None:
        """Cambia le coppie seguite senza chiudere la connessione (SUBSCRIBE/UNSUBSCRIBE di Binance).

        Le coppie nuove hanno il periodo di grazia del controllo dei dati da adesso. Se l'invio non riesce
        la connessione si riapre, gia con l'elenco nuovo."""
        new = sorted(set(pairs))
        if not new or new == self.pairs:
            return
        added = [p for p in new if p not in self.symbols.values()]
        removed = [p for p in self.pairs if p not in new]
        self.pairs = new
        self.symbols = {to_exchange(p): p for p in new}
        now = self._clock()
        for p in added:
            self._last_seen[p] = now
            self._last_closed.pop(p, None)
        for p in removed:
            self._last_seen.pop(p, None)
            self._last_closed.pop(p, None)
            self._stale.discard(p)
        ws = self._ws
        if ws is None:
            return  # alla prossima connessione l'indirizzo ha gia l'elenco nuovo
        try:
            for method, group in (("UNSUBSCRIBE", removed), ("SUBSCRIBE", added)):
                if group:
                    await ws.send(json.dumps({"method": method, "params": _streams(group),
                                              "id": next(self._sub_ids)}))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("cambio delle coppie seguite non riuscito (%s): riconnessione", type(exc).__name__)
            await self._kick("coppie seguite cambiate")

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
        served = 0
        try:
            while True:
                yield await self._next()
                served += 1
                if served % YIELD_EVERY == 0:
                    await asyncio.sleep(0)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _merge_key(ev: MarketEvent) -> tuple | None:
        if isinstance(ev, BookTop):
            return ("book", ev.symbol)
        if isinstance(ev, Candle):  # la versione chiusa della stessa candela sostituisce quella aperta
            return ("kline", ev.symbol, ev.interval, ev.open_time)
        return None

    async def _put(self, ev: MarketEvent) -> None:
        key = self._merge_key(ev)
        if key is not None and key in self._latest:
            self._latest[key] = ev  # gia in coda: si consegna la versione nuova al suo posto
            return
        if isinstance(ev, MarketStatus):
            # Uno status non si scarta mai: quello di ripresa e l'unico che sblocca la coppia (Codex C1-8).
            # Gli ultimi STATUS_RESERVE posti della coda sono suoi, cosi non aspetta (Codex PR41-4).
            if self._queue.full():
                await self._queue.put((self._clock(), ev))
            else:
                self._queue.put_nowait((self._clock(), ev))
            return
        if self._queue.qsize() >= self._queue.maxsize - STATUS_RESERVE:
            log.error("coda eventi piena: evento scartato")
            return
        if key is not None:
            self._latest[key] = ev
        self._queue.put_nowait((self._clock(), key if key is not None else ev))

    async def _next(self) -> MarketEvent:
        queued_at, item = await self._queue.get()
        ev = self._latest.pop(item) if isinstance(item, tuple) else item
        self._watch_lag(queued_at)
        return ev

    def _watch_lag(self, queued_at: datetime) -> None:
        now = self._clock()
        lag = (now - queued_at).total_seconds()
        if lag > LAG_WARN_S and (self._lag_warned is None or (now - self._lag_warned).total_seconds() >= 60):
            self._lag_warned = now
            log.warning("eventi elaborati con %.0f s di ritardo (%d in coda): il motore non sta al passo",
                        lag, self._queue.qsize())

    async def _ws_loop(self) -> None:
        if self._ws_connect is None:
            import websockets

            self._ws_connect = websockets.connect
        attempt = 0
        backoff = 1
        while True:
            # L'indirizzo si rifa a ogni connessione: le coppie seguite possono cambiare (paniere di C3).
            url = stream_url(self.pairs, WS_BASES[attempt % len(WS_BASES)])
            reason = ""
            try:
                async with self._ws_connect(url, ping_interval=PING_INTERVAL_S, ping_timeout=PING_TIMEOUT_S) as ws:
                    backoff = 1
                    self._ws, self._connected_at, self._kick_reason = ws, self._clock(), ""
                    await self._put(MarketStatus("*", True, "connesso", self._clock()))
                    async for raw in ws:
                        for ev in parse_message(json.loads(raw), self.symbols, self._clock()):
                            self._last_seen[ev.symbol] = self._clock()
                            if isinstance(ev, Candle) and ev.closed and ev.interval == "1m":
                                self._last_closed[ev.symbol] = self._clock()
                            await self._put(ev)
                reason = self._kick_reason or "chiusa dal server"
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # rete, chiusura dopo 24h, JSON
                # Il testo dice perche (codice di chiusura, ping senza risposta, ...): serve a capire le cadute.
                reason = f"{type(exc).__name__}: {str(exc)[:200]}"
                log.warning("WebSocket Binance interrotto (%s): %s", url.split("/stream?")[0], reason)
            finally:
                self._ws = None
            lasted = (self._clock() - self._connected_at).total_seconds() if self._connected_at else 0
            self._connected_at = None
            if lasted < STAY_AFTER_S:
                attempt += 1  # caduta presto: al prossimo giro l'altro indirizzo
            detail = f"riconnessione tra {backoff}s" + (f" ({reason})" if reason else "")
            await self._put(MarketStatus("*", False, detail, self._clock()))
            await self._sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_S)

    async def _funding_loop(self) -> None:
        self._client()
        while True:
            for pair in self._funding_pairs:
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
        tick = self._clock()
        while True:
            await self._sleep(every_s)
            try:
                tick = await self._watch_once(tick)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - un errore non deve spegnere il controllo dei dati (Codex C1-9)
                log.exception("controllo dei dati: errore, riprovo al prossimo giro")
                tick = self._clock()

    async def _watch_once(self, tick: datetime) -> datetime:
        """Un giro del controllo: sospensione, coppie mute, flusso a gocce. Restituisce l'ora del giro."""
        now = self._clock()
        gap, tick = (now - tick).total_seconds(), now
        if gap > SLEEP_GAP_S:
            # Il giro ogni 15 s non e partito per minuti: il PC era in sospensione (o il programma
            # fermo). La connessione di prima e quasi certamente morta: si riapre subito, e il motivo
            # resta nel log e nel "Sono vivo".
            reason = f"PC in sospensione o programma fermo per circa {max(1, round(gap / 60))} minuti"
            log.warning("%s: riconnessione", reason)
            if self._ws is not None:
                await self._kick(reason)
            return tick
        for ev in self.check_stale():
            await self._put(ev)
        late = self.late_candles()
        # Solo se e ferma la maggioranza delle coppie: una coppia sospesa da Binance la segnala gia
        # check_stale, e non deve far riaprire la connessione di tutte ogni due minuti e mezzo.
        if 2 * len(late) > len(self.pairs) and self._ws is not None:
            log.warning("flusso Binance a gocce (candele ferme su %s): riconnessione", ", ".join(late))
            await self._kick(f"candele da 1 minuto ferme su {', '.join(late)}")
        return tick

    async def _kick(self, reason: str) -> None:
        """Chiude la connessione perche si riapra; su un collegamento bloccato si taglia il trasporto."""
        ws = self._ws
        if ws is None:
            return
        self._kick_reason = reason
        try:
            await asyncio.wait_for(ws.close(), CLOSE_WAIT_S)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - timeout o errore di chiusura: si taglia il trasporto (Codex C1-9)
            if not isinstance(exc, TimeoutError):
                log.warning("chiusura della connessione non riuscita (%s): taglio il trasporto", type(exc).__name__)
            transport = getattr(ws, "transport", None)
            if transport is not None:
                try:
                    transport.abort()
                except Exception:  # noqa: BLE001 - il watchdog non deve mai fermarsi
                    log.warning("taglio del trasporto non riuscito", exc_info=True)

    def late_candles(self) -> list[str]:
        """Coppie senza candele da 1 minuto chiuse da oltre CANDLES_LATE_S, a connessione aperta da almeno tanto.

        Una connessione rallentata resta su (i ping passano) ma i dati arrivano a gocce: le candele chiuse,
        una al minuto per coppia, sono il segnale piu semplice."""
        if self._connected_at is None:
            return []
        now = self._clock()
        if (now - self._connected_at).total_seconds() <= CANDLES_LATE_S:
            return []
        return [p for p in self.pairs
                if (now - max(self._last_closed.get(p, self._connected_at), self._connected_at)).total_seconds()
                > CANDLES_LATE_S]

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
