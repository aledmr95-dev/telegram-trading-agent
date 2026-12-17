"""C3 dal vivo: il paniere a rotazione con le candele giornaliere di tutte le coppie (live_basket.py).

Il confronto chiave: con HISTORY_DAYS di storico e i passi da STEP_AFTER in poi, paniere e stop di ieri sono quelli
di un percorso come il backtest, che fa un passo ogni giorno dalla quotazione di ogni moneta.
"""
import asyncio
import json
import random
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent import live_basket as LB
from agent.config import ConfigError, StrategyConfig, parse_config
from agent.data.binance_live import BinanceLiveSource
from agent.data.source import BookTop, Candle
from agent.engine import Engine
from agent.events import EventStore
from agent.live_basket import LiveBasket
from agent.main import PROMOTED, build_strategies, orphan_holdings
from agent.models import Target
from agent.strategies.breakout_basket import BreakoutBasket

START = date(2024, 1, 1)
DAY = date(2026, 12, 16)  # giorno della decisione: ieri (t) e il 15
COINS = ["BTC", "ETH", "SOL", "XRP", "ADA", "DOGE", "LINK", "AVAX", "DOT", "LTC", "TRX", "NEAR", "USDC", "BTCUP"]


def series(seed: int, days: int) -> list[tuple[D, D, D, D, D]]:
    rnd = random.Random(seed)
    px, out = 100.0, []
    for _ in range(days):
        o = px
        px = max(0.01, px * (1 + rnd.gauss(0.0005, 0.04)))
        hi, lo = max(o, px) * (1 + abs(rnd.gauss(0, 0.01))), min(o, px) * (1 - abs(rnd.gauss(0, 0.01)))
        vol = 1000 * (1 + rnd.random() * (20 if seed % 3 else 5))
        out.append(tuple(D(str(round(x, 6))) for x in (o, hi, lo, px, vol)))
    return out


def make_data():
    data = {}
    for i, coin in enumerate(COINS):
        listed = START + timedelta(days=0 if i < 10 else 300 + 30 * i)
        n = (DAY - listed).days
        rows = series(i + 1, n)
        if coin == "USDC":
            rows = [(D(1), D("1.001"), D("0.999"), D(1), r[4] * 50) for r in rows]
        data[f"{coin}/USDT"] = [Candle(f"{coin}/USDT", "1d", datetime(d.year, d.month, d.day, tzinfo=UTC),
                                       *r, closed=True)
                                for d, r in ((listed + timedelta(days=k), r) for k, r in enumerate(rows))]
    return data


class Fetcher:
    def __init__(self, data, upto: date | None = None, fail=(), bad=()):
        self.data, self.upto, self.fail, self.bad = data, upto, set(fail), set(bad)
        self.calls: list[tuple[str, date, date]] = []
        self.first_calls = 0

    async def tickers(self, quote="USDT"):
        return {p: D(1) for p in self.data} | {p: D(1) for p in self.bad}

    async def first_day(self, pair, interval="1d"):
        self.first_calls += 1
        if pair in self.bad:
            raise _HttpError(400)
        return self.data[pair][0].open_time.date()

    async def candles_between(self, pair, interval, start, end):
        self.calls.append((pair, start.date(), end.date()))
        if pair in self.fail:
            raise _HttpError(503)
        if pair in self.bad:
            raise _HttpError(400)
        last = self.upto
        return [c for c in self.data[pair] if start <= c.open_time < end
                and (last is None or c.open_time.date() <= last)]


class _HttpError(Exception):
    def __init__(self, status):
        super().__init__(status)
        self.response = type("R", (), {"status_code": status})()


async def _no_sleep(_):
    return None


def reference(data, t: date) -> BreakoutBasket:
    """Come il backtest: ogni giorno dalla prima quotazione le candele del giorno, poi il passo."""
    ref = BreakoutBasket()
    by_day: dict[date, list[Candle]] = {}
    for cs in data.values():
        for c in cs:
            by_day.setdefault(c.open_time.date(), []).append(c)
    d = min(by_day)
    while d <= t:
        for c in sorted(by_day.get(d, []), key=lambda c: c.symbol):
            ref.on_candle(c, None)
        ref.step(d)
        d += timedelta(days=1)
    return ref


