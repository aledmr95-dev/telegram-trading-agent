"""Candidato 3 · paniere a rottura dei massimi (versione C3-v1, congelata nel registro prove).

Versione semplificata di Zarattini, Pagani e Barbon (2025): piu orizzonti insieme, stop che sale col prezzo,
pesi sulla volatilita. Solo acquisti spot. Regole del documento "Strategie piu profittevoli", sezione "3 ·
Paniere a rottura dei massimi", decise prima di qualsiasi backtest e non ritoccabili dopo.

Paniere: `rotating_basket` (le 10 monete con il volume mediano a 30 giorni piu alto, come erano a quella data).

Per ogni moneta tre sotto-sistemi, N = 20, 60 e 120 giorni, sulla chiusura giornaliera C_t:
- ingresso (solo se la moneta e nel paniere del giorno t): C_t strettamente sopra la chiusura piu alta fra
  C_t-N e C_t-1 (C_t esclusa);
- L_t = meta fra la chiusura piu alta e la piu bassa fra C_t-N e C_t-1;
- all'ingresso stop = L_t; nei giorni dopo stop = il maggiore fra lo stop di ieri e L_t (non scende mai);
- uscita se C_t e strettamente sotto lo stop (anche fuori dal paniere); dopo un'uscita il sotto-sistema
  puo rientrare a una nuova rottura.
Stato della moneta = sotto-sistemi attivi / 3. Peso = stato x 17,5% x il minore fra 1 e 60% / sigma_60;
senza sigma_60 il peso e zero. Poi i tetti del mandato (li applica `weights.plan`).

Una moneta senza la candela di t non aggiorna i suoi sotto-sistemi quel giorno; con un buco nelle 121
chiusure un sotto-sistema non entra e non sposta lo stop (l'uscita sullo stop gia fissato si controlla), e
nella finestra di sigma_60 la moneta resta com'e. Parametri fissati prima di qualsiasi backtest.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from ..data.source import Candle
from ..models import Target
from .daily import DailySeries
from .rotating_basket import VolumeBook, ranking

TWO = Decimal(2)


@dataclass(frozen=True)
class BreakoutParams:
    horizons: tuple[int, ...] = (20, 60, 120)
    vol_days: int = 60
    vol_target: Decimal = Decimal("0.60")
    max_weight: Decimal = Decimal("0.175")


class BreakoutBasket:
    name = "paniere_rotture"
    version = "C3-v1"
    interval = "1d"
    universe = "paniere a rotazione: le 10 monete con il volume mediano a 30 giorni piu alto (rotating_basket)"

    def __init__(self, symbols: tuple[str, ...] = (), params: BreakoutParams | None = None):
        self.p = params or BreakoutParams()
        self.symbols = symbols  # monete seguite dal motore (vuoto: tutte quelle che arrivano)
        self.book = VolumeBook()
        self._s: dict[str, DailySeries] = {}
        self.stops: dict[str, dict[int, Decimal]] = {}  # moneta -> {N: stop} dei sotto-sistemi attivi
        self.basket: list[str] = []
        self.stepped: date | None = None  # ultimo giorno t chiuso dai sotto-sistemi

    @property
    def _keep(self) -> int:
        return max(max(self.p.horizons), self.p.vol_days) + 5

    def warmup(self, candles: list[Candle]) -> None:
        for c in sorted(candles, key=lambda c: c.open_time):
            self.on_candle(c, lambda _: None)

    def on_candle(self, candle: Candle, has_position) -> list:
        if candle.interval == self.interval and (not self.symbols or candle.symbol in self.symbols):
            s = self._s.setdefault(candle.symbol, DailySeries(keep=self._keep))
            if s.add(candle):
                self.book.add(candle)
        return []

    def _previous(self, s: DailySeries, n: int) -> list[Decimal] | None:
        """C_t-N ... C_t-1, se ci sono tutte senza buchi."""
        if len(s.closes) < n + 1 or s.gap(n + 1):
            return None
        return [s.close(i) for i in range(1, n + 1)]

    def step(self, t: date, basket: list[str] | None = None) -> None:
        """Chiusura del giorno t: paniere e sotto-sistemi, una volta per giorno e in ordine di tempo.
        `basket` sostituisce il paniere calcolato (solo il backtest, per togliere una moneta alla volta)."""
        if self.stepped is not None and t <= self.stepped:
            return
        self.basket = list(basket) if basket is not None else ranking(self.book, t)
        inside = set(self.basket)
        for pair in sorted(set(self.stops) | inside):
            s = self._s.get(pair)
            if s is None or s.last_day != t:
                continue  # niente candela di t: i sotto-sistemi restano come sono
            active = self.stops.setdefault(pair, {})
            c = s.close()
            for n in self.p.horizons:
                prev = self._previous(s, n)
                mid = (max(prev) + min(prev)) / TWO if prev is not None else None
                if n in active:
                    if mid is not None:
                        active[n] = max(active[n], mid)
                    if c < active[n]:
                        del active[n]
                elif pair in inside and prev is not None and c > max(prev):
                    active[n] = mid
            if not active:
                del self.stops[pair]
        self.stepped = t

    def weight(self, symbol: str) -> tuple[Decimal, str]:
        active = sorted(self.stops.get(symbol, {}))
        if not active:
            return Decimal(0), "nessun sotto-sistema attivo"
        sig = self._s[symbol].sigma(self.p.vol_days)
        if sig is None:
            return Decimal(0), f"storico corto per sigma {self.p.vol_days}"
        f = min(Decimal(1), self.p.vol_target / sig) if sig > 0 else Decimal(1)
        state = Decimal(len(active)) / Decimal(len(self.p.horizons))
        return state * self.p.max_weight * f, f"rotture attive N={active}, sigma60 {sig:.4f}"

    def targets(self, day: date, current: dict[str, Decimal], basket: list[str] | None = None) -> list[Target]:
        """Pesi per la decisione del giorno `day`, sulla chiusura di ieri. Monete senza la candela di ieri o con
        un buco nella finestra di sigma_60 restano come sono (nessun Target)."""
        t = day - timedelta(days=1)
        self.step(t, basket)
        out = []
        for sym in sorted(set(self.basket) | set(self.stops) | set(current)):
            s = self._s.get(sym)
            if s is None or s.last_day != t or s.gap(self.p.vol_days + 1):
                continue
            w, why = self.weight(sym)
            out.append(Target(self.name, sym, w, why))
        return out
