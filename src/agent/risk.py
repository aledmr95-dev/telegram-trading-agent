"""Risk Manager: decide se un intento diventa un ordine e di quale dimensione.

Funzione pura e deterministica: stessi ingressi, stessa decisione. Non legge rete o disco.
Ogni rifiuto ha un motivo leggibile, che finisce nel registro eventi e su Telegram.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal

from .config import Config
from .models import AlertLevel, Intent, OrderType, PortfolioState, SymbolRules

ZERO = Decimal("0")


@dataclass(frozen=True)
class Decision:
    approved: bool
    quantity: Decimal = ZERO
    notional: Decimal = ZERO
    risk_amount: Decimal = ZERO
    reasons: tuple[str, ...] = ()
    # Azioni che il motore deve applicare, anche se l'ordine e rifiutato.
    actions: frozenset[str] = field(default_factory=frozenset)


PAUSE_PORTFOLIO = "pause_portfolio"
PAUSE_STRATEGY = "pause_strategy"


def _reject(reason: str, actions: frozenset[str] = frozenset()) -> Decision:
    return Decision(approved=False, reasons=(reason,), actions=actions)


def _floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise ValueError("lot_step deve essere positivo")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


class RiskManager:
    def __init__(self, config: Config):
        self.cfg = config
        # Strategie a pesi: il loro stop d'emergenza al 25% non conta nel rischio aperto del 4%,
        # che vale per le strategie a stop stretti (mandato del 70%).
        self.exempt: set[str] = set()
        # Soglia di pausa del portafoglio; con una strategia a pesi attiva il motore mette quella del mandato,
        # cosi vale la stessa per tutti.
        self.portfolio_drawdown: Decimal = config.risk.portfolio_drawdown
        # Strategie spente: solo uscite, nessun nuovo ingresso e nessun capitale da impegnare.
        self.retired: set[str] = set()

    def _entry_fee(self, order_type: OrderType) -> Decimal:
        return self.cfg.costs.maker_fee if order_type is OrderType.LIMIT else self.cfg.costs.taker_fee

    def open_risk(self, state: PortfolioState) -> Decimal:
        fee = self.cfg.costs.taker_fee
        return sum((p.risk_at_stop(fee) for p in state.positions if p.strategy not in self.exempt), ZERO)

    def evaluate(self, intent: Intent, state: PortfolioState, rules: SymbolRules) -> Decision:
        r = self.cfg.risk

        if intent.strategy in self.retired:
            return _reject(f"strategia {intent.strategy} spenta: solo uscite")

        # 1. Blocchi globali
        if state.paused:
            return _reject("agente in pausa")
        if state.equity <= state.peak_equity * (1 - self.portfolio_drawdown):
            return _reject(
                f"drawdown del portafoglio oltre il {self.portfolio_drawdown:.0%}",
                frozenset({PAUSE_PORTFOLIO}),
            )
        # Una volta toccati, i limiti restano accesi fino a lunedi o a mezzanotte UTC, anche se il
        # patrimonio risale: la regola e "niente nuovi ingressi per il resto del periodo".
        if state.week_locked or state.equity <= state.week_start_equity * (1 - r.weekly_loss):
            return _reject(f"perdita settimanale oltre il {r.weekly_loss:.0%}")
        if state.day_locked or state.equity <= state.day_start_equity * (1 - r.daily_loss):
            return _reject(f"perdita giornaliera oltre il {r.daily_loss:.0%}")
        if state.alert is AlertLevel.RED:
            return _reject("allerta AI rossa: nessun nuovo ingresso")

        # 2. Blocchi della strategia
        scfg = self.cfg.strategies.get(intent.strategy)
        book = state.strategies.get(intent.strategy)
        if scfg is None or book is None:
            return _reject(f"strategia sconosciuta: {intent.strategy}")
        if intent.symbol not in scfg.symbols:
            return _reject(f"{intent.symbol} non e nell'universo di {intent.strategy}")
        if book.paused:
            return _reject(f"strategia {intent.strategy} in pausa")
        if book.equity <= book.peak_equity * (1 - r.strategy_drawdown):
            return _reject(
                f"drawdown di {intent.strategy} oltre il {r.strategy_drawdown:.0%} del budget",
                frozenset({PAUSE_STRATEGY}),
            )
        own = [p for p in state.positions if p.strategy == intent.strategy]
        if len({p.symbol for p in own}) >= scfg.max_positions:  # un ingresso in parte eseguito conta una volta
            return _reject(f"{intent.strategy} ha gia {scfg.max_positions} posizioni")
        if any(p.symbol == intent.symbol for p in own):
            return _reject(f"{intent.strategy} ha gia una posizione su {intent.symbol}")

        # 3. Coerenza dell'intento
        if intent.entry_price <= 0 or intent.stop_price <= 0:
            return _reject("prezzi non validi")
        if intent.stop_price >= intent.entry_price:
            return _reject("lo stop deve stare sotto l'ingresso (solo long)")

        entry_fee = self._entry_fee(intent.order_type)
        exit_fee = self.cfg.costs.taker_fee  # lo stop si esegue a mercato
        loss_per_unit = (
            intent.entry_price - intent.stop_price
            + intent.entry_price * entry_fee
            + intent.stop_price * exit_fee
        )

        if intent.target_price is not None:
            if intent.target_price <= intent.entry_price:
                return _reject("il target deve stare sopra l'ingresso")
            # All'uscita sul target si assume un limit (maker).
            round_trip_cost = intent.entry_price * entry_fee + intent.target_price * self.cfg.costs.maker_fee
            reward = intent.target_price - intent.entry_price
            if reward < r.min_reward_cost_ratio * round_trip_cost:
                return _reject(
                    f"movimento atteso troppo piccolo: meno di {r.min_reward_cost_ratio} volte i costi"
                )

        # 4. Dimensione
        multiplier = Decimal("1")
        if state.alert is AlertLevel.YELLOW:
            multiplier = self.cfg.alert.yellow_risk_multiplier
        risk_budget = state.equity * r.risk_per_trade * multiplier
        quantity = risk_budget / loss_per_unit

        cost_per_unit = intent.entry_price * (1 + entry_fee)
        # Capitale libero della strategia: budget piu realizzato, meno quanto e impegnato. I guadagni non
        # realizzati non sono cassa: contarli farebbe comprare con soldi che non ci sono ancora.
        base = book.capital if book.capital is not None else book.equity
        strategy_free = base - sum((p.notional for p in own), ZERO)
        capital_cap = min(state.cash, strategy_free)
        notes: list[str] = []
        if quantity * cost_per_unit > capital_cap:
            quantity = max(capital_cap, ZERO) / cost_per_unit
            notes.append("dimensione ridotta dal capitale disponibile")

        quantity = _floor_to_step(quantity, rules.lot_step)
        notional = quantity * intent.entry_price
        if quantity <= 0 or notional < rules.min_notional:
            return _reject("controvalore sotto il minimo dell'exchange")

        risk_amount = quantity * loss_per_unit

        # 5. Rischio aperto totale
        cap = state.equity * r.max_open_risk
        if self.open_risk(state) + risk_amount > cap:
            return _reject(f"rischio aperto totale oltre il {r.max_open_risk:.0%}")

        return Decision(
            approved=True,
            quantity=quantity,
            notional=notional,
            risk_amount=risk_amount,
            reasons=tuple(notes),
        )