def live(data, tmp_path, **kw) -> tuple[LiveBasket, Fetcher]:
    f = Fetcher(data, **kw)
    return LiveBasket(fetcher=f, first_days_file=tmp_path / "quotazioni.json", sleep=_no_sleep), f


def test_live_basket_matches_a_backtest_like_path(tmp_path):
    data = make_data()
    t = DAY - timedelta(days=1)
    ref = reference(data, t)
    lb, f = live(data, tmp_path)
    assert lb.targets(DAY, {}) == [] and lb.stale(DAY) == {"paniere"}  # non ancora pronta: nessun peso
    asyncio.run(lb.load(DAY))
    assert lb.ready(DAY) and lb.stale(DAY) == set()
    assert lb.inner.basket == ref.basket and len(ref.basket) == 10
    assert "USDC/USDT" not in ref.basket and "BTCUP/USDT" not in ref.basket
    assert lb.inner.stops == ref.stops and ref.stops  # stessi sotto-sistemi attivi e stessi stop
    assert lb.live_symbols() == tuple(sorted(set(ref.basket) | set(ref.stops)))
    current = {"BTC/USDT": D("0.1")}
    assert lb.targets(DAY, current) == ref.targets(DAY, current)
    # una richiesta per coppia, dagli ultimi HISTORY_DAYS giorni; le date di quotazione restano su disco
    assert {p for p, *_ in f.calls} == set(data) and all(s >= t - timedelta(days=LB.HISTORY_DAYS) for _, s, _ in f.calls)
    saved = json.loads((tmp_path / "quotazioni.json").read_text())
    assert saved["NEAR/USDT"] == data["NEAR/USDT"][0].open_time.date().isoformat()


def test_next_day_fetches_one_candle_per_pair_and_steps_once(tmp_path):
    data = make_data()
    lb, f = live(data, tmp_path, upto=DAY - timedelta(days=2))
    asyncio.run(lb.load(DAY - timedelta(days=1)))
    assert lb.ready(DAY - timedelta(days=1))
    f.upto, f.calls = None, []
    asyncio.run(lb.load(DAY))
    t = DAY - timedelta(days=1)
    assert all(s == t and e == DAY for _, s, e in f.calls) and len(f.calls) == len(data)
    ref = reference(data, t)
    assert lb.inner.basket == ref.basket and lb.inner.stops == ref.stops
    # ai riavvii le date di quotazione vengono dal file
    lb2, f2 = live(data, tmp_path)
    asyncio.run(lb2.load(DAY))
    assert f2.first_calls == 0 and lb2.inner.basket == ref.basket


def test_silent_pair_is_skipped_after_three_rounds_and_bad_symbol_dropped(tmp_path):
    data = make_data()
    lb, f = live(data, tmp_path, fail={"DOGE/USDT"}, bad={"OLD/USDT"})
    asyncio.run(lb.load(DAY))
    t = DAY - timedelta(days=1)
    assert lb.ready(DAY) and lb.skipped[t] == ["DOGE/USDT"]
    assert sum(1 for p, *_ in f.calls if p == "DOGE/USDT") == LB.ROUNDS
    assert "OLD/USDT" in lb.dropped and "DOGE/USDT" not in lb.inner.basket


def test_prepare_runs_in_the_background_once(tmp_path):
    data = make_data()
    lb, f = live(data, tmp_path)

    async def go():
        lb.prepare(DAY)
        first = lb._task
        lb.prepare(DAY)  # gia in corso: nessun secondo compito
        assert lb._task is first
        await first
        lb.prepare(DAY)  # pronta: niente da fare
        assert lb._task is first
    asyncio.run(go())
    assert lb.ready(DAY)


# --- motore: monete seguite e preparazione prima delle 00:05 ------------------------------------

