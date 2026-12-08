"""Strategie a pesi: dai pesi voluti agli ordini, con i tetti del mandato e la soglia dei 5 punti.

Funzioni pure, senza rete ne disco: il motore raccoglie i dati, questo modulo decide, il motore
esegue. Ordine delle regole:

1. il peso voluto da una strategia e una quota del SUO capitale; si traduce in quota del patrimonio;
2. tetto per moneta (35% BTC o ETH, 17,5% le altre), sommando tutte le strategie a pesi e quanto
   tengono gia le strategie a stop stretti; se superato, le quote su quella moneta scendono in
   proporzione;
3. tetto totale (70%): se superato, tutte le quote scendono in proporzione;
4. si confronta il peso risultante con quello attuale. Si agisce solo se cambia di PIU di 5 punti
   (uguale alla soglia non basta). Sono esenti: l'apertura da zero, la chiusura a zero e le
   riduzioni imposte dai tetti;
5. prima le vendite, poi gli acquisti, nei limiti della cassa; quantita arrotondate per difetto al
   passo dell'exchange, sotto il controvalore minimo non si fa nulla.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

from .config import Mandate
from .models import SymbolRules

ZERO = Decimal(0)
ONE = Decimal(1)
Key = tuple[str, str]  # (strategia, moneta)

OPEN, INCREASE, REDUCE, CLOSE, NONE = "apertura", "aumento", "riduzione", "chiusura", "nessuna"


def apply_caps(shares: dict[Key, Decimal], mandate: Mandate,
               fixed: dict[str, Decimal] | None = None) -> dict[Key, Decimal]:
    """Quote del patrimonio dopo i tetti: prima per moneta, poi sul totale, sempre in proporzione.

    `fixed` e la quota per moneta gia occupata da posizioni che qui non si toccano (strategie a stop
    stretti): consuma spazio nei tetti ma non viene ridotta."""
    fixed = fixed or {}
    out = {k: max(v, ZERO) for k, v in shares.items()}
    for symbol in sorted({s for _, s in out}):
        keys = [k for k in out if k[1] == symbol]
        room = max(mandate.coin_cap(symbol) - fixed.get(symbol, ZERO), ZERO)
        total = sum((out[k] for k in keys), ZERO)
        if total > room:
            for k in keys:
                out[k] = out[k] * room / total
    room = max(mandate.total - sum(fixed.values(), ZERO), ZERO)
    total = sum(out.values(), ZERO)
    if total > room:
        out = {k: v * room / total for k, v in out.items()}
    return out


@dataclass(frozen=True)
class Holding:
    """Una moneta di una strategia a pesi al momento della decisione."""

    strategy: str
    symbol: str
    wanted: Decimal | None  # peso voluto (quota del capitale della strategia); None = tenere com'e
    quantity: Decimal       # quantita posseduta
    price: Decimal | None   # prezzo di valutazione (meta fra bid e ask)
    bid: Decimal | None


@dataclass(frozen=True)
class Step:
    strategy: str
    symbol: str
    action: str             # apertura | aumento | riduzione | chiusura | nessuna
    current: Decimal        # peso attuale
    wanted: Decimal         # peso voluto dalla strategia
    target: Decimal         # peso dopo i tetti del mandato
    side: str | None = None  # buy | sell
    quantity: Decimal = ZERO
    price: Decimal | None = None  # bid per gli acquisti (limit), indicativo per le vendite
    why: str = ""

    def as_record(self) -> dict:
        return {"action": self.action, "current": self.current, "wanted": self.wanted, "target": self.target,
                "side": self.side, "quantity": self.quantity, "price": self.price, "why": self.why}


def _floor(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def plan(holdings: list[Holding], strategy_equity: dict[str, Decimal], portfolio_equity: Decimal,
         mandate: Mandate, rules: Callable[[str], SymbolRules], cash: Decimal, buy_fee: Decimal,
         sell_fee: Decimal, fixed: dict[str, Decimal] | None = None,
         blocked: Callable[[Key, bool], str | None] = lambda key, opening: None,
         max_positions: dict[str, int] | None = None) -> list[Step]:
    """Cosa fare su ogni moneta. `blocked(chiave, apertura)` dice perche non si puo comprare (o None).

    Restituisce un passo per moneta, nell'ordine in cui eseguirli: prima le vendite, poi gli acquisti."""
    weights: dict[Key, tuple[Decimal, Decimal]] = {}  # chiave -> (attuale, voluto)
    shares: dict[Key, Decimal] = {}
    by_key = {(h.strategy, h.symbol): h for h in holdings}
    for key, h in by_key.items():
        eq = strategy_equity.get(h.strategy, ZERO)
        current = h.quantity * h.price / eq if (eq > 0 and h.price is not None) else ZERO
        wanted = current if h.wanted is None else min(max(h.wanted, ZERO), ONE)
        if eq <= 0:
            wanted = ZERO
        weights[key] = (current, wanted)
        shares[key] = wanted * eq / portfolio_equity if portfolio_equity > 0 else ZERO
    capped = apply_caps(shares, mandate, fixed)

    sells: list[Step] = []
    buys: list[tuple[Key, Decimal, Decimal, Decimal, bool]] = []  # chiave, attuale, voluto, finale, esente
    idle: list[Step] = []
    for key in sorted(by_key):
        h = by_key[key]
        current, wanted = weights[key]
        eq = strategy_equity.get(h.strategy, ZERO)
        target = capped[key] * portfolio_equity / eq if eq > 0 else ZERO
        base = dict(strategy=h.strategy, symbol=h.symbol, current=current, wanted=wanted, target=target)
        r = rules(h.symbol)
        if h.price is None or h.price <= 0:
            idle.append(Step(**base, action=NONE, why="manca il prezzo"))
            continue
        if h.quantity > 0 and target <= 0:
            sells.append(Step(**base, action=CLOSE, side="sell", quantity=h.quantity, price=h.bid,
                              why="peso a zero"))
            continue
        if h.quantity <= 0:
            if target > 0:
                buys.append((key, current, wanted, target, True))
            continue  # niente e niente da fare: nessun passo
        delta = target - current
        cap_cut = target < wanted  # i tetti hanno tagliato il peso voluto
        if delta < 0 and (-delta > mandate.threshold or cap_cut):
            qty = _floor(-delta * eq / h.price, r.lot_step)
            rest = h.quantity - qty
            why = "tetto del mandato" if (cap_cut and -delta <= mandate.threshold) else "peso sceso oltre la soglia"
            if qty * h.price < r.min_notional:
                idle.append(Step(**base, action=NONE, why="riduzione sotto il minimo dell'exchange"))
            elif rest <= 0 or rest * h.price < r.min_notional:
                sells.append(Step(**base, action=CLOSE, side="sell", quantity=h.quantity, price=h.bid,
                                  why=why + "; il resto sarebbe sotto il minimo dell'exchange"))
            else:
                sells.append(Step(**base, action=REDUCE, side="sell", quantity=qty, price=h.bid, why=why))
        elif delta > mandate.threshold:
            buys.append((key, current, wanted, target, False))
        else:
            idle.append(Step(**base, action=NONE, why="variazione entro la soglia di 5 punti"))

    for s in sells:
        if s.price is not None:
            cash += s.quantity * s.price * (1 - sell_fee)
    held = {k[0]: set() for k in by_key}
    for key, h in by_key.items():
        if h.quantity > 0:
            held[key[0]].add(key[1])
    for s in sells:
        if s.action == CLOSE:
            held[s.strategy].discard(s.symbol)

    out_buys: list[Step] = []
    for key, current, wanted, target, opening in buys:
        h = by_key[key]
        eq = strategy_equity[h.strategy]
        base = dict(strategy=h.strategy, symbol=h.symbol, current=current, wanted=wanted, target=target)
        action = OPEN if opening else INCREASE
        reason = blocked(key, opening)
        limit = (max_positions or {}).get(h.strategy)
        if reason is None and opening and limit is not None and len(held[h.strategy]) >= limit:
            reason = f"gia {limit} posizioni"
        if reason is None and (h.bid is None or h.bid <= 0):
            reason = "manca il bid"
        if reason is not None:
            idle.append(Step(**base, action=NONE, why=f"{action} bloccato: {reason}"))
            continue
        r = rules(h.symbol)
        qty = (target - current) * eq / h.bid
        note = ""
        if qty * h.bid * (1 + buy_fee) > cash:
            qty = max(cash, ZERO) / (h.bid * (1 + buy_fee))
            note = " (ridotto dalla cassa disponibile)"
        qty = _floor(qty, r.lot_step)
        if qty <= 0 or qty * h.bid < r.min_notional:
            idle.append(Step(**base, action=NONE, why=f"{action} sotto il minimo dell'exchange{note}"))
            continue
        cash -= qty * h.bid * (1 + buy_fee)
        if opening:
            held[h.strategy].add(h.symbol)
        out_buys.append(Step(**base, action=action, side="buy", quantity=qty, price=h.bid,
                             why=("apertura da zero" if opening else "peso salito oltre la soglia") + note))
    return sells + out_buys + idle
