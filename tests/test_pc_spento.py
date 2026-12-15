"""Ripasso del periodo a PC spento: stop, target, uscite a tempo ricostruiti dalle candele 1m."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.catchup import catch_up
from agent.data.binance_live import BinanceLiveSource
from agent.data.source import BookTop, Candle, Trade
from agent.engine import Engine
from agent.events import EventStore
from agent.models import Intent, OrderType
from agent.recovery import restore
from agent.strategies.flow_divergence import FlowDivergence, Setup

T0 = datetime(2026, 12, 7, tzinfo=UTC)
SYM = "BTC/USDT"
KEY = ("trend_basket", SYM)


class Targeted:
    """Entra una volta a 10000, stop 9800, target 10400 (tutto o meta)."""

    name = "trend_basket"
    version = "test"
    interval = "1h"
    symbols = (SYM,)

    def __init__(self, symbols=(SYM,), p=None, fraction=D("1"), breakeven=False):
        self.n = 0
        self.p = p
        self.fraction, self.breakeven = fraction, breakeven

    def warmup(self, candles):
        pass

    def on_candle(self, c, has_position):
        self.n += 1
        if self.n == 1:
            return [Intent(self.name, SYM, D("10000"), D("9800"), OrderType.LIMIT, target_price=D("10400"),
                           target_fraction=self.fraction, breakeven_after_target=self.breakeven, reason="prova")]
        return []


class Past:
    """Sorgente finta con lo storico del periodo perso.

    Come l'exchange, da tutti i minuti: quelli non scritti nel test sono piatti all'ultimo prezzo
    (10000 prima del primo minuto scritto). `holes` sono minuti che l'exchange non restituisce."""

    def __init__(self, minutes, holes=()):
        self.minutes = minutes
        self.holes = set(holes)
        self.asked = []

    async def candles_between(self, pair, interval, start, end):
        self.asked.append((pair, interval, start, end))
        given = {m.open_time: m for m in self.minutes if m.symbol == pair and start <= m.open_time < end}
        out, last, t = [], "10000", start
        while t < end:
            if t in self.holes:
                pass
            elif t in given:
                out.append(given[t])
                last = str(given[t].close)
            else:
                out.append(Candle(pair, "1m", t, D(last), D(last), D(last), D(last), D(1), True))
            t += timedelta(minutes=1)
        return out

    async def candles_before(self, pair, interval, end, limit):
        return []


def minute(t, o, h, low, c):
    return Candle(SYM, "1m", t, D(o), D(h), D(low), D(c), D(1), True)


def flat(start, n, price="10050"):
    return [minute(start + timedelta(minutes=i), price, price, price, price) for i in range(n)]


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


async def notify(_):
    pass


def open_position(tmp_path, strategy, clock):
    """Primo avvio: apre la posizione dal vivo, poi il PC si spegne alle 01:30."""
    e = Engine(cfg_holder["cfg"], EventStore(tmp_path / "e.sqlite3"), [SYM], strategies=[strategy],
               notify=notify, clock=clock)

    async def run():
        clock.t = T0
        await e.handle(BookTop(SYM, D("9999"), D("10"), D("10001"), D("10"), T0))
        for m in range(60):
            clock.t = T0 + timedelta(minutes=m)
            await e.handle(minute(T0 + timedelta(minutes=m), "10000", "10000", "10000", "10000"))
        clock.t = T0 + timedelta(hours=1, minutes=30)
        await e.handle(Trade(SYM, D("9990"), D("50"), False, clock.t))

    asyncio.run(run())
    assert KEY in e.portfolio.positions
    return e


def restart(tmp_path, strategy, clock, minutes, now):
    clock.t = now
    e = Engine(cfg_holder["cfg"], EventStore(tmp_path / "e.sqlite3"), [SYM], strategies=[strategy],
               notify=notify, clock=clock)
    restore(e)
    summary = asyncio.run(catch_up(e, Past(minutes), e.resume_from, now))
    return e, summary


cfg_holder = {}


@pytest.fixture(autouse=True)
def _cfg(cfg):
    cfg_holder["cfg"] = cfg


