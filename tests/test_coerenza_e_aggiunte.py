"""Controlli di coerenza del report, periodo tenuto da parte, paniere di luglio 2024, "sono vivo"."""

import asyncio
import csv
import io
import zipfile
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from agent.backtest import universe
from agent.backtest.coherence import check
from agent.backtest.data import Minute
from agent.backtest.report import build_report, final_verdict, render_html
from agent.backtest.source import Clock, HistoricalSource
from agent.daily import DailySummary
from agent.data.source import BookTop, Candle
from agent.engine import Engine
from agent.events import EventStore
from agent.recovery import restore

SYM = "BTC/USDT"
T0 = datetime(2024, 7, 1, tzinfo=UTC)


def _store(tmp_path, name="c.sqlite3"):
    return EventStore(tmp_path / name, durable=False)


def _base(**kw):
    args = {"start": date(2024, 7, 1), "end": date(2024, 7, 2), "pairs": [SYM],
            "stats": {SYM: {"minutes": 1440, "first": D(100), "last": D(110), "max_jump": 0.001, "max_jump_at": None}},
            "funding_counts": {}, "oi_counts": {}, "initial_equity": D(10000), "final_equity": D(10000),
            "open_pnl": D(0)}
    args.update(kw)
    return args


def _hour(store, symbol, at, low, high):
    store.append("candle", {"symbol": symbol, "interval": "1h", "open_time": at.isoformat(), "open": low,
                            "high": high, "low": low, "close": high, "volume": 1, "complete": True}, ts=at)


def test_clean_run_is_valid(tmp_path):
    r = check(_store(tmp_path), **_base())
    assert r["valid"] and r["problems"] == [] and abs(r["buy_hold"][SYM] - 0.10) < 1e-9


def test_missing_minutes_and_price_jumps_block_the_report(tmp_path):
    stats = {SYM: {"minutes": 700, "first": D(1), "last": D(1), "max_jump": 0.9, "max_jump_at": "2024-07-01T03:59"}}
    r = check(_store(tmp_path), **_base(stats=stats))
    assert not r["valid"]
    assert any("minuti" in p for p in r["problems"]) and any("salto" in p for p in r["problems"])


def test_fill_outside_the_hour_and_impossible_loss_block_the_report(tmp_path):
    """Il trade del primo report: comprato a un prezzo da BNB su una moneta da 14 dollari."""
    s = _store(tmp_path)
    _hour(s, "XRP/USDT", T0, "14.1", "14.4")
    s.append("fill", {"at": T0.replace(minute=59).isoformat(), "symbol": "XRP/USDT", "purpose": "entry",
                      "price": "585.34"}, ts=T0)
    s.append("position_closed", {"strategy": "trend_basket", "symbol": "XRP/USDT", "opened_at": T0.isoformat(),
                                 "pnl": "-895.11", "return_pct": "-0.9766"}, ts=T0)
    r = check(s, **_base(final_equity=D("9104.89")))
    assert not r["valid"]
    assert any("fuori dal prezzo" in p for p in r["problems"])
    assert any("impossibile" in p for p in r["problems"])


def test_equity_that_does_not_reconcile_blocks_the_report(tmp_path):
    s = _store(tmp_path)
    s.append("position_closed", {"strategy": "a", "symbol": SYM, "opened_at": T0.isoformat(), "pnl": "-10",
                                 "return_pct": "-0.01"}, ts=T0)
    assert not check(s, **_base(final_equity=D(10000)))["valid"]
    assert check(s, **_base(final_equity=D(9990)))["valid"]


def test_pause_right_after_every_resume_blocks_the_report(tmp_path):
    s = _store(tmp_path)
    for k in range(3):
        t = T0 + timedelta(days=7 * k)
        s.append("resume", {"by": "backtest"}, ts=t)
        s.append("pause", {"by": "risk", "strategy": "trend_basket"}, ts=t + timedelta(hours=4))
    r = check(s, **_base())
    assert not r["valid"] and any("subito dopo la ripresa" in p for p in r["problems"])


def test_missing_funding_blocks_and_partial_funding_warns(tmp_path):
    r = check(_store(tmp_path), **_base(funding_counts={SYM: 0}, oi_counts={SYM: 288}))
    assert not r["valid"] and any("funding" in p for p in r["problems"])
    r = check(_store(tmp_path), **_base(funding_counts={SYM: 3}, oi_counts={SYM: 260}))
    assert r["valid"] and any("open interest" in w for w in r["warnings"])


