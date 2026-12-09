"""Backtest di sviluppo del candidato 5: candele giornaliere, paniere del mese, regole dell'ombra, Risk Manager."""
import asyncio
import random
import tomllib
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from agent import registry
from agent.backtest import c5, slow
from agent.data.source import Candle
from agent.strategies.support_basket import choose_basket

ROOT = Path(__file__).resolve().parents[1]
REG = tomllib.loads((ROOT / "registro_prove.toml").read_text(encoding="utf-8"))
X, Y = "XXX/USDT", "YYY/USDT"


def candle(pair, day, o, h, low, c, v=1000):
    return Candle(pair, "1d", datetime(day.year, day.month, day.day, tzinfo=UTC), D(str(o)), D(str(h)), D(str(low)),
                  D(str(c)), D(str(v)), True)


def flat(pair, first, n, price=100.0):
    """n giorni che oscillano fra 97 e 103 (non agganciata), chiusura sempre a `price`."""
    return [candle(pair, first + timedelta(days=i), price, price * 1.03, price * 0.97, price) for i in range(n)]


@dataclass
class Sig:
    day: date
    stop: D
    skipped: str | None = None


# --- simulazione a mano ---------------------------------------------------------------------------

def _one_trade(cfg, after, sig_stop=D(90)):
    """Ritest il 10/1, ingresso all'apertura dell'11/1 a 100, poi i giorni `after`."""
    first = date(2024, 1, 1)
    cs = flat(X, first, 10) + [candle(X, date(2024, 1, 11), 100, 101, 99, 100)] + after
    daily = {X: cs}
    signals = {X: {date(2024, 1, 10): Sig(date(2024, 1, 10), sig_stop)}}
    end = cs[-1].open_time.date() + timedelta(days=1)
    return c5.simulate(daily, signals, {date(2024, 1, 1): [X]}, first, end, 10, cfg)


def test_target_after_entry_pays_about_3r_minus_costs(cfg):
    sim = _one_trade(cfg, [candle(X, date(2024, 1, 12), 100, 131, 99, 130)])
    (t,) = sim.trades
    assert (t["entry_day"], t["exit_day"], t["reason"]) == ("2024-01-11", "2024-01-12", "obiettivo")
    assert 2.8 < t["r"] < 3.0  # obiettivo a 3R, meno fee e mezzo spread
    risk = D(str(t["pnl"])) / D(str(t["r"]))
    assert abs(risk - D("75")) < D("0.01")  # 0,75% di 10.000 allo stop, fee comprese
    assert sim.problems == []


def test_stop_comes_before_target_in_the_same_day_and_open_gaps_fill_at_the_open(cfg):
    both = _one_trade(cfg, [candle(X, date(2024, 1, 12), 100, 140, 85, 120)])
    assert both.trades[0]["reason"] == "stop" and -1.1 < both.trades[0]["r"] < -0.99
    gap = _one_trade(cfg, [candle(X, date(2024, 1, 12), 80, 82, 79, 80)])
    assert gap.trades[0]["reason"] == "stop (apertura sotto)" and gap.trades[0]["r"] < -1.9


def test_thirty_days_then_out_at_the_close_and_a_missing_day_is_conservative(cfg):
    days = [candle(X, date(2024, 1, 12) + timedelta(days=i), 100, 102, 98, 101) for i in range(40)]
    sim = _one_trade(cfg, days)
    assert sim.trades[0]["reason"] == "30 giorni" and sim.trades[0]["exit_day"] == "2024-02-09"
    hole = _one_trade(cfg, [candle(X, date(2024, 1, 12), 100, 102, 98, 101),
                            candle(X, date(2024, 1, 14), 100, 102, 98, 101)])
    assert hole.trades[0]["reason"].startswith("giorno mancante") and hole.trades[0]["r"] < -0.99


