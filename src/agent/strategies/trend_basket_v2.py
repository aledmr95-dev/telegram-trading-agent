"""Candidato 2 · A-v2, la A ricostruita su candele giornaliere (versione A-v2, congelata nel registro prove).

Universo fisso: BTC, ETH, SOL, BNB, XRP, LINK. Prima del 2024 una moneta e idonea solo dopo 365
giorni di storia su Binance (dalla data di quotazione, se nota; altrimenti dal primo giorno visto).

Sulla chiusura giornaliera C_t, confronti stretti:
- ingresso: C_t > EMA30_t, EMA30_t > EMA30 di 5 giorni prima, C_t > chiusura di 7 giorni prima;
- filtro di mercato: nessun nuovo ingresso se la chiusura di BTC non e sopra la sua SMA200;
- uscita: C_t < EMA30_t x 0,98;
- peso: il minore fra 17,5% e 17,5% x 60% / sigma_30, ricalcolato ogni giorno (la soglia dei 5 punti
  la applica il motore); senza sigma_30 il peso e zero;
- massimo 4 posizioni. Se i posti non bastano entrano le monete con rendimento a 7 giorni piu alto, a
  parita in ordine alfabetico. Una posizione aperta non viene mai sostituita.

Se manca la candela completa di ieri per una moneta, o un giorno nella finestra che le serve, quella
moneta resta com'e (niente ingresso ne uscita); senza la chiusura di BTC (o con un buco nelle sue 200)
nessun nuovo ingresso.
Parametri fissati prima di qualsiasi backtest: non si ritoccano dopo.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from ..data.source import Candle
from ..models import Target
from .daily import DailySeries

ZERO = Decimal(0)


@dataclass(frozen=True)
class TrendBasketV2Params:
    ema_days: int = 30
    slope_days: int = 5
    momentum_days: int = 7
    exit_band: Decimal = Decimal("0.02")
    market_symbol: str = "BTC/USDT"
    market_sma: int = 200
    vol_days: int = 30
    vol_target: Decimal = Decimal("0.60")
    max_weight: Decimal = Decimal("0.175")
    max_positions: int = 4
    history_days: int = 365
    history_rule_until: date = date(2024, 1, 1)


class TrendBasketV2:
    name = "trend_basket_v2"
    version = "A-v2"
    interval = "1d"
    universe = ("BTC/USDT", "ETH/USDT", "SOL/USDT", "BNB/USDT", "XRP/USDT", "LINK/USDT")  # registrato

    def __init__(self, symbols: tuple[str, ...], params: TrendBasketV2Params | None = None,
                 listed: dict[str, date] | None = None):
        self.p = params or TrendBasketV2Params()
        self.symbols = symbols
        self.listed = dict(listed or {})  # data di quotazione su Binance, se nota (backtest)
        keep = max(self.p.market_sma, self.p.vol_days + 1, self.p.momentum_days + 1) + 5
        names = set(symbols) | {self.p.market_symbol}
        self._s = {s: DailySeries(keep=keep, ema_periods=(self.p.ema_days,), ema_lookback=self.p.slope_days)
                   for s in names}

    def warmup(self, candles: list[Candle]) -> None:
        for c in sorted(candles, key=lambda c: c.open_time):
            self.on_candle(c, lambda _: None)

    def on_candle(self, candle: Candle, has_position) -> list:
        if candle.interval == self.interval and candle.symbol in self._s:
            self._s[candle.symbol].add(candle)
        return []

    def _window(self) -> int:
        return max(self.p.ema_days + self.p.slope_days, self.p.vol_days + 1, self.p.momentum_days + 1)

    def stale(self, day: date) -> set[str]:
        """Monete (e BTC per il filtro) senza la candela completa di ieri o con un buco: da ricostruire."""
        yesterday = day - timedelta(days=1)
        out = {s for s in self.symbols if self._s[s].last_day != yesterday or self._s[s].gap(self._window())}
        b = self._s[self.p.market_symbol]
        if b.last_day != yesterday or b.gap(self.p.market_sma):
            out.add(self.p.market_symbol)
        return out

    def rebuild(self, symbol: str, candles: list[Candle]) -> None:
        """Serie rifatta da zero dallo storico dell'exchange (solo candele chiuse e complete).

        La data di quotazione resta quella nota o il primo giorno visto prima."""
        old = self._s.get(symbol)
        if old is None:
            return
        first = old.first_day
        new = DailySeries(keep=old.closes.maxlen, ema_periods=(self.p.ema_days,), ema_lookback=self.p.slope_days)
        for c in sorted(candles, key=lambda c: c.open_time):
            new.add(c)
        if first is not None and (new.first_day is None or first < new.first_day):
            new.first_day = first
        self._s[symbol] = new

    # --- regole ---------------------------------------------------------------------

    def eligible(self, symbol: str, day: date) -> bool:
        if day >= self.p.history_rule_until:
            return True
        first = self.listed.get(symbol) or self._s[symbol].first_day
        return first is not None and (day - first).days >= self.p.history_days

    def weight(self, symbol: str) -> Decimal:
        sig = self._s[symbol].sigma(self.p.vol_days)
        if sig is None:
            return ZERO
        if sig <= 0:
            return self.p.max_weight
        return min(self.p.max_weight, self.p.max_weight * self.p.vol_target / sig)

    def market_ok(self, day: date) -> bool:
        b = self._s[self.p.market_symbol]
        sma = b.sma(self.p.market_sma)
        return (b.last_day == day - timedelta(days=1) and not b.gap(self.p.market_sma) and sma is not None
                and b.close() > sma)

    def entry_signal(self, symbol: str) -> bool:
        s = self._s[symbol]
        c, e, e_prev = s.close(), s.ema(self.p.ema_days), s.ema(self.p.ema_days, self.p.slope_days)
        c_prev = s.close(self.p.momentum_days)
        if None in (c, e, e_prev, c_prev):
            return False
        return c > e and e > e_prev and c > c_prev

    def exit_signal(self, symbol: str) -> bool:
        s = self._s[symbol]
        c, e = s.close(), s.ema(self.p.ema_days)
        return e is not None and c < e * (1 - self.p.exit_band)

    def momentum(self, symbol: str) -> Decimal:
        s = self._s[symbol]
        return s.close() / s.close(self.p.momentum_days) - 1

    def targets(self, day: date, current: dict[str, Decimal]) -> list[Target]:
        yesterday = day - timedelta(days=1)
        fresh = [s for s in self.symbols if self._s[s].last_day == yesterday and not self._s[s].gap(self._window())]
        held = {s for s in self.symbols if current.get(s, ZERO) > 0}
        out: list[Target] = []
        exited = set()
        for sym in sorted(held & set(fresh)):
            if self.exit_signal(sym):
                exited.add(sym)
                out.append(Target(self.name, sym, ZERO, "chiusura sotto EMA30 x 0,98"))
            else:
                out.append(Target(self.name, sym, self.weight(sym), "posizione tenuta, peso dalla volatilita"))
        # posti liberi dopo le uscite di oggi; una moneta appena uscita non rientra lo stesso giorno
        free = self.p.max_positions - len(held - exited)
        if free <= 0 or not self.market_ok(day):
            return out + [Target(self.name, s, ZERO, "nessun ingresso") for s in fresh if s not in held]
        candidates = [s for s in fresh if s not in held and self.eligible(s, day) and self.entry_signal(s)
                      and self.weight(s) > 0]
        candidates.sort(key=lambda s: (-self.momentum(s), s))
        chosen = candidates[:free]
        for sym in fresh:
            if sym in held:
                continue
            if sym in chosen:
                out.append(Target(self.name, sym, self.weight(sym),
                                  "sopra EMA30 in salita, rendimento 7 giorni positivo, BTC sopra SMA200"))
            else:
                out.append(Target(self.name, sym, ZERO, "nessun ingresso"))
        return out
