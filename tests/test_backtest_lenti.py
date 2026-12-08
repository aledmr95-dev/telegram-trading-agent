"""Backtest delle strategie lente: sorgente che salta i minuti inutili, metriche, benchmark, soglie."""
import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.backtest import slow
from agent.backtest.data import Archive, Minute
from agent.backtest.slow_source import SlowSource, daily_candles
from agent.backtest.source import Clock
from agent.data.source import BookTop, Candle, Trade
from agent.models import Target

from test_backtest import Offline, _zip, kline_rows

BTC, ETH = "BTC/USDT", "ETH/USDT"
T0 = datetime(2024, 6, 1, tzinfo=UTC)


def mins(start, n, price=100.0, step=0.0):
    out = []
    for i in range(n):
        p = D(str(round(price + step * i, 4)))
        out.append(Minute(int((start + timedelta(minutes=i)).timestamp() * 1000), p, p + 1, p - 1, p, D(2), D(1)))
    return out


async def collect(src):
    return [ev async for ev in src.events()]


# --- sorgente -------------------------------------------------------------------------------------

def test_daily_candle_at_midnight_and_quiet_minutes_skipped():
    data = mins(T0, 2 * 1440, step=0.01)
    src = SlowSource({BTC: lambda: iter(data)}, {}, Clock(T0))
    evs = asyncio.run(collect(src))
    (c1, c2) = [e for e in evs if isinstance(e, Candle)]
    assert (c1.open_time, c1.open, c1.close, c1.complete) == (T0, data[0].open, data[1439].close, True)
    assert c1.high == max(m.high for m in data[:1440]) and c1.low == min(m.low for m in data[:1440])
    books = [e for e in evs if isinstance(e, BookTop)]
    # al giorno: 24 book di fine ora + quello delle 00:04 + 4 del percorso completo delle 00:05
    assert len(books) == 2 * (24 + 1 + 4)
    assert sum(isinstance(e, Trade) for e in evs) == 2 * 4
    assert src.stats.minutes == 2880 and src.stats.detailed == 2
    first_full = [e.ts for e in books if e.ts.date() == T0.date()][:2]
    assert first_full[0] == T0 + timedelta(minutes=4, seconds=59)  # book delle 00:04 per decidere
    assert first_full[1] == T0 + timedelta(minutes=5)              # poi il minuto delle 00:05


def test_busy_pair_and_stop_at_risk_get_every_minute():
    data = mins(T0, 120)
    src = SlowSource({BTC: lambda: iter(data)}, {}, Clock(T0), busy=lambda p: True)
    asyncio.run(collect(src))
    assert src.stats.detailed == 120
    risky = SlowSource({BTC: lambda: iter(data)}, {}, Clock(T0),
                       stop_at_risk=lambda p, low: low <= D(99))  # il minimo di ogni minuto e 99
    asyncio.run(collect(risky))
    assert risky.stats.detailed == 120


def test_stop_check_uses_the_bid_at_the_low_like_the_broker():
    """Minimo 99 e spread di 2 punti percentuali: il bid al minimo e 98,01, sotto uno stop a 98,5."""
    data = mins(T0 + timedelta(hours=1), 10)
    seen = []
    src = SlowSource({BTC: lambda: iter(data)}, {}, Clock(T0), spread={BTC: D("0.02")},
                     stop_at_risk=lambda p, low: seen.append(low) or low <= D("98.5"))
    asyncio.run(collect(src))
    assert seen[0] == D(99) * D("0.99") and src.stats.detailed == 10


def test_risk_minutes_send_the_full_path():
    """Revisore PR 23 (B): un minuto di rischio va per intero, come nella corsa completa."""
    data = mins(T0 + timedelta(hours=1), 3)
    src = SlowSource({BTC: lambda: iter(data)}, {}, Clock(T0), risk=lambda lows, highs: (True, True))
    books = [e for e in asyncio.run(collect(src)) if isinstance(e, BookTop)]
    assert len(books) == 12 and src.stats.risk == 3
    mid = [(b.bid + b.ask) / 2 for b in books[:4]]
    assert mid == [data[0].open, data[0].high, data[0].low, data[0].close]  # apertura, massimo, minimo, chiusura


