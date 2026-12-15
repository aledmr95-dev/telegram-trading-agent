"""Candidato 6 · trend al ribasso: C1 rovesciato con short su futures perpetui (versione C6-v1, congelata).

Regole del documento "Strategie piu profittevoli", sezione "Passo successivo (15 dicembre 2026)", scelte da
Alessandro il 15/12/2026 e fissate prima di qualsiasi backtest:

Per BTC ed ETH, sulla chiusura giornaliera spot C_t (la stessa serie di C1):
- s = 1/3 per ogni media superata fra SMA50, SMA100 e SMA200 (C_t strettamente sopra), come C1;
- f = il minore fra 1 e 50% / sigma_30, come C1;
- peso short = 35% x (1 - s) x f del capitale della strategia, venduto sul future perpetuo in USDT della
  moneta; il resto resta in USDT come margine.
Leva al massimo 1 (controvalore short totale mai oltre il patrimonio); stop d'emergenza 25% sopra il prezzo
medio di vendita; il funding e un flusso di cassa vero della posizione (lo short lo paga quando il tasso e
negativo e lo incassa quando e positivo). Tetti del mandato al 70% e soglia dei 5 punti come le strategie a
pesi (`weights.plan` sulla grandezza dell'esposizione).

Una media non ancora calcolabile conta come non superata (quindi spinge verso lo short solo con s); senza
sigma_30 il peso e zero. Se manca la candela completa di ieri, o un giorno nella finestra piu lunga, quella
moneta resta com'e. Universo fisso: BTC ed ETH.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from ..data.source import Candle
from ..models import Target
from .daily import DailySeries


@dataclass(frozen=True)
class TrendShortParams:
    smas: tuple[int, ...] = (50, 100, 200)
    vol_days: int = 30
    vol_target: Decimal = Decimal("0.50")
    max_weight: Decimal = Decimal("0.35")
    emergency_stop: Decimal = Decimal("0.25")  # sopra il prezzo medio di vendita
    max_leverage: Decimal = Decimal("1")


class TrendShort:
    name = "trend_ribasso"
    version = "C6-v1"
    interval = "1d"
    side = "short"  # vende sul future perpetuo: il backtest lento spot non la fa girare
    universe = ("BTC/USDT", "ETH/USDT")  # registrato: un altro paniere e un'altra prova

    def __init__(self, symbols: tuple[str, ...], params: TrendShortParams | None = None):
        self.p = params or TrendShortParams()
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
        n = max(max(self.p.smas), self.p.vol_days + 1)
        return {s for s in self.symbols
                if self._s[s].last_day != day - timedelta(days=1) or self._s[s].gap(n)}

    def weight(self, symbol: str) -> tuple[Decimal, str]:
        s = self._s[symbol]
        c = s.close()
        above = [n for n in self.p.smas if (m := s.sma(n)) is not None and c > m]
        sig = s.sigma(self.p.vol_days)
        if sig is None:
            return Decimal(0), f"storico corto per sigma {self.p.vol_days}"
        f = min(Decimal(1), self.p.vol_target / sig) if sig > 0 else Decimal(1)
        down = Decimal(1) - Decimal(len(above)) / Decimal(len(self.p.smas))
        return self.p.max_weight * down * f, f"short: sopra SMA {above or 'nessuna'}, sigma30 {sig:.4f}"

    def targets(self, day: date, current: dict[str, Decimal]) -> list[Target]:
        """Pesi short (grandezza dell'esposizione venduta) per la decisione del giorno `day`."""
        out = []
        stale = self.stale(day)
        for sym in self.symbols:
            if sym in stale:
                continue
            w, why = self.weight(sym)
            out.append(Target(self.name, sym, w, why))
        return out
