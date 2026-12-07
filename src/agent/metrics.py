"""Gemelli casuali e metriche di valutazione.

Gemello casuale: per ogni trade chiuso, un trade virtuale sulla stessa moneta, con la stessa
dimensione e durata, ma con ingresso in un'ora scelta a caso nei 7 giorni precedenti
l'ingresso vero. Costi identici. Se una strategia non batte i suoi gemelli, il suo risultato
e mercato o fortuna. Il seme di ogni scelta e registrato, quindi tutto e riproducibile.
"""

from __future__ import annotations

import math
import random
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from statistics import mean, pstdev

from .data.source import Candle

TWIN_WINDOW = timedelta(days=7)
HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class TwinResult:
    strategy: str
    symbol: str
    seed: str
    entry_time: datetime
    exit_time: datetime
    entry_price: Decimal
    exit_price: Decimal
    return_pct: Decimal
    pnl: Decimal


class TwinTracker:
    """Conserva le chiusure orarie e valorizza i gemelli quando un trade si chiude."""

    def __init__(self, maker_fee: Decimal, taker_fee: Decimal, seed: str = "gemelli-v1", keep_days: int = 60):
        self.maker_fee = maker_fee
        self.taker_fee = taker_fee
        self.seed = seed
        self.keep = timedelta(days=keep_days)
        self._times: dict[str, list[datetime]] = {}
        self._closes: dict[str, list[Decimal]] = {}

    def add(self, c: Candle) -> None:
        if c.interval != "1h":
            return
        times = self._times.setdefault(c.symbol, [])
        closes = self._closes.setdefault(c.symbol, [])
        if times and c.open_time <= times[-1]:
            return
        times.append(c.open_time)
        closes.append(c.close)
        cutoff = c.open_time - self.keep
        drop = bisect_right(times, cutoff)
        if drop > 500:  # pulizia a blocchi
            del times[:drop]
            del closes[:drop]

    def _close_at(self, symbol: str, t: datetime) -> tuple[datetime, Decimal] | None:
        """Ultima chiusura oraria con apertura <= t."""
        times = self._times.get(symbol, [])
        i = bisect_right(times, t) - 1
        if i < 0:
            return None
        return times[i], self._closes[symbol][i]

    def twin(
        self, strategy: str, symbol: str, opened_at: datetime, closed_at: datetime, notional: Decimal
    ) -> TwinResult | None:
        times = self._times.get(symbol, [])
        lo = bisect_right(times, opened_at - TWIN_WINDOW - HOUR)
        hi = bisect_right(times, opened_at - HOUR)
        candidates = times[lo:hi]
        if not candidates:
            return None
        seed = f"{self.seed}|{strategy}|{symbol}|{opened_at.isoformat()}"
        entry_t = random.Random(seed).choice(candidates)
        entry_close = self._closes[symbol][lo + candidates.index(entry_t)]
        found = self._close_at(symbol, entry_t + (closed_at - opened_at))
        if found is None:
            return None
        exit_t, exit_close = found
        ret = (exit_close * (1 - self.taker_fee)) / (entry_close * (1 + self.maker_fee)) - 1
        return TwinResult(strategy, symbol, seed, entry_t, exit_t, entry_close, exit_close, ret, ret * notional)


# --- metriche ------------------------------------------------------------------------


@dataclass(frozen=True)
class StrategyMetrics:
    trades: int
    net_pnl: float
    win_rate: float | None
    mean_return: float | None
    profit_factor: float | None
    twin_edge: float | None  # rendimento medio per trade meno quello dei gemelli
    twin_p_value: float | None  # probabilita che il vantaggio sia caso, test a blocchi settimanali
    paired: int
    twin_p_value_trade: float | None = None  # stesso test trade per trade (piu ottimista, per confronto)
    weeks: int = 0  # settimane con almeno un trade appaiato


def permutation_p_value(diffs: list[float], n_perm: int = 10_000, seed: int = 20261207) -> float | None:
    """Test di permutazione a segni casuali, unilaterale: H1 = la strategia batte i gemelli."""
    if len(diffs) < 2:
        return None
    observed = mean(diffs)
    rng = random.Random(seed)
    hits = 0
    for _ in range(n_perm):
        s = sum(d if rng.random() < 0.5 else -d for d in diffs) / len(diffs)
        if s >= observed:
            hits += 1
    return (hits + 1) / (n_perm + 1)


