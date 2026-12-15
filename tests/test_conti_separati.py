"""Conti separati ([portfolio] separate_accounts): ogni strategia e un conto a se, come nel suo backtest.

Due strategie a pesi con 10.000 ciascuna (20.000 in tutto, budget 50/50). Tetti del mandato, pause per drawdown
e limiti di perdita si misurano sul patrimonio di ciascuna: una non toglie spazio all'altra e non la ferma.
Fee a zero e bid = ask: ogni quantita si controlla con peso x 10.000 / 100.
"""
import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.config import ConfigError, CostConfig, StrategyConfig, parse_config
from agent.data.source import BookTop, Trade
from agent.engine import Engine
from agent.events import EventStore
from agent.models import Target
from agent.portfolio import Portfolio
from agent.recovery import restore

BTC, ETH, SOL = "BTC/USDT", "ETH/USDT", "SOL/USDT"
D1 = datetime(2026, 12, 7, tzinfo=UTC)  # lunedi


class Pesi:
    interval = "1d"
    version = "test"

    def __init__(self, name, weights: dict[date, dict[str, str]]):
        self.name, self.weights, self.symbols = name, weights, (BTC, ETH, SOL)

    def warmup(self, candles):
        pass

    def on_candle(self, c, has_position):
        return []

    def targets(self, day, current):
        return [Target(self.name, s, D(w), "prova") for s, w in self.weights.get(day, {}).items()]


def config(cfg, separate=True):
    strategies = {n: StrategyConfig(n, D("0.5"), 10, (BTC, ETH, SOL)) for n in ("a", "b")}
    return replace(cfg, initial_equity=D("20000"), costs=CostConfig(D(0), D(0)), strategies=strategies,
                   separate_accounts=separate)


def make(cfg, tmp_path, a, b, now, sent=None):
    async def note(t):
        if sent is not None:
            sent.append(t)
    return Engine(cfg, EventStore(tmp_path / "ev.sqlite3"), [BTC, ETH, SOL], strategies=[a, b], notify=note,
                  clock=lambda: now[0])


async def prices(e, t):
    for when in (t - timedelta(seconds=1), t):
        for sym in (ETH, SOL, BTC):
            await e.handle(BookTop(sym, D(100), D(1000), D(100), D(1000), when))


def qty(e, strategy, sym):
    return sum((o.quantity for o in e.broker.open_orders()
                if o.purpose == "entry" and o.symbol == sym and e.orders[o.client_id].strategy == strategy), D(0))


A_DAY = {D1.date(): {BTC: "0.35", ETH: "0.35"}}
B_DAY = {D1.date(): {BTC: "0.35", ETH: "0.35", SOL: "0.175"}}


def test_caps_are_measured_on_each_account(cfg, tmp_path):
    now = [D1]
    e = make(config(cfg), tmp_path, Pesi("a", A_DAY), Pesi("b", B_DAY), now)
    asyncio.run(prices(e, D1 + timedelta(minutes=5)))
    # a: 35% + 35% = 70% del suo conto, nei tetti: 3.500 + 3.500
    assert (qty(e, "a", BTC), qty(e, "a", ETH), qty(e, "a", SOL)) == (D(35), D(35), D(0))
    # b: 87,5% del suo conto -> x 0,8 = 28/28/14%, senza toccare a
    assert (qty(e, "b", BTC), qty(e, "b", ETH), qty(e, "b", SOL)) == (D(28), D(28), D(14))


def test_shared_caps_without_the_option_cut_both(cfg, tmp_path):
    now = [D1]
    e = make(config(cfg, separate=False), tmp_path, Pesi("a", A_DAY), Pesi("b", B_DAY), now)
    asyncio.run(prices(e, D1 + timedelta(minutes=5)))
    # sul totale: 78,75% di 20.000 -> tutti x 0,7/0,7875; a non resta a 35
    assert qty(e, "a", BTC) < D(35)


def test_room_at_order_time_counts_only_the_own_account(cfg, tmp_path):
    now = [D1]
    e = make(config(cfg), tmp_path, Pesi("a", A_DAY), Pesi("b", B_DAY), now)

    async def go():
        t = D1 + timedelta(minutes=5)
        await prices(e, t)
        for o in [o for o in e.broker.open_orders() if o.side == "buy"]:
            await e.handle(Trade(o.symbol, o.price - D("0.01"), D("100000"), False, t))
    asyncio.run(go())
    pf = e.portfolio
    assert pf.positions[("a", BTC)].quantity == D(35) and pf.positions[("b", BTC)].quantity == D(28)
    assert e._mandate_room(SOL, strategy="b") == D(0)  # b e al suo 70%
    e.portfolio.positions.pop(("b", SOL))
    e.portfolio.cash += D(1400)  # come venduta a 100
    # Sul totale BTC ha ancora 700 (6.300 su 7.000), ma a e gia al suo 35% su BTC e al suo 70%: per a niente
    assert e._mandate_room(BTC) == D("700")
    assert e._mandate_room(BTC, strategy="a") == D(0)
    assert e._mandate_room(BTC, strategy="b") == D("700")  # 3.500 - 2.800, sul suo conto