OFF = T0 + timedelta(hours=1, minutes=30)  # spegnimento
BACK = T0 + timedelta(hours=6)             # riaccensione


def closed(e):
    return [ev.payload for ev in e.store.iter("position_closed")]


def test_dip_through_the_stop_while_off_closes_at_the_stop(tmp_path):
    clock = Clock(T0)
    open_position(tmp_path, Targeted(), clock)
    path = flat(OFF, 30) + [minute(OFF + timedelta(minutes=30), "10000", "10010", "9750", "9900")]
    path += flat(OFF + timedelta(minutes=31), 200, "10100")  # poi risale: dal vivo saremmo usciti comunque
    e, summary = restart(tmp_path, Targeted(), clock, path, BACK)
    assert e.portfolio.positions == {}
    (t,) = closed(e)
    assert D(t["exit_price"]) == D("9800") and t["exit_reason"] == "stop (ricostruito)"
    assert t["reconstructed"] is True and D(t["pnl"]) < 0
    assert t["closed_at"] == (OFF + timedelta(minutes=31)).isoformat()
    assert summary["exits"] == 1 and summary["minutes"] == 31
    sell = [ev.payload for ev in e.store.iter("fill") if ev.payload["side"] == "sell"]
    assert sell[0]["reconstructed"] is True
    assert e.store.verify() == (True, None)


def test_gap_below_the_stop_exits_at_the_open(tmp_path):
    clock = Clock(T0)
    open_position(tmp_path, Targeted(), clock)
    path = [minute(OFF, "9700", "9720", "9650", "9710")]
    e, _ = restart(tmp_path, Targeted(), clock, path, BACK)
    (t,) = closed(e)
    assert D(t["exit_price"]) == D("9700")


def test_target_touched_while_off_is_sold_at_the_target(tmp_path):
    clock = Clock(T0)
    open_position(tmp_path, Targeted(), clock)
    path = flat(OFF, 10) + [minute(OFF + timedelta(minutes=10), "10300", "10450", "10290", "10200")]
    path += flat(OFF + timedelta(minutes=11), 10, "10000")
    e, _ = restart(tmp_path, Targeted(), clock, path, BACK)
    (t,) = closed(e)
    assert D(t["exit_price"]) == D("10400") and t["exit_reason"] == "target (ricostruito)"


def test_touching_the_target_is_not_enough(tmp_path):
    clock = Clock(T0)
    open_position(tmp_path, Targeted(), clock)
    path = [minute(OFF, "10300", "10400", "10290", "10350")]
    e, _ = restart(tmp_path, Targeted(), clock, path, BACK)
    assert KEY in e.portfolio.positions


def test_stop_and_target_in_the_same_minute_counts_the_stop(tmp_path):
    clock = Clock(T0)
    open_position(tmp_path, Targeted(), clock)
    path = [minute(OFF, "10000", "10500", "9700", "10000")]
    e, _ = restart(tmp_path, Targeted(), clock, path, BACK)
    (t,) = closed(e)
    assert D(t["exit_price"]) == D("9800")


def test_half_target_then_breakeven_stop_while_off(tmp_path):
    clock = Clock(T0)
    s = Targeted(fraction=D("0.5"), breakeven=True)
    open_position(tmp_path, s, clock)
    path = [minute(OFF, "10300", "10450", "10290", "10300"),
            minute(OFF + timedelta(minutes=1), "10100", "10100", "9950", "9960")]
    e, _ = restart(tmp_path, Targeted(fraction=D("0.5"), breakeven=True), clock, path, BACK)
    (t,) = closed(e)
    assert "ricostruito" in t["exit_reason"]
    sells = [ev.payload for ev in e.store.iter("fill") if ev.payload["side"] == "sell"]
    assert [s["purpose"] for s in sells] == ["target", "stop"]
    assert D(sells[1]["price"]) > D(t["entry_price"])  # pareggio con le fee, non lo stop iniziale


def test_untouched_position_stays_open_with_its_orders(tmp_path):
    clock = Clock(T0)
    open_position(tmp_path, Targeted(), clock)
    e, summary = restart(tmp_path, Targeted(), clock, flat(OFF, 270), BACK)
    assert KEY in e.portfolio.positions and summary["exits"] == 0
    assert sorted(o.purpose for o in e.broker.open_orders()) == ["stop", "target"]
    assert e.reconstructing is False


