"""Revisore: con un mandato diverso da quello deciso (config.toml) il backtest lento parte lo stesso e darebbe
un giudizio ufficiale con le stesse impronte."""
from pathlib import Path
import pytest
from agent.backtest import slow

class Started(Exception):
    pass

def test_official_run_refuses_a_different_mandate(tmp_path, monkeypatch):
    src = (Path(__file__).resolve().parents[1] / "config" / "config.example.toml").read_text(encoding="utf-8")
    cfg = tmp_path / "config.toml"
    cfg.write_text(src.replace('total = "0.70"', 'total = "0.95"').replace('major = "0.35"', 'major = "0.60"'), encoding="utf-8")
    from agent.config import load_config
    assert load_config(cfg).mandate.total == __import__("decimal").Decimal("0.95")
    async def fake_prepare(*a, **k):
        raise Started
    monkeypatch.setattr(slow, "prepare", fake_prepare)
    monkeypatch.chdir(tmp_path)
    try:
        code = slow.main([str(cfg), "--non-aprire"])
    except Started:
        pytest.fail("con il mandato al 95% la corsa ufficiale parte: il giudizio non e legato al mandato deciso")
    assert code == 2


def test_same_mandate_written_differently_is_accepted(tmp_path, monkeypatch):
    """Revisione giro 2 (facoltativo 1): "0.7" e "0.70" sono lo stesso mandato."""
    src = (Path(__file__).resolve().parents[1] / "config" / "config.example.toml").read_text(encoding="utf-8")
    cfg = tmp_path / "config.toml"
    cfg.write_text(src.replace('total = "0.70"', 'total = "0.7"'), encoding="utf-8")

    async def fake_prepare(*a, **k):
        raise Started
    monkeypatch.setattr(slow, "prepare", fake_prepare)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(Started):  # supera i controlli e arriva al download
        slow.main([str(cfg), "--non-aprire"])
