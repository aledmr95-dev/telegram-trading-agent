"""Candidati 1 (C1-v1) e 2 (A-v2): regole del documento su serie corte costruite a mano."""
import math
import statistics
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

from agent.data.source import Candle
from agent.strategies.daily import DailySeries
from agent.strategies.trend_basket_v2 import TrendBasketV2
from agent.strategies.trend_cash import TrendCash

BTC, ETH, SOL, BNB, XRP, LINK = (f"{b}/USDT" for b in ("BTC", "ETH", "SOL", "BNB", "XRP", "LINK"))
START = date(2025, 1, 1)


def candles(sym, closes, start=START):
    t0 = datetime(start.year, start.month, start.day, tzinfo=UTC)
    return [Candle(sym, "1d", t0 + timedelta(days=i), D(str(c)), D(str(c)), D(str(c)), D(str(c)), D(1), True)
            for i, c in enumerate(closes)]


def decision_day(closes, start=START):
    return start + timedelta(days=len(closes))  # il giorno dopo l'ultima candela, alle 00:05


def vol(closes, n=30):
    """sigma_n calcolata qui in modo indipendente (float), per confronto."""
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - n, len(closes))]
    return statistics.stdev(rets) * math.sqrt(365)


# --- regole comuni --------------------------------------------------------------------------

def test_ema_starts_from_sma_and_uses_2_over_n_plus_1():
    s = DailySeries(ema_periods=(3,))
    for c in candles(BTC, [1, 2, 3, 4]):
        s.add(c)
    assert s.ema(3, 1) == D(2)          # SMA delle prime 3
    assert s.ema(3) == D(3)             # 2 + 0,5 x (4 - 2)


def test_sma_includes_today_and_sigma_is_sample_std_of_log_returns():
    closes = [100, 110, 99, 105, 120, 90, 100]
    s = DailySeries()
    for c in candles(BTC, closes):
        s.add(c)
    assert s.sma(3) == (D(120) + D(90) + D(100)) / 3
    assert abs(float(s.sigma(6)) - vol(closes, 6)) < 1e-12
    assert s.sigma(7) is None  # servono 8 chiusure


def test_repeated_day_is_ignored():
    s = DailySeries()
    cs = candles(BTC, [100, 101])
    assert s.add(cs[0]) and s.add(cs[1]) and not s.add(cs[1]) and not s.add(cs[0])
    assert list(s.closes) == [D(100), D(101)]


# --- candidato 1 ------------------------------------------------------------------------------

def c1(closes_by_sym):
    st = TrendCash(tuple(closes_by_sym))
    st.warmup([c for sym, cl in closes_by_sym.items() for c in candles(sym, cl)])
    return st


def test_c1_full_weight_in_a_calm_uptrend():
    closes = [100 + i for i in range(250)]  # sopra tutte le medie, volatilita minima
    st = c1({BTC: closes})
    (t,) = st.targets(decision_day(closes), {})
    assert t.weight == D("0.35")  # 35% x 1 x 1


def test_c1_one_third_when_only_above_sma50():
    closes = [300] * 100 + [150] * 50 + [90] * 49 + [101]
    # SMA50 = 90,22 (sopra), SMA100 = 120,11 (sotto), SMA200 piu alta (sotto); sigma30 = 0,40 -> f = 1
    assert vol(closes) < 0.5
    st = c1({BTC: closes})
    (t,) = st.targets(decision_day(closes), {})
    assert t.weight == D("0.35") / 3


def test_c1_volatility_scales_down():
    closes = [100 + i for i in range(220)] + [320 * (1.1 if i % 2 else 0.95) for i in range(30)]
    st = c1({BTC: closes})
    s = st._s[BTC]
    above = sum(1 for n in (50, 100, 200) if s.close() > s.sma(n))
    (t,) = st.targets(decision_day(closes), {})
    expected = 0.35 * above / 3 * min(1, 0.5 / vol(closes))
    assert vol(closes) > 0.5 and abs(float(t.weight) - expected) < 1e-9


def test_c1_equal_to_the_average_is_not_above():
    closes = [100] * 250  # chiusura uguale a tutte le medie: nessuna superata
    (t,) = c1({BTC: closes}).targets(decision_day(closes), {})
    assert t.weight == 0


