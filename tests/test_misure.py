import pytest

from agent.metrics import (
    block_permutation_p_value,
    cost_stress,
    permutation_p_value,
    strategy_metrics,
)


def test_block_test_is_more_cautious_with_correlated_trades():
    # 20 trade vincenti ma tutti in 2 settimane: per trade sembra certo, a blocchi no.
    diffs = [0.01] * 20
    assert permutation_p_value(diffs) < 0.01
    assert block_permutation_p_value([diffs[:10], diffs[10:]]) > 0.2
    # Lo stesso vantaggio distribuito su 12 settimane diventa significativo.
    assert block_permutation_p_value([[0.01, 0.005]] * 12) < 0.01
    assert block_permutation_p_value([[0.01] * 5]) is None
    assert block_permutation_p_value([[0.01, -0.01]] * 10) > 0.3


def test_metrics_group_twin_pairs_by_week():
    trades = [{"trade_id": f"t{i}", "pnl": "10", "return_pct": "0.01",
               "opened_at": f"2026-11-{2 + i:02d}T10:00:00+00:00"} for i in range(20)]
    m = strategy_metrics(trades, {f"t{i}": 0.0 for i in range(20)})
    assert m.paired == 20 and m.weeks == 3  # 2-22 novembre 2026: settimane 45, 46, 47
    assert m.twin_p_value > m.twin_p_value_trade


def trade(entry, exit_, qty="1", fee_rate=0.001):
    e, x, q = float(entry), float(exit_), float(qty)
    fees = (e + x) * q * fee_rate
    return {"quantity": qty, "entry_price": entry, "exit_price": exit_, "fees": str(fees),
            "pnl": str((x - e) * q - fees)}


def test_cost_stress_and_breakeven():
    trades = [trade("100", "104"), trade("100", "99")]   # lordo +3 su un controvalore di 403
    c = cost_stress(trades)
    assert c.net == pytest.approx(3 - 0.403)
    assert c.double_fees == pytest.approx(3 - 0.806)
    assert c.double_fees_spread == pytest.approx(3 - 0.806 - 403 * 0.0005)
    assert c.cost_per_side == pytest.approx(0.001)
    assert c.breakeven_per_side == pytest.approx(3 / 403)     # circa 74 bp per lato
    empty = cost_stress([])
    assert empty.trades == 0 and empty.breakeven_per_side is None
