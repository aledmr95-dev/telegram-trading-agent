import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from aiohttp.test_utils import TestClient, TestServer

from agent.config import ConfigError, DashboardConfig, parse_config
from agent.dashboard import auth
from agent.dashboard.auth import (
    AuthError,
    Sessions,
    get_password_record,
    hash_password,
    verify_password,
)
from agent.dashboard.server import SECURITY_HEADERS, build_app, is_local_address
from agent.dashboard.snapshot import SnapshotBuilder
from agent.data.source import BookTop, Candle, Trade
from agent.engine import Engine
from agent.events import EventStore
from agent.models import Intent, OrderType

T0 = datetime(2026, 12, 7, tzinfo=UTC)
SYM = "BTC/USDT"
FAST = 1000  # iterazioni PBKDF2 ridotte per i test


# --- configurazione ---------------------------------------------------------------------

def test_dashboard_config_defaults_and_validation(cfg):
    assert cfg.dashboard == DashboardConfig(enabled=True, port=8765, lan=True, open_browser=True)
    assert cfg.dashboard.host == "0.0.0.0"
    assert DashboardConfig(lan=False).host == "127.0.0.1"
    import tomllib
    from pathlib import Path

    raw = tomllib.loads(Path("config/config.example.toml").read_text())
    raw.pop("dashboard")
    assert parse_config(raw).dashboard == DashboardConfig()  # config vecchie senza sezione
    for bad in ({"port": 80}, {"port": "8765"}, {"lan": "si"}):
        raw["dashboard"] = bad
        with pytest.raises(ConfigError):
            parse_config(raw)


# --- password e sessioni ----------------------------------------------------------------

def test_password_hash_round_trip():
    rec = hash_password("una password lunga", iterations=FAST)
    assert "una password" not in json.dumps(rec)
    assert verify_password("una password lunga", rec)
    assert not verify_password("sbagliata", rec)
    assert not verify_password("x", {"salt": "zz"})


def test_first_run_asks_twice_and_saves_only_the_hash(tmp_path):
    path = tmp_path / "dashboard.json"
    answers = iter(["corta", "password-buona", "diversa-ancora", "password-buona", "password-buona\x16"])
    rec = get_password_record(path, env={}, ask_secret=lambda _: next(answers), interactive=True,
                              iterations=FAST)
    assert verify_password("password-buona", rec)
    assert json.loads(path.read_text()) == rec
    assert "password-buona" not in path.read_text()
    assert get_password_record(path, env={}, interactive=False) == rec  # avvii successivi: niente domande


def test_password_sources(tmp_path):
    rec = get_password_record(tmp_path / "x.json", env={"DASHBOARD_PASSWORD": "dall-ambiente"}, iterations=FAST)
    assert verify_password("dall-ambiente", rec)
    assert get_password_record(tmp_path / "x.json", env={}, interactive=False) is None
    (tmp_path / "rotto.json").write_text("non json")
    with pytest.raises(AuthError):
        get_password_record(tmp_path / "rotto.json", env={})


def test_sessions_lockout_and_expiry():
    now = [T0]
    s = Sessions(hash_password("giusta-giusta", iterations=FAST), clock=lambda: now[0])
    for _ in range(auth.MAX_FAILURES):
        assert s.login("192.168.1.5", "no") is None
    assert s.locked("192.168.1.5") and not s.locked("192.168.1.6")
    assert s.login("192.168.1.5", "giusta-giusta") is None   # bloccato anche con la password giusta
    now[0] += auth.LOCKOUT
    token = s.login("192.168.1.5", "giusta-giusta")
    assert token and s.valid(token) and not s.valid("inventato") and not s.valid(None)
    now[0] += auth.SESSION_TTL + timedelta(seconds=1)
    assert not s.valid(token)


@pytest.mark.parametrize("ip,ok", [
    ("127.0.0.1", True), ("::1", True), ("192.168.1.20", True), ("10.0.0.7", True), ("172.16.3.4", True),
    ("fe80::1%eth0", True), ("::ffff:192.168.1.9", True), ("8.8.8.8", False), ("2a00:1450::1", False),
    (None, False), ("boh", False),
])
def test_only_local_addresses(ip, ok):
    assert is_local_address(ip) is ok


# --- fotografia dello stato ---------------------------------------------------------------

class Targeted:
    name = "trend_basket"
    version = "A-test"
    interval = "1h"
    symbols = (SYM,)

    def __init__(self):
        self.n = 0

    def warmup(self, candles):
        pass

    def on_candle(self, c, has_position):
        self.n += 1
        if self.n == 1:
            return [Intent(self.name, SYM, D("10000"), D("9800"), OrderType.LIMIT, target_price=D("10400"),
                           target_fraction=D("0.5"), breakeven_after_target=True, reason="prova")]
        return []