def test_a_busy_coin_sends_the_whole_minute_for_every_coin_and_syncs_skipped_prices_first():
    """Revisore PR 23 (B): con una moneta occupata, anche l'altra va per intero; e prima il motore riceve in
    silenzio la chiusura del minuto prima delle monete saltate (mai prezzi vecchi di ore)."""
    a, b = mins(T0 + timedelta(hours=1), 5), mins(T0 + timedelta(hours=1), 5, price=50)
    synced = []
    src = SlowSource({BTC: lambda: iter(a), ETH: lambda: iter(b)}, {}, Clock(T0),
                     busy=lambda p: p == BTC and clock_minute[0] >= 3, sync=synced.append)
    clock_minute = [0]
    orig = src._plan_minute

    def plan(batch, t_ms, in_day):
        clock_minute[0] = (t_ms - int((T0 + timedelta(hours=1)).timestamp() * 1000)) // 60_000
        return orig(batch, t_ms, in_day)
    src._plan_minute = plan
    evs = asyncio.run(collect(src))
    eth = [e for e in evs if isinstance(e, BookTop) and e.symbol == ETH]
    assert len(eth) == 2 * 4  # minuti 3 e 4, per intero anche se ETH non e occupata
    first_sync = {bk.symbol: bk.ts for bk in synced[0]}
    assert first_sync == {BTC: T0 + timedelta(hours=1, minutes=2, seconds=59),
                          ETH: T0 + timedelta(hours=1, minutes=2, seconds=59)}


def test_incomplete_day_arrives_incomplete_but_the_exchange_history_has_it():
    """Come dal vivo: la candela fatta dai minuti e incompleta (manca un minuto), ma lo storico giornaliero
    dell'exchange ha la candela di quel giorno, e il motore rifa la serie da li. Corsa 1 dell'8/12/2026: un
    solo minuto mancante nell'archivio fermava la moneta per 200 giorni."""
    data = mins(T0, 1440 - 1) + mins(T0 + timedelta(days=1), 10)  # manca l'ultimo minuto del primo giorno
    src = SlowSource({BTC: lambda: iter(data)}, {}, Clock(T0))
    seen = []

    async def go():
        async for ev in src.events():
            if isinstance(ev, Candle):
                seen.append((ev, await src.history(BTC, "1d", 1000)))
    asyncio.run(go())
    first, hist = seen[0]
    assert not first.complete  # l'evento resta come dal vivo: il motore se ne accorge e chiede lo storico
    assert [(c.open_time, c.close, c.complete) for c in hist] == [(T0, data[-11].close, True)]
    assert T0.date() in src.closes[BTC]  # il benchmark usa la stessa chiusura
    assert src.stats.incomplete == {BTC: 2}  # anche l'ultimo giorno, di soli 10 minuti


def test_events_of_one_minute_are_in_time_order_across_coins():
    a, b = mins(T0, 10), mins(T0, 10, price=50)
    src = SlowSource({BTC: lambda: iter(a), ETH: lambda: iter(b)}, {}, Clock(T0), busy=lambda p: True)
    ts = [e.ts for e in asyncio.run(collect(src)) if not isinstance(e, Candle)]
    assert ts == sorted(ts)


def test_warmup_daily_candles_only_complete_days():
    data = mins(T0, 1440 + 100)
    cs = daily_candles(BTC, data)
    assert len(cs) == 1 and cs[0].complete


def test_warmup_history_keeps_finished_days_with_missing_minutes():
    """Lo storico dell'exchange ha la candela di ogni giorno finito, anche se nell'archivio mancano minuti; un
    giorno senza nessun minuto resta un buco; l'ultimo giorno conta se finisce entro la fine del riscaldamento."""
    day = timedelta(days=1)
    data = mins(T0, 700) + mins(T0 + day, 1440) + mins(T0 + 3 * day, 1439)
    cs = daily_candles(BTC, data)
    assert [c.open_time for c in cs] == [T0, T0 + day] and all(c.complete for c in cs)
    until = int((T0 + 4 * day).timestamp() * 1000)
    cs = daily_candles(BTC, data, until)
    assert [c.open_time for c in cs] == [T0, T0 + day, T0 + 3 * day]


# --- metriche e benchmark (a mano) ---------------------------------------------------------------

def test_nav_metrics_by_hand():
    d = [date(2024, 1, 1) + timedelta(days=i) for i in range(4)]
    m = slow.nav_metrics(list(zip(d, [100.0, 110.0, 99.0, 120.0])))
    assert m["total_return"] == pytest.approx(0.2)
    assert m["max_dd"] == pytest.approx(1 - 99 / 110)


