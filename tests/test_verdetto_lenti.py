"""Verdetto finale delle strategie lente: regole scritte prima, una volta sola, soglie dei mesi tenuti da parte."""
import asyncio
import json
import tomllib
from datetime import date, timedelta
from pathlib import Path

import pytest

from agent import registry
from agent.backtest import slow, slow_final
from agent.backtest.data import Archive

from test_backtest import Offline, _zip

ROOT = Path(__file__).resolve().parents[1]
REG = tomllib.loads((ROOT / "registro_prove.toml").read_text(encoding="utf-8"))
# Il registro com'era prima della corsa (senza l'esito): per provare l'apertura.
BEFORE = {**REG, "verdetto_finale_lenti": {k: v for k, v in REG["verdetto_finale_lenti"].items()
                                           if k not in ("aperto_il", "report", "report_sha256_file", "esito")}}
BTC, ETH = "BTC/USDT", "ETH/USDT"


def test_registry_fixes_the_final_rules_before_opening():
    """Scritte prima di aprire (e fuori dall'impronta): C1-v1, settembre-novembre 2026, 10 bp, benchmark delle
    soglie di sviluppo, soglie di [mesi_tenuti_da_parte]."""
    rules = slow_final.final_rules(REG, date(2026, 12, 9))
    assert rules == {"prova": "C1-v1", "start": date(2026, 9, 1), "end": date(2026, 12, 1), "cost_bp": 10,
                     "max_dd": 0.175, "points": 0.05}
    assert "investito medio della strategia nei mesi tenuti da parte" in REG["verdetto_finale_lenti"]["benchmark"]
    assert "verdetto_finale_lenti" not in registry.manifest(REG["prova"][0], REG)


def test_final_rules_refuse_a_missing_section_another_start_or_a_future_end():
    with pytest.raises(slow_final.FinalError):
        slow_final.final_rules({}, date(2026, 12, 9))
    base = {**REG["verdetto_finale_lenti"]}
    with pytest.raises(slow_final.FinalError):
        slow_final.final_rules({**REG, "verdetto_finale_lenti": {**base, "da": "2026-08-01"}}, date(2026, 12, 9))
    with pytest.raises(slow_final.FinalError):
        slow_final.final_rules(REG, date(2026, 11, 30))  # fine dopo oggi: dati che non ci sono ancora


def test_judge_by_hand():
    rules = {"max_dd": 0.175, "points": 0.05}
    ok = slow_final.judge({"max_dd": 0.175, "total_return": 0.01}, {"total_return": 0.06}, [], rules)
    assert ok["passed"]  # al limite: drawdown 17,5% e 5 punti sotto
    deep = slow_final.judge({"max_dd": 0.18, "total_return": 0.2}, {"total_return": 0.0}, [], rules)
    behind = slow_final.judge({"max_dd": 0.05, "total_return": 0.0}, {"total_return": 0.051}, [], rules)
    broken = slow_final.judge({"max_dd": 0.05, "total_return": 0.2}, {"total_return": 0.0}, ["x"], rules)
    assert not deep["passed"] and not behind["passed"] and not broken["passed"]


def test_only_the_final_mode_reads_the_held_out_months():
    with pytest.raises(slow.HoldoutError):
        slow.check_period(slow.HOLDOUT, slow.HOLDOUT + timedelta(days=30))
    slow.check_period(slow.HOLDOUT, slow.HOLDOUT + timedelta(days=30), final=True)
    with pytest.raises(slow.HoldoutError):  # il verdetto finale parte proprio dall'inizio del periodo
        slow.check_period(slow.HOLDOUT - timedelta(days=1), slow.HOLDOUT + timedelta(days=30), final=True)


CONF = str(ROOT / "config" / "config.example.toml")


def _setup_main(tmp_path, monkeypatch, gaps=(), reg=None):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(slow_final, "home_dir", lambda: tmp_path / "home" / ".telegram-trading-agent")
    monkeypatch.setattr(slow_final, "datetime", _Fixed)
    monkeypatch.setattr(slow_final.slow, "settings_check", lambda cfg, r: ({}, []))
    monkeypatch.setattr(registry, "load", lambda path=None: reg or BEFORE)
    monkeypatch.setattr(registry, "check", lambda tid, *a, **k: "f" * 64)
    calls = []

    async def fake_prepare(*a, **k):
        calls.append(k)
        return {}, {BTC: date(2018, 1, 1), ETH: date(2018, 1, 1)}, list(gaps)

    async def interrupted(*a, **k):
        raise KeyboardInterrupt  # finestra chiusa durante la simulazione
    monkeypatch.setattr(slow_final.slow, "prepare", fake_prepare)
    monkeypatch.setattr(slow_final, "run_final", interrupted)
    return calls


def _logs(tmp_path):
    return [x for x in (tmp_path / "data" / "backtest" / slow_final.FINAL_LOG,
                        tmp_path / "home" / ".telegram-trading-agent" / slow_final.FINAL_LOG) if x.exists()]


