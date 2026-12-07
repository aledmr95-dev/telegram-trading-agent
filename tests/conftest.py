from decimal import Decimal
from pathlib import Path

import pytest

from agent.config import load_config
from agent.models import PortfolioState, StrategyBook, SymbolRules

ROOT = Path(__file__).resolve().parents[1]

D = Decimal


@pytest.fixture
def cfg():
    return load_config(ROOT / "config" / "config.example.toml")


@pytest.fixture
def rules():
    return SymbolRules(lot_step=D("0.00001"), min_notional=D("5"))


@pytest.fixture
def state():
    """Portafoglio fresco: 10.000 USDT, budget 40/30/30, nessuna posizione."""
    return PortfolioState(
        equity=D("10000"),
        cash=D("10000"),
        peak_equity=D("10000"),
        day_start_equity=D("10000"),
        week_start_equity=D("10000"),
        strategies={
            "trend_basket": StrategyBook(equity=D("4000"), peak_equity=D("4000")),
            "funding_squeeze": StrategyBook(equity=D("3000"), peak_equity=D("3000")),
            "flow_divergence": StrategyBook(equity=D("3000"), peak_equity=D("3000")),
        },
    )