def test_benchmark_equal_weights_monthly_with_costs():
    d = [date(2024, 1, 31), date(2024, 2, 1), date(2024, 2, 2)]
    # chiusure per giorno di apertura della candela: quella del 30/1 si conosce alle 00:00 del 31/1
    c = [date(2024, 1, 30), date(2024, 1, 31), date(2024, 2, 1)]
    closes = {"A": {c[0]: 100.0, c[1]: 200.0, c[2]: 200.0}, "B": {c[0]: 100.0, c[1]: 100.0, c[2]: 50.0}}
    navs = slow.benchmark(closes, d, share=0.5, cost=0.0, initial=1000.0)
    # 31/1: valore 1000 (prima degli scambi), poi 250 su A e 250 su B. 1/2: A raddoppia -> 500 + 500 + 250 =
    # 1250, e si ribilancia (nuovo mese): 312,5 su ciascuna. 2/2: B dimezza -> 625 + 312,5 + 156,25 = 1093,75
    assert [round(v, 2) for _, v in navs] == [1000.0, 1250.0, 1093.75]
    with_cost = slow.benchmark(closes, d[:2], share=0.5, cost=0.001, initial=1000.0)
    # parte da 1000 come la strategia; il costo d'ingresso (2 x 0,25) si vede nel valore del giorno dopo
    assert [round(v, 2) for _, v in with_cost] == [1000.0, 1249.5]
    spread = slow.benchmark(closes, d[:2], share=0.5, cost=0.0, initial=1000.0, spread={"A": 0.02})
    assert spread[1][1] == pytest.approx(500 + 250 / 101 * 200 + 250)  # A comprata a 101 (mezzo spread)


def test_benchmark_never_uses_the_close_of_the_same_day():
    d = [date(2024, 3, 1), date(2024, 3, 2)]
    closes = {"A": {d[0]: 100.0, d[1]: 300.0}}  # chiusure del 1/3 e del 2/3: note solo il giorno dopo
    navs = slow.benchmark(closes, d, share=0.5, cost=0.0, initial=1000.0)
    assert navs[0][1] == 1000.0  # il 1/3 a mezzanotte non si conosce ancora nessuna chiusura
    assert navs[1][1] == 1000.0  # il 2/3 si compra alla chiusura del 1/3; quella del 2/3 non conta ancora


def test_theory_compares_exposure_below_and_above_sma200():
    days = [date(2023, 1, 1) + timedelta(days=i) for i in range(260)]
    btc = {d: (100.0 if i < 230 else 50.0) for i, d in enumerate(days)}  # crollo dopo 230 giorni
    exposure = {d + timedelta(days=1): (0.0 if btc[d] < 90 else 0.6) for d in days}
    th = slow.theory(exposure, btc)
    assert th["below"] == 0.0 and th["above"] == 0.6 and th["days_below"] == 30


def _windows(pairs):
    return [{"window": str(2020 + i), "strategy": s, "benchmark": b} for i, (s, b) in enumerate(pairs)]


WF_GOOD = _windows([(0.12, 0.0)] * 4 + [(0.0, 0.1)] * 3)


def _verdict(*a, **k):
    return slow.verdict(*a, **({"windows": WF_GOOD} | k))


def test_verdict_needs_every_threshold():
    good = {"total_return": 0.5, "cagr": 0.08, "sharpe": 1.0, "max_dd": 0.2}
    bench = {"total_return": 0.4, "cagr": 0.06, "sharpe": 0.8, "max_dd": 0.3}
    th = {"below": 0.05, "above": 0.5}
    assert _verdict(good, good, bench, {"BTC": good}, th, valid=True)["passed"]
    bad25 = dict(good, cagr=-0.031)
    assert not _verdict(good, bad25, bench, {"BTC": good}, th, valid=True)["passed"]
    assert not _verdict(good, good, bench, {"BTC": dict(good, total_return=-0.01)}, th, valid=True)["passed"]
    flat = dict(good, total_return=0.0)  # una versione senza una moneta che resta in cassa non e negativa
    assert _verdict(good, good, bench, {"BTC": flat}, th, valid=True)["passed"]
    assert not _verdict(good, good, dict(bench, max_dd=0.2), {}, th, valid=True)["passed"]  # uguale non basta
    v = _verdict(good, good, bench, {}, th, valid=False)
    assert not v["passed"] and "NON VALIDO" in v["label"]
    assert not _verdict(good, good, bench, {"BTC": good}, th, valid=True, windows=[])["passed"]
    v = _verdict(good, good, bench, {"BTC": good}, th, valid=True, full=False)
    assert not v["passed"] and "periodo parziale" in v["label"]