BTC, ETH = "BTC/USDT", "ETH/USDT"
D1 = datetime(2026, 12, 7, tzinfo=UTC)


class Rotating:
    """Strategia a paniere di prova: il paniere lo decide il test."""
    interval, version, name, rotating = "1d", "test", "paniere", True

    def __init__(self):
        self.symbols, self.basket, self.prepared, self.ready_day = (), [], [], None

    def warmup(self, candles):
        pass

    def on_candle(self, c, has_position):
        return []

    def prepare(self, day):
        self.prepared.append(day)
        self.ready_day = day

    def stale(self, day):
        return set() if self.ready_day == day else {"paniere"}

    def live_symbols(self):
        return tuple(self.basket)

    def targets(self, day, current):
        return [Target(self.name, s, D("0.1"), "prova") for s in self.basket]


def engine(cfg, tmp_path, strat, now):
    c = replace(cfg, initial_equity=D(20000), separate_accounts=True, strategies={
        "fissa": StrategyConfig("fissa", D("0.5"), 2, (BTC, ETH)),
        "paniere": StrategyConfig("paniere", D("0.5"), 50, (), rotating=True)})
    e = Engine(c, EventStore(tmp_path / "ev.sqlite3"), [BTC, ETH], strategies=[strat], clock=lambda: now[0])
    seen = []

    async def follow(pairs):
        seen.append(pairs)
    e.follow_pairs = follow
    return e, seen


def bk(sym, t, px="100"):
    return BookTop(sym, D(px), D(1000), D(px), D(1000), t)


def test_engine_prepares_at_0001_follows_the_basket_and_decides_on_it(cfg, tmp_path):
    now = [D1]
    s = Rotating()
    e, seen = engine(cfg, tmp_path, s, now)

    async def go():
        await e.handle(bk(BTC, D1 + timedelta(seconds=30)))
        assert s.prepared == []  # prima delle 00:01 niente
        s.basket = ["SOL/USDT", "XRP/USDT"]
        await e.handle(bk(BTC, D1 + timedelta(minutes=1)))
        assert s.prepared == [D1.date()]
        assert seen[-1] == ["BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT"]
        assert "SOL/USDT" in e.state.markets
        t = D1 + timedelta(minutes=5)
        for sym in ("SOL/USDT", "XRP/USDT", BTC):
            await e.handle(bk(sym, t))
    asyncio.run(go())
    dec = next(e.store.iter("decision")).payload
    assert set(dec["symbols"]) == {"SOL/USDT", "XRP/USDT"}
    assert {o.symbol for o in e.broker.open_orders()} == {"SOL/USDT", "XRP/USDT"}
    assert [x.payload for x in e.store.iter("follow")][0]["added"] == ["SOL/USDT", "XRP/USDT"]


def test_engine_stops_following_a_coin_only_when_nothing_is_left_on_it(cfg, tmp_path):
    now = [D1]
    s = Rotating()
    e, seen = engine(cfg, tmp_path, s, now)
    s.basket = ["SOL/USDT"]

    async def go():
        await e.follow()
        assert "SOL/USDT" in e.state.markets
        s.basket = []
        e.portfolio.positions[("paniere", "SOL/USDT")] = type("P", (), {"symbol": "SOL/USDT"})()
        await e.follow()
        assert "SOL/USDT" in e.state.markets  # posizione aperta: resta seguita
        e.portfolio.positions.clear()
        await e.follow()
        assert "SOL/USDT" not in e.state.markets and seen[-1] == ["BTC/USDT", "ETH/USDT"]
    asyncio.run(go())


def test_orphan_check_accepts_coins_held_by_a_basket_strategy(cfg, tmp_path):
    now = [D1]
    s = Rotating()
    e, _ = engine(cfg, tmp_path, s, now)
    e.portfolio.positions[("paniere", "SOL/USDT")] = object()
    asyncio.run(e.follow())
    assert orphan_holdings(e) == []


# --- sorgente dal vivo: sottoscrizioni senza riconnessione ---------------------------------------

