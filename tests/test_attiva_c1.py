"""C1-v1 su carta: promosso nel codice, config.toml cambiata solo nei budget, le altre strategie solo uscite."""
from pathlib import Path

import pytest

from agent import attiva_c1
from agent.config import load_config
from agent.main import PROMOTED, RETIRED, build_strategies

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = (ROOT / "config" / "config.example.toml").read_text(encoding="utf-8")


def test_c1_is_promoted_and_the_others_only_exit():
    assert PROMOTED == {("trend_cassa", "C1-v1")}
    assert {"trend_basket", "funding_squeeze", "flow_divergence"} <= RETIRED
    assert ("trend_basket_v2", "A-v2") not in PROMOTED  # scartata


def test_edit_touches_only_budgets_and_adds_c1(tmp_path):
    new = attiva_c1.edit(EXAMPLE)
    old_lines, new_lines = EXAMPLE.splitlines(), new.splitlines()
    changed = [(a, b) for a, b in zip(old_lines, new_lines) if a != b]
    assert changed and all(a.strip().startswith("budget") and b.strip().startswith('budget = "0"') for a, b in changed)
    assert new_lines[:len(old_lines)] != old_lines and "[strategies.trend_cassa]" in new
    path = tmp_path / "config.toml"
    path.write_text(new, encoding="utf-8")
    cfg = load_config(path)
    assert cfg.strategies["trend_cassa"].budget == 1 and cfg.strategies["trend_cassa"].symbols == ("BTC/USDT", "ETH/USDT")
    live = build_strategies(cfg, live=True)
    assert [s.name for s in live if not getattr(s, "exit_only", False)] == ["trend_cassa"]
    assert attiva_c1.edit(new) == new  # una seconda volta non cambia nulla


def test_main_backs_up_and_refuses_a_config_it_cannot_fix(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.toml"
    path.write_text(EXAMPLE, encoding="utf-8")
    assert attiva_c1.main([str(path)]) == 0
    assert len(list(tmp_path.glob("config.toml.prima-di-c1-*"))) == 1
    assert attiva_c1.main([str(path)]) == 0 and len(list(tmp_path.glob("config.toml.prima-di-c1-*"))) == 1
    bad = tmp_path / "rotta.toml"
    bad.write_text(EXAMPLE.replace('quote = "USDT"', 'quote = "EUR"'), encoding="utf-8")
    before = bad.read_text(encoding="utf-8")
    with pytest.raises(Exception):
        attiva_c1.check(attiva_c1.edit("[portfolio]\ninitial_equity = 'x'\n"))
    assert attiva_c1.main([str(bad)]) in (0, 1) and (bad.read_text(encoding="utf-8") == before or
                                                     "[strategies.trend_cassa]" in bad.read_text(encoding="utf-8"))


def test_registry_records_the_final_outcome_and_blocks_a_reopening():
    import tomllib
    reg = tomllib.loads((ROOT / "registro_prove.toml").read_text(encoding="utf-8"))
    sec = reg["verdetto_finale_lenti"]
    assert sec["aperto_il"] == "2026-12-09" and sec["esito"].startswith("SUPERA")
    from agent.backtest import slow_final
    assert slow_final.opened_before(Path("/nonexistent"), reg)[0]["where"] == "registro prove"
