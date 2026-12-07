"""Strategia C · Divergenza fra prezzo e flusso degli acquisti (CVD).

Il prezzo fa un nuovo minimo di 48 ore, ma il saldo cumulato fra acquisti e vendite aggressive
(CVD) resta sopra il valore che aveva al minimo precedente: chi vende spinge meno di prima.
Il setup si arma alla chiusura della candela 1h del minimo; si entra solo se il prezzo poi
supera il massimo di quella candela, con un limit proprio a quel massimo (si compra sul
ritorno, non inseguendo). Stop poco sotto il nuovo minimo, target a 2,5R, uscita a tempo.

Parametri dal documento di progetto, versione v1.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from ..data.source import Candle, MarketEvent, Trade
from ..models import Exit, Intent, OrderType
from .base import HasPosition

ONE_HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class FlowDivergenceParams:
    low_bars: int = 48                     # nuovo minimo delle ultime 48 ore
    min_gap_bars: int = 6                  # il minimo precedente deve avere almeno 6 ore
    stop_buffer: Decimal = Decimal("0.002")  # stop 0,2% sotto il nuovo minimo
    target_r: Decimal = Decimal("2.5")
    arm_for: timedelta = timedelta(hours=4)  # setup e limit validi 4 ore dalla chiusura della candela
    max_hold: timedelta = timedelta(hours=36)
    entry_ttl_minutes: int = 240
    chase_bid: bool = False                # il limit resta al massimo della candela


@dataclass(frozen=True)
class _Bar:
    low: Decimal
    cvd: Decimal | None  # None se il flusso di questa ora non e noto


@dataclass(frozen=True)
class Setup:
    high: Decimal
    low: Decimal
    armed_at: datetime
    expires_at: datetime
    cvd_now: Decimal
    cvd_before: Decimal


class FlowDivergence:
    name = "flow_divergence"
    version = "C-v1"
    interval = "1h"

    def __init__(self, symbols: tuple[str, ...], params: FlowDivergenceParams | None = None):
        self.p = params or FlowDivergenceParams()
        self.symbols = symbols
        self._bars: dict[str, deque[_Bar]] = {s: deque(maxlen=self.p.low_bars - 1) for s in symbols}
        self._cvd: dict[str, Decimal] = {s: Decimal(0) for s in symbols}
        self.setups: dict[str, Setup] = {}

    def warmup(self, candles: list[Candle]) -> None:
        for c in sorted(candles, key=lambda c: c.open_time):
            if c.symbol in self._bars and c.interval == self.interval:
                self._check(c)
        self.setups.clear()  # nessun ingresso nato dallo storico

    def _check(self, c: Candle) -> Setup | None:
        """Aggiorna CVD e minimi; restituisce il setup se questa candela lo arma."""
        delta = c.flow_delta if c.complete else None
        bars = self._bars[c.symbol]
        if delta is None:
            # Un buco nel flusso rende il CVD di prima non confrontabile con quello di dopo:
            # i valori vecchi si dimenticano (i minimi restano) e il conto riparte da zero.
            self._cvd[c.symbol] = Decimal(0)
            kept = [_Bar(b.low, None) for b in bars]
            bars.clear()
            bars.extend(kept)
            cvd = None
        else:
            cvd = self._cvd[c.symbol] + delta
            self._cvd[c.symbol] = cvd
        history = list(bars)
        bars.append(_Bar(c.low, cvd))
        if cvd is None or len(history) < self.p.low_bars - 1:
            return None
        if c.low >= min(b.low for b in history):
            return None  # non e un nuovo minimo di 48 ore
        older = history[: len(history) - (self.p.min_gap_bars - 1)]
        if not older:
            return None
        before = min(older, key=lambda b: b.low)
        if before.cvd is None or cvd <= before.cvd:
            return None
        close_time = c.open_time + ONE_HOUR
        return Setup(c.high, c.low, close_time, close_time + self.p.arm_for, cvd, before.cvd)

    def on_candle(self, candle: Candle, has_position: HasPosition) -> list[Intent | Exit]:
        if candle.symbol not in self._bars or candle.interval != self.interval:
            return []
        setup = self._check(candle)
        now = candle.open_time + ONE_HOUR
        pos = has_position(candle.symbol)
        if pos:
            self.setups.pop(candle.symbol, None)
            opened = getattr(pos, "opened_at", None)
            if opened is not None and now - opened >= self.p.max_hold:
                return [Exit(self.name, candle.symbol, "36 ore senza target ne stop: uscita a tempo")]
            return []
        old = self.setups.get(candle.symbol)
        if setup is not None:
            self.setups[candle.symbol] = setup
        elif old is not None and (now >= old.expires_at or candle.low < old.low):
            del self.setups[candle.symbol]  # scaduto, o minimo rotto senza divergenza
        return []

    def on_market(self, event: MarketEvent, has_position: HasPosition) -> list[Intent | Exit]:
        if not isinstance(event, Trade):
            return []
        setup = self.setups.get(event.symbol)
        if setup is None or event.price <= setup.high:
            return []
        del self.setups[event.symbol]  # un solo tentativo per setup
        if event.ts >= setup.expires_at or has_position(event.symbol):
            return []
        entry = setup.high
        stop = setup.low * (1 - self.p.stop_buffer)
        return [
            Intent(
                strategy=self.name,
                symbol=event.symbol,
                entry_price=entry,
                stop_price=stop,
                order_type=OrderType.LIMIT,
                target_price=entry + self.p.target_r * (entry - stop),
                expires_at=setup.expires_at,
                reason=(f"nuovo minimo di 48 ore con flusso acquisti piu forte del minimo precedente "
                        f"(CVD {setup.cvd_now:.2f} contro {setup.cvd_before:.2f}); prezzo sopra il "
                        f"massimo della candela del minimo"),
            )
        ]