def test_a_second_restart_keeps_the_reconstructed_times(tmp_path):
    clock = Clock(T0)
    open_position(tmp_path, Targeted(), clock)
    path = [minute(OFF + timedelta(minutes=5), "9900", "9900", "9700", "9750")]
    restart(tmp_path, Targeted(), clock, path, BACK)
    clock.t = BACK + timedelta(hours=1)
    e = Engine(cfg_holder["cfg"], EventStore(tmp_path / "e.sqlite3"), [SYM], strategies=[Targeted()],
               notify=notify, clock=clock)
    summary = restore(e)
    assert summary["trades"] == 1 and e.portfolio.positions == {}
    assert e.portfolio.cash < D("10000")


def test_too_long_absence_is_not_reconstructed(tmp_path):
    clock = Clock(T0)
    open_position(tmp_path, Targeted(), clock)
    e, summary = restart(tmp_path, Targeted(), clock, [], OFF + timedelta(days=31))
    assert summary["skipped"] == "assenza oltre 30 giorni" and KEY in e.portfolio.positions


def test_time_exit_of_strategy_c_happens_at_the_right_candle(tmp_path):
    clock = Clock(T0)
    strat = FlowDivergence((SYM,))
    e = Engine(cfg_holder["cfg"], EventStore(tmp_path / "e.sqlite3"), [SYM], strategies=[strat],
               notify=notify, clock=clock)
    strat.setups[SYM] = Setup(D("10000"), D("9900"), T0, T0 + timedelta(hours=4), D(5), D(-5))
    opened = T0 + timedelta(minutes=2)

    async def live():
        await e.handle(BookTop(SYM, D("10019"), D("10"), D("10021"), D("10"), T0 + timedelta(minutes=1)))
        await e.handle(Trade(SYM, D("10020"), D("0.001"), False, T0 + timedelta(minutes=1)))
        clock.t = opened
        await e.handle(Trade(SYM, D("9990"), D("50"), False, opened))
        clock.t = T0 + timedelta(minutes=10)
        await e.handle(BookTop(SYM, D("10000"), D("10"), D("10002"), D("10"), clock.t))

    asyncio.run(live())
    assert ("flow_divergence", SYM) in e.portfolio.positions
    back = T0 + timedelta(hours=40)
    path = flat(T0 + timedelta(minutes=10), 40 * 60 - 10, "10010")
    e2, _ = restart(tmp_path, FlowDivergence((SYM,)), clock, path, back)
    (t,) = closed(e2)
    assert t["exit_reason"] == "36 ore senza target ne stop: uscita a tempo (ricostruito)"
    # Prima chiusura oraria dopo 36 ore dall'ingresso (00:02 + 36h -> candela che chiude alle 13:00 del giorno dopo).
    assert t["closed_at"] == (T0 + timedelta(hours=37)).isoformat()


def test_binance_candles_between_pages_through_the_range():
    start = T0
    rows_seen = []

    class Resp:
        def __init__(self, rows):
            self.rows = rows

        def raise_for_status(self):
            pass

        def json(self):
            return self.rows

    class Client:
        async def get(self, url):
            rows_seen.append(url)
            begin = int(url.split("startTime=")[1].split("&")[0])
            n = 1000 if len(rows_seen) == 1 else 500
            return Resp([[begin + i * 60_000, "1", "1", "1", "1", "1", begin + i * 60_000 + 59_999, "0", 0,
                          "0.5"] for i in range(n)])

    src = BinanceLiveSource([SYM], http_client=Client(), clock=lambda: T0 + timedelta(days=5))
    out = asyncio.run(src.candles_between(SYM, "1m", start, start + timedelta(minutes=1500)))
    assert len(rows_seen) == 2 and len(out) == 1500
    assert out[0].open_time == start and out[-1].open_time == start + timedelta(minutes=1499)
    assert all(u.startswith("https://api.binance.com/api/v3/klines?symbol=BTCUSDT&interval=1m") for u in rows_seen)