def test_c1_downtrend_goes_to_cash_and_short_history_weighs_zero():
    down = [400 - i for i in range(250)]
    (t,) = c1({BTC: down}).targets(decision_day(down), {})
    assert t.weight == 0
    short = [100 + i for i in range(30)]  # 30 chiusure: 29 rendimenti, sigma30 non calcolabile
    (t,) = c1({BTC: short}).targets(decision_day(short), {})
    assert t.weight == 0


def test_c1_missing_yesterday_keeps_the_coin_as_it_is():
    closes = [100 + i for i in range(250)]
    st = c1({BTC: closes})
    assert st.targets(decision_day(closes) + timedelta(days=1), {}) == []


# --- candidato 2 ------------------------------------------------------------------------------

def grow(rate, n=260, base=100.0):
    return [base * (1 + rate) ** i for i in range(n)]


def a2(series, listed=None):
    st = TrendBasketV2((BTC, ETH, SOL, BNB, XRP, LINK), listed=listed)
    st.warmup([c for sym, cl in series.items() for c in candles(sym, cl)])
    return st


def weights(targets):
    return {t.symbol: t.weight for t in targets}


def test_a2_max_four_by_7_day_return_then_alphabetical():
    # tutte in salita calma; il rendimento a 7 giorni cresce con il tasso di crescita giornaliero
    rates = {BTC: 0.001, ETH: 0.002, SOL: 0.005, BNB: 0.004, XRP: 0.003, LINK: 0.003}
    series = {s: grow(r) for s, r in rates.items()}
    st = a2(series)
    w = weights(st.targets(decision_day(series[BTC]), {}))
    chosen = {s for s, x in w.items() if x > 0}
    # SOL (0,5%), BNB (0,4%), poi LINK e XRP a pari merito (0,3%): entrano entrambi, restano fuori ETH e BTC
    assert chosen == {SOL, BNB, LINK, XRP}
    assert all(w[s] == D("0.175") for s in chosen)  # volatilita minima: 17,5% pieno


def test_a2_tie_break_is_alphabetical():
    rates = {BTC: 0.001, ETH: 0.003, SOL: 0.003, BNB: 0.003, XRP: 0.003, LINK: 0.003}
    series = {s: grow(r) for s, r in rates.items()}
    w = weights(a2(series).targets(decision_day(series[BTC]), {}))
    assert {s for s, x in w.items() if x > 0} == {BNB, ETH, LINK, SOL}  # XRP ultimo in ordine alfabetico


def test_a2_market_filter_blocks_new_entries_but_keeps_positions():
    series = {s: grow(0.003) for s in (ETH, SOL, BNB, XRP, LINK)}
    series[BTC] = grow(-0.002)  # BTC sotto la SMA200
    st = a2(series)
    w = weights(st.targets(decision_day(series[ETH]), {ETH: D("0.17")}))
    assert w[ETH] == D("0.175")  # tenuta, peso ricalcolato
    assert all(w[s] == 0 for s in (SOL, BNB, XRP, LINK))


def test_a2_exit_below_ema30_times_098():
    series = {s: grow(0.003) for s in (BTC, SOL, BNB, XRP, LINK)}
    series[ETH] = grow(0.003, 259) + [grow(0.003)[258] * 0.9]  # ultimo giorno -10%: sotto EMA30 x 0,98
    st = a2(series)
    s = st._s[ETH]
    assert s.close() < s.ema(30) * D("0.98")
    assert weights(st.targets(decision_day(series[BTC]), {ETH: D("0.17")}))[ETH] == 0


def test_a2_open_position_is_never_replaced():
    series = {s: grow(0.001) for s in (BTC, ETH, SOL, BNB)}
    series.update({XRP: grow(0.01), LINK: grow(0.01)})  # segnali migliori, ma i posti sono pieni
    held = {BTC: D("0.17"), ETH: D("0.17"), SOL: D("0.17"), BNB: D("0.17")}
    w = weights(a2(series).targets(decision_day(series[BTC]), held))
    assert w[XRP] == 0 and w[LINK] == 0 and all(w[s] > 0 for s in held)


def test_a2_weight_scaled_by_volatility():
    base = grow(0.003, 230)
    wild = base + [base[-1] * (1.08 if i % 2 else 0.97) for i in range(30)]
    series = {s: grow(0.003) for s in (BTC, ETH, SOL, BNB, XRP)}
    series[LINK] = wild
    st = a2(series)
    sig = vol(wild)
    assert sig > 0.6
    assert abs(float(st.weight(LINK)) - 0.175 * 0.6 / sig) < 1e-9


