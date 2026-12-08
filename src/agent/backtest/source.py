"""Sorgente storica: trasforma i minuti d'archivio negli stessi eventi del live.

Il motore del backtest e lo stesso del live (Engine, Risk Manager, PaperBroker, gemelli):
cambia solo da dove arrivano gli eventi. Per ogni minuto di ogni coppia:

- se c'e qualcosa da eseguire (ordini aperti, o un setup della strategia C armato), il
  percorso del minuto: apertura, poi minimo e massimo nell'ordine naturale della candela
  (rialzo: minimo prima; ribasso: massimo prima), poi chiusura. A ogni punto un book con
  spread fisso e uno scambio a quel prezzo;
- altrimenti solo il book alla chiusura (serve a valorizzare il portafoglio);
- poi la candela 1m chiusa, da cui il motore costruisce 1h e 4h come dal vivo.

Ogni ora, per ogni coppia, un evento di funding con l'ultimo regolamento noto e l'open
interest dell'ultimo dato a 5 minuti. Il tasso "previsto" non ha storico: si usa l'ultimo
regolato (approssimazione dichiarata nel report).
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass
from bisect import bisect_right
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from ..data.candles import CandleAggregator
from ..data.source import BookTop, Candle, FundingInfo, MarketEvent, Trade
from ..strategies.base import FUNDING_DAYS
from .data import Minute

MINUTE = timedelta(minutes=1)
HOUR_MS = 3_600_000


def _dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


# Spread tipico dei grandi mercati spot in USDT (punti base, conservativo): BTC ed ETH 1, le altre 2.
SPREAD_BP = {"BTC": Decimal(1), "ETH": Decimal(1)}


def default_spread(pair: str) -> Decimal:
    return SPREAD_BP.get(pair.split("/")[0], Decimal(2)) / 10_000


def _tagged(pair: str, stream: Iterable[Minute]) -> Iterator[tuple[int, str, Minute]]:
    """Ogni minuto con la sua coppia. Una funzione e non un'espressione nel ciclo: li la coppia
    verrebbe letta solo al consumo, cioe sempre l'ultima, e i prezzi finirebbero sulla moneta sbagliata."""
    for m in stream:
        yield m.t, pair, m


class Clock:
    """Orologio del backtest: segue gli eventi, cosi il registro ha gli istanti storici."""

    def __init__(self, t: datetime):
        self.t = t

    def __call__(self) -> datetime:
        return self.t


@dataclass(frozen=True)
class _Mid:
    """Segnaposto per il massimo o il minimo del minuto, deciso al momento (vedi _mid_order)."""
    pair: str
    minute: Minute
    index: int
    ts: datetime
    qty: Decimal


