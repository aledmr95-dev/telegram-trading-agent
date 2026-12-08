"""Backtest: lettura dell'archivio, percorso del minuto, giro completo su un archivio finto."""

import asyncio
import hashlib
import csv
import io
import json
import math
import random
import zipfile
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.backtest import run as bt
from agent.backtest.data import ARCHIVE, Archive, Minute, read_funding, read_klines, read_metrics
from agent.backtest.report import build_report, verdict, write_report
from agent.backtest.source import Clock, HistoricalSource
from agent.events import EventStore
from agent.data.source import BookTop, Candle, Trade

SYM = "BTC/USDT"


def _zip(path, rows, header=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    w = csv.writer(buf)
    if header:
        w.writerow(header)
    w.writerows(rows)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(path.with_suffix(".csv").name, buf.getvalue())


def kline_rows(start, n, seed, micro=False):
    rng = random.Random(seed)
    p, rows = 60000.0, []
    for i in range(n):
        t = int((start + timedelta(minutes=i)).timestamp() * 1000)
        o = p
        p *= math.exp(rng.gauss(0, 0.0008))
        v = rng.uniform(1, 5)
        k = 1000 if micro else 1
        rows.append([t * k, f"{o:.2f}", f"{max(o, p) * 1.0002:.2f}", f"{min(o, p) * 0.9998:.2f}", f"{p:.2f}",
                     f"{v:.4f}", (t + 59999) * k, "0", 10, f"{v * rng.uniform(0.3, 0.7):.4f}", "0", "0"])
    return rows


def test_klines_in_milliseconds_and_microseconds(tmp_path):
    t = datetime(2025, 1, 1, tzinfo=UTC)
    _zip(tmp_path / "a.zip", kline_rows(t, 2, 1))
    _zip(tmp_path / "b.zip", kline_rows(t, 2, 1, micro=True))
    a, b = list(read_klines(tmp_path / "a.zip")), list(read_klines(tmp_path / "b.zip"))
    assert a == b and a[0].t == int(t.timestamp() * 1000) and a[1].t - a[0].t == 60_000


def test_funding_and_metrics_files_with_headers(tmp_path):
    _zip(tmp_path / "f.zip", [[1719792000000, 8, "-0.00012"]], ["calc_time", "funding_interval_hours", "last_funding_rate"])
    _zip(tmp_path / "m.zip", [["2024-07-01 00:05:00", "BTCUSDT", "81234.5", "0", "0", "0", "0", "0"]],
         ["create_time", "symbol", "sum_open_interest", "a", "b", "c", "d", "e"])
    assert read_funding(tmp_path / "f.zip") == [(1719792000000, D("-0.00012"))]
    (t, oi), = read_metrics(tmp_path / "m.zip")
    assert oi == D("81234.5") and t == int(datetime(2024, 7, 1, 0, 5, tzinfo=UTC).timestamp() * 1000)


def test_archive_plans_monthly_files_then_daily_for_the_current_month(tmp_path):
    a = Archive(tmp_path, today=date(2024, 7, 15))
    groups = a.kline_files(SYM, date(2024, 5, 20), date(2024, 7, 15))
    assert [len(g) for g in groups] == [1, 1, 14]
    assert groups[0][0].url == f"{ARCHIVE}/spot/monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2024-05.zip"
    assert groups[2][0].url.endswith("/daily/klines/BTCUSDT/1m/BTCUSDT-1m-2024-07-01.zip")


def test_minute_path_is_the_worst_case_and_ends_with_the_candle():
    at_risk = {"v": False}
    src = HistoricalSource({SYM: lambda: iter(())}, {}, {}, {}, Clock(datetime(2024, 7, 1, tzinfo=UTC)),
                           stop_at_risk=lambda pair, low: at_risk["v"])
    t = int(datetime(2024, 7, 1, tzinfo=UTC).timestamp() * 1000)
    up = Minute(t, D(100), D(103), D(99), D(102), D(8), D(4))
    evs = src.minute_events(SYM, up, active=True)
    trades = [e.price for e in evs if isinstance(e, Trade)]
    assert trades == [D(100), D(103), D(99), D(102)]  # nessuno stop a rischio: prima il massimo
    down = Minute(t, D(100), D(101), D(97), D(98), D(8), D(4))
    at_risk["v"] = True  # uno stop al minimo o sopra: prima il minimo, anche su una candela rossa
    assert [e.price for e in src.minute_events(SYM, down, True) if isinstance(e, Trade)] == [D(100), D(97), D(101), D(98)]
    assert isinstance(evs[-1], Candle) and evs[-1].taker_buy_volume == D(4)
    book = evs[0]
    assert isinstance(book, BookTop) and book.bid < D(100) < book.ask
    idle = src.minute_events(SYM, up, active=False)
    assert len(idle) == 2 and idle[0].bid < D(102) < idle[0].ask


def test_verdict_follows_the_preregistered_criteria():
    stress = {"double_fees_spread": 1.0}
    base = {"trades": 80, "paired": 80, "twin_edge": 0.004, "p_value": 0.03}

    def sem(*edges):
        return [{"trades": 20, "paired": 20, "twin_edge": x} for x in edges]
    assert verdict(base, sem(0.01, 0.002, -0.001), stress)["code"] == "live"
    assert verdict({**base, "paired": 30}, sem(0.01, 0.002, -0.001), stress)["code"] == "sospesa"
    # 80 trade ma solo 30 con gemello: il minimo conta i trade appaiati
    assert "30 trade con gemello" in verdict({**base, "paired": 30}, sem(0.01), stress)["label"]
    assert verdict({**base, "twin_edge": -0.001}, sem(0.01), stress)["code"] == "scartata"
    assert verdict({**base, "p_value": 0.2}, sem(0.01), stress)["code"] == "sospesa"
    assert "pochi periodi" in verdict(base, sem(0.03, -0.002, -0.001), stress)["label"]
    unpaired = [{"trades": 20, "paired": 2, "twin_edge": -0.01}] * 2 + sem(0.01)
    assert verdict(base, unpaired, stress)["code"] == "live"  # semestri senza gemelli non si giudicano
    assert verdict(base, sem(0.01), {"double_fees_spread": -5})["notes"]


class Offline:
    """Client finto: l'archivio e gia su disco, tutto il resto risponde 404."""

    class R:
        status_code = 404
        content = b""
        text = ""

        def raise_for_status(self):
            raise RuntimeError("404")

        def json(self):
            return []

    async def get(self, url):
        return self.R()


@pytest.fixture
def archive(tmp_path, monkeypatch):
    """Archivio finto: maggio e giugno per mese, luglio per giorno (istanti in microsecondi)."""
    monkeypatch.setattr(bt, "WARM_DAYS", 40)
    root = tmp_path / "storico"
    a = Archive(root, today=date(2024, 7, 11))
    for m, n in ((date(2024, 5, 1), 31), (date(2024, 6, 1), 30)):
        start = datetime(m.year, m.month, 1, tzinfo=UTC)
        _zip(a.kline_month(SYM, m).path, kline_rows(start, n * 1440, seed=m.month))
        _zip(a.funding_month(SYM, m).path,
             [[int((start + timedelta(hours=8 * k)).timestamp() * 1000), 8, "-0.00015"] for k in range(n * 3)])
    for i in range(10):
        d = date(2024, 7, 1) + timedelta(days=i)
        start = datetime(d.year, d.month, d.day, tzinfo=UTC)
        _zip(a.kline_day(SYM, d).path, kline_rows(start, 1440, seed=100 + i, micro=True))
    for i in range(14):
        d = date(2024, 6, 28) + timedelta(days=i)
        start = datetime(d.year, d.month, d.day, tzinfo=UTC)
        _zip(a.metrics_day(SYM, d).path,
             [[(start + timedelta(minutes=5 * k)).strftime("%Y-%m-%d %H:%M:%S"), "BTCUSDT", f"{80000 + k}", 0, 0, 0, 0, 0]
              for k in range(288)])
    return root


def test_full_backtest_on_an_offline_archive(cfg, tmp_path, archive):
    cfg = replace(cfg, strategies={k: replace(v, symbols=(SYM,)) for k, v in cfg.strategies.items()})
    start, end, today = date(2024, 7, 1), date(2024, 7, 11), date(2024, 7, 11)
    out = tmp_path / "backtest"
    out.mkdir()
    groups, funding, oi, gaps = asyncio.run(bt.prepare_data([SYM], archive, start, end, today, client=Offline()))
    assert gaps["metrics_days"] == 0 and gaps["funding_rest"] == [SYM]
    assert len(funding[SYM]) == 61 * 3 and len(oi[SYM]) == 13 * 288
    engine, store, source, _counter = asyncio.run(bt.run_backtest(cfg, [SYM], groups, funding, oi, start, end, out, "t",
                                                                  retired=frozenset()))  # anche B e C, spente dal vivo
    assert source.minutes == 10 * 1440
    started = next(store.iter("engine_started"))
    assert started.ts.startswith("2024-07-01")  # il registro porta gli istanti storici
    assert {e.payload["strategy"] for e in store.iter("warmup")} == {"trend_basket", "funding_squeeze", "flow_divergence"}
    assert store.verify() == (True, None)
    report = build_report(store, cfg, engine.strategies, start, end, bt.SPLIT, {"gaps": gaps, "repeats": 0})
    path = write_report(report, out, "t", store)
    page = path.read_text(encoding="utf-8")
    assert "Criteri fissati prima del lancio" in page and "<script" not in page
    assert {s["name"] for s in report["strategies"]} == {"trend_basket", "funding_squeeze", "flow_divergence"}
    assert all(s["verdict"]["code"] == "sospesa" for s in report["strategies"])  # pochi trade: niente verdetti
    assert (out / "ultimo.html").exists() and (out / "segnali-t.csv").exists()
    json.loads((out / "report-t.json").read_text(encoding="utf-8"))


def test_launch_log_counts_repeats(tmp_path):
    entry = {"when": "1", "versions": {"a": "A-v1"}, "start": "2024-07-01"}
    assert bt._launch_log(tmp_path, entry) == (0, 0)
    assert bt._launch_log(tmp_path, {**entry, "when": "2"}) == (1, 0)
    assert bt._launch_log(tmp_path, {**entry, "versions": {"a": "A-v2"}}) == (0, 0)
    # Il periodo tenuto da parte: la seconda apertura, con qualsiasi versione, e dichiarata.
    assert bt._launch_log(tmp_path, {**entry, "holdout": True}) == (0, 0)
    assert bt._launch_log(tmp_path, {**entry, "versions": {"a": "A-v3"}, "holdout": True}) == (0, 1)


class EveryTwelve:
    """Compra a mercato alle 00 e alle 12 UTC, target +2,4%, stop -2%."""

    name, version, interval, symbols = "trend_basket", "prova", "1h", (SYM,)

    def __init__(self):
        self.p = type("P", (), {"entry_ttl_minutes": 60, "chase_bid": False})()

    def warmup(self, candles):
        pass

    def on_candle(self, c, has_position):
        close = c.open_time + timedelta(hours=1)
        if has_position(SYM) or close.hour % 12 or close < datetime(2024, 7, 1, tzinfo=UTC):
            return []
        from agent.models import Intent, OrderType
        return [Intent(self.name, SYM, c.close, c.close * D("0.98"), OrderType.MARKET,
                       target_price=c.close * D("1.024"))]


def test_orders_fill_through_the_historical_source(cfg, tmp_path):
    """Mercato a dente di sega (+3% dopo le 00 e le 12): ingressi, target e gemelli passano dalla sorgente storica."""
    from agent.engine import Engine
    from agent.events import EventStore

    t0 = datetime(2024, 6, 20, tzinfo=UTC)

    def price(i):
        k = i % 720
        return 10000 * (1 + (0.03 * k / 180 if k < 180 else 0.03 * (720 - k) / 540))

    def mins(a, b):
        for i in range(a, b):
            p0, p1 = price(i - 1), price(i)
            t = int((t0 + timedelta(minutes=i)).timestamp() * 1000)
            yield Minute(t, D(f"{p0:.2f}"), D(f"{max(p0, p1):.2f}"), D(f"{min(p0, p1):.2f}"), D(f"{p1:.2f}"), D(4), D(2))

    split = 11 * 1440
    clock = Clock(t0)
    strat = EveryTwelve()
    e = Engine(cfg, EventStore(tmp_path / "s.sqlite3", durable=False), [SYM], strategies=[strat], clock=clock)
    src = HistoricalSource({SYM: lambda: mins(split, split + 10 * 1440)}, {SYM: lambda: mins(1, split)}, {}, {}, clock,
                           is_active=lambda: bool(e.broker.open_orders()))
    asyncio.run(e.run(src))
    closed = [ev.payload for ev in e.store.iter("position_closed")]
    assert len(closed) >= 18 and all(t["exit_reason"] == "target" for t in closed)
    assert len(list(e.store.iter("twin_closed"))) == len(closed)
    assert 0 < src.active_minutes < src.minutes


def test_minute_path_is_decided_after_the_opening_fills():
    """Rilievo Codex: un ingresso eseguito all'apertura mette uno stop; se il bid al minimo lo tocca,
    il minimo viene prima del massimo nello stesso minuto."""
    import asyncio

    stops: list[D] = []

    def at_risk(pair, bid):
        return any(s >= bid for s in stops)
    t = int(datetime(2024, 7, 1, tzinfo=UTC).timestamp() * 1000)
    m = Minute(t, D(100), D(103), D("99.95"), D(102), D(8), D(4))  # rialzo; minimo appena sopra lo stop
    src = HistoricalSource({SYM: lambda: iter([m])}, {}, {}, {}, Clock(datetime(2024, 7, 1, tzinfo=UTC)),
                           spread={SYM: D("0.002")}, stop_at_risk=at_risk)
    prices = []

    async def go():
        async for ev in src.events():
            if isinstance(ev, Trade):
                prices.append(ev.price)
                if len(prices) == 1:
                    stops.append(D("99.9"))  # ingresso all'apertura, stop 99,9: il bid al minimo e 99,85
    asyncio.run(go())
    assert prices == [D(100), D("99.95"), D(103), D(102)]


class EveryTwelveHalf(EveryTwelve):
    """Come EveryTwelve, ma vende meta al target: restano posizioni aperte con vendite parziali."""

    def on_candle(self, c, has_position):
        out = super().on_candle(c, has_position)
        return [replace(i, target_fraction=D("0.5"), breakeven_after_target=True) for i in out]


def test_offline_holdout_run_repeats_the_normal_run_and_reconciles(cfg, tmp_path, archive, monkeypatch):
    """Integrazione (rilievi M1, M4): lo stesso archivio lanciato fino al taglio e oltre. I numeri di prima del
    taglio sono identici, il verdetto finale parte da quello salvato, e il patrimonio torna anche con
    posizioni aperte dopo una vendita parziale al target."""
    import agent.main
    from agent.backtest.coherence import check
    from agent.backtest.twins import full_period_twins

    monkeypatch.setattr(agent.main, "build_strategies", lambda cfg, *a, **k: [EveryTwelveHalf()])
    cfg = replace(cfg, strategies={k: replace(v, symbols=(SYM,)) for k, v in cfg.strategies.items()})
    start, cut, end, today = date(2024, 7, 1), date(2024, 7, 6), date(2024, 7, 11), date(2024, 7, 11)
    out = tmp_path / "backtest"
    out.mkdir()
    groups, funding, oi, gaps = asyncio.run(bt.prepare_data([SYM], archive, start, end, today, client=Offline()))
    reports = {}
    for name, stop_at in (("normale", cut), ("finale", end)):
        engine, store, source, _ = asyncio.run(bt.run_backtest(cfg, [SYM], groups, funding, oi, start, stop_at, out, name))
        pf = engine.portfolio
        closed = [ev.payload for ev in store.iter("position_closed")]
        r = check(store, start=start, end=stop_at, pairs=[SYM], stats=source.stats, funding_counts={}, oi_counts={},
                  initial_equity=cfg.initial_equity, final_equity=pf.equity(), open_pnl=bt.open_pnl(pf))
        assert not [p for p in r["problems"] if "patrimonio" in p], r["problems"]
        twins = {k: d["return_pct"] for k, d in full_period_twins(
            closed, source.prices, start, stop_at, cut, cfg.costs.maker_fee, cfg.costs.taker_fee).items()}
        reports[name] = build_report(store, cfg, engine.strategies, start, stop_at, date(2024, 7, 4),
                                     {"engine_final_equity": float(pf.equity()), "stamp": name}, twins=twins,
                                     holdout=cut if name == "finale" else None,
                                     base=reports.get("normale") if name == "finale" else None)
        if name == "finale":
            assert any(ev.payload["purpose"] == "target" for ev in store.iter("fill"))
    normal, final = reports["normale"], reports["finale"]
    (a,), (b,) = normal["strategies"], final["strategies"]
    assert a["overall"]["trades"] >= 3 and a["overall"] == b["overall"]
    assert b["verdict_before_holdout"] == a["verdict"] and final["base_mismatch"] == []
    assert final["final_equity"] == normal["final_equity"] and final["base_report"] == "normale"


def test_launch_is_logged_before_running_and_marked_when_done(tmp_path):
    entry = {"when": "1", "versions": {"a": "A-v1"}, "start": "2024-07-01", "holdout": True}
    bt._launch_log(tmp_path, entry)                      # interrotto: resta "iniziato"
    assert bt._launch_log(tmp_path, {**entry, "when": "2"}) == (1, 1)  # e conta come apertura
    bt._launch_done(tmp_path, "2", valid=True)
    runs = json.loads((tmp_path / "lanci.json").read_text(encoding="utf-8"))
    assert [r["status"] for r in runs] == ["iniziato", "concluso"] and runs[1]["valid"]


def test_final_verdict_needs_a_saved_valid_normal_report(tmp_path):
    def save(stamp, **kw):
        r = {"stamp": stamp, "holdout": None, "valid": True, "start": "2024-07-01", "end": bt.HOLDOUT.isoformat(),
             "strategies": [{"name": "a", "version": "A-v1"}], "basket": {"strategies": {"a": ["BTC/USDT"]}}}
        r.update(kw)
        text = json.dumps(r)
        (tmp_path / f"report-{stamp}.json").write_text(text, encoding="utf-8")
        log = tmp_path / "lanci.json"
        runs = json.loads(log.read_text(encoding="utf-8")) if log.exists() else []
        runs.append({"when": stamp, "status": "concluso", "holdout": False, "report": f"report-{stamp}.json",
                     "report_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()})
        log.write_text(json.dumps(runs), encoding="utf-8")
    args = (tmp_path, {"a": "A-v1"}, {"a": ["BTC/USDT"]}, "2024-07-01")
    assert bt.normal_report(*args) is None
    save("1", valid=False)
    save("2", strategies=[{"name": "a", "version": "A-v2"}])
    save("3", basket={"strategies": {"a": ["ETH/USDT"]}})
    assert bt.normal_report(*args) is None
    save("4", config_digest="abc")
    assert bt.normal_report(*args)["stamp"] == "4"
    # con l'impronta della configurazione: solo i report con la stessa
    assert bt.normal_report(*args, "zzz") is None
    save("5", config_digest="abc")  # un secondo lancio valido non sostituisce il primo
    r = bt.normal_report(*args, "abc")
    assert r["stamp"] == "4" and r["_file"] == "report-4.json" and len(r["_sha256"]) == 64
    # Codex 20-H1: un report ritoccato dopo il lancio non vale piu; vale il primo intatto (nell'ordine dei lanci)
    (tmp_path / "report-4.json").write_text(json.dumps({**r, "valid": True, "ritocco": 1}), encoding="utf-8")
    assert bt.normal_report(*args, "abc")["stamp"] == "5"
    save("0", config_digest="abc")  # nome che viene prima, ma lanciato dopo
    assert bt.normal_report(*args, "abc")["stamp"] == "5"


def test_config_digest_sees_strategy_order(cfg):
    v = {k: "x" for k in cfg.strategies}
    flipped = replace(cfg, strategies=dict(reversed(list(cfg.strategies.items()))))
    assert bt.config_digest(cfg, v) != bt.config_digest(flipped, v)


def test_config_digest_changes_with_fees_budget_or_risk(cfg):
    v = {"trend_basket": "A-v1"}
    d = bt.config_digest(cfg, v)
    assert d == bt.config_digest(cfg, v)
    assert d != bt.config_digest(replace(cfg, costs=replace(cfg.costs, maker_fee=D("0.002"))), v)
    assert d != bt.config_digest(replace(cfg, risk=replace(cfg.risk, risk_per_trade=D("0.01"))), v)
    other = dict(cfg.strategies)
    other["trend_basket"] = replace(other["trend_basket"], budget=D("0.5"))
    assert d != bt.config_digest(replace(cfg, strategies=other), v)
    assert d != bt.config_digest(cfg, {"trend_basket": "A-v2"})


def test_launch_log_is_locked_and_stamps_are_unique(tmp_path, monkeypatch):
    path = tmp_path / "lanci.json"
    with bt._locked(path):  # un altro lancio sta scrivendo
        with pytest.raises(RuntimeError):
            with bt._locked(path, wait=0.3):
                pass
    # Codex PR 24 N1: un file di blocco rimasto da un processo ucciso non ferma i lanci dopo
    (tmp_path / "lanci.json.lock").write_text("")
    entry = {"versions": {"a": "A-v1"}, "start": "2024-07-01", "holdout": False, "basket": {},
             "file": "backtest-{stamp}.sqlite3"}
    t = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return t
    monkeypatch.setattr(bt, "datetime", Fixed)
    first, _, _ = bt.open_launch(tmp_path, entry)
    second, _, _ = bt.open_launch(tmp_path, entry)  # stesso secondo, nessun file ancora scritto
    assert first != second and second == first + "-2"
    runs = json.loads(path.read_text(encoding="utf-8"))
    assert [r["file"] for r in runs] == [f"backtest-{first}.sqlite3", f"backtest-{second}.sqlite3"]
    assert not (tmp_path / "lanci.json.tmp").exists()  # scrittura atomica


def test_final_mode_refuses_an_end_that_opens_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "backtest").mkdir(parents=True)
    (tmp_path / "data" / "backtest" / "paniere-2024-07.json").write_text(json.dumps(
        {"strategies": {"trend_basket": ["BTC/USDT"] * 6, "funding_squeeze": ["BTC/USDT"] * 3,
                        "flow_divergence": ["BTC/USDT"] * 3}}))
    from pathlib import Path
    cfg_path = Path(__file__).resolve().parents[1] / "config" / "config.example.toml"
    assert bt.main([str(cfg_path), "--verdetto-finale", "--a", bt.HOLDOUT.isoformat(), "--non-aprire"]) == 1
    assert not (tmp_path / "data" / "backtest" / "lanci.json").exists()  # nessuna apertura consumata


def test_funding_request_excludes_the_end_instant():
    from agent.backtest.data import funding_rest

    end = datetime(2026, 9, 1, tzinfo=UTC)
    stop = int(end.timestamp() * 1000)
    seen = []

    class Client:
        class R:
            def __init__(self, rows):
                self.rows = rows

            def raise_for_status(self):
                pass

            def json(self):
                return self.rows

        async def get(self, url):
            seen.append(url)
            return self.R([{"fundingTime": stop - 8 * 3600_000, "fundingRate": "0.0001"},
                           {"fundingTime": stop, "fundingRate": "0.0002"}])

    rows = asyncio.run(funding_rest("BTC/USDT", end - timedelta(days=1), end, client=Client()))
    assert [t for t, _ in rows] == [stop - 8 * 3600_000]
    assert f"endTime={stop - 1}" in seen[0]


def test_p_value_calibration_on_strategies_without_edge():
    import random as rnd

    from agent.backtest.twins import MinutePrices, calibrate

    t0 = datetime(2024, 7, 1, tzinfo=UTC)
    p, x, r = MinutePrices(), 100.0, rnd.Random(1)
    for i in range(120 * 1440):
        x *= 1 + r.gauss(0, 0.0008)
        p.add(SYM, int((t0 + timedelta(minutes=i)).timestamp() * 1000), x)
    trades = []
    for k in range(80):
        o = t0 + timedelta(minutes=r.randrange(110 * 1440))
        trades.append({"trade_id": f"T{k}", "symbol": SYM, "opened_at": o.isoformat(),
                       "closed_at": (o + timedelta(hours=r.randrange(1, 48))).isoformat()})
    c = calibrate(p, trades, date(2024, 7, 1), date(2024, 10, 29), D("0.001"), D("0.001"), n=100, n_perm=500)
    assert c["tests"] == 100 and c["false_positive"] <= 0.2 and 0 < c["threshold"] <= 1
    assert verdict({"trades": 80, "paired": 80, "twin_edge": 0.01, "p_value": 0.08},
                   [], {"double_fees_spread": 1.0}, p_max=0.05)["code"] == "sospesa"  # soglia tarata piu bassa


def test_holdout_coverage_is_checked_on_its_own(cfg, tmp_path, archive):
    """Revisione Codex (PR 20, H3): copertura buona prima del taglio, dopo il taglio mancano quasi tutti i
    minuti. Sul periodo intero il buco sarebbe piccolo; controllato da solo rende il report non valido."""
    from agent.portfolio import Portfolio

    start, cut, end = date(2024, 7, 1), date(2024, 7, 10), date(2024, 7, 13)  # archivio fino all'11/7
    groups, funding, oi, _ = asyncio.run(bt.prepare_data([SYM], archive, start, date(2024, 7, 11),
                                                         date(2024, 7, 11), client=Offline()))
    store = EventStore(tmp_path / "h.sqlite3")
    ok = {"valid": True, "problems": [], "warnings": []}
    pf = Portfolio(cfg)
    out = bt.with_holdout_check(ok, store, groups, funding, oi, [SYM], [], cut, end, cfg, pf)
    assert not out["valid"] and any(p.startswith("periodo tenuto da parte") for p in out["problems"])
    good = bt.with_holdout_check(ok, store, groups, funding, oi, [SYM], [], date(2024, 7, 9), date(2024, 7, 11), cfg, pf)
    assert good["valid"], good["problems"]