def test_walk_forward_cuts_the_same_navs_by_calendar_year():
    days = [date(2020, 1, 1) + timedelta(days=i) for i in range((date(2026, 9, 1) - date(2020, 1, 1)).days + 1)]
    navs = [(d, 100.0 * (1.1 ** (d.year - 2020)) * (1 + (d.month - 1) / 100)) for d in days]
    bench = [(d, 100.0) for d in days]
    w = slow.walk_forward(navs, bench)
    assert [x["window"] for x in w] == [str(y) for y in range(2020, 2027)]
    assert w[0]["from"] == date(2020, 1, 1) and w[0]["to"] == date(2021, 1, 1)  # NAV di capodanno = fine anno
    assert w[-1]["to"] == date(2026, 9, 1)
    assert abs(w[0]["strategy"] - (1.1 / 1 - 1)) < 1e-9 and w[0]["benchmark"] == 0.0
    total = 1.0
    for x in w:
        total *= 1 + x["strategy"]
    assert abs(total - navs[-1][1] / navs[0][1]) < 1e-9  # le finestre si compongono nella corsa intera


def test_walk_forward_threshold_needs_breadth_and_not_one_lucky_year():
    ok, _ = slow.walk_forward_check(WF_GOOD)
    assert ok
    three = _windows([(0.1, 0.0)] * 3 + [(0.0, 0.01)] * 4)  # solo 3 anni su 7
    assert not slow.walk_forward_check(three)[0]
    lucky = _windows([(3.0, 0.0)] + [(0.01, 0.0)] * 3 + [(-0.3, 0.0)] * 3)  # 4 su 7, ma tutto da un anno
    ok, detail = slow.walk_forward_check(lucky)
    assert not ok and "senza il 2020" in detail
    assert not slow.walk_forward_check(WF_GOOD[:6])[0]  # periodo non intero: nessun giudizio
    tie = _windows([(0.1, 0.1)] * 7)  # uguale al benchmark non conta come sopra
    assert not slow.walk_forward_check(tie)[0]


# --- giro completo su un archivio finto ----------------------------------------------------------

class Steady:
    """Strategia a pesi di prova: ogni giorno BTC al 30% ed ETH al 20%."""
    name, version, interval = "fissa", "test", "1d"

    def __init__(self, symbols, listed=None):
        self.symbols, self.days = symbols, set()

    def warmup(self, candles):
        pass

    def on_candle(self, c, has_position):
        return []

    def targets(self, day, current):
        w = {BTC: D("0.3"), ETH: D("0.2")}
        return [Target(self.name, s, w[s]) for s in self.symbols]


def test_full_slow_run_on_offline_archive(tmp_path, monkeypatch, cfg):
    monkeypatch.setattr(slow, "WARM_DAYS", 3)
    root = tmp_path / "storico"
    a = Archive(root, today=date(2024, 8, 1))
    _zip(a.kline_month(BTC, date(2024, 6, 1)).path, kline_rows(T0, 30 * 1440, seed=1))
    eth_start = T0 + timedelta(days=2)  # ETH quotata il 3 giugno: prima non e un buco
    _zip(a.kline_month(ETH, date(2024, 6, 1)).path, kline_rows(eth_start, 28 * 1440, seed=2))
    start, end = date(2024, 6, 1), date(2024, 6, 11)
    groups, listed, gaps = asyncio.run(slow.prepare(["BTC", "ETH"], "USDT", root, start - timedelta(days=3), end,
                                                    date(2024, 8, 1), client=Offline()))
    assert listed == {BTC: date(2024, 6, 1), ETH: date(2024, 6, 3)} and gaps == []
    entry = {"id": "T-v1", "nome": "prova", "classe": "test_backtest_lenti.Steady", "monete": ["BTC", "ETH"]}
    r = asyncio.run(slow.run_one(cfg, entry, ("BTC", "ETH"), 10, groups, listed, start, end, tmp_path / "r.sqlite3"))
    assert r["problems"] == []
    assert r["decisions"] == 10  # una al giorno
    assert len(r["navs"]) == 11 and r["navs"][0][1] == float(cfg.initial_equity)
    assert 0.45 < r["exposure"][date(2024, 6, 5)] < 0.55  # 30% + 20% dopo i primi acquisti
    assert r["detailed"] < r["minutes"] / 10  # la gran parte dei minuti non serve


