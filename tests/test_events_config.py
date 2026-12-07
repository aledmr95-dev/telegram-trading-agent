import sqlite3
from decimal import Decimal as D

import pytest

from agent.config import ConfigError, parse_config
from agent.events import EventStore


def test_append_and_read(tmp_path):
    store = EventStore(tmp_path / "e.sqlite3")
    s1 = store.append("signal", {"symbol": "BTCUSDT", "price": D("100000.5")})
    s2 = store.append("decision", {"approved": False, "reason": "allerta rossa"})
    assert s2 == s1 + 1
    events = list(store.iter())
    assert [e.type for e in events] == ["signal", "decision"]
    assert events[0].payload["price"] == "100000.5"  # Decimal salvato senza perdita
    assert [e.type for e in store.iter("decision")] == ["decision"]
    assert store.verify() == (True, None)


def test_updates_and_deletes_are_blocked(tmp_path):
    store = EventStore(tmp_path / "e.sqlite3")
    store.append("fill", {"qty": "1"})
    with pytest.raises(sqlite3.IntegrityError):
        store._db.execute("UPDATE events SET payload = '{}'")
    with pytest.raises(sqlite3.IntegrityError):
        store._db.execute("DELETE FROM events")


def test_tampering_is_detected(tmp_path):
    path = tmp_path / "e.sqlite3"
    store = EventStore(path)
    for i in range(3):
        store.append("fill", {"i": i})
    store.close()
    raw = sqlite3.connect(path)
    raw.execute("DROP TRIGGER events_no_update")
    raw.execute("UPDATE events SET payload = '{\"i\":99}' WHERE seq = 2")
    raw.commit()
    raw.close()
    assert EventStore(path).verify() == (False, 2)


def test_example_config_loads(cfg):
    assert cfg.initial_equity == D("10000")
    assert cfg.risk.risk_per_trade == D("0.0075")
    assert sum(s.budget for s in cfg.strategies.values()) == D("1")
    assert cfg.strategies["funding_squeeze"].symbols == ("BTC/USDT", "ETH/USDT", "SOL/USDT")


def test_quote_change_applies_everywhere():
    data = _raw()
    data["exchange"] = {"name": "kraken", "quote": "eur"}
    c = parse_config(data)
    assert (c.exchange, c.quote) == ("kraken", "EUR")
    assert c.strategies["a"].symbols == ("BTC/EUR",)


def test_symbols_must_be_bases():
    data = _raw()
    data["strategies"]["a"]["symbols"] = ["BTC/USDT"]
    with pytest.raises(ConfigError):
        parse_config(data)


def _raw():
    return {
        "exchange": {"name": "binance", "quote": "USDT"},
        "portfolio": {"initial_equity": "10000"},
        "risk": {
            "risk_per_trade": "0.0075", "max_open_risk": "0.04", "daily_loss": "0.03",
            "weekly_loss": "0.06", "portfolio_drawdown": "0.15", "strategy_drawdown": "0.10",
            "min_reward_cost_ratio": "6",
        },
        "costs": {"maker_fee": "0.001", "taker_fee": "0.001"},
        "alert": {"yellow_risk_multiplier": "0.5", "red_block_hours": 6},
        "strategies": {"a": {"budget": "0.5", "max_positions": 1, "symbols": ["BTC"]}},
    }


@pytest.mark.parametrize(
    "path,value",
    [
        (("risk", "risk_per_trade"), "0.2"),        # oltre il 5% ammesso
        (("risk", "risk_per_trade"), 0.01),         # numero invece di stringa
        (("strategies", "a", "budget"), "1.5"),
        (("strategies", "a", "max_positions"), 0),
    ],
)
def test_bad_config_rejected(path, value):
    data = _raw()
    node = data
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    with pytest.raises(ConfigError):
        parse_config(data)


def test_budgets_cannot_exceed_100(cfg):
    data = _raw()
    data["strategies"]["b"] = {"budget": "0.6", "max_positions": 1, "symbols": ["ETH"]}
    with pytest.raises(ConfigError):
        parse_config(data)