def test_historical_source_counts_minutes_per_pair():
    def mins(price):
        def gen():
            for i in range(5):
                p = D(price)
                yield Minute(int(T0.timestamp() * 1000) + 60_000 * i, p, p, p, p, D(1), D("0.5"))
        return gen

    src = HistoricalSource({SYM: mins("60000"), "XRP/USDT": mins("0.5")}, {}, {}, {}, Clock(T0),
                           is_active=lambda: False)

    async def go():
        return [ev async for ev in src.events()]

    asyncio.run(go())
    assert src.stats[SYM]["minutes"] == 5 and src.stats["XRP/USDT"]["minutes"] == 5
    assert src.stats[SYM]["max_jump"] == 0 and src.stats["XRP/USDT"]["last"] == D("0.5")


# --- report non valido e periodo tenuto da parte ------------------------------------------


def _trade(opened, ret, strategy="trend_basket", closed=None):
    return {"strategy": strategy, "symbol": SYM, "opened_at": opened, "closed_at": closed or opened,
            "pnl": str(ret * 1000),
            "return_pct": str(ret), "trade_id": f"T-{opened}", "exit_reason": "stop", "fees": "1",
            "quantity": "1", "entry_price": "100", "exit_price": "100"}


class _S:
    name, version, symbols = "trend_basket", "A-v1", (SYM,)


def test_holdout_trades_stay_out_of_the_main_numbers(cfg, tmp_path):
    s = _store(tmp_path)
    s.append("position_closed", _trade("2025-01-10T00:00:00+00:00", 0.02), ts=T0)
    s.append("position_closed", _trade("2026-09-10T00:00:00+00:00", -0.05), ts=T0)
    normal = build_report(s, cfg, [_S()], date(2024, 7, 1), date(2026, 12, 1), date(2025, 7, 1), {})
    before = EventStore(tmp_path / "normale.sqlite3")  # il lancio normale si ferma al 1/9/2026
    before.append("position_closed", _trade("2025-01-10T00:00:00+00:00", 0.02), ts=T0)
    base = build_report(before, cfg, [_S()], date(2024, 7, 1), date(2026, 9, 1), date(2025, 7, 1), {})
    final = build_report(s, cfg, [_S()], date(2024, 7, 1), date(2026, 12, 1), date(2025, 7, 1), {},
                         holdout=date(2026, 9, 1), base=base)
    assert normal["strategies"][0]["overall"]["trades"] == 2
    assert final["strategies"][0]["overall"]["trades"] == 1
    assert final["strategies"][0]["holdout"]["trades"] == 1
    assert "Tenuto da parte" in render_html(final)


def test_final_run_main_numbers_equal_the_normal_run(cfg, tmp_path):
    """Il lancio normale finisce il 1/9/2026: conta i trade chiusi prima. Il verdetto finale deve dare
    gli stessi numeri principali; un trade a cavallo non conta in nessuno dei due periodi."""
    cut = datetime(2026, 9, 1, tzinfo=UTC)
    full = _store(tmp_path)
    normal_store = EventStore(tmp_path / "normale.sqlite3")
    rows = [
        ("position_closed", _trade("2025-01-10T00:00:00+00:00", 0.02), cut - timedelta(days=500)),
        ("equity", {"equity": "10200", "cash": "10200", "strategies": {}}, cut - timedelta(days=500)),
        ("pause", {"by": "risk"}, cut - timedelta(days=10)),
        ("equity", {"equity": "9000", "cash": "9000", "strategies": {}}, cut - timedelta(hours=1)),
        # a cavallo: aperto il 31/8, chiuso il 2/9
        ("position_closed", _trade("2026-08-31T00:00:00+00:00", 0.10, closed="2026-09-02T00:00:00+00:00"),
         cut + timedelta(days=1)),
        ("pause", {"by": "risk"}, cut + timedelta(days=3)),
        ("equity", {"equity": "8000", "cash": "8000", "strategies": {}}, cut + timedelta(days=5)),
        ("position_closed", _trade("2026-09-10T00:00:00+00:00", -0.05), cut + timedelta(days=9)),
    ]
    for kind, payload, ts in rows:
        full.append(kind, payload, ts=ts)
        if ts < cut:
            normal_store.append(kind, payload, ts=ts)
    args = (cfg, [_S()], date(2024, 7, 1))
    normal = build_report(normal_store, *args, date(2026, 9, 1), date(2025, 7, 1), {})
    final = build_report(full, *args, date(2026, 12, 1), date(2025, 7, 1), {}, holdout=date(2026, 9, 1),
                         base=normal)
    assert final["base_mismatch"] == []  # rifatti qui, i numeri prima del taglio sono gli stessi del report salvato
    for k in ("final_equity", "max_drawdown", "pauses"):
        assert final[k] == normal[k], k
    assert final["strategies"][0]["overall"] == normal["strategies"][0]["overall"]
    assert final["strategies"][0]["verdict_before_holdout"] == normal["strategies"][0]["verdict"]
    assert final["strategies"][0]["holdout"]["trades"] == 1 and final["holdout_straddling"] == 1
    assert final["holdout_final_equity"] == 8000
    assert "a cavallo" in render_html(final)


