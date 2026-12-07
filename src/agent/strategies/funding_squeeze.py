"""Strategia B · Funding sotto la norma con open interest in crescita (short affollati).

Sui perpetui chi e long paga di solito lo 0,01% ogni 8 ore. Quando il funding di una moneta
scende sotto la sua norma (sotto lo 0,01% e fra il 20% piu basso dei suoi ultimi 30 giorni)
gli short sono piu affollati del solito; se intanto si aprono nuove posizioni (open interest
+3% in 24 ore) e il prezzo rompe il massimo della candela precedente, chi e short rischia di
dover ricomprare in fretta. Si compra spot quella candela, si incassa meta a +2R e si lascia
correre il resto con lo stop a pareggio finche il funding torna alla sua mediana di 30 giorni.

Versione B-v2, scritta e congelata il 7 dicembre 2026 prima di guardare qualsiasi risultato.
B-v1 (due regolamenti di fila sotto -0,01%) e scartata: scattava 0, 2 e 19 volte in un anno
su BTC, ETH e SOL, troppo poche per giudicarla.

Decide sulle candele 4h chiuse e complete; legge funding e open interest dagli eventi di mercato.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from ..data.source import Candle, FundingInfo, MarketEvent
from ..models import Exit, Intent, OrderType
from .base import HasPosition
from .indicators import Window

FOUR_HOURS = timedelta(hours=4)


@dataclass(frozen=True)
class FundingSqueezeParams:
    funding_ceiling: Decimal = Decimal("0.0001")  # l'ultimo regolamento deve stare sotto lo 0,01%...
    funding_quantile: Decimal = Decimal("0.20")   # ...e fra il 20% piu basso degli ultimi 30 giorni
    funding_window: timedelta = timedelta(days=30)
    min_settlements: int = 60                     # almeno 20 giorni di storia per dire cosa e normale
    oi_growth: Decimal = Decimal("0.03")          # open interest +3% in 24 ore
    oi_lookback: timedelta = timedelta(hours=24)
    oi_tolerance: timedelta = timedelta(hours=2)  # il dato "di 24 ore fa" puo essere vecchio fino a 26 ore
    low_bars: int = 3                             # minimo delle ultime 12 ore (3 candele 4h)
    stop_buffer: Decimal = Decimal("0.001")       # stop 0,1% sotto quel minimo
    max_stop_pct: Decimal = Decimal("0.04")       # ma mai piu lontano del 4%
    target_r: Decimal = Decimal("2")              # meta a +2R
    target_fraction: Decimal = Decimal("0.5")
    max_hold: timedelta = timedelta(hours=72)     # il resto esce col funding alla mediana, o dopo 72 ore
    entry_ttl_minutes: int = 120                  # limit valido 2 ore
    chase_bid: bool = False                       # il limit resta dov'e: niente inseguimento


class FundingSqueeze:
    name = "funding_squeeze"
    version = "B-v2"
    interval = "4h"

    def __init__(self, symbols: tuple[str, ...], params: FundingSqueezeParams | None = None):
        self.p = params or FundingSqueezeParams()
        self.symbols = symbols
        self._lows = {s: Window(self.p.low_bars) for s in symbols}
        self._prev_high: dict[str, Decimal | None] = {s: None for s in symbols}
        self._settled: dict[str, dict[datetime, Decimal]] = {s: {} for s in symbols}
        self._predicted: dict[str, Decimal | None] = {s: None for s in symbols}
        self._oi: dict[str, deque[tuple[datetime, Decimal]]] = {s: deque() for s in symbols}

    # --- dati ---------------------------------------------------------------------

    def warmup(self, candles: list[Candle]) -> None:
        for c in sorted(candles, key=lambda c: c.open_time):
            if c.symbol in self._lows and c.interval == self.interval:
                self._lows[c.symbol].push(c.low)
                self._prev_high[c.symbol] = c.high

    def warmup_market(self, events: list[MarketEvent]) -> None:
        for ev in sorted(events, key=lambda e: e.ts):
            self._absorb(ev)

    def _absorb(self, ev: MarketEvent) -> bool:
        if not isinstance(ev, FundingInfo) or ev.symbol not in self._settled:
            return False
        self._predicted[ev.symbol] = ev.funding_rate
        if ev.settled_rate is not None and ev.settled_time is not None:
            book = self._settled[ev.symbol]
            book[ev.settled_time] = ev.settled_rate
            oldest = max(book) - self.p.funding_window
            for t in [t for t in book if t <= oldest]:  # bastano gli ultimi 30 giorni
                del book[t]
        if ev.open_interest is not None:
            hist = self._oi[ev.symbol]
            if not hist or ev.ts > hist[-1][0]:
                hist.append((ev.ts, ev.open_interest))
            keep_from = ev.ts - self.p.oi_lookback - self.p.oi_tolerance - timedelta(hours=1)
            while len(hist) > 1 and hist[0][0] < keep_from:
                hist.popleft()
        return True

    def on_market(self, event: MarketEvent, has_position: HasPosition) -> list[Intent | Exit]:
        self._absorb(event)
        return []  # decide solo alla chiusura delle candele 4h

    def snapshot(self, symbol: str, now: datetime) -> dict:
        """Valori correnti, per il registro eventi, Telegram e i test."""
        book = self._settled[symbol]
        rates = sorted(book.values())
        last = book[max(book)] if book else None
        quantile = rates[int(self.p.funding_quantile * (len(rates) - 1))] if rates else None
        median = rates[(len(rates) - 1) // 2] if rates else None
        oi_now = self._oi[symbol][-1][1] if self._oi[symbol] else None
        return {"settled": last, "settlements": len(rates), "quantile": quantile, "median": median,
                "predicted": self._predicted[symbol], "oi_now": oi_now, "oi_change": self._oi_change(symbol, now)}

    def _oi_change(self, symbol: str, now: datetime) -> Decimal | None:
        hist = self._oi[symbol]
        if not hist:
            return None
        t_now, oi_now = hist[-1]
        if now - t_now > self.p.oi_tolerance:
            return None  # dato attuale troppo vecchio
        target = now - self.p.oi_lookback
        past = [(t, v) for t, v in hist if t <= target]
        if not past:
            return None
        t_past, oi_past = past[-1]
        if target - t_past > self.p.oi_tolerance or oi_past <= 0:
            return None
        return oi_now / oi_past - 1

    # --- decisioni ----------------------------------------------------------------

    def on_candle(self, candle: Candle, has_position: HasPosition) -> list[Intent | Exit]:
        if candle.symbol not in self._lows or candle.interval != self.interval:
            return []
        self._lows[candle.symbol].push(candle.low)
        prev_high, self._prev_high[candle.symbol] = self._prev_high[candle.symbol], candle.high
        now = candle.open_time + FOUR_HOURS  # momento della chiusura
        s = self.snapshot(candle.symbol, now)

        pos = has_position(candle.symbol)
        if pos:
            predicted = s["predicted"]
            if predicted is not None and s["median"] is not None and predicted >= s["median"]:
                return [Exit(self.name, candle.symbol, "funding tornato alla sua mediana: affollamento finito")]
            opened = getattr(pos, "opened_at", None)
            if opened is not None and now - opened >= self.p.max_hold:
                return [Exit(self.name, candle.symbol, "72 ore senza esito: uscita a tempo")]
            return []

        if not candle.complete or candle.close <= candle.open:
            return []
        if prev_high is None or candle.close <= prev_high:
            return []  # deve chiudere sopra il massimo della candela precedente
        last = s["settled"]
        if last is None or s["settlements"] < self.p.min_settlements:
            return []
        if last >= self.p.funding_ceiling or last > s["quantile"]:
            return []
        if s["oi_change"] is None or s["oi_change"] < self.p.oi_growth:
            return []
        lows = [self._lows[candle.symbol].ago(i) for i in range(self.p.low_bars)]
        if any(v is None for v in lows):
            return []
        entry = candle.close
        stop = max(min(lows) * (1 - self.p.stop_buffer), entry * (1 - self.p.max_stop_pct))
        if stop >= entry:
            return []
        risk = entry - stop
        return [
            Intent(
                strategy=self.name,
                symbol=candle.symbol,
                entry_price=entry,
                stop_price=stop,
                order_type=OrderType.LIMIT,
                target_price=entry + self.p.target_r * risk,
                target_fraction=self.p.target_fraction,
                breakeven_after_target=True,
                reason=(f"funding {last * 100:.4f}% sotto la norma (20% piu basso: {s['quantile'] * 100:.4f}%), "
                        f"open interest +{s['oi_change'] * 100:.1f}% in 24h, rottura del massimo 4h"),
            )
        ]
