"""Test del warm-up: gli indicatori danno gli stessi valori con piu o meno storico alle spalle.

Dal vivo le strategie partono con WARMUP_CANDLES candele (e ripartono da li a ogni riavvio del PC);
nel backtest, dopo qualche mese, hanno anni di storia. Se i valori differiscono, il live non fa
quello che il backtest promette. Con 400 candele la media di 30 giorni della strategia A differiva:
il test lo mostra, ed e il motivo per cui il warm-up e passato a 1000.
"""

import math
import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.checks import warmup_check
from agent.data.source import Candle
from agent.strategies.base import WARMUP_CANDLES
from agent.strategies.flow_divergence import FlowDivergence
from agent.strategies.funding_squeeze import FundingSqueeze
from agent.strategies.trend_basket import TrendBasket

SYM = "BTC/USDT"
T0 = datetime(2023, 1, 1, tzinfo=UTC)
LONG = 3000
WINDOW = 400


def walk(n, interval, seed=3):
    """Prezzo con fasi di salita, discesa e laterali, e flusso degli acquisti variabile."""
    rng = random.Random(seed)
    step = {"4h": timedelta(hours=4), "1h": timedelta(hours=1)}[interval]
    p, out, drift = 30000.0, [], 0.0
    for i in range(n):
        if i % 150 == 0:
            drift = rng.choice((-0.004, 0.0, 0.004))
        o = p
        p *= math.exp(drift + rng.gauss(0, 0.012))
        hi, lo = max(o, p) * (1 + abs(rng.gauss(0, 0.004))), min(o, p) * (1 - abs(rng.gauss(0, 0.004)))
        vol = D(f"{rng.uniform(50, 150):.4f}")
        taker = vol * D(f"{rng.uniform(0.35, 0.65):.4f}")
        out.append(Candle(SYM, interval, T0 + step * i, D(f"{o:.2f}"), D(f"{hi:.2f}"), D(f"{lo:.2f}"), D(f"{p:.2f}"),
                          vol, True, taker_buy_volume=taker))
    return out


def trend_values(s, c):
    snap = s.snapshot(c.symbol)
    return {"media": snap["ema"], "media di 5 giorni fa": snap["ema_prev"]}


def test_trend_basket_same_indicators_and_signals_with_live_warmup():
    candles = walk(LONG + WINDOW, "4h")
    problems = warmup_check(lambda: TrendBasket((SYM,)), candles, WARMUP_CANDLES, LONG, WINDOW, trend_values)
    assert problems == []
    # La finestra deve contenere segnali, altrimenti il confronto dei segnali non direbbe nulla.
    s = TrendBasket((SYM,))
    s.warmup(candles[:-WINDOW])
    assert sum(bool(s.on_candle(c, lambda _: None)) for c in candles[-WINDOW:]) >= 5


def test_with_400_candles_the_trend_average_was_different():
    """Il controllo ha i denti: con il vecchio warm-up da 400 candele la media non coincideva."""
    candles = walk(LONG + WINDOW, "4h")
    problems = warmup_check(lambda: TrendBasket((SYM,)), candles, 400, LONG, WINDOW, trend_values)
    assert any(p.what == "media" for p in problems)


def test_flow_divergence_same_signals_with_live_warmup():
    candles = walk(LONG + WINDOW, "1h", seed=5)
    problems = warmup_check(lambda: FlowDivergence((SYM,)), candles, WARMUP_CANDLES, LONG, WINDOW,
                            lambda s, c: {"setup": s.setups[c.symbol].high if c.symbol in s.setups else None})
    assert problems == []


def test_funding_squeeze_lows_do_not_depend_on_history():
    candles = walk(LONG + WINDOW, "4h", seed=8)
    problems = warmup_check(lambda: FundingSqueeze((SYM,)), candles, WARMUP_CANDLES, LONG, WINDOW,
                            lambda s, c: {"minimo 12 ore": min(x for x in (s._lows[c.symbol].ago(i) for i in range(3)))})
    assert problems == []


@pytest.mark.parametrize("interval,days", [("4h", 170), ("1h", 170)])
def test_backtest_history_covers_the_live_warmup(interval, days):
    from agent.backtest.run import WARM_DAYS

    per_day = {"4h": 6, "1h": 24}[interval]
    assert WARM_DAYS >= days and WARM_DAYS * per_day >= WARMUP_CANDLES