def test_final_report_requires_the_saved_normal_report_and_flags_any_difference(cfg, tmp_path):
    s = _store(tmp_path)
    s.append("position_closed", _trade("2025-01-10T00:00:00+00:00", 0.02), ts=T0)
    args = (cfg, [_S()], date(2024, 7, 1))
    with pytest.raises(ValueError):
        build_report(s, *args, date(2026, 12, 1), date(2025, 7, 1), {}, holdout=date(2026, 9, 1))
    base = build_report(s, *args, date(2026, 9, 1), date(2025, 7, 1), {})
    base["strategies"][0]["overall"]["twin_edge"] = 0.5  # stesso numero di trade e P&L, altro confronto
    final = build_report(s, *args, date(2026, 12, 1), date(2025, 7, 1), {}, holdout=date(2026, 9, 1), base=base)
    assert any("twin_edge" in m for m in final["base_mismatch"])
    assert final["strategies"][0]["overall"]["twin_edge"] == 0.5  # vale il numero salvato


def test_final_verdict_can_only_confirm_or_withdraw_the_live():
    live = {"code": "live", "label": "Al live", "notes": []}
    good = {"trades": 6, "paired": 6, "twin_edge": 0.01}
    assert final_verdict(live, good)["code"] == "live"
    assert final_verdict(live, {"trades": 6, "paired": 6, "twin_edge": -0.01})["code"] == "sospesa"
    assert final_verdict(live, {"trades": 3, "paired": 3, "twin_edge": 0.05})["code"] == "sospesa"
    assert final_verdict(live, {"trades": 8, "paired": 4, "twin_edge": 0.05})["code"] == "sospesa"
    dropped = {"code": "scartata", "label": "Scartata", "notes": []}
    assert final_verdict(dropped, good)["code"] == "scartata"


def test_invalid_report_gives_no_verdict(cfg, tmp_path):
    coherence = {"valid": False, "problems": ["XRP/USDT: salto di prezzo del 99%"], "warnings": [], "buy_hold": {}}
    r = build_report(_store(tmp_path), cfg, [_S()], date(2024, 7, 1), date(2024, 8, 1), date(2025, 7, 1),
                     {"coherence": coherence})
    assert r["strategies"][0]["verdict"]["code"] == "non-valido" and not r["valid"]
    page = render_html(r)
    assert "Report non valido" in page and "salto di prezzo" in page


def test_normal_run_stops_before_the_holdout():
    """Senza --verdetto-finale la fine del backtest non supera il 1 settembre 2026."""
    from agent.backtest.run import HOLDOUT, backtest_end

    today = date(2026, 12, 7)
    assert HOLDOUT == date(2026, 9, 1)
    assert backtest_end(today, None, final=False) == HOLDOUT
    assert backtest_end(today, date(2026, 11, 1), final=False) == HOLDOUT
    assert backtest_end(today, date(2025, 1, 1), final=False) == date(2025, 1, 1)
    assert backtest_end(today, None, final=True) == today


# --- paniere di luglio 2024 ------------------------------------------------------------