def test_a2_before_2024_needs_365_days_of_history():
    start = date(2022, 1, 1)
    series = {s: grow(0.003) for s in (BTC, ETH, SOL, BNB, XRP, LINK)}
    st = TrendBasketV2((BTC, ETH, SOL, BNB, XRP, LINK),
                       listed={SOL: date(2022, 1, 15), BNB: date(2021, 1, 1)})
    st.warmup([c for sym, cl in series.items() for c in candles(sym, cl, start)])
    day = decision_day(series[BTC], start)  # 18/9/2022
    assert not st.eligible(SOL, day) and st.eligible(BNB, day)  # SOL quotata da meno di 365 giorni
    assert not st.eligible(ETH, day)  # senza data nota: dal primo giorno visto (1/1/2022)
    assert st.eligible(SOL, date(2024, 1, 1))  # dal 2024 la regola non vale piu


# --- nel motore: dallo storico giornaliero all'ordine -------------------------------------------

def test_c1_in_the_engine_buys_its_weight_at_0005(cfg, tmp_path):
    import asyncio
    from dataclasses import replace

    from agent.config import CostConfig, StrategyConfig
    from agent.data.source import BookTop
    from agent.engine import Engine
    from agent.events import EventStore

    up, down = [100 + i for i in range(250)], [400 - i for i in range(250)]

    class Source:
        async def history(self, pair, interval, limit):
            return candles(pair, up if pair == BTC else down) if interval == "1d" else []

    c = replace(cfg, costs=CostConfig(D(0), D(0)),
                strategies={"trend_cassa": StrategyConfig("trend_cassa", D(1), 2, (BTC, ETH))})
    day = decision_day(up)
    t = datetime(day.year, day.month, day.day, 0, 5, tzinfo=UTC)
    e = Engine(c, EventStore(tmp_path / "ev.sqlite3"), [BTC, ETH], strategies=[TrendCash((BTC, ETH))],
               clock=lambda: t)

    async def go():
        await e.warmup(Source())
        for when in (t - timedelta(seconds=1), t):  # prezzi di entrambe prima delle 00:05
            await e.handle(BookTop(ETH, D(151), D(9), D(151), D(9), when))
            await e.handle(BookTop(BTC, D(350), D(9), D(350), D(9), when))
    asyncio.run(go())
    (o,) = e.broker.open_orders()
    # 35% di 10.000 a 350 = 10 BTC, limit al bid; ETH in discesa resta in cassa
    assert (o.symbol, o.side, o.quantity, o.price) == (BTC, "buy", D(10), D(350))


# --- rilievi Codex sulla PR 22 -----------------------------------------------------------------

def test_incomplete_day_is_not_a_close_and_does_not_mark_the_day_seen():
    s = DailySeries()
    full, partial = candles(BTC, [100, 101])
    partial_bad = Candle(BTC, "1d", partial.open_time, D(99), D(99), D(99), D(99), D(1), True, False)
    assert s.add(full) and not s.add(partial_bad)
    assert s.last_day == full.open_time.date()
    assert s.add(partial)  # la chiusura vera, arrivata dopo, entra


def test_missing_day_is_a_gap_for_windows_that_cross_it():
    cs = candles(BTC, [100, 101, 102, 103, 104])
    s = DailySeries()
    for c in cs[:2] + cs[3:]:  # manca il terzo giorno
        s.add(c)
    assert s.gap(3) and s.gap(4) and not s.gap(2) and not s.gap(1)  # n = chiusure guardate


def test_gap_just_before_the_last_200_closes_does_not_block_the_sma200():
    """Codex PR 22 M3: 200 chiusure continue dopo un buco bastano per la SMA200."""
    cs = candles(BTC, [100 + i for i in range(202)])
    s = DailySeries()
    for c in cs[:1] + cs[2:]:  # manca il secondo giorno, poi 200 chiusure di fila
        s.add(c)
    assert not s.gap(200) and s.gap(201)