def test_missing_minutes_are_not_a_reconstruction(tmp_path):
    """Una risposta bucata non vale: il ripasso fallisce e verra ritentato (stop nei minuti mancanti)."""
    from agent.catchup import IncompleteData

    clock = Clock(T0)
    open_position(tmp_path, Targeted(), clock)
    dip = OFF + timedelta(minutes=30)
    clock.t = BACK
    e = Engine(cfg_holder["cfg"], EventStore(tmp_path / "e.sqlite3"), [SYM], strategies=[Targeted()],
               notify=notify, clock=clock)
    restore(e)
    src = Past([], holes=[dip])  # proprio il minuto in cui il prezzo sarebbe sceso sotto lo stop
    with pytest.raises(IncompleteData):
        asyncio.run(catch_up(e, src, e.resume_from, BACK))
    with pytest.raises(IncompleteData):  # anche una risposta vuota
        asyncio.run(catch_up(e, type("Vuota", (Past,), {"candles_between": _empty})([]), e.resume_from, BACK))
    assert KEY in e.portfolio.positions and not list(e.store.iter("catch_up"))


async def _empty(self, *a):
    return []


def _engine_back(tmp_path, clock, sent=None):
    async def note(t):
        if sent is not None:
            sent.append(t)
    e = Engine(cfg_holder["cfg"], EventStore(tmp_path / "e.sqlite3"), [SYM], strategies=[Targeted()],
               notify=note, clock=clock)
    restore(e)
    return e


def test_engine_retries_and_accepts_only_the_same_small_gap(tmp_path):
    """Un buco piccolo che l'exchange ripete identico (stessi minuti) per tre tentativi di fila, senza
    errori in mezzo, e un vuoto vero nei suoi dati: al quarto si accetta e si avvisa. Il conteggio
    sta nel registro e sopravvive a un riavvio."""
    clock = Clock(T0)
    open_position(tmp_path, Targeted(), clock)
    clock.t = BACK
    e = _engine_back(tmp_path, clock)
    hole = Past(flat(OFF, 10), holes=[OFF + timedelta(minutes=100)])
    other = Past(flat(OFF, 10), holes=[OFF + timedelta(minutes=101)])  # stesso numero, minuto diverso
    since = e.resume_from
    asyncio.run(e._try_catch_up(hole, since, BACK, first=True))
    asyncio.run(e._try_catch_up(other, since, BACK, first=False))
    assert e._catch_up_gaps[since][1] == 1  # minuti diversi: si riparte da uno

    class Down(Past):
        async def candles_between(self, *a):
            raise ConnectionError("rete")
    asyncio.run(e._try_catch_up(Down([]), since, BACK, first=False))
    assert since not in e._catch_up_gaps  # un errore in mezzo azzera il conteggio
    e.store.close()
    e = _engine_back(tmp_path, clock)  # riavvio subito dopo l'errore: l'azzeramento e nel registro
    assert since not in e._catch_up_gaps
    asyncio.run(e._try_catch_up(hole, since, BACK, first=False))
    asyncio.run(e._try_catch_up(hole, since, BACK, first=False))
    e.store.close()

    sent = []
    e = _engine_back(tmp_path, clock, sent)  # riavvio: i due tentativi uguali restano contati
    assert e._catch_up_gaps[since][1] == 2
    asyncio.run(e._try_catch_up(hole, since, BACK, first=True))
    assert since in e._catch_up_retry and not list(e.store.iter("catch_up"))
    asyncio.run(e._try_catch_up(hole, since, BACK, first=False))
    assert since not in e._catch_up_retry
    (ok,) = [ev.payload for ev in e.store.iter("catch_up")]
    assert ok["missing_minutes"] == 1 and ok["holes"] == {SYM: 1}
    assert any("minuti che mancano" in t and "trend_basket BTC/USDT" in t for t in sent)


def test_a_big_gap_is_never_accepted(tmp_path):
    clock = Clock(T0)
    open_position(tmp_path, Targeted(), clock)
    clock.t = BACK
    e = _engine_back(tmp_path, clock)
    big = Past(flat(OFF, 10), holes=[OFF + timedelta(minutes=100 + i) for i in range(5)])  # 5 su 270: 1,9%
    for i in range(5):
        asyncio.run(e._try_catch_up(big, e.resume_from, BACK, first=i == 0))
    assert not list(e.store.iter("catch_up")) and not e._catch_up_gaps[e.resume_from][2]


