"""Costruisce candele 1h e 4h (o 1d) dalle candele 1m chiuse.

Le candele sono allineate ai confini UTC: 1h inizia al minuto 0, 4h alle 00/04/08/12/16/20.
Una candela aggregata con minuti mancanti viene emessa con complete=False: le strategie
la possono scartare. Minuti duplicati o arrivati in ritardo sono ignorati.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from .source import Candle

_INTERVALS = {"1h": 60, "4h": 240, "1d": 1440}


def _bucket_start(ts: datetime, minutes: int) -> datetime:
    epoch_min = int(ts.timestamp()) // 60
    start = epoch_min - epoch_min % minutes
    return datetime.fromtimestamp(start * 60, tz=ts.tzinfo)


@dataclass
class _Bucket:
    start: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    taker_buy: Decimal | None = Decimal("0")
    minutes: set[datetime] = field(default_factory=set)


class CandleAggregator:
    def __init__(self, intervals: tuple[str, ...] = ("1h", "4h")):
        unknown = set(intervals) - _INTERVALS.keys()
        if unknown:
            raise ValueError(f"intervalli non supportati: {sorted(unknown)}")
        self.intervals = intervals
        self._buckets: dict[tuple[str, str], _Bucket] = {}
        self._last_minute: dict[str, datetime] = {}

    def add(self, c: Candle) -> list[Candle]:
        """Aggiunge una candela 1m chiusa; ritorna le candele aggregate appena chiuse."""
        if c.interval != "1m" or not c.closed:
            return []
        if c.open_time.tzinfo is None:
            raise ValueError("open_time senza fuso orario")
        last = self._last_minute.get(c.symbol)
        if last is not None and c.open_time <= last:
            return []  # duplicato o fuori ordine
        self._last_minute[c.symbol] = c.open_time

        out: list[Candle] = []
        for iv in self.intervals:
            size = _INTERVALS[iv]
            start = _bucket_start(c.open_time, size)
            key = (c.symbol, iv)
            b = self._buckets.get(key)
            if b is not None and b.start != start:
                # Il periodo precedente non ha ricevuto il suo ultimo minuto: chiudilo incompleto.
                out.append(self._emit(c.symbol, iv, b))
                b = None
            if b is None:
                b = _Bucket(start, c.open, c.high, c.low, c.close, Decimal("0"))
                self._buckets[key] = b
            b.high = max(b.high, c.high)
            b.low = min(b.low, c.low)
            b.close = c.close
            b.volume += c.volume
            if b.taker_buy is not None and c.taker_buy_volume is not None:
                b.taker_buy += c.taker_buy_volume
            else:
                b.taker_buy = None
            b.minutes.add(c.open_time)
            if c.open_time + timedelta(minutes=1) == start + timedelta(minutes=size):
                out.append(self._emit(c.symbol, iv, b))
                del self._buckets[key]
        return out

    @staticmethod
    def _emit(symbol: str, iv: str, b: _Bucket) -> Candle:
        return Candle(
            symbol=symbol,
            interval=iv,
            open_time=b.start,
            open=b.open,
            high=b.high,
            low=b.low,
            close=b.close,
            volume=b.volume,
            closed=True,
            complete=len(b.minutes) == _INTERVALS[iv],
            taker_buy_volume=b.taker_buy,
        )