def test_ema_restarts_after_a_missing_day_and_carries_no_error():
    """Codex PR 22 M3: dopo un buco l'EMA riparte; quando torna disponibile e uguale a quella di una serie
    che inizia dopo il buco (nessun errore portato dietro)."""
    closes = [100 + (i % 7) * 3 for i in range(80)]
    cs = candles(BTC, closes)
    gapped, fresh = DailySeries(ema_periods=(30,), ema_lookback=5), DailySeries(ema_periods=(30,), ema_lookback=5)
    for c in cs[:20] + cs[21:]:
        gapped.add(c)
    for c in cs[21:]:
        fresh.add(c)
    assert gapped.ema(30) == fresh.ema(30) and gapped.ema(30, 5) == fresh.ema(30, 5)
    short = DailySeries(ema_periods=(30,), ema_lookback=5)
    for c in cs[:20] + cs[21:40]:
        short.add(c)
    assert short.ema(30) is None  # meno di 30 chiusure dopo il buco: nessuna EMA


def test_c1_gap_in_the_window_keeps_the_coin_as_it_is():
    closes = [100 + i for i in range(250)]
    cs = candles(BTC, closes)
    st = TrendCash((BTC, ETH))
    st.warmup(cs[:200] + cs[201:])  # un giorno mancante 50 giorni fa
    assert [t.symbol for t in st.targets(decision_day(closes), {})] == []
    st.rebuild(BTC, cs)  # lo storico dell'exchange colma il buco
    assert [t.symbol for t in st.targets(decision_day(closes), {})] == [BTC]


def test_a2_no_new_entries_without_a_continuous_btc_close():
    up = grow(0.01)
    series = {s: up for s in (ETH, SOL, BNB, XRP, LINK)}
    st = a2(series)
    cs = candles(BTC, up)
    st.warmup(cs[:100] + cs[101:])  # BTC con un buco nelle sue 200 chiusure
    w = weights(st.targets(decision_day(up), {}))
    assert w and all(v == 0 for v in w.values())


def test_candidates_declare_the_registered_universe():
    import tomllib
    from pathlib import Path
    reg = tomllib.loads((Path(__file__).resolve().parents[1] / "registro_prove.toml").read_text(encoding="utf-8"))
    by_id = {p["id"]: p for p in reg["prova"]}
    assert TrendCash.universe == tuple(f"{b}/USDT" for b in by_id["C1-v1"]["monete"])
    assert TrendBasketV2.universe == tuple(f"{b}/USDT" for b in by_id["A-v2"]["monete"])


def test_engine_rebuilds_a_series_with_a_hole_from_exchange_history(cfg, tmp_path):
    """PC spento a mezzanotte: la candela di ieri manca; prima di decidere si rifa dallo storico."""
    import asyncio
    from dataclasses import replace

    from agent.config import CostConfig, StrategyConfig
    from agent.data.source import BookTop
    from agent.engine import Engine
    from agent.events import EventStore

    up = [100 + i for i in range(250)]

    class Source:
        async def history(self, pair, interval, limit):
            return candles(pair, up) if interval == "1d" else []

    c = replace(cfg, costs=CostConfig(D(0), D(0)),
                strategies={"trend_cassa": StrategyConfig("trend_cassa", D(1), 2, (BTC, ETH))})
    day = decision_day(up)
    t = datetime(day.year, day.month, day.day, 0, 5, tzinfo=UTC)
    st = TrendCash((BTC, ETH))
    st.warmup([x for sym in (BTC, ETH) for x in candles(sym, up)[:-1]])  # ieri manca
    e = Engine(c, EventStore(tmp_path / "ev.sqlite3"), [BTC, ETH], strategies=[st], clock=lambda: t)
    e._history = Source().history

    async def go():
        for when in (t - timedelta(seconds=1), t):
            await e.handle(BookTop(ETH, D(349), D(9), D(349), D(9), when))
            await e.handle(BookTop(BTC, D(349), D(9), D(349), D(9), when))
    asyncio.run(go())
    assert {x.payload["symbol"] for x in e.store.iter("daily_refresh")} == {BTC, ETH}
    assert {o.symbol for o in e.broker.open_orders()} == {BTC, ETH}


# --- secondo giro Codex sulla PR 22 -------------------------------------------------------------

def _c1_engine(cfg, tmp_path, clock):
    from dataclasses import replace

    from agent.config import CostConfig, StrategyConfig
    from agent.engine import Engine
    from agent.events import EventStore

    c = replace(cfg, costs=CostConfig(D(0), D(0)),
                strategies={"trend_cassa": StrategyConfig("trend_cassa", D(1), 2, (BTC, ETH))})
    return Engine(c, EventStore(tmp_path / "ev.sqlite3"), [BTC, ETH], strategies=[TrendCash((BTC, ETH))],
                  clock=clock)


