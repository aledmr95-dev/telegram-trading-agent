"""Revisione, test 3d: il ripasso di un periodo vecchio non tocca una posizione aperta dopo."""

from datetime import timedelta
from decimal import Decimal as D

from test_avvocato_diavolo import (
    T0,
    A,
    FailingPast,
    GoodPast,
    Intent,
    OrderType,
    Stub,
    book,
    make,
    minute,
    restore,
    run,
    trade,
)

ETH = "ETH/USDT"


class FailThenLiveEntry(FailingPast):
    """Storico REST in errore; dal vivo si apre una nuova posizione su ETH a 100."""
    def __init__(self, e, t):
        self.e, self.t = e, t

    async def events(self):
        yield book(ETH, "100", t=self.t)
        await self.e._enter(Intent(A, ETH, D(100), D(92), OrderType.LIMIT, reason="t"), Stub())
        yield trade(ETH, "99.9", t=self.t + timedelta(minutes=1))
        yield book(ETH, "100", t=self.t + timedelta(minutes=2))


def test_3d_position_opened_live_is_not_hit_by_replay_of_older_window(cfg, tmp_path):
    path = tmp_path / "e.sqlite3"
    e1 = make(cfg, path, ("BTC/USDT", ETH), clock=T0)

    async def open_btc():
        await e1.handle(book("BTC/USDT", "100"))
        await e1._enter(Intent(A, "BTC/USDT", D(100), D(92), OrderType.LIMIT, reason="t"), Stub())
        await e1.handle(trade("BTC/USDT", "99.9"))
    run(open_btc())
    e1.store.close()
    t2 = T0 + timedelta(hours=2)
    e2 = make(cfg, path, ("BTC/USDT", ETH), clock=t2)
    restore(e2)
    run(e2.run(FailThenLiveEntry(e2, t2)))
    assert (A, ETH) in e2.portfolio.positions
    e2.store.close()
    # ETH crolla a T0+30m, PRIMA che la posizione ETH esistesse (aperta a T0+2h).
    mins = [minute(T0 + timedelta(minutes=i), "100", "100", "100", "100", sym=s)
            for s in ("BTC/USDT", ETH) for i in range(180)]
    mins = [m if not (m.symbol == ETH and m.open_time == T0 + timedelta(minutes=30))
            else minute(m.open_time, "100", "100", "85", "86", sym=ETH) for m in mins]
    e3 = make(cfg, path, ("BTC/USDT", ETH), clock=T0 + timedelta(hours=3))
    restore(e3)
    run(e3.run(GoodPast(mins)))
    assert (A, ETH) in e3.portfolio.positions, "posizione aperta alle 14 chiusa da un crollo delle 12:30"