def test_last_minutes_not_yet_published_are_checked_later(tmp_path):
    """Gli ultimi 2 minuti possono non essere ancora pubblicati: il ripasso arriva fin dove i minuti sono
    contigui e ricontrolla il resto poco dopo, in silenzio. Qui manca il penultimo ma l'ultimo c'e gia:
    l'ultimo non si ripassa finche il buco prima non e chiuso. Lo stop toccato li scatta al nuovo controllo."""
    clock = Clock(T0)
    open_position(tmp_path, Targeted(), clock)
    clock.t = BACK
    sent = []
    e = _engine_back(tmp_path, clock, sent)
    tail = BACK - timedelta(minutes=2)
    dip = minute(BACK - timedelta(minutes=1), "9900", "9900", "9700", "9750")
    asyncio.run(e._try_catch_up(Past([dip], holes=[tail]), e.resume_from, BACK, first=True))
    assert e._catch_up_retry[tail][0] == BACK and KEY in e.portfolio.positions  # l'ultimo minuto non ripassato
    (rec,) = [ev.payload for ev in e.store.iter("catch_up")]
    assert rec["covered_until"] == tail.isoformat() and rec["until"] == BACK.isoformat()
    clock.t = BACK + timedelta(minutes=3)
    asyncio.run(e._try_catch_up(Past([dip]), tail, BACK, first=False))
    assert tail not in e._catch_up_retry and KEY not in e.portfolio.positions  # stop al minuto pubblicato tardi
    assert not any("nuovo tentativo" in t for t in sent)


def test_live_marks_come_back_after_a_catch_up(tmp_path):
    clock = Clock(T0)
    open_position(tmp_path, Targeted(), clock)
    clock.t = BACK
    e = _engine_back(tmp_path, clock)
    asyncio.run(e.handle(BookTop(SYM, D("10122"), D("10"), D("10124"), D("10"), BACK)))  # prezzo dal vivo
    late = [BACK - timedelta(minutes=2), BACK - timedelta(minutes=1)]
    for _ in range(2):  # due ripassi di fila: il secondo non rimette la chiusura storica del primo
        asyncio.run(e._try_catch_up(Past(flat(OFF, 10, "10050"), holes=late), e.resume_from, BACK, first=True))
        assert e.portfolio.marks[SYM] == D("10123")


class _Run(Past):
    """Sorgente per Engine.run: storico come Past, poi un book dal vivo."""

    def __init__(self, minutes, now, holes=(), live=True):
        super().__init__(minutes, holes)
        self.now, self.live = now, live

    async def events(self):
        if self.live:
            yield BookTop(SYM, D("10049"), D("10"), D("10051"), D("10"), self.now)