def test_a_one_row_history_answer_is_merged_not_a_replacement(cfg, tmp_path):
    """N1: storico iniziale senza ieri; la ricostruzione risponde con la sola riga di ieri: si unisce alle
    249 chiusure gia note e C1 compra il suo peso (non vende tutto per una serie di una riga)."""
    import asyncio

    from agent.data.source import BookTop

    up = [100 + i for i in range(250)]
    full = {s: candles(s, up) for s in (BTC, ETH)}
    answers = {"n": 0}

    class Source:
        async def history(self, pair, interval, limit):
            if interval != "1d":
                return []
            answers["n"] += 1
            return full[pair][:-1] if answers["n"] <= 2 else full[pair][-1:]  # warmup, poi una riga

    day = decision_day(up)
    t = datetime(day.year, day.month, day.day, 0, 5, tzinfo=UTC)
    e = _c1_engine(cfg, tmp_path, lambda: t)

    async def go():
        await e.warmup(Source())
        e._history = Source().history
        for when in (t - timedelta(seconds=1), t):
            await e.handle(BookTop(ETH, D(349), D(9), D(349), D(9), when))
            await e.handle(BookTop(BTC, D(349), D(9), D(349), D(9), when))
    asyncio.run(go())
    refresh = {x.payload["symbol"]: x.payload for x in e.store.iter("daily_refresh")}
    assert refresh[BTC]["candles"] == 1 and refresh[BTC]["series"] == 250
    assert {o.symbol for o in e.broker.open_orders()} == {BTC, ETH}


def test_orders_after_a_slow_history_wait_for_a_fresh_book(cfg, tmp_path):
    """N2: lo storico ci mette 3 minuti; l'ordine non usa il book che ha fatto partire la decisione."""
    import asyncio

    from agent.data.source import BookTop

    up = [100 + i for i in range(250)]
    day = decision_day(up)
    t = datetime(day.year, day.month, day.day, 0, 5, tzinfo=UTC)
    now = [t]

    class Source:
        async def history(self, pair, interval, limit):
            now[0] = t + timedelta(minutes=3)  # la risposta arriva tre minuti dopo
            return candles(pair, up) if interval == "1d" else []

    e = _c1_engine(cfg, tmp_path, lambda: now[0])
    e.strategies[0].warmup([x for sym in (BTC, ETH) for x in candles(sym, up)[:-1]])  # ieri manca
    e._history = Source().history

    async def go():
        for when in (t - timedelta(seconds=1), t):
            await e.handle(BookTop(ETH, D(349), D(9), D(349), D(9), when))
            await e.handle(BookTop(BTC, D(349), D(9), D(349), D(9), when))
        assert e.broker.open_orders() == []  # book di 3 minuti prima: niente acquisto
        later = now[0]
        await e.handle(BookTop(ETH, D(349), D(9), D(349), D(9), later))
        await e.handle(BookTop(BTC, D(350), D(9), D(350), D(9), later))
    asyncio.run(go())
    assert {o.price for o in e.broker.open_orders() if o.symbol == BTC} == {D(350)}


def test_legacy_backtest_refuses_a_config_with_only_switched_off_strategies(cfg):
    """N3: solo B e C (spente): niente report "valido" senza strategie ne dati."""
    from dataclasses import replace

    from agent.backtest.run import legacy_refusal
    c = replace(cfg, strategies={k: v for k, v in cfg.strategies.items()
                                 if k in ("funding_squeeze", "flow_divergence")})
    assert "Nessuna strategia attiva" in legacy_refusal(c)


def test_startup_names_open_positions_no_strategy_follows(cfg, tmp_path):
    """H5: una posizione di C su SOL ripresa dal registro, ma SOL tolta da C in config: avvio bloccato."""
    from agent.engine import Engine
    from agent.events import EventStore
    from agent.main import orphan_holdings
    from agent.portfolio import Position

    e = Engine(cfg, EventStore(tmp_path / "ev.sqlite3"), [BTC], strategies=[])
    e.portfolio.positions[("flow_divergence", "SOL/USDT")] = object.__new__(Position)
    assert orphan_holdings(e) == ["flow_divergence su SOL/USDT"]
