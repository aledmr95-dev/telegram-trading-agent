"""C1-v1 su carta: promosso nel codice, config.toml cambiata solo nei budget, le altre strategie solo uscite."""
import asyncio
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent import attiva_c1
from agent.config import load_config
from agent.main import PROMOTED, RETIRED, build_strategies

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = (ROOT / "config" / "config.example.toml").read_text(encoding="utf-8")


def test_c1_is_promoted_and_the_others_only_exit():
    assert PROMOTED == {("trend_cassa", "C1-v1"), ("paniere_rotture", "C3-v1")}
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


@pytest.fixture(autouse=True)
def _own_lock(tmp_path, monkeypatch):
    """Mai il lock vero dell'agente (sul PC di Alessandro i test non devono toccarlo)."""
    import agent.instance_lock as il
    monkeypatch.setattr(il, "default_path", lambda: tmp_path / "lock" / "agente.lock")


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


def _real_db(tmp_path, monkeypatch):
    """Un registro eventi vero, come lo lascia l'agente (avvio, senza trade)."""
    from agent.config import parse_config
    from agent.engine import Engine
    from agent.events import EventStore
    import tomllib
    cfg = parse_config(tomllib.loads(EXAMPLE))
    data = tmp_path / "data"
    data.mkdir()
    store = EventStore(data / "events.sqlite3")
    Engine(cfg, store, ["BTC/USDT"], strategies=[])
    store.close()
    return data


def test_fresh_start_moves_the_log_when_nothing_is_open(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = _real_db(tmp_path, monkeypatch)
    before = sorted(f.name for f in data.iterdir())
    (tmp_path / "config.toml").write_text(EXAMPLE, encoding="utf-8")
    assert attiva_c1.main([str(tmp_path / "config.toml")]) == 0
    moved = [d for d in data.iterdir() if d.name.startswith("prima-di-c1-")]
    assert len(moved) == 1 and sorted(f.name for f in moved[0].iterdir()) == before
    assert not (data / "events.sqlite3").exists()


def test_open_positions_or_a_running_agent_change_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = _real_db(tmp_path, monkeypatch)
    conf = tmp_path / "config.toml"
    conf.write_text(EXAMPLE, encoding="utf-8")
    monkeypatch.setattr(attiva_c1, "open_positions", lambda db, text: ["SOL/USDT (trend_basket)"])
    assert attiva_c1.main([str(conf)]) == 1
    assert conf.read_text(encoding="utf-8") == EXAMPLE and (data / "events.sqlite3").exists()
    monkeypatch.setattr(attiva_c1, "open_positions", lambda db, text: [])
    from agent.instance_lock import InstanceLock
    running = InstanceLock().acquire()
    try:
        assert attiva_c1.main([str(conf)]) == 1
    finally:
        running.release()
    assert conf.read_text(encoding="utf-8") == EXAMPLE and (data / "events.sqlite3").exists()


def test_open_positions_reads_a_copy_and_finds_none_in_a_fresh_log(tmp_path, monkeypatch):
    data = _real_db(tmp_path, monkeypatch)
    size = (data / "events.sqlite3").stat().st_size
    assert attiva_c1.open_positions(data / "events.sqlite3", EXAMPLE) == []
    assert (data / "events.sqlite3").stat().st_size == size  # il registro vero non si tocca


# --- test del revisore (PR 35, primo giro) -------------------------------------------------------

from agent.engine import Engine  # noqa: E402
from agent.events import EventStore  # noqa: E402
from agent.config import parse_config  # noqa: E402
from agent.telegram.panel import ControlPanel  # noqa: E402

T0 = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)


def _cfg_after_attiva():
    text = attiva_c1.edit((ROOT / "config" / "config.example.toml").read_text(encoding="utf-8"))
    return parse_config(tomllib.loads(text))


def _engine(cfg, tmp_path):
    sent = []

    async def notify(t):
        sent.append(t)
    e = Engine(cfg, EventStore(tmp_path / "ev.sqlite3"), ["BTC/USDT", "ETH/USDT"], notify=notify, clock=lambda: T0)
    e.sent = sent
    return e


def test_portfolio_button_works_with_budget_zero_strategies(tmp_path):
    """Dopo attiva_c1 le strategie spente hanno budget 0: il pulsante "portafoglio" del pannello Telegram
    divide patrimonio per budget (se / b) e non deve andare in errore."""
    e = _engine(_cfg_after_attiva(), tmp_path)
    p = ControlPanel(e, 4242, clock=lambda: T0)
    reply = asyncio.run(p.on_button(4242, "private", "portafoglio"))
    assert reply is not None and "trend_cassa" in reply.text


def test_budget_zero_strategies_are_not_paused_for_drawdown_at_start(tmp_path):
    """Con budget 0 e nessun trade, patrimonio della strategia 0 <= massimo 0 x 0,9: il controllo dei drawdown
    mette in pausa ogni strategia spenta e manda ad Alessandro un messaggio di drawdown per ciascuna."""
    e = _engine(_cfg_after_attiva(), tmp_path)
    asyncio.run(e._check_drawdowns())
    assert not e.portfolio.strategy_paused, e.portfolio.strategy_paused
    assert not any("drawdown" in s for s in e.sent), e.sent


def test_a_failed_move_puts_back_the_log_and_the_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = _real_db(tmp_path, monkeypatch)
    before = sorted(f.name for f in data.iterdir())
    conf = tmp_path / "config.toml"
    conf.write_text(EXAMPLE, encoding="utf-8")
    real_move = attiva_c1.shutil.move
    calls = []

    def flaky(src, dst):
        calls.append(src)
        if len(calls) == 2:
            raise OSError("file in uso")
        return real_move(src, dst)

    monkeypatch.setattr(attiva_c1.shutil, "move", flaky)
    assert attiva_c1.main([str(conf)]) == 1
    assert conf.read_text(encoding="utf-8") == EXAMPLE
    assert sorted(f.name for f in data.iterdir() if f.is_file()) == before