def test_entry_is_rechecked_at_the_open_and_only_basket_coins_trade(cfg):
    far = _one_trade(cfg, [candle(X, date(2024, 1, 12), 100, 101, 99, 100)], sig_stop=D(80))
    assert far.trades == [] and far.skipped == {"stop oltre il 15% dall'apertura": 1}
    first = date(2024, 1, 1)
    cs = flat(X, first, 15)
    out = c5.simulate({X: cs}, {X: {date(2024, 1, 10): Sig(date(2024, 1, 10), D(90))}}, {date(2024, 1, 1): [Y]},
                      first, date(2024, 1, 15), 10, cfg)
    assert out.trades == []


def test_strategy_drawdown_pauses_new_entries_until_monday(cfg):
    """Con la pausa della strategia al 3% (qui, per la prova): dopo uno stop sotto l'apertura (-5%) il ritest di
    martedi non entra; il lunedi dopo la ripresa automatica azzera i massimi e il ritest successivo entra."""
    from dataclasses import replace
    c = replace(cfg, risk=replace(cfg.risk, strategy_drawdown=D("0.03")))
    first = date(2024, 1, 1)  # lunedi
    cs = flat(X, first, 4)
    cs += [candle(X, date(2024, 1, 5), 100, 101, 99, 100), candle(X, date(2024, 1, 6), 30, 31, 29, 30)]
    cs += flat(X, date(2024, 1, 7), 20, price=30)
    sig = {date(2024, 1, 4): Sig(date(2024, 1, 4), D(90)), date(2024, 1, 9): Sig(date(2024, 1, 9), D(28)),
           date(2024, 1, 16): Sig(date(2024, 1, 16), D(28))}
    sim = c5.simulate({X: cs}, {X: sig}, {date(2024, 1, 1): [X]}, first, date(2024, 1, 20), 10, c)
    assert sim.trades[0]["reason"] == "stop (apertura sotto)"
    assert sim.skipped == {"in pausa per drawdown (ripresa il lunedi)": 1} and sim.pauses == 1
    assert [t["entry_day"] for t in sim.trades] == ["2024-01-05", "2024-01-17"]


# --- paniere, benchmark, dati ---------------------------------------------------------------------

def test_monthly_ranking_is_choose_basket_on_the_whole_history():
    first = date(2023, 10, 1)
    daily = {f"C{i}/USDT": flat(f"C{i}/USDT", first, 150, price=10 + i) for i in range(14)}
    rank = c5.monthly_ranking(daily, date(2024, 1, 1), date(2024, 3, 1))
    for m, r in rank.items():
        assert r[:10] == [x["pair"] for x in choose_basket(m, {}, daily)][:10]
    without = c5.baskets_without(rank, frozenset({"C13/USDT"}))
    assert "C13/USDT" not in without[date(2024, 2, 1)] and len(without[date(2024, 2, 1)]) == 10


def test_basket_benchmark_by_hand():
    d = [date(2024, 1, 1) + timedelta(days=i) for i in range(3)]
    daily = {X: [candle(X, date(2023, 12, 31), 100, 100, 100, 100), candle(X, d[0], 100, 200, 100, 200),
                 candle(X, d[1], 200, 200, 200, 200)]}
    navs = c5.basket_benchmark(daily, {date(2024, 1, 1): [X]}, d, 0.5, 0.0, 1000.0)
    # 500 in X a 100 (con 1 bp di mezzo spread), poi X a 200
    assert navs[0][1] == pytest.approx(1000.0)
    assert navs[1][1] == pytest.approx(500 + 500 / 1.0001 * 2, rel=1e-6)


def test_held_out_months_are_never_planned_or_read(tmp_path):
    with pytest.raises(slow.HoldoutError):
        c5.plan_files(tmp_path, {"XXXUSDT": [date(2026, 9, 1)]}, date(2026, 10, 1))
    files = c5.plan_files(tmp_path, {"XXXUSDT": [date(2019, 6, 1), date(2020, 1, 1), date(2026, 8, 1),
                                                 date(2026, 9, 1)]}, slow.HOLDOUT)
    assert [f.url.rsplit("-", 2)[-2:] for f in files] == [["2020", "01.zip"], ["2026", "08.zip"]]