class SmallTrend:
    """C1 con medie corte, per una corsa breve: stessa serie giornaliera, stesso stale e rebuild."""

    def __new__(cls, symbols, listed=None):
        from agent.strategies.trend_cash import TrendCash, TrendCashParams
        return TrendCash(symbols, TrendCashParams(smas=(2, 3), vol_days=2))


def _rising_archive(root, skip):
    a = Archive(root, today=date(2024, 8, 1))
    for sym, base in ((BTC, 100.0), (ETH, 50.0)):
        rows = []
        for i in range(30 * 1440):
            t = T0 + timedelta(minutes=i)
            if (sym, t) in skip:
                continue
            ms, p = int(t.timestamp() * 1000), f"{base + i * 0.001:.3f}"
            rows.append([ms, p, p, p, p, "3", ms + 59999, "0", 10, "1", "0", "0"])
        _zip(a.kline_month(sym, date(2024, 6, 1)).path, rows)


def _targets(path):
    from agent.events import EventStore
    store = EventStore(path)
    out = {(e.payload["day"], s): str(v["target"]) for e in store.iter("decision") for s, v in e.payload["symbols"].items()}
    store.close()
    return out


def test_a_missing_minute_in_the_archive_does_not_freeze_the_coin(tmp_path, monkeypatch, cfg):
    """Corsa 1 dell'8/12/2026: un minuto mancante (nel riscaldamento o nella corsa) fermava la moneta per tutta
    la finestra delle medie. Ora, come dal vivo, il motore rifa la serie dallo storico giornaliero e le
    decisioni sono quelle dell'archivio senza buchi."""
    monkeypatch.setattr(slow, "WARM_DAYS", 6)
    start, end = date(2024, 6, 7), date(2024, 6, 14)
    entry = {"id": "T-v1", "nome": "prova", "classe": "test_backtest_lenti.SmallTrend", "monete": ["BTC", "ETH"]}
    results = {}
    for name, skip in (("pieno", set()),
                       ("buchi", {(BTC, T0 + timedelta(days=3, hours=5)),             # nel riscaldamento
                                  (BTC, T0 + timedelta(days=8, hours=12, minutes=7))})):  # nella corsa
        root = tmp_path / name
        _rising_archive(root, skip)
        groups, listed, _ = asyncio.run(slow.prepare(["BTC", "ETH"], "USDT", root, start - timedelta(days=6), end,
                                                     date(2024, 8, 1), client=Offline()))
        path = tmp_path / f"{name}.sqlite3"
        r = asyncio.run(slow.run_one(cfg, entry, ("BTC", "ETH"), 10, groups, listed, start, end, path))
        assert r["problems"] == []
        results[name] = (r, _targets(path))
    full, gaps = results["pieno"], results["buchi"]
    assert gaps[0]["incomplete_days"] == {BTC: 1} and gaps[0]["daily_refreshes"] >= 1
    assert full[0]["daily_refreshes"] == 0
    assert gaps[1] == full[1]  # stessi pesi voluti ogni giorno, anche il giorno dopo il buco
    assert any(t != "0" for (d, s), t in gaps[1].items() if s == BTC and d == "2024-06-10")


def test_coherence_flags_buy_outside_the_decision_hour(cfg):
    from agent.backtest.slow_source import Stats
    from agent.portfolio import Portfolio
    pf = Portfolio(cfg)
    fills = [{"side": "buy", "at": "2024-06-01T03:00:00+00:00", "symbol": BTC}]
    probs = slow.coherence(cfg, pf, [], fills, Stats(), {}, [BTC], date(2024, 6, 1), date(2024, 6, 2))
    assert any("fuori dall'ora" in p for p in probs)
    dec = [{"day": "2024-06-01", "symbols": {"SOL/USDT": {"target": "0.2"}}}]
    probs = slow.coherence(cfg, pf, dec, [], Stats(), {}, [BTC], date(2024, 6, 1), date(2024, 6, 2))
    assert any("tetto per moneta" in p for p in probs)


# --- rilievi Codex sulla PR 23 -----------------------------------------------------------------