def _daily_zip(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(path.with_suffix(".csv").name, buf.getvalue())


def _month(root, base, m, days, low, high, volume):
    f = universe._daily(root, f"{base}USDT", m)
    rows = [[0, low, high, low, high, 1, 0, volume, 1, 0, 0, 0] for _ in range(days)]
    _daily_zip(f.path, rows)


def test_candidates_drop_wrapped_gold_and_leveraged_tokens():
    names = ["BTCUSDT", "WBTCUSDT", "PAXGUSDT", "BTCUPUSDT", "ETHBTC", "LUNAUSDT", "USDT"]
    assert universe.candidates(names) == ["BTC", "LUNA"]


def test_rank_by_june_volume_excluding_pegged_and_recent_coins(tmp_path):
    june, dec = universe.RANK_MONTH, universe.LISTED_MONTH
    _month(tmp_path, "BTC", june, 30, "60000", "71000", "100")
    _month(tmp_path, "BTC", dec, 31, "40000", "44000", "50")
    _month(tmp_path, "USDC", june, 30, "0.999", "1.001", "90")   # agganciata al dollaro
    _month(tmp_path, "USDC", dec, 31, "0.999", "1.001", "90")
    _month(tmp_path, "NOT", june, 30, "0.01", "0.03", "80")      # quotata a maggio 2024
    _month(tmp_path, "DOGE", june, 30, "0.11", "0.16", "10")
    _month(tmp_path, "DOGE", dec, 31, "0.08", "0.11", "5")
    table = universe.rank(tmp_path, ["BTC", "DOGE", "NOT", "USDC", "GONE"])
    assert [r["base"] for r in table] == ["BTC", "USDC", "NOT", "DOGE"]
    assert [r["base"] for r in table if not r["excluded"]] == ["BTC", "DOGE"]
    assert "agganciato" in table[1]["excluded"] and "troppo poco" in table[2]["excluded"]


def test_basket_replaces_todays_coins_only_in_the_backtest_config(cfg):
    out = universe.apply(cfg, {"trend_basket": ["BTC/USDT", "PEPE/USDT"]})
    assert out.strategies["trend_basket"].symbols == ("BTC/USDT", "PEPE/USDT")
    assert out.strategies["funding_squeeze"].symbols == cfg.strategies["funding_squeeze"].symbols
    assert cfg.strategies["trend_basket"].symbols != out.strategies["trend_basket"].symbols


# --- /riprendi e ripresa dopo un riavvio ------------------------------------------------


def test_resume_resets_drawdown_reference(cfg, tmp_path):
    e = Engine(cfg, EventStore(tmp_path / "e.sqlite3"), [SYM], clock=lambda: T0)
    e.portfolio.realized["trend_basket"] = D("-500")
    e.portfolio.cash -= D(500)
    e.portfolio.strategy_paused.add("trend_basket")
    e._roll(T0)
    assert e.portfolio.strategy_peaks["trend_basket"] == D(4000)
    assert e.resume("telegram")
    assert e.portfolio.strategy_peaks["trend_basket"] == D(3500) and e.portfolio.peak_equity == D(9500)
    assert e.portfolio.strategy_paused == set()
    assert not e.resume("telegram")  # gia attivo


def test_after_restart_peaks_before_the_resume_no_longer_count(cfg, tmp_path):
    path = tmp_path / "e.sqlite3"
    s = EventStore(path)
    s.append("equity", {"equity": "12000", "cash": "12000", "strategies": {"trend_basket": "5000"}}, ts=T0)
    s.append("pause", {"by": "risk", "strategy": "trend_basket"}, ts=T0 + timedelta(hours=1))
    s.append("resume", {"by": "telegram", "peak_equity": "9500", "strategy_peaks": {"trend_basket": "3500"}},
             ts=T0 + timedelta(hours=2))
    s.close()
    e = Engine(cfg, EventStore(path), [SYM], clock=lambda: T0 + timedelta(hours=3))
    restore(e)
    assert e.portfolio.peak_equity == D(10000)  # il patrimonio attuale, non i 12.000 di prima della ripresa
    assert e.portfolio.strategy_peaks["trend_basket"] == D(4000)
    assert e.portfolio.strategy_paused == set()


# --- "sono vivo" ----------------------------------------------------------------------


def test_daily_message_once_a_day_after_eight_and_not_again_after_restart(cfg, tmp_path):
    sent = []

    async def notify(text):
        sent.append(text)

    path = tmp_path / "d.sqlite3"
    now = {"t": datetime(2026, 12, 8, 6, 30, tzinfo=UTC)}
    e = Engine(cfg, EventStore(path), [SYM], notify=notify, clock=lambda: now["t"])
    e.daily = DailySummary(e, tz=UTC)

    async def book(t):
        now["t"] = t
        await e.handle(BookTop(SYM, D(100), D(1), D("100.01"), D(1), t))

    asyncio.run(book(datetime(2026, 12, 8, 7, 59, tzinfo=UTC)))
    assert sent == []
    asyncio.run(book(datetime(2026, 12, 8, 8, 0, tzinfo=UTC)))
    asyncio.run(book(datetime(2026, 12, 8, 9, 0, tzinfo=UTC)))
    assert len(sent) == 1
    text = sent[0]
    assert text.startswith("Sono vivo · martedi 8 dicembre, 08:00")
    assert "Stato: attivo" in text and "Patrimonio: 10.000,00 USDT" in text
    assert "Posizioni aperte: nessuna" in text and "qualcosa e fermo" in text
    e.store.close()

    e2 = Engine(cfg, EventStore(path), [SYM], notify=notify, clock=lambda: now["t"])
    e2.daily = DailySummary(e2, tz=UTC)
    asyncio.run(e2.handle(BookTop(SYM, D(100), D(1), D("100.01"), D(1), datetime(2026, 12, 8, 10, tzinfo=UTC))))
    assert len(sent) == 1
    now["t"] = datetime(2026, 12, 9, 8, 5, tzinfo=UTC)
    asyncio.run(e2.handle(BookTop(SYM, D(100), D(1), D("100.01"), D(1), now["t"])))
    assert len(sent) == 2 and "mercoledi 9 dicembre" in sent[1]


def test_daily_message_reports_losses_pauses_and_silent_markets(cfg, tmp_path):
    e = Engine(cfg, _store(tmp_path), [SYM, "ETH/USDT"], clock=lambda: T0)
    e.record("equity", {"equity": "10000", "cash": "10000", "strategies": {}})
    e.record("position_closed", {"pnl": "-25.5", "strategy": "trend_basket", "symbol": SYM})
    e.record("pause", {"by": "risk", "strategy": "trend_basket"})
    e.portfolio.cash -= D("25.5")
    e.portfolio.strategy_paused.add("trend_basket")
    e.state.markets[SYM].healthy, e.state.markets[SYM].last_update = True, T0
    e.state.markets["ETH/USDT"].last_update = T0
    e.state.markets["ETH/USDT"].healthy = False
    text = DailySummary(e, tz=UTC).text(T0 + timedelta(hours=1))
    assert "in pausa: trend_basket" in text
    assert "-25,50 (-0.26%)" in text
    assert "Trade chiusi nelle ultime 24 ore: 1, netto -25,50 USDT" in text
    assert "fermi per ETH" in text and "BTC" not in text.split("Dati di mercato")[1] and "pausa 1" in text


def test_b_v2_report_says_to_weigh_the_verification_period(cfg, tmp_path):
    class B:
        name, version, symbols = "funding_squeeze", "B-v2", (SYM,)

    r = build_report(_store(tmp_path), cfg, [B()], date(2024, 7, 1), date(2024, 8, 1), date(2025, 7, 1), {})
    assert any("periodo di verifica" in n for n in r["strategies"][0]["verdict"]["notes"])


def test_catch_up_gives_strategies_thirty_days_of_funding(cfg, tmp_path):
    """Nel ripasso a PC spento la copia di B riceve 31 giorni di regolamenti, come dal vivo."""
    from agent.catchup import catch_up
    from agent.strategies.funding_squeeze import FundingSqueeze

    asked = []

    class Src:
        async def candles_between(self, sym, interval, start, end):
            out, t = [], start
            while t < end:
                out.append(Candle(sym, "1m", t, D(100), D(100), D(100), D(100), D(1), True))
                t += timedelta(minutes=1)
            return out

        async def candles_before(self, sym, interval, end, limit):
            return []

        async def funding_between(self, sym, start, end):
            asked.append((start, end))
            return []

    e = Engine(cfg, _store(tmp_path), [SYM], strategies=[FundingSqueeze((SYM,))], clock=lambda: T0)
    e.portfolio.positions[("funding_squeeze", SYM)] = type(
        "P", (), {"strategy": "funding_squeeze", "symbol": SYM, "opened_at": T0 - timedelta(days=1),
                  "quantity": D(1), "cost": D(100)})()
    now = T0 + timedelta(hours=10)
    asyncio.run(catch_up(e, Src(), T0, now))
    assert asked and all(end == now and end - start >= timedelta(days=31) for start, end in asked)


def test_basket_is_computed_once_and_reused(tmp_path):
    import json

    from agent.backtest.run import saved_basket

    path = tmp_path / "paniere-2024-07.json"
    assert saved_basket(path, {"trend_basket": 2}) is None
    path.write_text(json.dumps({"strategies": {"trend_basket": ["BTC/USDT", "ETH/USDT"]}}), encoding="utf-8")
    assert saved_basket(path, {"trend_basket": 2})["strategies"]["trend_basket"] == ["BTC/USDT", "ETH/USDT"]
    assert saved_basket(path, {"trend_basket": 3}) is None          # configurazione cambiata: si ricalcola
    assert saved_basket(path, {"trend_basket": 2, "flow_divergence": 3}) is None
    path.write_text("non json", encoding="utf-8")
    assert saved_basket(path, {"trend_basket": 2}) is None


def test_engine_errors_invalidate_the_report(tmp_path):
    s = _store(tmp_path)
    s.append("error", {"where": "engine.handle", "event": "Candle"}, ts=T0)
    r = check(s, **_base())
    assert not r["valid"] and any("errori del motore" in p for p in r["problems"])


def test_reconciliation_counts_partial_sales_of_open_positions(tmp_path):
    """Rilievo M4: meta venduta al target (+50 in cassa), meta ancora aperta (+20 sulla carta)."""
    r = check(_store(tmp_path), **_base(final_equity=D(10070), open_pnl=D(70)))
    assert r["valid"]
    r = check(_store(tmp_path), **_base(final_equity=D(10070), open_pnl=D(20)))  # come prima: non tornava
    assert not r["valid"]


def test_clock_never_goes_back_between_coins_in_the_same_minute():
    """Rilievo L3: prima tutti gli eventi di una moneta, poi l'altra ripartiva dal secondo 0."""
    def mins(price):
        def gen():
            for i in range(3):
                p = D(price)
                yield Minute(int(T0.timestamp() * 1000) + 60_000 * i, p, p * 2, p / 2, p, D(1), D("0.5"))
        return gen
    clock = Clock(T0)
    src = HistoricalSource({SYM: mins("60000"), "XRP/USDT": mins("0.5")}, {}, {}, {}, clock)
    seen = []

    async def go():
        async for _ in src.events():
            seen.append(clock.t)
    asyncio.run(go())
    assert seen == sorted(seen) and len(seen) == 3 * 2 * 9


def test_daily_message_counts_connection_drops_as_episodes_with_their_length(cfg, tmp_path):
    now = {"t": T0}
    base = T0 + timedelta(days=2)  # dopo l'evento del capitale iniziale: il registro e in ordine di tempo
    e = Engine(cfg, _store(tmp_path), [SYM, "ETH/USDT"], clock=lambda: now["t"])

    def at(minutes, symbol, healthy, detail="x"):
        now["t"] = base + timedelta(minutes=minutes)
        e.record("market_status", {"symbol": symbol, "healthy": healthy, "detail": detail})

    at(-30, "*", False, "riconnessione tra 1s (ping timeout)")  # gia giu prima delle 24 ore
    at(-20, "*", True, "connesso")
    for m in range(60):  # una rete giu per un'ora: un tentativo al minuto
        at(10 + m, "*", False, "riconnessione tra 60s (ConnectionClosedError: no close frame received or sent)")
    at(70, "*", True, "connesso")
    at(100, "*", False)
    at(105, "*", True)
    at(110, "SOL/USDT", False)
    at(111, "SOL/USDT", True)
    text = DailySummary(e, tz=UTC).text(base + timedelta(hours=3))
    assert "Connessione ai dati caduta 3 volte, ferma in tutto 1 h 15 min" in text
    assert "Motivo piu frequente: ConnectionClosedError: no close frame received or sent (60 volte)" in text
    # una caduta iniziata prima delle 24 ore e finita dentro conta dal loro inizio
    text = DailySummary(e, tz=UTC).text(base + timedelta(hours=24, minutes=-25))
    assert "Connessione ai dati caduta 3 volte, ferma in tutto 1 h 10 min" in text
    assert "Monete rimaste mute a tratti: SOL" in text and "interrotti" not in text


def test_daily_message_says_what_c1_decided_and_why(cfg, tmp_path):
    e = Engine(cfg, _store(tmp_path), [SYM], clock=lambda: T0)
    e.record("decision", {"strategy": "trend_cassa", "day": "2024-07-01", "symbols": {
        "BTC/USDT": {"wanted": "0", "reason": "sopra SMA nessuna, sigma30 0.0300"},
        "ETH/USDT": {"wanted": "0", "reason": "sopra SMA nessuna, sigma30 0.0400"}}})
    text = DailySummary(e, tz=UTC).text(T0 + timedelta(hours=1))
    assert ("Decisione del 2024-07-01 (trend_cassa): BTC 0% (sopra SMA nessuna), ETH 0% (sopra SMA nessuna) "
            "-> tutto in cassa") in text