def test_missing_data_stops_before_opening(tmp_path, monkeypatch):
    """Revisione PR 33: un file mancante non brucia i mesi. Si scarica prima, si apre dopo."""
    calls = _setup_main(tmp_path, monkeypatch, gaps=["https://x/BTCUSDT-1m-2026-11.zip"])
    assert slow_final.main([CONF, "--non-aprire"]) == 2
    assert calls and calls[0]["final"] is True and _logs(tmp_path) == []


def test_the_opening_is_recorded_before_simulating_in_and_outside_the_project(tmp_path, monkeypatch):
    calls = _setup_main(tmp_path, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        slow_final.main([CONF, "--non-aprire"])
    logs = _logs(tmp_path)
    assert len(logs) == 2 and all(json.loads(x.read_text())[0]["prova"] == "C1-v1" for x in logs)
    calls.clear()
    assert slow_final.main([CONF, "--non-aprire"]) == 2 and calls == []  # interrotto conta lo stesso


def test_another_copy_of_the_project_sees_the_opening(tmp_path, monkeypatch):
    """Revisione PR 33: il blocco non dipende dalla cartella. Basta il file fuori dal progetto."""
    calls = _setup_main(tmp_path, monkeypatch)
    home = tmp_path / "home" / ".telegram-trading-agent"
    home.mkdir(parents=True)
    (home / slow_final.FINAL_LOG).write_text(json.dumps([{"when": "x", "prova": "C1-v1"}]))
    assert slow_final.main([CONF, "--non-aprire"]) == 2 and calls == []
    (home / slow_final.FINAL_LOG).write_text("rovinato")
    assert slow_final.main([CONF, "--non-aprire"]) == 2 and calls == []


def test_a_registry_with_the_outcome_refuses(tmp_path, monkeypatch):
    reg = {**BEFORE, "verdetto_finale_lenti": {**BEFORE["verdetto_finale_lenti"], "aperto_il": "2026-12-09"}}
    calls = _setup_main(tmp_path, monkeypatch, reg=reg)
    assert slow_final.main([CONF, "--non-aprire"]) == 2 and calls == []


def test_two_windows_cannot_both_record_the_opening(tmp_path, monkeypatch):
    monkeypatch.setattr(slow_final, "home_dir", lambda: tmp_path / "home")
    (tmp_path / "out").mkdir()
    slow_final.record_opening(tmp_path / "out", {"prova": "C1-v1"})
    with pytest.raises(FileExistsError):
        slow_final.record_opening(tmp_path / "out", {"prova": "C1-v1"})


class _Fixed(slow_final.datetime):
    @classmethod
    def now(cls, tz=None):
        return slow_final.datetime(2026, 12, 9, 8, 0, tzinfo=tz)


def test_full_final_run_on_an_offline_archive(tmp_path, monkeypatch, cfg):
    """Corsa vera sui mesi dopo un inizio del periodo tenuto da parte spostato al 10/6/2024."""
    from test_backtest_lenti import T0, kline_rows
    held = date(2024, 6, 10)
    monkeypatch.setattr(slow, "HOLDOUT", held)
    monkeypatch.setattr(slow, "WARM_DAYS", 3)
    root = tmp_path / "storico"
    a = Archive(root, today=date(2024, 8, 1))
    _zip(a.kline_month(BTC, date(2024, 6, 1)).path, kline_rows(T0, 30 * 1440, seed=1))
    _zip(a.kline_month(ETH, date(2024, 6, 1)).path, kline_rows(T0, 30 * 1440, seed=2))
    rules = {"prova": "T-v1", "start": held, "end": date(2024, 6, 20), "cost_bp": 10, "max_dd": 0.175, "points": 0.05}
    with pytest.raises(slow.HoldoutError):  # senza final i mesi restano chiusi anche qui
        asyncio.run(slow.prepare(["BTC", "ETH"], "USDT", root, held - timedelta(days=3), rules["end"],
                                 date(2024, 8, 1), client=Offline()))
    groups, listed, gaps = asyncio.run(slow.prepare(["BTC", "ETH"], "USDT", root, held - timedelta(days=3),
                                                    rules["end"], date(2024, 8, 1), client=Offline(), final=True))
    assert gaps == []
    entry = {"id": "T-v1", "nome": "prova", "classe": "test_backtest_lenti.Steady", "monete": ["BTC", "ETH"]}
    res = asyncio.run(slow_final.run_final(cfg, entry, rules, groups, listed, tmp_path, "s", "f" * 64,
                                           progress=lambda *_: None))
    assert res["problems"] == []
    assert res["runs"]["10"]["decisions"] == 10 and set(res["runs"]) == {"10", "25"}
    assert [name for name, _, _ in res["verdict"]["checks"]][0].startswith("Drawdown massimo")
    path, sha = slow_final.write_final_report(res, rules, tmp_path, "s")
    assert res["verdict"]["label"] in path.read_text(encoding="utf-8") and len(sha) == 64