def test_holdout_stays_closed_in_every_entry_point(tmp_path, cfg):
    hold = slow.HOLDOUT
    for start, end in ((hold, hold + timedelta(days=1)), (hold - timedelta(days=5), hold + timedelta(days=1)),
                       (hold - timedelta(days=1), hold - timedelta(days=1))):
        with pytest.raises(slow.HoldoutError):
            slow.check_period(start, end)
        with pytest.raises(slow.HoldoutError):
            asyncio.run(slow.run_one(cfg, {"classe": "test_backtest_lenti.Steady"}, ("BTC",), 10, {}, {},
                                     start, end, tmp_path / "x.sqlite3"))
    with pytest.raises(slow.HoldoutError):
        asyncio.run(slow.prepare(["BTC"], "USDT", tmp_path, hold - timedelta(days=260), hold + timedelta(days=2),
                                 hold + timedelta(days=40), client=Offline()))
    a = Archive(tmp_path, today=hold + timedelta(days=60))
    with pytest.raises(slow.HoldoutError):  # un file di settembre fra quelli da leggere: non si apre
        slow.check_groups({BTC: [[a.kline_month(BTC, hold)]]})
    assert not (tmp_path / "x.sqlite3").exists()  # nessun registro creato prima del controllo
    assert slow.main(["--da", (hold + timedelta(days=1)).isoformat(), "--non-aprire"]) == 2


def test_empty_candidate_selection_is_an_error():
    assert slow.main(["--solo", "nessuno", "--non-aprire"]) == 2


def test_missing_required_coin_invalidates_the_run(cfg):
    from agent.backtest.slow_source import Stats
    from agent.portfolio import Portfolio
    probs = slow.coherence(cfg, Portfolio(cfg), [], [], Stats(), {BTC: date(2020, 1, 1)}, [BTC, ETH],
                           date(2024, 6, 1), date(2024, 6, 2))
    assert any(p.startswith("ETH/USDT: nessun dato") for p in probs)


def test_engine_errors_and_missing_decision_days_invalidate(cfg):
    from agent.backtest.slow_source import Stats
    from agent.portfolio import Portfolio
    at = {"2024-06-01": datetime(2024, 6, 1, 0, 5, tzinfo=UTC)}
    probs = slow.coherence(cfg, Portfolio(cfg), [{"day": "2024-06-01", "symbols": {}}], [], Stats(), {}, [],
                           date(2024, 6, 1), date(2024, 6, 3), at, [{"where": "engine.handle", "event": "BookTop"}])
    assert any("errore del motore" in p for p in probs)
    assert any("1 giorni senza decisione" in p for p in probs)


def test_buy_check_follows_the_recorded_decision_time(cfg):
    from agent.backtest.slow_source import Stats
    from agent.portfolio import Portfolio
    late = {"2024-06-01": datetime(2024, 6, 1, 0, 59, tzinfo=UTC)}  # decisione in ritardo
    ok = [{"side": "buy", "at": "2024-06-01T01:30:00+00:00", "symbol": BTC}]
    bad = [{"side": "buy", "at": "2024-06-01T01:09:00+00:00", "symbol": BTC}]
    dec = [{"day": "2024-06-01", "symbols": {}}]
    args = (Stats(), {}, [], date(2024, 6, 1), date(2024, 6, 2))
    assert not any("fuori" in p for p in slow.coherence(cfg, Portfolio(cfg), dec, ok, *args, late, []))
    normal = {"2024-06-01": datetime(2024, 6, 1, 0, 5, tzinfo=UTC)}
    assert any("fuori" in p for p in slow.coherence(cfg, Portfolio(cfg), dec, bad, *args, normal, []))


def _dip_archive(root):
    """BTC ed ETH piatti a 100 per giugno 2024; il 5 giugno alle 10:00 BTC scende a 80 per 10 minuti
    (minimo), ma chiude ogni minuto a 100: nessuno stop al 25%, ma -6% del patrimonio con BTC al 30%."""
    a = Archive(root, today=date(2024, 8, 1))
    for sym, dip in ((BTC, True), (ETH, False)):
        rows = []
        for i in range(30 * 1440):
            t = T0 + timedelta(minutes=i)
            low = 80.0 if dip and t.day == 5 and t.hour == 10 and t.minute < 10 else 99.99
            ms = int(t.timestamp() * 1000)
            rows.append([ms, "100", "100.01", f"{low}", "100", "3", ms + 59999, "0", 10, "1", "0", "0"])
        _zip(a.kline_month(sym, date(2024, 6, 1)).path, rows)
    return a


