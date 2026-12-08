from dataclasses import replace
from decimal import Decimal as D

import pytest

from agent.models import AlertLevel, Intent, OpenPosition, OrderType, StrategyBook
from agent.risk import PAUSE_PORTFOLIO, PAUSE_STRATEGY, RiskManager


def intent(**kw):
    base = dict(
        strategy="funding_squeeze",
        symbol="BTC/USDT",
        entry_price=D("100000"),
        stop_price=D("97000"),  # 3% sotto
        order_type=OrderType.LIMIT,
        target_price=D("106000"),
    )
    base.update(kw)
    return Intent(**base)


def test_size_matches_risk_budget(cfg, state, rules):
    d = RiskManager(cfg).evaluate(intent(), state, rules)
    assert d.approved
    # 0,75% di 10.000 = 75 USDT persi allo stop, costi inclusi
    assert D("74") <= d.risk_amount <= D("75")
    loss_per_unit = D("3000") + D("100000") * D("0.001") + D("97000") * D("0.001")
    assert d.quantity == (D("75") / loss_per_unit).quantize(D("0.00001"), rounding="ROUND_DOWN")


def test_never_risks_more_than_budget(cfg, state, rules):
    for stop in ["99900", "99000", "95000", "90000", "60000"]:
        d = RiskManager(cfg).evaluate(intent(stop_price=D(stop), target_price=None), state, rules)
        if d.approved:
            assert d.risk_amount <= D("75")


def test_capital_cap_reduces_size(cfg, state, rules):
    # Stop molto stretto: la dimensione teorica supera il budget della strategia (3.000)
    d = RiskManager(cfg).evaluate(intent(stop_price=D("99900"), target_price=None), state, rules)
    assert d.approved
    assert d.notional <= D("3000")
    assert "capitale" in d.reasons[0]


def test_yellow_alert_halves_risk(cfg, state, rules):
    rm = RiskManager(cfg)
    normal = rm.evaluate(intent(), state, rules)
    yellow = rm.evaluate(intent(), replace(state, alert=AlertLevel.YELLOW), rules)
    assert yellow.approved
    assert abs(yellow.risk_amount * 2 - normal.risk_amount) < D("0.1")


def test_red_alert_blocks(cfg, state, rules):
    d = RiskManager(cfg).evaluate(intent(), replace(state, alert=AlertLevel.RED), rules)
    assert not d.approved and "rossa" in d.reasons[0]


def test_paused_blocks(cfg, state, rules):
    assert not RiskManager(cfg).evaluate(intent(), replace(state, paused=True), rules).approved


@pytest.mark.parametrize(
    "field,value,word",
    [
        ("day_start_equity", D("10310"), "giornaliera"),   # -3% oggi
        ("week_start_equity", D("10640"), "settimanale"),  # -6% questa settimana
    ],
)
def test_loss_limits(cfg, state, rules, field, value, word):
    d = RiskManager(cfg).evaluate(intent(), replace(state, **{field: value}), rules)
    assert not d.approved and word in d.reasons[0]


def test_portfolio_drawdown_pauses_everything(cfg, state, rules):
    s = replace(state, peak_equity=D("11800"), day_start_equity=D("10000"), week_start_equity=D("10000"))
    d = RiskManager(cfg).evaluate(intent(), s, rules)
    assert not d.approved and PAUSE_PORTFOLIO in d.actions


def test_strategy_drawdown_pauses_strategy(cfg, state, rules):
    books = dict(state.strategies)
    books["funding_squeeze"] = StrategyBook(equity=D("2690"), peak_equity=D("3000"))
    d = RiskManager(cfg).evaluate(intent(), replace(state, strategies=books), rules)
    assert not d.approved and PAUSE_STRATEGY in d.actions


def test_open_risk_cap(cfg, state, rules):
    # Posizioni esistenti con ~380 USDT di rischio aperto: un altro trade da 75 sfora il 4% (400)
    pos = tuple(
        OpenPosition("trend_basket", sym, D("1"), D("1000"), D("905"))
        for sym in ["ETH/USDT", "SOL/USDT", "BNB/USDT", "XRP/USDT"]
    )
    d = RiskManager(cfg).evaluate(intent(), replace(state, positions=pos), rules)
    assert not d.approved and "rischio aperto" in d.reasons[0]


def test_max_positions_per_strategy(cfg, state, rules):
    pos = tuple(
        OpenPosition("funding_squeeze", sym, D("0.001"), D("1000"), D("990"))
        for sym in ["ETH/USDT", "SOL/USDT"]
    )
    d = RiskManager(cfg).evaluate(intent(), replace(state, positions=pos), rules)
    assert not d.approved and "posizioni" in d.reasons[0]


def test_no_duplicate_symbol(cfg, state, rules):
    pos = (OpenPosition("funding_squeeze", "BTC/USDT", D("0.001"), D("100000"), D("99000")),)
    assert not RiskManager(cfg).evaluate(intent(), replace(state, positions=pos), rules).approved


def test_reward_must_beat_costs(cfg, state, rules):
    # Target a +0,5%: costi di un giro ~0,2%, servono almeno 6 volte => rifiutato
    d = RiskManager(cfg).evaluate(intent(target_price=D("100500")), state, rules)
    assert not d.approved and "costi" in d.reasons[0]


@pytest.mark.parametrize(
    "kw",
    [
        dict(stop_price=D("100000")),
        dict(stop_price=D("101000")),
        dict(target_price=D("99000")),
        dict(symbol="DOGE/USDT"),
        dict(strategy="sconosciuta"),
    ],
)
def test_invalid_intents_rejected(cfg, state, rules, kw):
    assert not RiskManager(cfg).evaluate(intent(**kw), state, rules).approved


def test_min_notional(cfg, state, rules):
    big_rules = replace(rules, min_notional=D("100000"))
    assert not RiskManager(cfg).evaluate(intent(), state, big_rules).approved


def test_deterministic(cfg, state, rules):
    rm = RiskManager(cfg)
    assert rm.evaluate(intent(), state, rules) == rm.evaluate(intent(), state, rules)


def test_unrealized_gains_are_not_free_strategy_cash(cfg, state, rules):
    """Rilievo Codex M7: la cassa libera della strategia non conta i guadagni non realizzati."""
    books = dict(state.strategies)
    books["funding_squeeze"] = StrategyBook(equity=D("3600"), peak_equity=D("3600"), capital=D("3000"))
    pos = (OpenPosition("funding_squeeze", "ETH/USDT", D("1"), D("2500"), D("2400")),)
    d = RiskManager(cfg).evaluate(intent(), replace(state, strategies=books, positions=pos), rules)
    assert d.approved and d.quantity * D("100000") <= D("500")  # 3000 - 2500, non 3600 - 2500


def test_strategy_capital_excludes_unrealized_gains_and_paid_entry_fees(cfg):
    from datetime import UTC, datetime

    from agent.broker.base import Fill
    from agent.portfolio import Portfolio

    pf = Portfolio(cfg)
    t = datetime(2026, 12, 8, tzinfo=UTC)
    pf.apply(Fill("x", "funding_squeeze", "ETH/USDT", "buy", D("1"), D("2500"), D("2.5"), "maker", t),
             stop_price=D("2400"))
    pf.mark("ETH/USDT", D("3100"))  # +600 sulla carta
    book = pf.state(False, AlertLevel.GREEN).strategies["funding_squeeze"]
    assert book.equity > D("3500") and book.capital == D("3000") - D("2.5")
    # libero per il rischio: 2997,5 - 2500 impegnati = 497,5 (non 3597,5 - 2500)