async def hour(e, h, close="10000"):
    for m in range(60):
        await e.handle(Candle(SYM, "1m", T0 + timedelta(minutes=h * 60 + m), D(close), D(close), D(close),
                              D(close), D(1), True))


@pytest.fixture
def busy_engine(cfg, tmp_path):
    """Motore con un trade chiuso (meta al target, resto a pareggio) e uno aperto."""
    async def notify(t):
        pass

    e = Engine(cfg, EventStore(tmp_path / "e.sqlite3"), [SYM], strategies=[Targeted()], notify=notify,
               clock=lambda: T0)
    for i in range(200):
        e.twins.add(Candle(SYM, "1h", T0 - timedelta(hours=200 - i), D("9500"), D("9500"), D("9500"),
                           D("9500"), D(1), True))

    async def run():
        e.record("engine_started", {})
        await e.handle(BookTop(SYM, D("9999"), D("10"), D("10001"), D("10"), T0))
        await hour(e, 0)
        await e.handle(Trade(SYM, D("9990"), D("50"), False, T0 + timedelta(hours=1)))
        await e.handle(BookTop(SYM, D("10399"), D("10"), D("10401"), D("10"), T0 + timedelta(hours=2)))
        await e.handle(Trade(SYM, D("10401"), D("50"), False, T0 + timedelta(hours=2)))
        await e.handle(BookTop(SYM, D("10000"), D("10"), D("10002"), D("10"), T0 + timedelta(hours=3)))

    asyncio.run(run())
    return e


def test_snapshot_has_everything_the_page_needs(busy_engine):
    b = SnapshotBuilder(busy_engine)
    s = b.build(T0 + timedelta(hours=3))
    json.dumps(s)  # tutto serializzabile
    assert set(s) >= {"agent", "portfolio", "risk", "strategies", "positions", "pending", "markets",
                      "trades", "curve", "log"}
    assert s["agent"]["mode"] == "attivo" and s["agent"]["quote"] == "USDT"
    (t,) = s["trades"]
    assert t["pnl"] > 0 and t["strategy"] == "trend_basket"
    names = [x["name"] for x in s["strategies"]]
    assert names == ["trend_basket", "funding_squeeze", "flow_divergence"]
    a = s["strategies"][0]
    assert a["active"] and a["version"] == "A-test" and a["metrics"]["trades"] == 1
    assert not s["strategies"][1]["active"]
    assert s["positions"] == []
    assert s["portfolio"]["equity"] == pytest.approx(10000 + t["pnl"])
    assert any(c.get("restart") for c in s["curve"]) and s["curve"][-1]["equity"] == s["portfolio"]["equity"]
    texts = " | ".join(entry["text"] for entry in s["log"])
    assert "Segnale trend_basket" in texts and "Chiusa BTC/USDT" in texts
    assert s["markets"][0]["pair"] == SYM and s["markets"][0]["mid"] == pytest.approx(10001)
    for k in ("daily_loss", "weekly_loss", "drawdown", "open_risk"):
        assert 0 <= s["risk"][k]["used"] and s["risk"][k]["limit"] > 0


def test_trade_log_summary_decisions_and_csv(busy_engine):
    busy_engine.record("signal", {"strategy": "flow_divergence", "symbol": SYM, "entry": "9000", "stop": "8900",
                                  "reason": "divergenza"})
    busy_engine.record("risk_decision", {"strategy": "flow_divergence", "symbol": SYM, "approved": False,
                                         "reasons": ["movimento atteso troppo piccolo"]})
    busy_engine.record("entry_not_filled", {"strategy": "trend_basket", "symbol": SYM})
    b = SnapshotBuilder(busy_engine)
    s = b.build(T0 + timedelta(hours=3))
    m = s["summary"]
    assert m["trades"] == 1 and m["wins"] == 1 and m["win_rate"] == 1.0
    assert m["net_pnl"] == pytest.approx(s["trades"][0]["pnl"]) and m["fees"] > 0
    assert s["trades"][0]["quantity"] > 0
    assert s["cumulative"][-1]["total"] == pytest.approx(m["net_pnl"])
    assert s["decision_counts"] == {"signals": 2, "approved": 1, "rejected": 1, "not_filled": 1, "filled": 1}
    late, early = s["decisions"]
    assert early["outcome"] == "respinto dal rischio" and early["signal"] == "divergenza"
    assert early["why"] == "movimento atteso troppo piccolo" and early["entry"] == 9000
    assert late["outcome"] == "ingresso scaduto"
    csv = b.trades_csv()
    lines = csv.lstrip("\ufeff").strip().split("\r\n")
    assert lines[0].startswith("id;strategia;coppia") and len(lines) == 2
    assert ";trend_basket;BTC/USDT;" in lines[1] and lines[1].split(";")[5] == "0,34278"  # virgola decimale