def test_one_account_drawdown_does_not_pause_the_other(cfg, tmp_path):
    now = [D1]
    sent = []
    e = make(config(cfg), tmp_path, Pesi("a", A_DAY), Pesi("b", B_DAY), now, sent)
    e.portfolio.peak_equity = D("30000")  # il totale e oltre il 25% sotto: con i conti separati non conta
    e.portfolio.strategy_peaks["b"] = D("12000")  # b e oltre il 10% sotto il suo massimo
    asyncio.run(prices(e, D1 + timedelta(minutes=5)))
    assert not e.state.paused
    assert "b" in e.portfolio.strategy_paused and "a" not in e.portfolio.strategy_paused
    assert qty(e, "a", BTC) == D(35) and qty(e, "b", BTC) == D(0)


def test_one_account_daily_loss_blocks_only_its_buys(cfg, tmp_path):
    now = [D1]
    e = make(config(cfg), tmp_path, Pesi("a", A_DAY), Pesi("b", B_DAY), now)

    async def go():
        t = D1 + timedelta(minutes=5)
        await e.handle(BookTop(ETH, D(100), D(1000), D(100), D(1000), t - timedelta(seconds=1)))
        e.portfolio.strategy_day_locked.add("b")
        e.portfolio._day = (t.year, t.month, t.day)
        e.portfolio._week = t.isocalendar()[:2]
        await prices(e, t)
    asyncio.run(go())
    assert qty(e, "a", BTC) == D(35) and qty(e, "b", BTC) == D(0)
    dec = {x.payload["strategy"]: x.payload for x in e.store.iter("decision")}
    assert "perdita giornaliera del suo conto" in dec["b"]["symbols"][BTC]["why"]


def test_portfolio_roll_locks_each_account_on_its_own_equity(cfg):
    pf = Portfolio(config(cfg))
    pf.roll(D1)
    pf.realized["b"] = D("-350")  # b: -3,5% dei suoi 10.000; il totale solo -1,75%
    pf.roll(D1 + timedelta(hours=1))
    assert pf.strategy_day_locked == {"b"} and pf.strategy_week_locked == set()
    assert not pf.day_locked
    pf.realized["b"] = D("-650")
    pf.roll(D1 + timedelta(hours=2))
    assert pf.strategy_week_locked == {"b"} and not pf.week_locked
    pf.roll(D1 + timedelta(days=1))  # giorno nuovo: il limite del giorno si spegne, quello della settimana no
    assert pf.strategy_day_locked == set() and pf.strategy_week_locked == {"b"}


def test_account_locks_and_starts_survive_a_restart(cfg, tmp_path):
    now = [D1 + timedelta(hours=3)]
    c = config(cfg)
    e = make(c, tmp_path, Pesi("a", {}), Pesi("b", {}), now)
    e.record("equity", {"equity": "20000", "cash": "20000", "strategies": {"a": "10000", "b": "10100"},
                        "peak_equity": "20000", "strategy_peaks": {"a": "10000", "b": "10100"}})
    e.record("loss_limit", {"period": "day", "strategy": "b", "equity": "9700", "day": D1.date().isoformat(),
                            "week": "2026-W50"})
    e.store.close()
    e2 = Engine(c, EventStore(tmp_path / "ev.sqlite3"), [BTC, ETH, SOL], strategies=[Pesi("a", {}), Pesi("b", {})],
                clock=lambda: now[0])
    restore(e2)
    pf = e2.portfolio
    assert pf.strategy_day_locked == {"b"} and not pf.day_locked
    assert pf.strategy_day_start["b"] == D("10100") and pf.strategy_day_start["a"] == D("10000")


def test_separate_accounts_option_in_config():
    import tomllib
    from pathlib import Path

    raw = tomllib.loads((Path(__file__).parent.parent / "config" / "config.example.toml").read_text("utf-8"))
    assert parse_config(raw).separate_accounts is False
    raw["portfolio"]["separate_accounts"] = True
    assert parse_config(raw).separate_accounts is True
    raw["portfolio"]["separate_accounts"] = "si"
    with pytest.raises(ConfigError):
        parse_config(raw)
