"""Candidato 5 · deviazione e riconquista del supporto (versione C5-v1, idea di Alessandro dell'8/12/2026).

Candele giornaliere chiuse e complete; regole meccaniche del documento "Strategie piu profittevoli",
sezione "Idea di Alessandro", fissate prima di qualsiasi prova:

- supporto S = chiusura piu bassa fra 60 e 11 giorni prima (da C_{t-60} a C_{t-11});
- deviazione: la prima chiusura sotto S (ieri sopra o a S, oggi sotto). Da li S resta quello di quel
  giorno;
  D = minimo (low) piu basso dal primo giorno sotto S fino alla riconquista compresa;
- riconquista: entro 10 giorni dalla prima chiusura sotto S, una chiusura sopra S; altrimenti il setup
  e annullato;
- ritest: nei 10 giorni dopo la riconquista, una candela con minimo al massimo 2% sopra S
  (low <= S x 1,02) e chiusura sopra S. Una chiusura a S o sotto prima del ritest annulla il setup (e
  puo aprirne uno nuovo lo stesso giorno, con il suo S);
- ingresso il giorno dopo il ritest, cioe alla chiusura della candela del ritest (00:00 UTC): limit al
  bid come le altre strategie a stop stretti;
- stop D x 0,99; se e a piu del 15% dal prezzo d'ingresso, niente trade;
- uscita all'obiettivo (3 volte la distanza dello stop) o alla chiusura dopo 30 giorni;
- dimensione dal Risk Manager attuale (0,75% del capitale a rischio allo stop).

Un giorno mancante o una candela incompleta azzerano la storia della moneta: si riparte quando ci sono
di nuovo 61 chiusure consecutive. I setup scartati (stop oltre il 15%) restano in `skipped`.
Parametri fissati prima di qualsiasi backtest: non si ritoccano dopo.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from ..data.source import Candle
from ..models import Exit, Intent, OrderType


@dataclass(frozen=True)
class SupportReclaimParams:
    support_from: int = 60          # C_{t-60}
    support_to: int = 11            # C_{t-11}
    reclaim_days: int = 10
    retest_days: int = 10
    retest_band: Decimal = Decimal("0.02")
    stop_buffer: Decimal = Decimal("0.01")
    max_stop: Decimal = Decimal("0.15")
    target_r: Decimal = Decimal("3")
    max_days: int = 30
    entry_ttl_minutes: int = 60
    chase_bid: bool = True


@dataclass
class Setup:
    support: Decimal
    started: date            # primo giorno con chiusura sotto S
    low: Decimal             # D
    reclaimed: date | None = None


@dataclass
class _Coin:
    days: deque = field(default_factory=lambda: deque(maxlen=61))
    closes: deque = field(default_factory=lambda: deque(maxlen=61))
    setup: Setup | None = None


@dataclass(frozen=True)
class Signal:
    """Un ritest completato: cosa la strategia chiede (o perche non chiede nulla)."""

    symbol: str
    day: date                # giorno della candela del ritest
    support: Decimal
    deviation_low: Decimal
    entry: Decimal
    stop: Decimal
    target: Decimal | None
    skipped: str | None = None


class SupportReclaim:
    name = "deviazione_supporto"
    version = "C5-v1"
    interval = "1d"

    def __init__(self, symbols: tuple[str, ...], params: SupportReclaimParams | None = None):
        self.p = params or SupportReclaimParams()
        self.symbols = tuple(symbols)
        self._c: dict[str, _Coin] = {}
        self.signals: list[Signal] = []  # tutti i ritest, anche quelli scartati

    def _coin(self, symbol: str) -> _Coin:
        if symbol not in self._c:
            n = self.p.support_from + 1
            self._c[symbol] = _Coin(deque(maxlen=n), deque(maxlen=n))
        return self._c[symbol]

    def warmup(self, candles: list[Candle]) -> None:
        for c in sorted(candles, key=lambda c: c.open_time):
            self._step(c)

    def on_candle(self, candle: Candle, has_position) -> list:
        if candle.interval != self.interval or candle.symbol not in self.symbols:
            return []
        out: list = []
        pos = has_position(candle.symbol)
        close_time = candle.open_time + timedelta(days=1)
        if pos and close_time - pos.opened_at >= timedelta(days=self.p.max_days):
            out.append(Exit(self.name, candle.symbol, f"{self.p.max_days} giorni senza obiettivo ne stop"))
        sig = self._step(candle)
        if sig is not None and sig.skipped is None and not pos:
            out.append(Intent(self.name, candle.symbol, sig.entry, sig.stop, OrderType.LIMIT, sig.target,
                              reason=f"ritest del supporto {sig.support} dopo la deviazione (minimo {sig.deviation_low})"))
        return out

    def _step(self, c: Candle) -> Signal | None:
        """Aggiunge la candela e fa avanzare il setup; restituisce il ritest, se c'e oggi."""
        if c.interval != self.interval or c.symbol not in self.symbols:
            return None
        coin = self._coin(c.symbol)
        day = c.open_time.date()
        if coin.days and day <= coin.days[-1]:
            return None
        if not c.closed or not c.complete or (coin.days and day != coin.days[-1] + timedelta(days=1)):
            coin.days.clear()
            coin.closes.clear()
            coin.setup = None
            if not c.closed or not c.complete:
                return None
        coin.days.append(day)
        coin.closes.append(c.close)
        p = self.p
        s = coin.setup
        if s is not None and s.reclaimed is None:  # in deviazione
            s.low = min(s.low, c.low)
            if c.close > s.support and (day - s.started).days <= p.reclaim_days:
                s.reclaimed = day
                return None
            if (day - s.started).days >= p.reclaim_days:
                coin.setup = None
            return None
        if s is not None:  # riconquistato: si aspetta il ritest
            if c.close <= s.support:
                coin.setup = None  # tornato sotto: annullato, si guarda se e una deviazione nuova (sotto)
            elif c.low <= s.support * (1 + p.retest_band):
                coin.setup = None
                return self._signal(c, s)
            elif (day - s.reclaimed).days >= p.retest_days:
                coin.setup = None
                return None
            else:
                return None
        if len(coin.closes) < p.support_from + 1:
            return None
        window = [coin.closes[-1 - k] for k in range(p.support_to, p.support_from + 1)]
        support = min(window)
        if c.close < support and coin.closes[-2] >= support:  # la prima chiusura sotto S (un attraversamento)
            coin.setup = Setup(support, day, c.low)
        return None

    def _signal(self, c: Candle, s: Setup) -> Signal:
        p = self.p
        entry = c.close
        stop = s.low * (1 - p.stop_buffer)
        if stop >= entry or (entry - stop) / entry > p.max_stop:
            sig = Signal(c.symbol, c.open_time.date(), s.support, s.low, entry, stop, None,
                         skipped=f"stop a piu del {p.max_stop:.0%} dall'ingresso")
        else:
            sig = Signal(c.symbol, c.open_time.date(), s.support, s.low, entry, stop,
                         entry + p.target_r * (entry - stop))
        self.signals.append(sig)
        return sig