def block_permutation_p_value(blocks: list[list[float]], n_perm: int = 10_000,
                              seed: int = 20261207) -> float | None:
    """Come `permutation_p_value`, ma il segno si inverte per blocco (una settimana) e non per trade.

    Le crypto si muovono insieme: trade della stessa settimana, anche su monete diverse, non sono
    indipendenti. Invertire il segno a blocchi interi rispetta questa dipendenza e da
    probabilita meno ottimistiche. Servono almeno 2 blocchi.
    """
    blocks = [b for b in blocks if b]
    if len(blocks) < 2:
        return None
    n = sum(len(b) for b in blocks)
    sums = [sum(b) for b in blocks]
    observed = sum(sums) / n
    rng = random.Random(seed)
    hits = 0
    for _ in range(n_perm):
        s = sum(x if rng.random() < 0.5 else -x for x in sums) / n
        if s >= observed:
            hits += 1
    return (hits + 1) / (n_perm + 1)


def week_of(ts: str) -> tuple[int, int]:
    iso = datetime.fromisoformat(ts).isocalendar()
    return iso.year, iso.week


@dataclass(frozen=True)
class CostStress:
    """Risultato netto di una strategia ricalcolato con costi peggiori, dai trade registrati."""

    trades: int
    net: float                 # come registrato
    double_fees: float         # commissioni raddoppiate
    double_fees_spread: float  # commissioni raddoppiate + spread aggiuntivo per lato
    extra_spread: float        # lo spread aggiuntivo usato, per lato (0.0005 = 5 bp)
    cost_per_side: float | None     # costo medio pagato per lato, in frazione del controvalore
    breakeven_per_side: float | None  # costo per lato che azzererebbe il risultato lordo


def cost_stress(trades: list[dict], fee_multiplier: float = 2.0, extra_spread: float = 0.0005) -> CostStress:
    net = fees = turnover = 0.0
    for t in trades:
        q = float(t["quantity"])
        net += float(t["pnl"])
        fees += float(t["fees"])
        turnover += q * (float(t["entry_price"]) + float(t["exit_price"]))
    gross = net + fees
    double = gross - fees * fee_multiplier
    return CostStress(
        trades=len(trades), net=net, double_fees=double,
        double_fees_spread=double - turnover * extra_spread, extra_spread=extra_spread,
        cost_per_side=fees / turnover if turnover else None,
        breakeven_per_side=gross / turnover if turnover else None,
    )


def strategy_metrics(trades: list[dict], twins: dict[str, float]) -> StrategyMetrics:
    """`trades`: eventi position_closed di una strategia; `twins`: trade_id -> rendimento gemello."""
    if not trades:
        return StrategyMetrics(0, 0.0, None, None, None, None, None, 0)
    pnls = [float(t["pnl"]) for t in trades]
    rets = [float(t["return_pct"]) for t in trades]
    gains = sum(p for p in pnls if p > 0)
    losses = -sum(p for p in pnls if p < 0)
    paired = [t for t in trades if t["trade_id"] in twins]
    diffs = [float(t["return_pct"]) - twins[t["trade_id"]] for t in paired]
    weeks: dict[tuple[int, int], list[float]] = {}
    for t, d in zip(paired, diffs):
        weeks.setdefault(week_of(t["opened_at"]), []).append(d)
    return StrategyMetrics(
        trades=len(trades),
        net_pnl=sum(pnls),
        win_rate=sum(1 for p in pnls if p > 0) / len(pnls),
        mean_return=mean(rets),
        profit_factor=(gains / losses) if losses > 0 else None,
        twin_edge=mean(diffs) if diffs else None,
        twin_p_value=block_permutation_p_value(list(weeks.values())),
        paired=len(diffs),
        twin_p_value_trade=permutation_p_value(diffs),
        weeks=len(weeks),
    )


def daily_sharpe(daily_equity: list[float]) -> float | None:
    """Sharpe annualizzato (365 giorni: il crypto non chiude) dai patrimoni di fine giornata."""
    if len(daily_equity) < 3:
        return None
    rets = [b / a - 1 for a, b in zip(daily_equity, daily_equity[1:]) if a > 0]
    sd = pstdev(rets)
    if sd == 0:
        return None
    return mean(rets) / sd * math.sqrt(365)


def max_drawdown(equity: list[float]) -> float:
    peak, worst = -math.inf, 0.0
    for e in equity:
        peak = max(peak, e)
        if peak > 0:
            worst = max(worst, 1 - e / peak)
    return worst
