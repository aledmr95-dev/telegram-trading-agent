"""Candidato 9 (C9-v1): momentum dell'ultima mezz'ora di BTC, long e short sul perpetuo BTCUSDT.

Fonte: documento "Strategie piu profittevoli", sezione "Dopo C7" (15/12/2026); idea da Shen, Urquhart, Wang (2022),
Financial Review, "Bitcoin intraday time series momentum". Scelta di Alessandro del 15/12/2026 (budget da 6 a 8,
prima C9 poi C8).

Regole, fissate prima di guardare qualsiasi dato:

- ogni giorno di calendario D (ora di New York, sabati e domeniche compresi), alle 16:30 di New York:
  r1 = P(D 10:00) / P(D-1 17:00) - 1 e r2 = P(D 16:30) / P(D 16:00) - 1, dove P(T) e il prezzo del perpetuo
  all'istante T, cioe la chiusura della candela da 30 minuti che finisce a T;
- r1 > 0 e r2 > 0: long; r1 < 0 e r2 < 0: short; altrimenti (anche uno dei due esattamente zero) nessun trade;
- ingresso a mercato alle 16:30 di New York, uscita a mercato alle 17:00 di New York, niente stop dentro la mezz'ora;
- posizione pari al 35% del patrimonio della strategia al momento dell'ingresso, leva al massimo 1;
- una candela mancante fra quelle che servono: nessun trade quel giorno (non si inventa un prezzo);
- gli orari seguono l'ora legale degli Stati Uniti (zoneinfo America/New_York).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class LastHalfHourParams:
    symbol: str = "BTC/USDT"
    first_from: time = time(17, 0)     # inizio di r1, il giorno prima
    first_to: time = time(10, 0)       # fine di r1
    last_from: time = time(16, 0)      # inizio di r2
    entry: time = time(16, 30)         # fine di r2 e ingresso
    exit: time = time(17, 0)           # uscita
    weight: Decimal = Decimal("0.35")
    max_leverage: Decimal = Decimal("1")
    bar_minutes: int = 30


def ny(day: date, t: time) -> datetime:
    """L'istante (in UTC) dell'ora `t` di New York del giorno `day`."""
    return datetime.combine(day, t, tzinfo=NEW_YORK).astimezone(UTC)


@dataclass(frozen=True)
class Plan:
    day: date
    prev_close: datetime   # D-1 17:00 NY
    first: datetime        # D 10:00 NY
    last_from: datetime    # D 16:00 NY
    entry: datetime        # D 16:30 NY
    exit: datetime         # D 17:00 NY


class LastHalfHour:
    name = "mezzora_finale"
    version = "C9-v1"
    interval = "30m"
    side = "both"

    def __init__(self, pairs: tuple[str, ...] = ("BTC/USDT",), params: LastHalfHourParams | None = None):
        self.pairs = tuple(pairs)
        self.p = params or LastHalfHourParams()

    def plan(self, day: date) -> Plan:
        p = self.p
        return Plan(day, ny(day - timedelta(days=1), p.first_from), ny(day, p.first_to), ny(day, p.last_from),
                    ny(day, p.entry), ny(day, p.exit))

    @staticmethod
    def direction(prev_close: Decimal, first: Decimal, last_from: Decimal, entry: Decimal) -> int:
        """+1 long, -1 short, 0 nessun trade."""
        r1 = first / prev_close - 1
        r2 = entry / last_from - 1
        if r1 > 0 and r2 > 0:
            return 1
        if r1 < 0 and r2 < 0:
            return -1
        return 0
