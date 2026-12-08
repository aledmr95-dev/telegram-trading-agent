"""Candidato 5 (deviazione e riconquista del supporto): regole su serie fatte a mano, e il giro in ombra."""
import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

from agent.data.binance_live import parse_tickers
from agent.data.source import Candle
from agent.engine import Engine
from agent.events import EventStore
from agent.models import Exit, Intent
from agent.shadow import Shadow, choose_basket, simulate
from agent.strategies.support_reclaim import SupportReclaim

SOL = "SOL/USDT"
D0 = date(2026, 1, 1)


def day(i):
    return datetime(D0.year, D0.month, D0.day, tzinfo=UTC) + timedelta(days=i)


def cdl(i, close, low=None, high=None, sym=SOL, complete=True, vol="10"):
    c = D(str(close))
    return Candle(sym, "1d", day(i), c, D(str(high)) if high is not None else c,
                  D(str(low)) if low is not None else c, c, D(vol), True, complete)


def base(n=61, price=100):
    """n giorni piatti a `price`, poi il resto lo scrive il test."""
    return [cdl(i, price) for i in range(n)]


def setup_series():
    """Supporto 100 (61 giorni piatti); giorno 61 chiude a 95 con minimo 90 (deviazione); giorno 63 chiude a
    102 (riconquista); giorno 66 minimo 101,5 (entro il 2% sopra 100) e chiusura 104: ritest."""
    cs = base()
    cs += [cdl(61, 95, low=90), cdl(62, 97, low=94), cdl(63, 102, low=96), cdl(64, 106, low=103),
           cdl(65, 108, low=105), cdl(66, 104, low=101.5)]
    return cs


def run_strategy(candles, pos=None):
    st = SupportReclaim((SOL,))
    out = []
    for c in candles:
        out += [(c.open_time.date(), s) for s in st.on_candle(c, lambda _: pos)]
    return st, out


def test_deviation_reclaim_and_retest_give_an_entry_with_stop_and_3r_target():
    st, out = run_strategy(setup_series())
    (d, intent), = out
    assert d == day(66).date() and isinstance(intent, Intent)
    stop = D(90) * D("0.99")
    assert (intent.entry_price, intent.stop_price) == (D(104), stop)
    assert intent.target_price == D(104) + 3 * (D(104) - stop)


def test_support_is_the_lowest_close_from_60_to_11_days_ago():
    cs = base()
    cs[10] = cdl(10, 96)  # 51 giorni prima del giorno 61: dentro la finestra
    cs += [cdl(61, 97, low=95)]  # sotto 100 ma non sotto 96: nessuna deviazione
    st, _ = run_strategy(cs)
    assert st._c[SOL].setup is None
    cs2 = base()
    cs2[55] = cdl(55, 96)  # 6 giorni prima: fuori dalla finestra (da t-60 a t-11)
    cs2 += [cdl(61, 97, low=95)]
    st2, _ = run_strategy(cs2)
    assert st2._c[SOL].setup is not None and st2._c[SOL].setup.support == D(100)


def test_no_reclaim_within_10_days_cancels():
    cs = base() + [cdl(61 + k, 95, low=94) for k in range(11)] + [cdl(72, 102), cdl(73, 104, low=101)]
    _, out = run_strategy(cs)
    assert out == []


def test_close_back_below_support_before_retest_cancels():
    cs = base() + [cdl(61, 95, low=90), cdl(62, 102, low=96), cdl(63, 99, low=98), cdl(64, 104, low=101)]
    _, out = run_strategy(cs)
    assert out == []


def test_stop_more_than_15_percent_away_means_no_trade():
    cs = base() + [cdl(61, 95, low=80), cdl(62, 102, low=96), cdl(63, 104, low=101.5)]
    st, out = run_strategy(cs)
    assert out == [] and st.signals[0].skipped and "15%" in st.signals[0].skipped


def test_exit_after_30_days():
    class Pos:
        opened_at = day(67)
    _, out = run_strategy(base(97), pos=Pos())
    exits = [d for d, s in out if isinstance(s, Exit)]
    assert exits and exits[0] == day(96).date()  # chiusura del giorno 96 = 30 giorni dopo l'apertura del 67


def test_missing_or_incomplete_day_resets_the_history():
    cs = setup_series()
    cs[30] = cdl(30, 100, complete=False)
    _, out = run_strategy(cs)
    assert out == []  # dopo il buco servono di nuovo 61 chiusure consecutive