def test_list_months_reads_the_archive_listing():
    xml = ('<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><IsTruncated>false</IsTruncated>'
           '<Contents><Key>data/spot/monthly/klines/XXXUSDT/1d/XXXUSDT-1d-2021-03.zip</Key></Contents>'
           '<Contents><Key>data/spot/monthly/klines/XXXUSDT/1d/XXXUSDT-1d-2021-03.zip.CHECKSUM</Key></Contents>'
           '<Contents><Key>data/spot/monthly/klines/XXXUSDT/1d/XXXUSDT-1d-2021-04.zip</Key></Contents>'
           '</ListBucketResult>')

    class R:
        text = xml

        def raise_for_status(self):
            pass

    class Client:
        urls = []

        async def get(self, url):
            self.urls.append(url)
            return R()
    cl = Client()
    assert asyncio.run(c5.list_months(cl, "XXXUSDT")) == [date(2021, 3, 1), date(2021, 4, 1)]
    assert cl.urls[0].endswith("prefix=data/spot/monthly/klines/XXXUSDT/1d/")


# --- giudizio e registro ------------------------------------------------------------------------

def test_fewer_than_30_trades_is_not_judgeable():
    m = {"total_return": 0.5, "cagr": 0.1, "sharpe": 2.0, "max_dd": 0.05}
    b = {"total_return": 0.1, "cagr": 0.02, "sharpe": 0.5, "max_dd": 0.3}
    trades = [{"pnl": 1.0, "r": 1.0}] * 29
    v = c5.verdict(m, m, b, {}, trades, [], 30, valid=True, full=True)
    assert v["label"].startswith("non giudicabile") and not v["passed"]


def test_registry_writes_the_backtest_rules_before_any_run_outside_the_fingerprint():
    rules = REG["backtest_c5"]
    assert rules["trade_minimi"] == 30 and "comprese quelle tolte" in rules["monete"]
    c5_trial = next(p for p in REG["prova"] if p["id"] == "C5-v1")
    assert "backtest_c5" not in registry.manifest(c5_trial, REG)
    assert registry.check("C5-v1").startswith("8a970124")


def test_full_run_finds_a_real_setup_and_trades_it(cfg):
    """Una deviazione sotto il supporto, la riconquista e il ritest veri (la strategia congelata), poi l'obiettivo."""
    first = date(2022, 12, 1)
    cs = flat(X, first, 70)                                          # fino all'8/2/2023, chiusure a 100
    cs += [candle(X, date(2023, 2, 9), 100, 100, 94, 95),            # deviazione: chiusura sotto 100, minimo 94
           candle(X, date(2023, 2, 10), 95, 101.5, 95, 101),         # riconquista
           candle(X, date(2023, 2, 11), 101, 103.5, 101, 103),       # ritest: minimo entro il 2%, chiusura sopra
           candle(X, date(2023, 2, 12), 103, 104, 102, 103.5),       # ingresso all'apertura (103)
           candle(X, date(2023, 2, 13), 104, 140, 103, 138)]         # obiettivo a 3R
    cs += flat(X, date(2023, 2, 14), 20, price=138)
    res = c5.run_all(cfg, {X: cs}, date(2023, 1, 1), date(2023, 3, 1), 30, progress=lambda *_: None)
    trades = c5.closed(res["runs"][10].trades)
    assert [(t["entry_day"], t["reason"]) for t in trades] == [("2023-02-12", "obiettivo")]
    assert res["baskets"]["2023-02-01"] == [X] and res["problems"] == [f"{date(2023, 1, 1)}: paniere di 0 monete",
                                                                       f"{date(2023, 2, 1)}: paniere di 1 monete"]
    assert res["verdict"]["label"].startswith("NON VALIDO")  # paniere di una moneta: solo un test