def test_skipping_minutes_keeps_locks_peaks_and_decisions_of_a_full_replay(tmp_path, monkeypatch, cfg):
    monkeypatch.setattr(slow, "WARM_DAYS", 3)
    root = tmp_path / "storico"
    _dip_archive(root)
    start, end = date(2024, 6, 1), date(2024, 6, 9)
    groups, listed, _ = asyncio.run(slow.prepare(["BTC", "ETH"], "USDT", root, start - timedelta(days=3), end,
                                                 date(2024, 8, 1), client=Offline()))
    entry = {"id": "T-v1", "nome": "prova", "classe": "test_backtest_lenti.Steady", "monete": ["BTC", "ETH"]}
    fast = asyncio.run(slow.run_one(cfg, entry, ("BTC", "ETH"), 10, groups, listed, start, end, tmp_path / "f.sqlite3"))
    full = asyncio.run(slow.run_one(cfg, entry, ("BTC", "ETH"), 10, groups, listed, start, end, tmp_path / "c.sqlite3",
                                    full=True))
    assert full["locks"] >= 1  # il calo di 10 minuti fa scattare il limite giornaliero
    for k in ("locks", "pauses", "decisions", "fills", "trades", "problems"):
        assert fast[k] == full[k], k
    assert fast["peak"] == pytest.approx(full["peak"]) and fast["final"] == pytest.approx(full["final"])
    assert [v for _, v in fast["navs"]] == pytest.approx([v for _, v in full["navs"]])
    assert fast["detailed"] < full["detailed"] / 10
    assert fast["timeline"] == full["timeline"]  # stessi limiti, pause, decisioni e fill, agli stessi istanti


def test_listing_before_the_warm_up_is_not_a_late_listing(tmp_path, monkeypatch):
    """Una moneta con file gia un anno prima dello storico iniziale e quotata da oltre un anno."""
    monkeypatch.setattr(slow, "WARM_DAYS", 3)
    root = tmp_path / "storico"
    a = Archive(root, today=date(2024, 8, 1))
    for m in (date(2023, 4, 1), date(2023, 5, 1), date(2024, 6, 1)):
        _zip(a.kline_month(BTC, m).path, kline_rows(datetime(m.year, m.month, 1, tzinfo=UTC), 60, seed=3))
    warm = date(2024, 4, 15)
    _, listed, _ = asyncio.run(slow.prepare(["BTC"], "USDT", root, warm, date(2024, 6, 20), date(2024, 8, 1),
                                            client=Offline()))
    assert listed[BTC] <= warm - timedelta(days=slow.LISTING_DAYS)


def test_yearly_benchmark_does_not_look_ahead():
    """Codex PR 26-01: cambiare solo l'investito degli anni dopo non cambia il benchmark degli anni prima."""
    days = [date(2020, 1, 1) + timedelta(days=i) for i in range(800)]
    btc = {d - timedelta(days=1): 100.0 * (1.1 if d >= date(2020, 1, 10) else 1.0) for d in days}
    early = {d: 0.2 for d in days}
    late = {d: (0.2 if d < date(2021, 6, 1) else 0.9) for d in days}
    a = slow.benchmark({"BTC": btc}, days, slow.lagged_shares(early), 0.001, 10000.0)
    b = slow.benchmark({"BTC": btc}, days, slow.lagged_shares(late), 0.001, 10000.0)
    cut = date(2021, 6, 1)
    assert [v for d, v in a if d <= cut] == [v for d, v in b if d <= cut]
    navs = [(d, 10000.0) for d in days]
    assert slow.walk_forward(navs, a)[0] == slow.walk_forward(navs, b)[0]  # il 2020 resta uguale
    # con la media di tutto il periodo, invece, il 2020 cambierebbe
    full_a = slow.benchmark({"BTC": btc}, days, sum(early.values()) / len(early), 0.001, 10000.0)
    full_b = slow.benchmark({"BTC": btc}, days, sum(late.values()) / len(late), 0.001, 10000.0)
    assert slow.walk_forward(navs, full_a)[0] != slow.walk_forward(navs, full_b)[0]


def test_lagged_share_uses_the_previous_month():
    exp = {date(2020, 1, 1): 0.3, date(2020, 1, 2): 0.5, date(2020, 2, 1): 0.9}
    assert slow.lagged_shares(exp) == {(2020, 1): 0.3, (2020, 2): 0.4}


def test_report_refuses_results_whose_fingerprint_is_not_the_launch_one(tmp_path):
    """Codex PR 26-03: un risultato vecchio non si pubblica con l'impronta della revisione nuova."""
    meta = {"fingerprints": {"C1-v1@r3": "nuova"}}  # chiavi con la revisione, come nel registro dei lanci
    with pytest.raises(ValueError):
        slow.write_report([{"id": "C1-v1@r3", "trial_id": "C1-v1", "fingerprint": "vecchia"}], meta, tmp_path, "x")
    with pytest.raises(ValueError):  # un risultato della revisione prima, anche con l'impronta giusta
        slow.write_report([{"id": "C1-v1@r2", "trial_id": "C1-v1", "fingerprint": "nuova"}], meta, tmp_path, "x")
    with pytest.raises(ValueError):  # e nemmeno un risultato in piu o in meno
        slow.write_report([], meta, tmp_path, "x")