class FakeWs:
    def __init__(self):
        self.sent = []

    async def send(self, msg):
        self.sent.append(json.loads(msg))


def test_source_follow_subscribes_and_unsubscribes_on_the_open_connection():
    src = BinanceLiveSource(["BTC/USDT", "ETH/USDT"])
    src._ws = FakeWs()
    asyncio.run(src.follow(["BTC/USDT", "SOL/USDT"]))
    assert src.pairs == ["BTC/USDT", "SOL/USDT"] and "SOLUSDT" in src.symbols and "ETHUSDT" not in src.symbols
    unsub, sub = src._ws.sent
    assert unsub["method"] == "UNSUBSCRIBE" and unsub["params"] == ["ethusdt@bookTicker", "ethusdt@aggTrade",
                                                                     "ethusdt@kline_1m"]
    assert sub["method"] == "SUBSCRIBE" and sub["params"][0] == "solusdt@bookTicker"
    assert src._funding_pairs == ["BTC/USDT", "ETH/USDT"]  # il funding resta sulle coppie di config.toml


# --- configurazione e avvio ---------------------------------------------------------------------

def _raw():
    import tomllib
    from pathlib import Path

    return tomllib.loads((Path(__file__).parent.parent / "config" / "config.example.toml").read_text("utf-8"))


def test_basket_strategy_config():
    raw = _raw()
    raw["strategies"]["paniere_rotture"] = {"budget": "0", "max_positions": 50, "symbols": [], "paniere": True}
    cfg = parse_config(raw)
    assert cfg.strategies["paniere_rotture"].rotating and cfg.strategies["paniere_rotture"].symbols == ()
    raw["strategies"]["paniere_rotture"]["symbols"] = ["BTC"]
    with pytest.raises(ConfigError):
        parse_config(raw)
    raw["strategies"]["paniere_rotture"] = {"budget": "0", "max_positions": 50, "symbols": []}
    with pytest.raises(ConfigError):
        parse_config(raw)


def test_build_strategies_uses_the_live_adapter_only_live():
    raw = _raw()
    raw["strategies"]["paniere_rotture"] = {"budget": "0.5", "max_positions": 50, "symbols": [], "paniere": True}
    for k in ("trend_basket", "funding_squeeze", "flow_divergence"):
        raw["strategies"][k]["budget"] = "0"
    cfg = parse_config(raw)
    live_ones = {s.name: s for s in build_strategies(cfg, live=True)}
    assert isinstance(live_ones["paniere_rotture"], LiveBasket)
    assert live_ones["paniere_rotture"].version == "C3-v1"
    assert isinstance({s.name: s for s in build_strategies(cfg)}["paniere_rotture"], BreakoutBasket)
    assert ("paniere_rotture", "C3-v1") in PROMOTED


# --- revisione PR 50 ------------------------------------------------------------------------------

class ExitOutsideBasket(Rotating):
    """Come BreakoutBasket: pesi anche per le monete in `current` (zero se senza stop)."""

    def __init__(self):
        super().__init__()
        self.stops: set[str] = set()

    def prepare(self, day):
        self.ready_day = day

    def live_symbols(self):
        return tuple(sorted(set(self.basket) | self.stops))

    def targets(self, day, current):
        return [Target(self.name, s, D("0.1") if s in self.stops else D(0), "prova")
                for s in sorted(set(self.basket) | self.stops | set(current))]


def test_held_coin_out_of_basket_with_stop_hit_is_sold(cfg, tmp_path):
    """B1: SOL e uscita dal paniere e ieri ha perso l'ultimo stop: peso zero e vendita, come nel backtest."""
    from agent.portfolio import Position

    now = [D1]
    s = ExitOutsideBasket()
    e, _ = engine(cfg, tmp_path, s, now)
    sol = "SOL/USDT"
    e.portfolio.positions[("paniere", sol)] = Position("paniere", sol, D(5), D(500), D(0), D1 - timedelta(days=3), D(5))

    async def go():
        await e.follow()  # come all'avvio (main.py): le monete in portafoglio si seguono subito
        t = D1 + timedelta(minutes=5)
        for sym in (sol, BTC):
            await e.handle(bk(sym, t))
    asyncio.run(go())
    dec = [x.payload for x in e.store.iter("decision")]
    assert dec[-1]["symbols"][sol]["action"] == "chiusura"


