"""C1 e C3 su carta, 10.000 ciascuna in conti separati: config.toml preparata da attiva_c3, registro nuovo."""
from pathlib import Path

import pytest

from agent import attiva_c1, attiva_c3
from agent.config import load_config
from agent.live_basket import LiveBasket
from agent.main import build_strategies

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = (ROOT / "config" / "config.example.toml").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _own_lock(tmp_path, monkeypatch):
    import agent.instance_lock as il
    monkeypatch.setattr(il, "default_path", lambda: tmp_path / "lock" / "agente.lock")


@pytest.mark.parametrize("start", ["example", "after_c1"])
def test_edit_gives_two_separate_accounts_of_10000(tmp_path, start):
    text = EXAMPLE if start == "example" else attiva_c1.edit(EXAMPLE)
    new = attiva_c3.edit(text)
    path = tmp_path / "config.toml"
    path.write_text(new, encoding="utf-8")
    cfg = load_config(path)
    assert cfg.initial_equity == 20000 and cfg.separate_accounts
    budgets = {n: s.budget for n, s in cfg.strategies.items()}
    assert budgets.pop("paniere_rotture") == budgets.pop("trend_cassa", None) == 0.5 or start == "example"
    assert all(b == 0 for b in budgets.values())
    attiva_c3.check(new) if start == "after_c1" else None
    assert attiva_c3.edit(new) == new  # una seconda volta non cambia nulla


def test_check_from_c1_config_builds_c1_and_the_live_basket():
    new = attiva_c3.edit(attiva_c1.edit(EXAMPLE))
    names = attiva_c3.check(new)
    assert "trend_cassa" in names and "paniere_rotture" in names


def test_check_refuses_a_config_without_c1():
    with pytest.raises(ValueError):
        attiva_c3.check(attiva_c3.edit(EXAMPLE))  # trend_cassa manca: aprirebbe solo C3


def test_main_moves_the_old_register_and_backs_up(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "events.sqlite3").write_bytes(b"")
    path = tmp_path / "config.toml"
    path.write_text(attiva_c1.edit(EXAMPLE), encoding="utf-8")
    monkeypatch.setattr(attiva_c3, "open_positions", lambda db, text: [])
    assert attiva_c3.main([str(path)]) == 0
    assert len(list(tmp_path.glob("config.toml.prima-di-c3-*"))) == 1
    assert not (tmp_path / "data" / "events.sqlite3").exists()
    assert len(list((tmp_path / "data").glob("prima-di-c3-*"))) == 1
    cfg = load_config(path)
    live = {s.name: s for s in build_strategies(cfg, live=True)}
    assert isinstance(live["paniere_rotture"], LiveBasket)
    assert attiva_c3.main([str(path)]) == 0  # gia fatto: non cambia nulla


def test_main_waits_while_positions_are_open(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.toml"
    before = attiva_c1.edit(EXAMPLE)
    path.write_text(before, encoding="utf-8")
    monkeypatch.setattr(attiva_c3, "open_positions", lambda db, text: ["BTC/USDT (trend_cassa)"])
    assert attiva_c3.main([str(path)]) == 1 and path.read_text(encoding="utf-8") == before


def test_exam_rule_is_written_in_the_registry_before_the_start():
    import tomllib

    reg = tomllib.loads((ROOT / "registro_prove.toml").read_text(encoding="utf-8"))
    rule = reg["esame_carta_c3"]
    assert len(rule["supera_se"]) == 3 and "43,4%" in rule["supera_se"][2] and "25 bp" in rule["supera_se"][1]
    assert "90 giorni" in rule["durata"] and "10 aperture" in rule["durata"]
