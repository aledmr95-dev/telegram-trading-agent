"""Revisione PR 21 (M2): con il motore indietro sulla coda, un ordine market si invia all'ora vera e non si
esegue su un book rimasto in coda da prima dell'invio."""
import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from agent.broker.base import OrderRequest
from agent.data.source import BookTop
from agent.engine import Engine, _OrderMeta
from agent.events import EventStore
from agent.models import OrderType

BTC = "BTC/USDT"
T0 = datetime(2026, 12, 8, 12, tzinfo=UTC)


def book(bid, ts):
    return BookTop(BTC, D(bid), D(10), D(bid) + 1, D(10), ts)


def test_market_order_sent_while_behind_waits_for_a_book_newer_than_the_send(cfg, tmp_path):
    real = [T0 + timedelta(seconds=60)]  # il motore e un minuto indietro sugli eventi in coda
    e = Engine(cfg, EventStore(tmp_path / "e.sqlite3"), [BTC], clock=lambda: real[0])

    async def go():
        await e.handle(book("10000", T0))  # in coda: vecchio di un minuto, ma "giovane" per l evento
        req = OrderRequest("x1", "s", BTC, "buy", D("0.001"), OrderType.MARKET, purpose="entry")
        e._submit(req, _OrderMeta("s", BTC, "entry", stop_price=D("9000"), placed_at=e._now))
        await e._broker_events([])
        assert not list(e.store.iter("fill"))  # non a 10001 di un minuto fa
        await e.handle(book("10100", T0 + timedelta(seconds=5)))  # anche questo era in coda prima dell'invio
        assert not list(e.store.iter("fill"))
        await e.handle(book("10200", real[0]))  # il primo book dopo l'invio
    asyncio.run(go())
    (fill,) = [ev.payload for ev in e.store.iter("fill")]
    assert D(str(fill["price"])) == D("10201")