def test_snapshot_reads_the_log_incrementally(busy_engine):
    b = SnapshotBuilder(busy_engine)
    b.build(T0)
    n = len(b.trades)
    b.build(T0)
    assert len(b.trades) == n  # niente doppioni alla seconda lettura


# --- server -------------------------------------------------------------------------------

def test_server_login_flow_and_headers(busy_engine):
    sessions = Sessions(hash_password("password-di-casa", iterations=FAST), clock=lambda: T0)

    async def run():
        client = TestClient(TestServer(build_app(busy_engine, sessions, clock=lambda: T0)))
        await client.start_server()
        try:
            r = await client.get("/", allow_redirects=False)
            assert r.status == 303 and r.headers["Location"] == "/accesso"
            for k in SECURITY_HEADERS:
                assert k in r.headers
            r = await client.get("/api/stato")
            assert r.status == 401
            r = await client.get("/accesso")
            assert r.status == 200 and "{{errore}}" not in await r.text()
            r = await client.post("/accesso", data={"password": "sbagliata"}, allow_redirects=False)
            assert r.headers["Location"] == "/accesso?errore=password"
            r = await client.get("/accesso?errore=password")
            assert "Password sbagliata" in await r.text()
            r = await client.post("/accesso", data={"password": "password-di-casa"}, allow_redirects=False)
            assert r.status == 303 and r.headers["Location"] == "/"
            cookie = r.cookies["agente_sessione"]
            assert cookie["httponly"] and cookie["samesite"] == "Strict"
            r = await client.get("/")
            assert r.status == 200 and "app.js" in await r.text()
            r = await client.get("/api/stato")
            data = await r.json()
            assert r.status == 200 and data["trades"][0]["pnl"] > 0
            r = await client.get("/api/registro.csv")
            assert r.status == 200 and "attachment" in r.headers["Content-Disposition"]
            assert (await r.text()).lstrip("\ufeff").startswith("id;strategia")
            r = await client.get("/static/app.js")
            assert r.status == 200 and r.content_type == "application/javascript"
            assert (await client.get("/static/..%2Fserver.py")).status == 404
            assert (await client.get("/static/index.html")).status == 404
            r = await client.post("/esci", allow_redirects=False)
            assert r.status == 303
            assert (await client.get("/api/stato")).status == 401
            assert (await client.get("/api/registro.csv")).status == 401
        finally:
            await client.close()

    asyncio.run(run())
    types = [ev.type for ev in busy_engine.store.iter()]
    assert "unauthorized" in types  # il tentativo sbagliato resta nel registro
    assert busy_engine.store.verify() == (True, None)


def test_backtest_page_needs_login_and_has_its_own_strict_policy(busy_engine, tmp_path):
    sessions = Sessions(hash_password("password-di-casa", iterations=FAST), clock=lambda: T0)
    page = tmp_path / "ultimo.html"

    async def run():
        client = TestClient(TestServer(build_app(busy_engine, sessions, clock=lambda: T0, backtest_page=page)))
        await client.start_server()
        try:
            r = await client.get("/backtest", allow_redirects=False)
            assert r.status == 303
            await client.post("/accesso", data={"password": "password-di-casa"}, allow_redirects=False)
            r = await client.get("/backtest")
            assert "Nessun backtest ancora" in await r.text()
            page.write_text("<html><body><main><h1>Report finto</h1></main></body></html>", encoding="utf-8")
            r = await client.get("/backtest")
            text = await r.text()
            assert "Report finto" in text and "Torna alla dashboard" in text
            assert "script-src" not in r.headers["Content-Security-Policy"]
        finally:
            await client.close()

    asyncio.run(run())


# --- una sola istanza ------------------------------------------------------------------------

def test_second_instance_is_refused_until_the_first_ends(tmp_path):
    from agent.instance_lock import AlreadyRunning, InstanceLock

    path = tmp_path / "agente.lock"
    first = InstanceLock(path).acquire()
    with pytest.raises(AlreadyRunning, match="gia acceso"):
        InstanceLock(path).acquire()
    first.release()
    InstanceLock(path).acquire().release()