def test_run_database_starts_with_the_trial_identity(cfg, tmp_path):
    from agent.events import EventStore
    entry = {"id": "C1-v1", "classe": "agent.strategies.trend_cash.TrendCash", "monete": ["BTC", "ETH"]}
    path = tmp_path / "r.sqlite3"
    r = asyncio.run(slow.run_one(cfg, entry, ("BTC", "ETH"), 10, {}, {}, date(2023, 1, 1), date(2023, 1, 3), path,
                                 identity={"trial": "C1-v1@r2", "fingerprint": "abc"}))
    assert r["problems"]  # senza dati la corsa non e valida, ma il primo evento e gia scritto
    store = EventStore(path)
    events = list(store.iter())
    i = next(k for k, ev in enumerate(events) if ev.type == "run_identity")
    assert events[i].payload["trial"] == "C1-v1@r2"
    assert {ev.type for ev in events[:i]} <= {"capital", "start"}  # prima solo la creazione del motore


def test_a_low_after_a_new_high_in_the_same_minute_is_checked_against_the_new_peak(cfg):
    """Codex PR 23 H3: da 10.000 a 11.000 e poi 9.800 nello stesso minuto: oltre il 10% dal massimo nuovo."""
    from types import SimpleNamespace as NS
    pos = NS(quantity=D(100), symbol=BTC, strategy="s", cost=D(10000))
    pf = NS(positions={("s", BTC): pos}, cash=D(0), marks={BTC: D(100)}, peak_equity=D(10000),
            day_start_equity=D(10000), week_start_equity=D(10000), strategy_peaks={"s": D(10000)},
            realized={}, budget=lambda n: D(10000))
    r = replace(cfg.risk, daily_loss=D("0.05"), weekly_loss=D("0.08"), strategy_drawdown=D("0.10"))
    low_hit, high_hit = slow.risk_hits(pf, r, D("0.25"), ["s"], {BTC: D(98)}, {BTC: D(110)})
    assert high_hit and low_hit
    assert slow.risk_hits(pf, r, D("0.25"), ["s"], {BTC: D(98)}, {BTC: D(101)}) == (False, True)


def test_missing_0004_and_0005_minutes_do_not_delay_the_decision_by_an_hour(tmp_path, monkeypatch, cfg):
    """Codex PR 23 N2: senza i minuti delle 00:04 e 00:05 del 6 giugno, la corsa veloce decide alle 00:06
    come quella completa (non alle 00:59)."""
    monkeypatch.setattr(slow, "WARM_DAYS", 3)
    root = tmp_path / "storico"
    a = Archive(root, today=date(2024, 8, 1))
    for sym in (BTC, ETH):
        rows = []
        for i in range(30 * 1440):
            t = T0 + timedelta(minutes=i)
            if t.day == 6 and t.hour == 0 and t.minute in (4, 5):
                continue
            ms = int(t.timestamp() * 1000)
            rows.append([ms, "100", "100.01", "99.99", "100", "3", ms + 59999, "0", 10, "1", "0", "0"])
        _zip(a.kline_month(sym, date(2024, 6, 1)).path, rows)
    start, end = date(2024, 6, 1), date(2024, 6, 9)
    groups, listed, _ = asyncio.run(slow.prepare(["BTC", "ETH"], "USDT", root, start - timedelta(days=3), end,
                                                 date(2024, 8, 1), client=Offline()))
    entry = {"id": "T-v1", "nome": "prova", "classe": "test_backtest_lenti.Steady", "monete": ["BTC", "ETH"]}
    fast = asyncio.run(slow.run_one(cfg, entry, ("BTC", "ETH"), 10, groups, listed, start, end, tmp_path / "f.sqlite3"))
    full = asyncio.run(slow.run_one(cfg, entry, ("BTC", "ETH"), 10, groups, listed, start, end, tmp_path / "c.sqlite3",
                                    full=True))
    dec = [ts for typ, ts in fast["timeline"] if typ == "decision" and ts.startswith("2024-06-06")]
    assert dec and dec[0].startswith("2024-06-06T00:06")
    assert [x for x in fast["timeline"] if x[0] == "decision"] == [x for x in full["timeline"] if x[0] == "decision"]
