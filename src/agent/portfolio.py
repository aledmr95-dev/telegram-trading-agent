"""Portafoglio virtuale: cassa, posizioni, patrimonio e budget per strategia.

Tutto si aggiorna solo tramite fill: nessun saldo viene modificato a mano. Le fee sono
contabilizzate nel costo d'acquisto e nel ricavo di vendita, quindi il P&L e sempre netto.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from .broker.base import Fill
from .config import Config
from .models import AlertLevel, OpenPosition, PortfolioState, StrategyBook

ZERO = Decimal("0")


@dataclass
class Position:
    strategy: str
    symbol: str
    quantity: Decimal
    cost: Decimal  # quanto e costata la quantita ancora aperta, fee incluse
    stop_price: Decimal
    opened_at: datetime
    max_quantity: Decimal = ZERO
    bought_value: Decimal = ZERO  # somma prezzo x quantita degli acquisti, senza fee
    sold_value: Decimal = ZERO
    sold_quantity: Decimal = ZERO
    fees: Decimal = ZERO
    realized: Decimal = ZERO

    @property
    def entry_price(self) -> Decimal:
        return self.bought_value / self.max_quantity if self.max_quantity else ZERO


@dataclass(frozen=True)
class ClosedTrade:
    strategy: str
    symbol: str
    opened_at: datetime
    closed_at: datetime
    quantity: Decimal
    entry_price: Decimal
    exit_price: Decimal
    fees: Decimal
    pnl: Decimal  # netto, in valuta di quotazione
    return_pct: Decimal  # pnl / costo totale d'acquisto
    exit_reason: str


@dataclass
class Portfolio:
    cfg: Config
    cash: Decimal = ZERO
    positions: dict[tuple[str, str], Position] = field(default_factory=dict)
    marks: dict[str, Decimal] = field(default_factory=dict)
    realized: dict[str, Decimal] = field(default_factory=dict)
    peak_equity: Decimal = ZERO
    day_start_equity: Decimal = ZERO
    week_start_equity: Decimal = ZERO
    strategy_peaks: dict[str, Decimal] = field(default_factory=dict)
    strategy_paused: set[str] = field(default_factory=set)
    day_locked: bool = False   # perdita giornaliera toccata oggi (UTC)
    week_locked: bool = False  # perdita settimanale toccata questa settimana
    # Conti separati (config [portfolio] separate_accounts): inizio giorno e settimana e limiti di perdita
    # misurati sul patrimonio di ciascuna strategia, come se fosse da sola.
    strategy_day_start: dict[str, Decimal] = field(default_factory=dict)
    strategy_week_start: dict[str, Decimal] = field(default_factory=dict)
    strategy_day_locked: set[str] = field(default_factory=set)
    strategy_week_locked: set[str] = field(default_factory=set)
    _day: tuple[int, int, int] | None = None
    _week: tuple[int, int] | None = None

    def __post_init__(self) -> None:
        if self.cash == ZERO:
            self.cash = self.cfg.initial_equity
        for name in self.cfg.strategies:
            self.realized.setdefault(name, ZERO)
            self.strategy_peaks.setdefault(name, self.budget(name))
            self.strategy_day_start.setdefault(name, self.budget(name))
            self.strategy_week_start.setdefault(name, self.budget(name))
        eq = self.equity()
        self.peak_equity = self.peak_equity or eq
        self.day_start_equity = self.day_start_equity or eq
        self.week_start_equity = self.week_start_equity or eq

    # --- valori ---------------------------------------------------------------------

    def budget(self, strategy: str) -> Decimal:
        return self.cfg.initial_equity * self.cfg.strategies[strategy].budget

    def mark(self, symbol: str, price: Decimal) -> None:
        self.marks[symbol] = price

    def position_value(self, p: Position) -> Decimal:
        price = self.marks.get(p.symbol)
        if price is None:  # senza prezzo, vale quanto e costata
            return p.cost
        return p.quantity * price

    def equity(self) -> Decimal:
        return self.cash + sum((self.position_value(p) for p in self.positions.values()), ZERO)

    def strategy_equity(self, strategy: str) -> Decimal:
        open_pnl = sum(
            (self.position_value(p) - p.cost for p in self.positions.values() if p.strategy == strategy),
            ZERO,
        )
        return self.budget(strategy) + self.realized.get(strategy, ZERO) + open_pnl

    # --- tempo ----------------------------------------------------------------------

    def roll(self, now: datetime) -> None:
        """Aggiorna massimi e inizio giorno/settimana (UTC). Chiamare a ogni evento."""
        eq = self.equity()
        day = (now.year, now.month, now.day)
        iso = now.isocalendar()
        week = (iso.year, iso.week)
        own = {name: self.strategy_equity(name) for name in self.cfg.strategies}
        if self._day != day:
            self._day = day
            self.day_start_equity = eq
            self.day_locked = False
            self.strategy_day_start.update(own)
            self.strategy_day_locked.clear()
        if self._week != week:
            self._week = week
            self.week_start_equity = eq
            self.week_locked = False
            self.strategy_week_start.update(own)
            self.strategy_week_locked.clear()
        r = self.cfg.risk
        if eq <= self.day_start_equity * (1 - r.daily_loss):
            self.day_locked = True
        if eq <= self.week_start_equity * (1 - r.weekly_loss):
            self.week_locked = True
        if self.cfg.separate_accounts:
            for name, v in own.items():
                if self.budget(name) <= 0:
                    continue  # strategia a budget zero: nessun conto da proteggere
                if v <= self.strategy_day_start[name] * (1 - r.daily_loss):
                    self.strategy_day_locked.add(name)
                if v <= self.strategy_week_start[name] * (1 - r.weekly_loss):
                    self.strategy_week_locked.add(name)
        self.peak_equity = max(self.peak_equity, eq)
        for name in self.cfg.strategies:
            self.strategy_peaks[name] = max(self.strategy_peaks[name], own[name])

    # --- fill -----------------------------------------------------------------------

    def apply(self, fill: Fill, stop_price: Decimal | None = None, exit_reason: str = "") -> ClosedTrade | None:
        key = (fill.strategy, fill.symbol)
        gross = fill.quantity * fill.price
        if fill.side == "buy":
            self.cash -= gross + fill.fee
            p = self.positions.get(key)
            if p is None:
                if stop_price is None:
                    raise ValueError("una nuova posizione richiede lo stop")
                p = Position(fill.strategy, fill.symbol, ZERO, ZERO, stop_price, fill.ts)
                self.positions[key] = p
            p.quantity += fill.quantity
            p.max_quantity += fill.quantity
            p.cost += gross + fill.fee
            p.bought_value += gross
            p.fees += fill.fee
            return None

        p = self.positions.get(key)
        if p is None or fill.quantity > p.quantity:
            raise ValueError(f"vendita senza posizione sufficiente: {key}")
        self.cash += gross - fill.fee
        cost_part = p.cost * fill.quantity / p.quantity
        pnl = gross - fill.fee - cost_part
        p.quantity -= fill.quantity
        p.cost -= cost_part
        p.sold_value += gross
        p.sold_quantity += fill.quantity
        p.fees += fill.fee
        p.realized += pnl
        self.realized[fill.strategy] = self.realized.get(fill.strategy, ZERO) + pnl
        if p.quantity > 0:
            return None
        del self.positions[key]
        buy_cost = p.bought_value  # base per il rendimento percentuale
        return ClosedTrade(
            strategy=p.strategy,
            symbol=p.symbol,
            opened_at=p.opened_at,
            closed_at=fill.ts,
            quantity=p.max_quantity,
            entry_price=p.entry_price,
            exit_price=p.sold_value / p.sold_quantity,
            fees=p.fees,
            pnl=p.realized,
            return_pct=p.realized / buy_cost if buy_cost else ZERO,
            exit_reason=exit_reason,
        )

    # --- vista per il Risk Manager ----------------------------------------------------

    def state(self, paused: bool, alert: AlertLevel) -> PortfolioState:
        return PortfolioState(
            equity=self.equity(),
            cash=self.cash,
            peak_equity=self.peak_equity,
            day_start_equity=self.day_start_equity,
            week_start_equity=self.week_start_equity,
            positions=tuple(
                OpenPosition(p.strategy, p.symbol, p.quantity, p.entry_price, p.stop_price)
                for p in self.positions.values()
            ),
            strategies={
                name: StrategyBook(
                    equity=self.strategy_equity(name),
                    peak_equity=self.strategy_peaks[name],
                    paused=name in self.strategy_paused,
                    # budget + realizzato, meno le fee d'ingresso gia pagate dalle posizioni aperte (sono nel
                    # loro costo, non nel prezzo medio con cui il rischio conta l'impegnato)
                    capital=self.budget(name) + self.realized.get(name, ZERO) - sum(
                        (p.cost - p.quantity * p.entry_price for p in self.positions.values() if p.strategy == name),
                        ZERO),
                )
                for name in self.cfg.strategies
            },
            paused=paused,
            alert=alert,
            day_locked=self.day_locked,
            week_locked=self.week_locked,
        )