class HistoricalSource:
    def __init__(
        self,
        streams: dict[str, Callable[[], Iterator[Minute]]],
        warm: dict[str, Callable[[], Iterable[Minute]]],
        funding: dict[str, list[tuple[int, Decimal]]],
        open_interest: dict[str, list[tuple[int, Decimal]]],
        clock: Clock,
        spread: dict[str, Decimal] | None = None,
        is_active: Callable[[], bool] = lambda: True,
        on_hour: Callable[[datetime], None] = lambda t: None,
        stop_at_risk: Callable[[str, Decimal], bool] = lambda pair, low: False,
        prices=None,
    ):
        self.pairs = sorted(streams)
        self.streams = streams
        self.warm = warm
        self.spread = {p: (spread or {}).get(p, default_spread(p)) for p in self.pairs}
        self.clock = clock
        self.is_active = is_active
        self.on_hour = on_hour
        self.stop_at_risk = stop_at_risk
        self.prices = prices  # MinutePrices: aperture al minuto per i gemelli di fine lancio
        self._funding = {p: sorted(funding.get(p, [])) for p in self.pairs}
        self._f_times = {p: [t for t, _ in v] for p, v in self._funding.items()}
        self._oi = {p: sorted(open_interest.get(p, [])) for p in self.pairs}
        self._oi_times = {p: [t for t, _ in v] for p, v in self._oi.items()}
        self._agg_cache: dict[tuple[str, str], list[Candle]] = {}
        self.minutes = 0
        self.active_minutes = 0
        # Per i controlli di coerenza: minuti ricevuti, primo e ultimo prezzo, salto piu grande.
        self.stats: dict[str, dict] = {p: {"minutes": 0, "first": None, "last": None, "max_jump": 0.0,
                                           "max_jump_at": None} for p in self.pairs}

    # --- storico iniziale, come lo darebbe l'exchange all'avvio ---------------------------

    def _aggregated(self, pair: str, interval: str) -> list[Candle]:
        if (pair, interval) not in self._agg_cache:
            agg = CandleAggregator(("1h", "4h", "1d"))
            built: dict[str, list[Candle]] = {"1h": [], "4h": [], "1d": []}
            for m in self.warm[pair]() if pair in self.warm else ():
                for c in agg.add(self.candle(pair, m)):
                    if c.complete:
                        built[c.interval].append(c)
            for iv, cs in built.items():
                self._agg_cache[(pair, iv)] = cs
        return self._agg_cache.get((pair, interval), [])

    async def history(self, pair: str, interval: str, limit: int) -> list[Candle]:
        return self._aggregated(pair, interval)[-limit:]

    async def funding_history(self, pair: str) -> list[FundingInfo]:
        hourly = self._aggregated(pair, "1h")
        if not hourly:
            return []
        end = int(hourly[-1].open_time.timestamp() * 1000) + HOUR_MS
        # Come dal vivo: i regolamenti degli ultimi 31 giorni, poi un evento all'ora per 30 ore.
        settled = [FundingInfo(pair, r, None, _dt(t), r, _dt(t)) for t, r in self._funding[pair]
                   if end - FUNDING_DAYS * 24 * HOUR_MS <= t < end - 30 * HOUR_MS]
        return settled + [self.funding_at(pair, t) for t in range(end - 30 * HOUR_MS, end, HOUR_MS)
                          if self.funding_at(pair, t) is not None]

    # --- eventi ----------------------------------------------------------------------------

    def candle(self, pair: str, m: Minute) -> Candle:
        return Candle(pair, "1m", _dt(m.t), m.open, m.high, m.low, m.close, m.volume, True,
                      taker_buy_volume=m.taker_buy)

    def funding_at(self, pair: str, t: int) -> FundingInfo | None:
        fi = bisect_right(self._f_times[pair], t) - 1
        oi = bisect_right(self._oi_times[pair], t) - 1
        if fi < 0 and oi < 0:
            return None
        rate_t, rate = self._funding[pair][fi] if fi >= 0 else (None, None)
        oi_t, oi_v = self._oi[pair][oi] if oi >= 0 else (t, None)
        return FundingInfo(
            symbol=pair,
            funding_rate=rate if rate is not None else Decimal(0),
            open_interest=oi_v,
            ts=_dt(oi_t if oi_v is not None else t),
            settled_rate=rate,
            settled_time=_dt(rate_t) if rate_t is not None else None,
        )

    def _book(self, pair: str, p: Decimal, ts: datetime) -> BookTop:
        size = Decimal("1000000")
        half = self.spread[pair] / 2
        return BookTop(pair, p * (1 - half), size, p * (1 + half), size, ts)

    def _mid_order(self, pair: str, m: Minute) -> tuple[Decimal, Decimal]:
        """Dentro il minuto l'ordine di massimo e minimo non si conosce: si sceglie quello peggiore.
        Se uno stop e a rischio (il bid al minimo, minimo meno mezzo spread, lo tocca: come confronta il
        broker paper) il minimo viene prima, cosi lo stop scatta prima di un target allo stesso minuto;
        altrimenti prima il massimo, cosi un ingresso al minimo non incassa anche il target del massimo."""
        low_bid = m.low * (1 - self.spread[pair] / 2)
        return (m.low, m.high) if self.stop_at_risk(pair, low_bid) else (m.high, m.low)

    def minute_events(self, pair: str, m: Minute, active: bool, lazy: bool = False) -> list:
        """Eventi del minuto. Con `lazy` l'ordine di massimo e minimo si decide piu tardi, dopo i fill
        dell'apertura (un ingresso eseguito all'apertura mette uno stop che puo essere a rischio)."""
        t = _dt(m.t)
        out: list = []
        if active:
            mid = None if lazy else self._mid_order(pair, m)
            qty = m.volume / 4
            for i in range(4):
                ts = t + timedelta(seconds=(0, 20, 40, 59)[i])
                if i in (1, 2) and lazy:
                    out.append(_Mid(pair, m, i - 1, ts, qty))
                    continue
                p = (m.open, *(mid or (None, None)), m.close)[i]
                out.append(self._book(pair, p, ts))
                out.append(Trade(pair, p, qty, False, ts))
        else:
            out.append(self._book(pair, m.close, t + timedelta(seconds=59)))
        out.append(self.candle(pair, m))
        return out

    @staticmethod
    def _at(ev) -> datetime:
        return ev.open_time + MINUTE if isinstance(ev, Candle) else ev.ts

    def _flush(self, batch: list):
        """Gli eventi di tutte le monete nello stesso minuto, in ordine di tempo: l'orologio non torna
        indietro passando da una moneta all'altra (a parita di istante resta l'ordine per moneta).
        L'ordine di massimo e minimo si decide al primo dei due, dopo i fill dell'apertura."""
        orders: dict[str, tuple[Decimal, Decimal]] = {}
        for ev in sorted(batch, key=self._at):
            self.clock.t = self._at(ev)
            if isinstance(ev, _Mid):
                if ev.index == 0:
                    orders[ev.pair] = self._mid_order(ev.pair, ev.minute)
                p = orders[ev.pair][ev.index]
                yield self._book(ev.pair, p, ev.ts)
                yield Trade(ev.pair, p, ev.qty, False, ev.ts)
                continue
            yield ev

    async def events(self) -> AsyncIterator[MarketEvent]:
        merged = heapq.merge(*(_tagged(p, self.streams[p]()) for p in self.pairs), key=lambda x: (x[0], x[1]))
        last_hour = None
        batch: list[MarketEvent] = []
        batch_t = None
        for t_ms, pair, m in merged:
            if t_ms != batch_t:
                for ev in self._flush(batch):
                    yield ev
                batch, batch_t = [], t_ms
                hour = t_ms - t_ms % HOUR_MS
                if hour != last_hour:
                    last_hour = hour
                    self.clock.t = _dt(hour)
                    self.on_hour(_dt(hour))
                    for p in self.pairs:
                        f = self.funding_at(p, hour)
                        if f is not None:
                            yield f
            st = self.stats[pair]
            st["minutes"] += 1
            if st["last"] is None:
                st["first"] = m.open
            else:
                jump = abs(float(m.open / st["last"]) - 1)
                if jump > st["max_jump"]:
                    st["max_jump"], st["max_jump_at"] = jump, _dt(m.t).isoformat()
            st["last"] = m.close
            if self.prices is not None:
                self.prices.add(pair, m.t, float(m.open))
            active = self.is_active()
            self.minutes += 1
            self.active_minutes += active
            batch.extend(self.minute_events(pair, m, active, lazy=True))
        for ev in self._flush(batch):
            yield ev