def test_failed_load_is_retried_only_after_five_minutes(tmp_path):
    """M1: un caricamento fallito non riparte a ogni prezzo (raffiche di richieste all'exchange)."""
    class Down(Fetcher):
        calls_tickers = 0

        async def tickers(self, quote="USDT"):
            Down.calls_tickers += 1
            raise _HttpError(429)

    clock = [1000.0]
    lb = LiveBasket(fetcher=Down(make_data()), first_days_file=None, sleep=_no_sleep, monotonic=lambda: clock[0])

    async def go():
        lb.prepare(DAY)
        await lb._task
        for _ in range(5):
            lb.prepare(DAY)
            await asyncio.sleep(0)
        assert Down.calls_tickers == 1
        clock[0] += LB.RETRY_AFTER_S
        lb.prepare(DAY)
        await lb._task
        assert Down.calls_tickers == 2
    asyncio.run(go())


def test_decision_waits_for_a_coin_followed_today_without_a_price_yet(cfg, tmp_path):
    """M2: la moneta entrata oggi nel paniere si aspetta (fino a 15 minuti) anche dopo i primi 15 minuti di vita."""
    now = [D1]
    s = Rotating()
    e, _ = engine(cfg, tmp_path, s, now)

    async def go():
        await e.handle(bk(BTC, D1 - timedelta(hours=2)))  # dal vivo da ore
        s.basket = ["SOL/USDT"]
        await e.handle(bk(BTC, D1 + timedelta(minutes=1)))
        await e.handle(bk(BTC, D1 + timedelta(minutes=5)))
        assert [x for x in e.store.iter("decision") if x.payload["day"] == "2026-12-07"] == []  # si aspetta SOL
        await e.handle(bk("SOL/USDT", D1 + timedelta(minutes=6)))
    asyncio.run(go())
    dec = [x.payload for x in e.store.iter("decision") if x.payload["day"] == "2026-12-07"][0]
    assert dec["symbols"]["SOL/USDT"]["action"] == "apertura"


def test_decision_records_the_reason_of_coins_with_nothing_to_do(cfg, tmp_path):
    """Messaggio delle 8 del 17/12/2026: "nessuna moneta" anche con le strategie che decidevano tutto in cassa."""
    from agent.daily import _decision_text

    class Cash(Rotating):
        def targets(self, day, current):
            return [Target(self.name, s, D(0), "rotture attive N=[], sigma60 0.0400") for s in self.basket]

    now = [D1]
    s = Cash()
    e, _ = engine(cfg, tmp_path, s, now)

    async def go():
        s.basket = ["SOL/USDT", "XRP/USDT"]
        await e.handle(bk(BTC, D1 + timedelta(minutes=1)))
        t = D1 + timedelta(minutes=5)
        for sym in ("SOL/USDT", "XRP/USDT", BTC):
            await e.handle(bk(sym, t))
    asyncio.run(go())
    dec = next(e.store.iter("decision")).payload
    assert set(dec["symbols"]) == {"SOL/USDT", "XRP/USDT"} and e.broker.open_orders() == []
    assert dec["symbols"]["SOL/USDT"]["side"] is None and dec["symbols"]["SOL/USDT"]["why"] == "niente da fare"
    assert _decision_text(dec) == "SOL 0% (rotture attive N=[]), XRP 0% (rotture attive N=[]) -> tutto in cassa"
    many = {"symbols": {f"C{i}/USDT": {"wanted": "0", "reason": "x"} for i in range(10)}}
    assert _decision_text(many).endswith("e altre 6 a 0% -> tutto in cassa")
    assert _decision_text({"symbols": {}}).startswith("nessuna moneta valutata")
