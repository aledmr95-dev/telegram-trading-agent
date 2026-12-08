"""Messaggio d'avvio: primo avvio o riavvio, da quanto era spento, come si era fermato."""
from datetime import UTC, datetime, timedelta

from agent.engine import Engine
from agent.events import EventStore
from agent.main import start_message
from agent.recovery import restore

T0 = datetime(2026, 12, 8, tzinfo=UTC)


async def notify(t):
    pass


def boot(cfg, path, now):
    e = Engine(cfg, EventStore(path), ["BTC/USDT"], strategies=[], notify=notify, clock=lambda: now)
    return e, restore(e)


def test_first_start_then_a_normal_close_then_a_silent_one(cfg, tmp_path):
    path = tmp_path / "e.sqlite3"
    e, r = boot(cfg, path, T0)
    msg = start_message(cfg, r, T0, [])
    assert msg.startswith("Agente avviato per la prima volta") and "10000.00 USDT" in msg
    e.record("shutdown", {"kind": "normal"})
    e.store.close()

    later = T0 + timedelta(minutes=47)
    e, r = boot(cfg, path, later)
    msg = start_message(cfg, r, later, ["http://127.0.0.1:8765 (da questo PC)"])
    assert msg.startswith("Agente riavviato")
    assert "spento da 47 minuti" in msg and "chiuso normalmente" in msg
    assert "Riparte da patrimonio 10000.00 USDT, 0 posizioni aperte" in msg
    assert msg.endswith("Dashboard: http://127.0.0.1:8765 (da questo PC)")
    e.store.close()  # nessuno shutdown registrato: finestra chiusa

    e, r = boot(cfg, path, later + timedelta(hours=3))
    msg = start_message(cfg, r, later + timedelta(hours=3), [])
    assert "spento da 3 ore" in msg and "non ha registrato la chiusura" in msg


def test_an_error_is_named_at_the_next_start(cfg, tmp_path):
    path = tmp_path / "e.sqlite3"
    e, _ = boot(cfg, path, T0)
    e.record("shutdown", {"kind": "error", "error": "ConnectionError"})
    e.store.close()
    _, r = boot(cfg, path, T0 + timedelta(minutes=1))
    msg = start_message(cfg, r, T0 + timedelta(minutes=1), [])
    assert "fermato per un errore (ConnectionError)" in msg and "spento da 1 minuto" in msg