def test_restart_with_a_pending_tail_replays_each_minute_once(tmp_path):
    """Target eseguito in parte e stop a pareggio prima dello spegnimento; un primo riavvio ripassa il
    periodo lasciando in sospeso la coda; al secondo riavvio Engine.run ripassa ogni tratto una volta sola."""
    clock = Clock(T0)
    e = open_position(tmp_path, Targeted(fraction=D("0.5"), breakeven=True), clock)
    asyncio.run(e.handle(Trade(SYM, D("10401"), D("50"), False, OFF + timedelta(seconds=10))))  # meta al target
    pos = e.portfolio.positions[KEY]
    assert e.plans[KEY].target_hit and pos.stop_price > pos.entry_price
    e.store.close()

    clock.t = BACK
    e1 = Engine(cfg_holder["cfg"], EventStore(tmp_path / "e.sqlite3"), [SYM],
                strategies=[Targeted(fraction=D("0.5"), breakeven=True)], notify=notify, clock=clock)
    restore(e1)
    tail = BACK - timedelta(minutes=2)
    late = [tail, BACK - timedelta(minutes=1)]
    # niente prezzi dal vivo dopo il ripasso (rete giu): nel registro l'ultimo istante coperto e la coda
    asyncio.run(e1.run(_Run(flat(OFF, 600, "10050"), BACK, holes=late, live=False)))
    e1.store.close()

    clock.t = BACK + timedelta(hours=1)
    e2 = Engine(cfg_holder["cfg"], EventStore(tmp_path / "e.sqlite3"), [SYM],
                strategies=[Targeted(fraction=D("0.5"), breakeven=True)], notify=notify, clock=clock)
    restore(e2)
    assert e2.resume_windows == [] and e2.resume_from == tail  # la coda e dentro l'ultimo buco, una volta
    first = len(list(e2.store.iter("catch_up")))
    src = _Run(flat(OFF, 600, "10050"), clock.t)
    asyncio.run(e2.run(src))
    spans = sorted((ev.payload["since"], ev.payload["until"]) for ev in e2.store.iter("catch_up"))[first - 1:]
    replayed = [(s, u) for s, u in spans if s >= tail.isoformat()]
    assert replayed and all(a[1] <= b[0] for a, b in zip(replayed, replayed[1:]))  # tratti disgiunti
    assert KEY in e2.portfolio.positions  # prezzi sempre a 10050, sopra il pareggio: il resto resta aperto
    covered = [(datetime.fromisoformat(s), datetime.fromisoformat(u)) for s, u in replayed]
    assert covered[0][0] <= tail and covered[-1][1] == clock.t


def test_a_network_drop_with_the_program_on_replays_the_lost_minutes(tmp_path):
    """Caduta di rete a programma acceso: lo stop toccato e riattraversato nei minuti persi scatta lo stesso."""
    from agent.data.source import MarketStatus

    clock = Clock(T0)
    e = open_position(tmp_path, Targeted(), clock)
    sent = []

    async def note(t):
        sent.append(t)
    e.notify = note
    down, back = OFF + timedelta(minutes=1), OFF + timedelta(minutes=40)

    async def outage():
        await e.handle(BookTop(SYM, D("9999"), D("10"), D("10001"), D("10"), OFF))  # ultimo prezzo visto
        clock.t = down
        await e.handle(MarketStatus("*", False, "nessun dato", down))
        clock.t = back
        await e.handle(MarketStatus("*", True, "riconnesso", back))

    asyncio.run(outage())
    assert e._catch_up_retry == {OFF: (back, back)} and OFF in e._live_gap_first
    assert [ev.payload["since"] for ev in e.store.iter("live_gap")] == [OFF.isoformat()]

    class Down(Past):
        async def candles_between(self, *a):
            raise ConnectionError("rete")
    asyncio.run(e._try_catch_up(Down([]), OFF, back, first=True))
    assert sent[-1].startswith("Non sono riuscito a ricostruire il periodo senza dati della caduta di rete")

    path = flat(OFF, 10) + [minute(OFF + timedelta(minutes=10), "10000", "10010", "9750", "9900")]
    path += flat(OFF + timedelta(minutes=11), 40, "10100")  # alla riconnessione e gia risalito
    clock.t = back + timedelta(minutes=5)
    asyncio.run(e._try_catch_up(Past(path), OFF, back, first=False))
    assert e.portfolio.positions == {}
    (t,) = closed(e)
    assert D(t["exit_price"]) == D("9800") and t["exit_reason"] == "stop (ricostruito)"
    assert sent[-1] == "Periodo senza dati della caduta di rete ricostruito al nuovo tentativo."
    assert not e._live_gaps


def test_a_short_drop_or_no_position_schedules_no_replay(tmp_path):
    from agent.data.source import MarketStatus

    clock = Clock(T0)
    e = open_position(tmp_path, Targeted(), clock)

    async def blip():
        await e.handle(BookTop(SYM, D("9999"), D("10"), D("10001"), D("10"), OFF))
        await e.handle(MarketStatus("*", False, "nessun dato", OFF + timedelta(seconds=20)))
        await e.handle(MarketStatus("*", True, "riconnesso", OFF + timedelta(seconds=50)))

    asyncio.run(blip())
    assert not e._catch_up_retry and not list(e.store.iter("live_gap"))
