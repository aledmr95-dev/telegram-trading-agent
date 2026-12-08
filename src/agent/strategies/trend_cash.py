"""Candidato 1 · BTC-ETH trend con cassa (versione C1-v1, congelata nel registro prove).

Per ciascuna moneta, sulla chiusura giornaliera C_t:
- s = 1/3 per ogni media superata fra SMA50, SMA100 e SMA200 (C_t strettamente sopra);
- f = il minore fra 1 e 50% / sigma_30;
- peso = 35% x s x f del capitale della strategia; il resto resta in USDT.

Una media non ancora calcolabile (storico troppo corto) conta come non superata; senza sigma_30 il
peso e zero. Se manca la candela completa di ieri, o un giorno nella finestra piu lunga (200 giorni),
quella moneta resta com'e. Universo fisso: BTC ed ETH.
Parametri fissati prima di qualsiasi backtest: non si ritoccano dopo.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from ..data.source import Candle
from ..models import Target
from .daily import DailySeries


@dataclass(frozen=True)
class TrendCashParams:
    smas: tuple[int, ...] = (50, 100, 200)
    vol_days: int = 30
    vol_target: Decimal = Decimal("0.50")
    max_weight: Decimal = Decimal("0.35")


class TrendCash:
    name = "trend_cassa"
    version = "C1-v1"
    interval = "1d"
    universe = ("BTC/USDT", "ETH/USDT")  # registrato: un altro paniere e un'altra prova

    def __init__(self, symbols: tuple[str, ...], params: TrendCashParams | None = None):
        self.p = params or TrendCashParams()
        self.symbols = symbols
        self._s = {s: DailySeries(keep=max(self.p.smas) + 5) for s in symbols}

    def warmup(self, candles: list[Candle]) -> None:
        for c in sorted(candles, key=lambda c: c.open_time):
            self.on_candle(c, lambda _: None)

    def on_candle(self, candle: Candle, has_position) -> list:
        if candle.interval == self.interval and candle.symbol in self._s:
            self._s[candle.symbol].add(candle)
        return []

    def stale(self, day: date) -> set[str]:
        """Monete senza la candela completa di ieri o con un buco nella finestra: da ricostruire."""
        n = max(max(self.p.smas), self.p.vol_days + 1)
        return {s for s in self.symbols
                if self._s[s].last_day != day - timedelta(days=1) or self._s[s].gap(n)}

    def rebuild(self, symbol: str, candles: list[Candle]) -> None:
        """Serie rifatta da zero dallo storico dell'exchange (solo candele chiuse e complete)."""
        if symbol in self._s:
            self._s[symbol] = DailySeries(keep=self._s[symbol].closes.maxlen)
            for c in sorted(candles, key=lambda c: c.open_time):
                self._s[symbol].add(c)

    def weight(self, symbol: str) -> tuple[Decimal, str]:
        s = self._s[symbol]
        c = s.close()
        above = [n for n in self.p.smas if (m := s.sma(n)) is not None and c > m]
        sig = s.sigma(self.p.vol_days)
        if sig is None:
            return Decimal(0), f"storico corto per sigma {self.p.vol_days}"
        f = min(Decimal(1), self.p.vol_target / sig) if sig > 0 else Decimal(1)
        sig_txt = f"{sig:.4f}"
        w = self.p.max_weight * Decimal(len(above)) / Decimal(len(self.p.smas)) * f
        return w, f"sopra SMA {above or 'nessuna'}, sigma30 {sig_txt}"

    def targets(self, day: date, current: dict[str, Decimal]) -> list[Target]:
        out = []
        stale = self.stale(day)
        for sym in self.symbols:
            if sym in stale:
                continue  # manca la candela di ieri o c'e un buco: la moneta resta com'e
            w, why = self.weight(sym)
            out.append(Target(self.name, sym, w, why))
        return out
