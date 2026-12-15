"""Candidato 7 · rottura e retest dei livelli settimanali (versione C7-v1, congelata nel registro prove).

Strategia intraday su candele da 1 ora chiuse, solo acquisti spot. Regole del documento "Strategie piu
profittevoli", sezione "Candidato 7" (scelta di Alessandro del 15/12/2026), decise prima di qualsiasi backtest e
non ritoccabili dopo. Le scelte di dettaglio che il documento non fissava sono scritte qui e nel registro, prima
di vedere qualsiasi dato.

Questo file trova i segnali di una moneta (rottura, retest e filtri della moneta e del mercato). Il paniere del
giorno (`rotating_basket`, lo stesso di C3), la dimensione (Risk Manager: 0,75% allo stop), al massimo 2
posizioni aperte, 2 nuovi trade al giorno (UTC) e la gestione dei trade aperti li applica chi esegue (backtest o
agente), con le regole qui sotto.

Livelli, per una candela della settimana W (lunedi 00:00 - domenica 23:59 UTC):
- L1 = massimo della settimana W-1; L4 = massimo delle settimane da W-4 a W-1 (servono tutte e quattro, con almeno
  una candela ciascuna). Se coincidono c'e un livello solo.
Rottura di un livello L: candela chiusa con chiusura > L, quella dell'ora prima (contigua) con chiusura <= L, e
volume >= 1,5 volte la media dei volumi delle 20 candele precedenti. Se una candela rompe sia L1 sia L4 conta la
rottura di L4. Il livello successivo di una rottura di L1 e L4 (se piu alto); di L4 nessuno.
Retest: nelle 24 ore dopo la candela di rottura (aperture fino a 24 ore dopo la sua), la prima candela con minimo
<= L x 1,003 e chiusura > L. Una chiusura <= L prima del retest annulla la rottura (rottura fallita). Ingresso alla
chiusura della candela di retest. Una rottura da al massimo un retest, valido o scartato dai filtri.
Filtri all'ingresso (sulla candela di retest):
- RSI a 14 ore (Wilder) fra 50 e 75 compresi;
- stop = minimo della candela di retest - 0,3 x ATR a 14 ore (Wilder); distanza dall'ingresso fra 0,8% e 3%
  compresi, altrimenti niente trade;
- token forte: rendimento a 7 giorni (168 ore) e a 30 giorni (720 ore) strettamente sopra quello di BTC nelle
  stesse ore (chiusure orarie; senza quelle candele niente trade). BTC stesso quindi non si opera;
- mercato: niente ingresso se BTC ha perso piu del 5% nelle ultime 24 ore (chiusura di adesso contro quella di 24
  ore prima; senza quelle candele niente trade);
- macro: niente ingresso da 30 minuti prima a 2 ore dopo FOMC, CPI e NFP (`macro_calendar`).
Uscite (le applica chi esegue): meta a 1,5R (R = ingresso - stop), poi stop della parte restante a pareggio
(prezzo d'ingresso); il resto a 3R, oppure al livello successivo se sta strettamente fra 1,5R e 3R; tutto chiuso
alla chiusura della candela che finisce 24 ore dopo l'ingresso (o la prima dopo, se manca).
Indicatori sulla sequenza delle candele presenti (un'ora mancante non si inventa).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from ..data.source import Candle
from . import macro_calendar

HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class WeeklyRetestParams:
    weeks: int = 4
    vol_window: int = 20
    vol_mult: Decimal = Decimal("1.5")
    retest_hours: int = 24
    retest_band: Decimal = Decimal("0.003")
    rsi_period: int = 14
    rsi_min: Decimal = Decimal("50")
    rsi_max: Decimal = Decimal("75")
    atr_period: int = 14
    atr_mult: Decimal = Decimal("0.3")
    min_stop: Decimal = Decimal("0.008")
    max_stop: Decimal = Decimal("0.03")
    strong_hours: tuple[int, ...] = (168, 720)
    btc_drop_hours: int = 24
    btc_drop: Decimal = Decimal("0.05")
    t1_r: Decimal = Decimal("1.5")
    t2_r: Decimal = Decimal("3")
    max_hold_hours: int = 24
    max_positions: int = 2
    max_trades_day: int = 2


@dataclass(frozen=True)
class Signal:
    pair: str
    candle: datetime        # apertura della candela di retest
    at: datetime            # ingresso: chiusura della candela di retest
    level: Decimal
    kind: str               # "L1" (settimana prima) o "L4" (4 settimane)
    next_level: Decimal | None
    entry: Decimal
    stop: Decimal | None
    t1: Decimal | None
    t2: Decimal | None
    rsi: float | None
    volume_ratio: Decimal   # volume della rottura sulla media delle 20 ore prima
    skipped: str | None = None


def week_start(t: datetime) -> datetime:
    d = t - timedelta(days=t.weekday())
    return d.replace(hour=0, minute=0, second=0, microsecond=0)


def _rsi(closes: list[Decimal], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains = losses = 0.0
    for i in range(1, n + 1):
        ch = float(closes[i] - closes[i - 1])
        gains += max(ch, 0.0)
        losses += max(-ch, 0.0)
    ag, al = gains / n, losses / n
    out[n] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(n + 1, len(closes)):
        ch = float(closes[i] - closes[i - 1])
        ag = (ag * (n - 1) + max(ch, 0.0)) / n
        al = (al * (n - 1) + max(-ch, 0.0)) / n
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def _atr(cs: list[Candle], n: int) -> list[Decimal | None]:
    out: list[Decimal | None] = [None] * len(cs)
    if len(cs) <= n:
        return out
    trs = [max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close)) for p, c in zip(cs, cs[1:])]
    atr = sum(trs[:n], Decimal(0)) / n
    out[n] = atr
    for i in range(n + 1, len(cs)):
        atr = (atr * (n - 1) + trs[i - 1]) / n
        out[i] = atr
    return out


class WeeklyRetest:
    name = "retest_settimanale"
    version = "C7-v1"
    interval = "1h"
    universe = "paniere a rotazione di C3 (rotating_basket): le 10 monete con il volume mediano a 30 giorni piu alto"

    def __init__(self, symbols: tuple[str, ...] = (), params: WeeklyRetestParams | None = None):
        self.p = params or WeeklyRetestParams()
        self.symbols = symbols

    def signals(self, pair: str, candles: list[Candle], btc_close: dict[datetime, Decimal]) -> list[Signal]:
        """Tutti i retest di una moneta sulle sue candele orarie chiuse (in ordine), con i filtri gia applicati
        (`skipped` dice perche un retest non da un trade). `btc_close`: chiusure orarie di BTC per apertura."""
        p = self.p
        cs = [c for c in candles if c.closed]
        if not cs:
            return []
        weeks: dict[datetime, Decimal] = {}
        for c in cs:
            w = week_start(c.open_time)
            weeks[w] = max(weeks.get(w, c.high), c.high)
        closes = [c.close for c in cs]
        rsi, atr = _rsi(closes, p.rsi_period), _atr(cs, p.atr_period)
        close_at = {c.open_time: c.close for c in cs}
        pending: list[tuple[Decimal, str, Decimal | None, datetime, Decimal]] = []  # L, tipo, successivo, rottura, vol
        out: list[Signal] = []
        for i, c in enumerate(cs):
            t = c.open_time
            # 1. retest delle rotture in attesa (prima delle rotture nuove: una candela non rompe e ritesta)
            still = []
            for level, kind, nxt, broke, ratio in pending:
                if t - broke > timedelta(hours=p.retest_hours):
                    continue  # finestra scaduta
                if c.close <= level:
                    continue  # rottura fallita
                if c.low <= level * (1 + p.retest_band):
                    out.append(self._entry(pair, i, cs, level, kind, nxt, ratio, rsi, atr, close_at, btc_close))
                    continue
                still.append((level, kind, nxt, broke, ratio))
            pending = still
            # 2. rottura nuova dei livelli della settimana di t
            if i < p.vol_window or cs[i - 1].open_time != t - HOUR:
                continue
            w = week_start(t)
            prev = [weeks.get(w - timedelta(weeks=k)) for k in range(1, p.weeks + 1)]
            if any(x is None for x in prev):
                continue
            l1, l4 = prev[0], max(prev)
            avg = sum((x.volume for x in cs[i - p.vol_window:i]), Decimal(0)) / p.vol_window
            if avg <= 0 or c.volume < p.vol_mult * avg:
                continue
            ratio = c.volume / avg
            before = cs[i - 1].close
            if before <= l4 < c.close:
                pending.append((l4, "L4", None, t, ratio))
            elif before <= l1 < c.close:
                pending.append((l1, "L1", l4 if l4 > l1 else None, t, ratio))
        return out

    def _entry(self, pair, i, cs, level, kind, nxt, ratio, rsi, atr, close_at, btc_close) -> Signal:
        p = self.p
        c = cs[i]
        t, at, entry = c.open_time, c.open_time + HOUR, c.close
        base = dict(pair=pair, candle=t, at=at, level=level, kind=kind, next_level=nxt, entry=entry,
                    rsi=rsi[i], volume_ratio=ratio)

        def skip(why: str) -> Signal:
            return Signal(**base, stop=None, t1=None, t2=None, skipped=why)

        if rsi[i] is None or atr[i] is None:
            return skip("storico corto per RSI o ATR")
        if not (float(p.rsi_min) <= rsi[i] <= float(p.rsi_max)):
            return skip("RSI fuori da 50-75")
        stop = c.low - p.atr_mult * atr[i]
        dist = (entry - stop) / entry
        if not (p.min_stop <= dist <= p.max_stop):
            return skip("stop fuori da 0,8%-3%")
        for h in p.strong_hours:
            back = t - timedelta(hours=h)
            if back not in close_at or back not in btc_close or t not in btc_close:
                return skip("storico mancante per il confronto con BTC")
            if not entry / close_at[back] > btc_close[t] / btc_close[back]:
                return skip("non piu forte di BTC a 7 e 30 giorni")
        back = t - timedelta(hours=p.btc_drop_hours)
        if back not in btc_close or t not in btc_close:
            return skip("storico mancante per BTC a 24 ore")
        if btc_close[t] / btc_close[back] - 1 < -p.btc_drop:
            return skip("BTC giu di oltre il 5% in 24 ore")
        event = macro_calendar.blocked(at)
        if event is not None:
            return skip(f"finestra macro ({event})")
        r = entry - stop
        t1, t2 = entry + p.t1_r * r, entry + p.t2_r * r
        if nxt is not None and t1 < nxt < t2:
            t2 = nxt
        return Signal(**base, stop=stop, t1=t1, t2=t2)
