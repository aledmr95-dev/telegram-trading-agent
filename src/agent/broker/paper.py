"""Broker paper: simula gli ordini sul book e sugli scambi reali.

Regole di esecuzione (prudenti per non gonfiare i risultati):
- MARKET: compra all'ask, vende al bid dell'ultimo book noto, fee taker. Senza book: attende.
- LIMIT buy: si esegue solo quando avviene uno scambio a un prezzo STRETTAMENTE inferiore al
  limite (toccarlo non basta, perche davanti in coda c'era altra gente). Quantita eseguita al
  massimo pari a quella scambiata sotto il limite. Fee maker, al prezzo limite.
  LIMIT sell: simmetrico, con scambi strettamente sopra il limite.
- STOP (sell): quando il bid scende allo stop o sotto, si vende al bid disponibile: in un gap
  il prezzo e peggiore dello stop. Fee taker.
- Gli ordini con scadenza escono dal libro al primo evento successivo alla scadenza.
- Un market o uno stop inviato quando l'ultimo book e vecchio (dati fermi) non si esegue su
  quel prezzo: aspetta il prossimo book fresco.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from ..data.source import BookTop, MarketEvent, Trade
from ..models import OrderType
from .base import Fill, OrderClosed, OrderRequest

ZERO = Decimal("0")
MAX_BOOK_AGE = timedelta(seconds=30)


@dataclass
class _Working:
    req: OrderRequest
    filled: Decimal = ZERO
    submitted_at: datetime | None = None  # un book piu vecchio dell'ordine non lo esegue (Codex 17-H2)

    @property
    def remaining(self) -> Decimal:
        return self.req.quantity - self.filled


class PaperBroker:
    def __init__(self, maker_fee: Decimal, taker_fee: Decimal):
        self.maker_fee = maker_fee
        self.taker_fee = taker_fee
        self._orders: dict[str, _Working] = {}
        self._book: dict[str, BookTop] = {}  # lo scrive anche backtest/slow.py (sync) per i minuti saltati

    # --- interfaccia ------------------------------------------------------------------

    def submit(self, order: OrderRequest, now: datetime) -> list[Fill]:
        if order.client_id in self._orders:
            raise ValueError(f"client_id duplicato: {order.client_id}")
        if order.quantity <= 0:
            raise ValueError("quantita non positiva")
        if order.order_type in (OrderType.LIMIT, OrderType.STOP) and (order.price is None or order.price <= 0):
            raise ValueError("prezzo mancante per ordine limit o stop")
        if order.order_type is OrderType.STOP and order.side != "sell":
            raise ValueError("solo stop di vendita (posizioni long)")
        w = _Working(order, submitted_at=now)
        self._orders[order.client_id] = w
        # Un market o uno stop gia superato si eseguono subito sul book corrente.
        book = self._book.get(order.symbol)
        if book is not None and not timedelta(0) <= now - book.ts <= MAX_BOOK_AGE:
            book = None  # prezzo vecchio (o dal futuro): si aspetta il prossimo book
        if book is not None and order.order_type in (OrderType.MARKET, OrderType.STOP):
            fill = self._try_taker(w, book, now)
            return [fill] if fill else []
        return []

    def cancel(self, client_id: str, now: datetime) -> OrderClosed | None:
        w = self._orders.pop(client_id, None)
        if w is None:
            return None
        return OrderClosed(client_id, w.req.strategy, w.req.symbol, "cancelled", w.filled, now, w.req.purpose)

    def remaining(self, client_id: str) -> Decimal:
        w = self._orders.get(client_id)
        return w.remaining if w is not None else ZERO

    def open_orders(self) -> list[OrderRequest]:
        return [w.req for w in self._orders.values()]

    def on_market(self, event: MarketEvent) -> list[Fill | OrderClosed]:
        out: list[Fill | OrderClosed] = []
        if isinstance(event, BookTop):
            self._book[event.symbol] = event
            out += self._expire(event.ts)
            for w in self._for(event.symbol):
                if w.req.order_type is OrderType.MARKET and w.submitted_at is not None and event.ts < w.submitted_at:
                    continue  # book rimasto in coda, di prima dell'ordine (es. dello stop d'emergenza)
                if w.req.order_type in (OrderType.MARKET, OrderType.STOP):
                    fill = self._try_taker(w, event, event.ts)
                    if fill:
                        out.append(fill)
        elif isinstance(event, Trade):
            out += self._expire(event.ts)
            available = event.quantity
            for w in self._for(event.symbol):
                if w.req.order_type is not OrderType.LIMIT or available <= 0:
                    continue
                if w.req.purpose == "entry" and w.submitted_at is not None and event.ts < w.submitted_at:
                    # Scambio rimasto in coda, avvenuto prima dell'ingresso: non lo puo eseguire (Codex C1-1).
                    # Gli obiettivi rimessi dopo un riavvio valgono invece dal loro invio originale: il
                    # ripasso del periodo a PC spento li esegue con gli scambi di allora.
                    continue
                crosses = (event.price < w.req.price) if w.req.side == "buy" else (event.price > w.req.price)
                if not crosses:
                    continue
                qty = min(w.remaining, available)
                available -= qty
                out.append(self._fill(w, qty, w.req.price, self.maker_fee, "maker", event.ts))
        return out

    # --- interni --------------------------------------------------------------------

    def _for(self, symbol: str) -> list[_Working]:
        # Ordine stabile: prima gli ordini inviati prima (coda FIFO).
        return [w for w in list(self._orders.values()) if w.req.symbol == symbol]

    def _expire(self, now: datetime) -> list[OrderClosed]:
        out = []
        for cid, w in list(self._orders.items()):
            if w.req.expires_at is not None and now >= w.req.expires_at:
                del self._orders[cid]
                out.append(OrderClosed(cid, w.req.strategy, w.req.symbol, "expired", w.filled, now, w.req.purpose))
        return out

    def _try_taker(self, w: _Working, book: BookTop, now: datetime) -> Fill | None:
        if w.req.side == "buy":
            if w.req.order_type is not OrderType.MARKET:
                return None
            return self._fill(w, w.remaining, book.ask, self.taker_fee, "taker", now)
        if w.req.order_type is OrderType.STOP and book.bid > w.req.price:
            return None
        return self._fill(w, w.remaining, book.bid, self.taker_fee, "taker", now)

    def _fill(self, w: _Working, qty: Decimal, price: Decimal, fee_rate: Decimal, liq: str, now: datetime) -> Fill:
        w.filled += qty
        if w.remaining <= 0:
            self._orders.pop(w.req.client_id, None)
        return Fill(
            client_id=w.req.client_id,
            strategy=w.req.strategy,
            symbol=w.req.symbol,
            side=w.req.side,
            quantity=qty,
            price=price,
            fee=qty * price * fee_rate,
            liquidity=liq,
            ts=now,
            purpose=w.req.purpose,
        )
