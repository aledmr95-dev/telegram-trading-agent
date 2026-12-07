"""Strategia A · Trend lento a paniere.

Stare dentro le monete che salgono in modo stabile, fuori dalle altre. Decide sulle candele
4h chiuse e complete. Parametri dal documento di progetto, versione v1.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ..data.source import Candle
from ..models import Exit, Intent, OrderType
from .base import HasPosition
from .indicators import EMA, Window


@dataclass(frozen=True)
class TrendBasketParams:
    ema_bars: int = 180          # 30 giorni di candele 4h
    slope_bars: int = 30         # pendenza misurata sugli ultimi 5 giorni
    momentum_bars: int = 42      # rendimento a 7 giorni
    exit_band: Decimal = Decimal("0.02")   # esce sotto la media di oltre il 2%
    stop_pct: Decimal = Decimal("0.08")    # stop di sicurezza
    entry_ttl_minutes: int = 60            # limit valido un'ora, riprezzato dal motore


class TrendBasket:
    name = "trend_basket"
    version = "A-v1"
    interval = "4h"

    def __init__(self, symbols: tuple[str, ...], params: TrendBasketParams | None = None):
        self.p = params or TrendBasketParams()
        self.symbols = symbols
        lookback = max(self.p.slope_bars, self.p.momentum_bars)
        self._ema = {s: EMA(self.p.ema_bars) for s in symbols}
        self._ema_hist = {s: Window(lookback) for s in symbols}
        self._close_hist = {s: Window(lookback) for s in symbols}

    def _update(self, c: Candle) -> None:
        e = self._ema[c.symbol].update(c.close)
        self._ema_hist[c.symbol].push(e)
        self._close_hist[c.symbol].push(c.close)

    def warmup(self, candles: list[Candle]) -> None:
        for c in sorted(candles, key=lambda c: c.open_time):
            if c.symbol in self._ema and c.interval == self.interval:
                self._update(c)

    def snapshot(self, symbol: str) -> dict:
        """Valori correnti degli indicatori, per il registro eventi e per Telegram."""
        e, c = self._ema_hist[symbol], self._close_hist[symbol]
        return {"ema": e.ago(0), "ema_prev": e.ago(self.p.slope_bars),
                "close": c.ago(0), "close_prev": c.ago(self.p.momentum_bars)}

    def on_candle(self, candle: Candle, has_position: HasPosition) -> list[Intent | Exit]:
        if candle.symbol not in self._ema or candle.interval != self.interval:
            return []
        self._update(candle)
        s = self.snapshot(candle.symbol)
        ema, ema_prev, close, close_prev = s["ema"], s["ema_prev"], s["close"], s["close_prev"]
        if ema is None:
            return []

        if has_position(candle.symbol):
            # L'uscita vale anche su una candela incompleta: un minuto mancante non deve tenere dentro.
            if close < ema * (1 - self.p.exit_band):
                return [Exit(self.name, candle.symbol, "chiusura 4h sotto la media di 30 giorni")]
            return []
        if not candle.complete:
            return []  # dati mancanti: niente nuovi ingressi su questa candela

        if ema_prev is None or close_prev is None:
            return []
        if close > ema and ema > ema_prev and close > close_prev:
            return [
                Intent(
                    strategy=self.name,
                    symbol=candle.symbol,
                    entry_price=close,
                    stop_price=close * (1 - self.p.stop_pct),
                    order_type=OrderType.LIMIT,
                    reason="sopra la media di 30 giorni, media in salita, rendimento 7 giorni positivo",
                )
            ]
        return []