def test_simulated_trade_stop_target_and_time():
    st, _ = run_strategy(setup_series())
    sig = st.signals[0]
    target_day = [cdl(67, 104, high=105), cdl(68, 110, high=sig.target + 1)]
    t = simulate(sig, setup_series() + target_day, D(10000), D("0.0075"), D(0), D(0), 30)
    assert (t.entry, t.exit, t.why) == (D(104), sig.target, "obiettivo")
    assert t.pnl == t.quantity * (sig.target - D(104))
    assert t.quantity * (D(104) - sig.stop) == D(75)  # 0,75% di 10.000 a rischio allo stop
    gap = [cdl(67, 104), cdl(68, 80, high=85, low=79)]
    t = simulate(sig, setup_series() + gap, D(10000), D("0.0075"), D(0), D(0), 30)
    assert (t.exit, t.why) == (D(80), "stop")  # apre sotto lo stop: esce all'apertura
    flat = [cdl(67 + k, 105) for k in range(30)]
    t = simulate(sig, setup_series() + flat, D(10000), D("0.0075"), D(0), D(0), 30)
    assert (t.exit_day, t.why) == (day(96).date(), "30 giorni")


def test_basket_rule_excludes_pegged_and_short_history():
    pairs = {"AAA/USDT": "1000", "USDC/USDT": "999999", "BBB/USDT": "10", "NEW/USDT": "5000", "WBTC/USDT": "8000"}
    daily = {}
    for p, vol in pairs.items():
        n = 20 if p == "NEW/USDT" else 70
        if p == "USDC/USDT":
            daily[p] = [cdl(i, 1, sym=p, vol=vol) for i in range(n)]
        else:
            daily[p] = [cdl(i, 100 + (i % 9), low=95, high=112, sym=p, vol=vol) for i in range(n)]
    rows = choose_basket(day(70).date(), {}, daily, size=10)
    assert [r["pair"] for r in rows] == ["AAA/USDT", "BBB/USDT"]


def test_tickers_parsed_per_quote():
    rows = [{"symbol": "BTCUSDT", "quoteVolume": "123.4"}, {"symbol": "ETHBTC", "quoteVolume": "9"}]
    assert parse_tickers(rows) == {"BTC/USDT": D("123.4")}


def test_shadow_day_records_setup_and_close_once_and_survives_restart(cfg, tmp_path):
    series = setup_series()
    st, _ = run_strategy(series)
    sig = st.signals[0]
    later = series + [cdl(67, 104, high=105), cdl(68, 110, high=sig.target + 1)]
    data = {"n": series}
    sent = []

    async def history(pair, interval, limit):
        return [replace(c, symbol=pair) for c in data["n"]]

    async def tickers():
        return {SOL: D(1)}

    async def note(t):
        sent.append(t)

    c = replace(cfg, risk=replace(cfg.risk, risk_per_trade=D("0.0075")))
    e = Engine(c, EventStore(tmp_path / "ev.sqlite3"), [SOL], strategies=[], notify=note)
    sh = Shadow(e, history, tickers)
    # l'ombra parte il giorno del ritest (giorno 66): il setup conta, ingresso all'apertura del 67
    e.record("shadow_started", {"day": day(66).date().isoformat(), "version": "C5-v1"})
    e.record("shadow_basket", {"month": "2026-03-01", "pairs": [SOL]})
    r = asyncio.run(sh.run_day(day(67).date()))
    assert len(r["setups"]) == 1 and r["setups"][0]["stop"] == sig.stop and r["closed"] == []
    assert any("avrebbe comprato" in m or "ritest" in m for m in sent)
    data["n"] = later
    r = asyncio.run(sh.run_day(day(69).date()))
    assert r["setups"] == [] and len(r["closed"]) == 1 and r["closed"][0]["reason"] == "obiettivo"
    # 3R meno le fee di ingresso e uscita
    assert D("2.9") < r["closed"][0]["r"] < 3
    e.store.close()
    e2 = Engine(c, EventStore(tmp_path / "ev.sqlite3"), [SOL], strategies=[], notify=note)
    r = asyncio.run(Shadow(e2, history, tickers).run_day(day(70).date()))  # dopo un riavvio: niente doppioni
    assert r["setups"] == [] and r["closed"] == []
    assert e2.portfolio.positions == {} and e2.portfolio.cash == c.initial_equity  # nessun capitale toccato


def test_setups_before_the_shadow_started_or_outside_the_basket_do_not_count(cfg, tmp_path):
    series = setup_series()

    async def history(pair, interval, limit):
        return series

    async def tickers():
        return {SOL: D(1)}

    e = Engine(cfg, EventStore(tmp_path / "ev.sqlite3"), [SOL], strategies=[])
    e.record("shadow_started", {"day": day(80).date().isoformat(), "version": "C5-v1"})
    e.record("shadow_basket", {"month": "2026-03-01", "pairs": [SOL]})
    assert asyncio.run(Shadow(e, history, tickers).run_day(day(81).date()))["setups"] == []
    e2 = Engine(cfg, EventStore(tmp_path / "ev2.sqlite3"), [SOL], strategies=[])
    e2.record("shadow_started", {"day": day(60).date().isoformat(), "version": "C5-v1"})
    e2.record("shadow_basket", {"month": "2026-03-01", "pairs": ["ETH/USDT"]})
    assert asyncio.run(Shadow(e2, history, tickers).run_day(day(67).date()))["setups"] == []