def test_no_same_day_reentry_after_an_exit(cfg):
    """Revisione PR 34 N3: come l'ombra e il live, dopo un'uscita all'apertura la moneta non rientra quel giorno."""
    first = date(2024, 1, 1)
    cs = flat(X, first, 10) + [candle(X, date(2024, 1, 11), 100, 101, 99, 100),
                               candle(X, date(2024, 1, 12), 100, 102, 98, 100),
                               candle(X, date(2024, 1, 13), 85, 99, 84, 95)] + flat(X, date(2024, 1, 14), 5, 95)
    sig = {date(2024, 1, 10): Sig(date(2024, 1, 10), D(90)), date(2024, 1, 12): Sig(date(2024, 1, 12), D(80))}
    sim = c5.simulate({X: cs}, {X: sig}, {date(2024, 1, 1): [X]}, first, date(2024, 1, 19), 10, cfg)
    assert [t["entry_day"] for t in sim.trades] == ["2024-01-11"]
    assert sim.trades[0]["reason"] == "stop (apertura sotto)" and sim.skipped == {"trade gia aperto sulla moneta": 1}


def test_rules_digest_changes_with_the_table_and_is_logged():
    a = c5.rules_digest(REG)
    b = c5.rules_digest({**REG, "backtest_c5": {**REG["backtest_c5"], "trade_minimi": 20}})
    assert a["c5_py"] == b["c5_py"] and a["backtest_c5"] != b["backtest_c5"]


# --- test del revisore (PR 34, primo giro) -------------------------------------------------------

def _c(pair, day, px, v):
    return Candle(pair, "1d", datetime(day.year, day.month, day.day, tzinfo=UTC), D(str(px)),
                  D(str(px * 1.04)), D(str(px * 0.96)), D(str(px)), D(str(v)), True, complete=True)


@pytest.mark.parametrize("seed", range(8))
def test_ranking_window_equals_full_history_with_gaps_listings_and_delistings(seed):
    """(d) Monete che nascono tardi, muoiono prima, con buchi e volumi casuali: la finestra di 100 candele
    da la stessa classifica (40 posti) di choose_basket sull'intero storico."""
    rnd = random.Random(seed)
    first = date(2019, 7, 1)
    daily = {}
    for i in range(60):
        p = f"K{i}/USDT"
        a = first + timedelta(days=rnd.randint(0, 500))
        b = a + timedelta(days=rnd.randint(20, 700))
        cs, d = [], a
        while d < b:
            if rnd.random() > 0.03:  # 3% di giorni mancanti
                cs.append(_c(p, d, 1 + rnd.random() * 100, rnd.randint(1, 10_000)))
            d += timedelta(days=rnd.randint(1, 1) if rnd.random() > 0.01 else rnd.randint(2, 60))
        if cs:
            daily[p] = cs
    rank = c5.monthly_ranking(daily, date(2020, 1, 1), date(2021, 12, 1))
    for m, r in rank.items():
        assert r == [x["pair"] for x in choose_basket(m, {}, daily, size=40)], m


def test_files_listed_in_the_archive_but_not_downloaded_stop_the_run(monkeypatch, tmp_path):
    """Un file che l'elenco dell'archivio dice presente ma che il download salta (403/404) oggi sparisce in
    silenzio: buchi a meta storia -> storia della moneta azzerata, uscite forzate allo stop, paniere diverso.
    Dovrebbe fermare la corsa (o renderla NON VALIDA)."""
    async def symbols(_client):
        return ["XXXUSDT"]

    async def months_(_client, _sym):
        return [date(2020, 1, 1), date(2020, 2, 1)]

    async def dl(files, progress, client=None):
        return files[:1]  # il primo file "manca" (403 dalla copia S3)

    import agent.backtest.universe as uni
    monkeypatch.setattr(uni, "list_symbols", symbols)
    monkeypatch.setattr(c5, "list_months", months_)
    monkeypatch.setattr(c5, "download", dl)
    with pytest.raises(Exception):
        asyncio.run(c5.fetch(tmp_path, date(2026, 9, 1), client=object(), progress=lambda *_: None))
