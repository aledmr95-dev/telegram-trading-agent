"""Gemelli del backtest su tutto il periodo, al minuto (metro cambiato dopo il primo risultato)."""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

from agent.backtest.twins import MinutePrices, full_period_twins, twin_return

SYM = "BTC/USDT"
T0 = datetime(2024, 7, 1, tzinfo=UTC)


def prices(n, f):
    p = MinutePrices()
    for i in range(n):
        p.add(SYM, int((T0 + timedelta(minutes=i)).timestamp() * 1000), f(i))
    return p


def trade(tid, opened, minutes):
    return {"trade_id": tid, "symbol": SYM, "opened_at": opened.isoformat(),
            "closed_at": (opened + timedelta(minutes=minutes)).isoformat()}


def test_twin_keeps_the_duration_at_minute_resolution():
    p = prices(10_000, lambda i: 100.0 * (1.001 ** i))  # +0,1% al minuto, ovunque
    t = trade("T1", T0 + timedelta(minutes=5000), 30)    # mezz'ora: con le chiusure orarie sarebbero solo fee
    r = twin_return(p, t, T0, T0 + timedelta(minutes=10_000), 0.001, 0.001)
    assert abs(r["return_pct"] - (1.001 ** 30 * 0.999 / 1.001 - 1)) < 1e-9
    entry, exit_ = datetime.fromisoformat(r["entry_time"]), datetime.fromisoformat(r["exit_time"])
    assert exit_ - entry == timedelta(minutes=30) and r["seed"] == "gemelli-v2|T1" and "v2" in r["metric"]


def test_entry_is_drawn_over_the_whole_period_and_is_reproducible():
    p = prices(20_000, lambda i: 100.0 + i)  # dal prezzo si risale al minuto d'entrata
    trades = [trade(f"T{i}", T0 + timedelta(minutes=19_000), 60) for i in range(300)]
    args = (p, date(2024, 7, 1), date(2024, 7, 14), date(2026, 9, 1), D("0"), D("0"))
    a, b = full_period_twins(trades, *args), full_period_twins(trades, *args)
    assert a == b and len(a) == 300
    entries = [60 / r["return_pct"] - 100 for r in a.values()]  # (100+i+60)/(100+i) - 1 = r
    # da tutto il periodo, non dai 7 giorni prima del trade
    assert min(entries) < 1000 and max(entries) > 17_000


def test_holes_are_skipped_and_holdout_trades_draw_only_after_it():
    p = MinutePrices()
    for i in range(4 * 1440):
        if 100 <= i < 200:
            continue  # buco nei dati
        p.add(SYM, int((T0 + timedelta(minutes=i)).timestamp() * 1000), 100.0 if i < 2 * 1440 else 200.0)
    before = trade("A", T0 + timedelta(minutes=10), 5)
    after = trade("B", T0 + timedelta(days=2, minutes=10), 5)
    tw = full_period_twins([before, after], p, date(2024, 7, 1), date(2024, 7, 5), date(2024, 7, 3),
                           D("0"), D("0"))
    # A pesca solo prima del 3/7 (prezzo 100), B solo dopo (200); nessun estremo in un minuto mancante
    assert tw["A"]["return_pct"] == 0.0 and tw["B"]["return_pct"] == 0.0


def test_twin_ends_never_cross_the_partition_border():
    p = prices(3 * 1440, lambda i: 100.0 + i)
    cut = T0 + timedelta(days=2)
    trades = [trade(f"T{i}", T0 + timedelta(minutes=10), 600) for i in range(200)]  # 10 ore
    tw = full_period_twins(trades, p, date(2024, 7, 1), date(2024, 7, 4), cut.date(), D("0"), D("0"))
    assert len(tw) == 200
    assert all(datetime.fromisoformat(r["exit_time"]) < cut for r in tw.values())
