"""Candidato 5 (deviazione e riconquista del supporto): regole su serie fatte a mano, e il giro in ombra."""
import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

from agent.data.binance_live import parse_tickers
from agent.data.source import Candle
from agent.engine import Engine
from agent.events import EventStore
from agent.models import Exit, Intent
import pytest

from agent import shadow as shadow_mod
from agent.shadow import Shadow, choose_basket, entry_for, exit_for
from agent.strategies.support_reclaim import Signal, SupportReclaimParams
from agent.strategies.support_reclaim import SupportReclaim

SOL = "SOL/USDT"
D0 = date(2026, 1, 1)


def day(i):
    return datetime(D0.year, D0.month, D0.day, tzinfo=UTC) + timedelta(days=i)


def cdl(i, close, low=None, high=None, sym=SOL, complete=True, vol="10"):
    c = D(str(close))
    return Candle(sym, "1d", day(i), c, D(str(high)) if high is not None else c,
                  D(str(low)) if low is not None else c, c, D(vol), True, complete)


def base(n=61, price=100):
    """n giorni piatti a `price`, poi il resto lo scrive il test."""
    return [cdl(i, price) for i in range(n)]


def setup_series():
    """Supporto 100 (61 giorni piatti); giorno 61 chiude a 95 con minimo 90 (deviazione); giorno 63 chiude a
    102 (riconquista); giorno 66 minimo 101,5 (entro il 2% sopra 100) e chiusura 104: ritest."""
    cs = base()
    cs += [cdl(61, 95, low=90), cdl(62, 97, low=94), cdl(63, 102, low=96), cdl(64, 106, low=103),
           cdl(65, 108, low=105), cdl(66, 104, low=101.5)]
    return cs


def run_strategy(candles, pos=None):
    st = SupportReclaim((SOL,))
    out = []
    for c in candles:
        out += [(c.open_time.date(), s) for s in st.on_candle(c, lambda _: pos)]
    return st, out


def test_deviation_reclaim_and_retest_give_an_entry_with_stop_and_3r_target():
    st, out = run_strategy(setup_series())
    (d, intent), = out
    assert d == day(66).date() and isinstance(intent, Intent)
    stop = D(90) * D("0.99")
    assert (intent.entry_price, intent.stop_price) == (D(104), stop)
    assert intent.target_price == D(104) + 3 * (D(104) - stop)


def test_support_is_the_lowest_close_from_60_to_11_days_ago():
    cs = base()
    cs[10] = cdl(10, 96)  # 51 giorni prima del giorno 61: dentro la finestra
    cs += [cdl(61, 97, low=95)]  # sotto 100 ma non sotto 96: nessuna deviazione
    st, _ = run_strategy(cs)
    assert st._c[SOL].setup is None
    cs2 = base()
    cs2[55] = cdl(55, 96)  # 6 giorni prima: fuori dalla finestra (da t-60 a t-11)
    cs2 += [cdl(61, 97, low=95)]
    st2, _ = run_strategy(cs2)
    assert st2._c[SOL].setup is not None and st2._c[SOL].setup.support == D(100)


def test_no_reclaim_within_10_days_cancels():
    cs = base() + [cdl(61 + k, 95, low=94) for k in range(11)] + [cdl(72, 102), cdl(73, 104, low=101)]
    _, out = run_strategy(cs)
    assert out == []


def test_close_back_below_support_before_retest_cancels():
    cs = base() + [cdl(61, 95, low=90), cdl(62, 102, low=96), cdl(63, 99, low=98), cdl(64, 104, low=101)]
    _, out = run_strategy(cs)
    assert out == []


def test_stop_more_than_15_percent_away_means_no_trade():
    cs = base() + [cdl(61, 95, low=80), cdl(62, 102, low=96), cdl(63, 104, low=101.5)]
    st, out = run_strategy(cs)
    assert out == [] and st.signals[0].skipped and "15%" in st.signals[0].skipped


def test_exit_after_30_days():
    class Pos:
        opened_at = day(67)
    _, out = run_strategy(base(97), pos=Pos())
    exits = [d for d, s in out if isinstance(s, Exit)]
    assert exits and exits[0] == day(96).date()  # chiusura del giorno 96 = 30 giorni dopo l'apertura del 67


def test_missing_or_incomplete_day_resets_the_history():
    cs = setup_series()
    cs[30] = cdl(30, 100, complete=False)
    _, out = run_strategy(cs)
    assert out == []  # dopo il buco servono di nuovo 61 chiusure consecutive


RISK, EQ = D("0.0075"), D(10000)


def _entry(sig, extra, fee=D(0)):
    return entry_for(sig, setup_series() + extra, EQ, RISK, fee, fee, D("0.15"), D(3))


def test_entry_is_rechecked_at_the_next_open():
    """Codex PR 25 H3: stop e obiettivo dal prezzo d'ingresso vero (apertura del giorno dopo)."""
    st, _ = run_strategy(setup_series())
    sig = st.signals[0]  # chiusura 104, stop 89,1
    assert _entry(sig, []) is None  # l'apertura di domani non c'e ancora
    e = _entry(sig, [cdl(67, 100)])
    assert (e["entry"], e["stop"], e["target"]) == (D(100), sig.stop, D(100) + 3 * (D(100) - sig.stop))
    assert e["quantity"] * (D(100) - sig.stop) == D(75)  # 0,75% di 10.000 allo stop
    assert "15%" in _entry(sig, [cdl(67, 106)])["skipped"]  # 106 -> 89,1 = 15,9%
    assert "sotto lo stop" in _entry(sig, [cdl(67, 85)])["skipped"]
    assert "non valutabile" in _entry(sig, [cdl(68, 100)])["skipped"]  # manca il giorno d'ingresso


def test_entry_never_buys_more_than_the_theoretical_capital():
    """Codex PR 25 H4: stop a 90 e apertura 90,10 non comprano 24.000 USDT con 10.000 di capitale."""
    sig = Signal(SOL, day(66).date(), D(91), D("90.9"), D("90.1"), D(90), D(91), None)
    e = entry_for(sig, [cdl(67, "90.10")], EQ, RISK, D("0.001"), D("0.001"), D("0.15"), D(3))
    assert e["quantity"] * e["entry"] * (1 + D("0.001")) <= EQ
    assert e["risk_amount"] < EQ * RISK  # meno del rischio pieno, perche il capitale finisce prima


def _pos(entry="100", stop="90", target="130", day_=67):
    return {"entry_day": day(day_).date().isoformat(), "entry": D(entry), "stop": D(stop), "target": D(target),
            "quantity": D(10), "fee_in": D(0), "fee_out": D(0)}


def test_exit_rules_open_gap_first_then_stop_before_target():
    """Codex PR 25 M6: un'apertura sopra l'obiettivo e l'obiettivo, anche se dopo il minimo va sotto lo stop."""
    pos = _pos()
    assert exit_for(pos, [cdl(67, 100), cdl(68, 135, low=85)], 30)["reason"].startswith("obiettivo")
    assert exit_for(pos, [cdl(67, 100), cdl(68, 135, low=85)], 30)["exit"] == D(135)
    assert exit_for(pos, [cdl(67, 100), cdl(68, 80, high=140)], 30)["exit"] == D(80)  # apre sotto lo stop
    both = exit_for(pos, [cdl(67, 100), cdl(68, 100, low=85, high=140)], 30)
    assert (both["exit"], both["reason"]) == (D(90), "stop")  # stesso giorno: prima lo stop
    flat = [cdl(67 + k, 105) for k in range(30)]
    assert exit_for(pos, flat[:29], 30) is None
    out = exit_for(pos, flat, 30)
    assert (out["exit_day"], out["reason"]) == (day(96).date().isoformat(), "30 giorni")


def test_missing_day_inside_the_trade_is_not_scored():
    """Codex PR 25 M5: un giorno mancante non nasconde uno stop: trade non valutabile."""
    out = exit_for(_pos(), [cdl(67, 100), cdl(69, 100)], 30)
    assert out["pnl"] is None and "non valutabile" in out["reason"]


def test_basket_rule_excludes_pegged_and_short_history():
    pairs = {"AAA/USDT": "1000", "USDC/USDT": "999999", "BBB/USDT": "10", "NEW/USDT": "5000", "WBTC/USDT": "8000"}
    daily = {}
    for p, vol in pairs.items():
        n = 20 if p == "NEW/USDT" else 70
        if p == "USDC/USDT":
            daily[p] = [cdl(i, 1, sym=p, vol=vol) for i in range(n)]
        else:
            daily[p] = [cdl(i, 100 + (i % 9), low=95, high=112, sym=p, vol=vol) for i in range(n)]
    rows = choose_basket(day(70).date(), {}, daily, size=10)
    assert [r["pair"] for r in rows] == ["AAA/USDT", "BBB/USDT"]


def test_tickers_parsed_per_quote():
    rows = [{"symbol": "BTCUSDT", "quoteVolume": "123.4"}, {"symbol": "ETHBTC", "quoteVolume": "9"}]
    assert parse_tickers(rows) == {"BTC/USDT": D("123.4")}


def _shadow(cfg, tmp_path, data, sent=None, name="ev.sqlite3", start=66, pairs=(SOL,)):
    async def history(pair, interval, limit):
        return [replace(c, symbol=pair) for c in data["n"]]

    async def tickers(quote="USDT"):
        return {SOL: D(1)}

    async def note(t):
        if sent is not None:
            sent.append(t)

    c = replace(cfg, risk=replace(cfg.risk, risk_per_trade=RISK))
    e = Engine(c, EventStore(tmp_path / name), [SOL], strategies=[], notify=note)
    if start is not None:
        e.record("shadow_started", {"day": day(start).date().isoformat(), "version": "C5-v1"})
        e.record("shadow_basket", {"month": "2026-03-01", "pairs": list(pairs), "effective_from": "2026-03-01"})
    return e, Shadow(e, history, tickers)


def test_shadow_day_records_setup_entry_and_close_once_and_survives_restart(cfg, tmp_path):
    series = setup_series()
    st, _ = run_strategy(series)
    sig = st.signals[0]
    data = {"n": series}
    sent = []
    e, sh = _shadow(cfg, tmp_path, data, sent)
    # l'ombra parte il giorno del ritest (giorno 66): il setup conta, ingresso all'apertura del 67
    r = asyncio.run(sh.run_day(day(67).date()))
    assert len(r["setups"]) == 1 and r["entries"] == [] and r["complete"]
    assert any("ritest" in m for m in sent)
    data["n"] = series + [cdl(67, 104, high=105)]
    r = asyncio.run(sh.run_day(day(68).date()))
    (ent,) = r["entries"]
    assert ent["entry"] == D(104) and ent["target"] == D(104) + 3 * (D(104) - sig.stop)
    assert any("avrebbe comprato" in m for m in sent)
    data["n"] += [cdl(68, 110, high=ent["target"] + 1)]
    r = asyncio.run(sh.run_day(day(69).date()))
    (out,) = r["closed"]
    assert out["reason"] == "obiettivo" and D("2.9") < out["r"] < 3  # 3R meno le fee, sul rischio registrato
    n_sent = len(sent)
    e.store.close()
    e2, sh2 = _shadow(cfg, tmp_path, data, sent, start=None)
    r = asyncio.run(sh2.run_day(day(70).date()))  # dopo un riavvio: niente doppioni
    assert r["setups"] == r["entries"] == r["closed"] == [] and len(sent) == n_sent
    assert e2.portfolio.positions == {} and e2.portfolio.cash == cfg.initial_equity  # nessun capitale toccato


def test_a_normal_stop_is_minus_one_r_with_fees(cfg, tmp_path):
    """Codex PR 25 L1: il rischio dell'ingresso comprende le fee: uno stop pieno vale -1R."""
    data = {"n": setup_series() + [cdl(67, 104), cdl(68, 100, low=80)]}
    c = replace(cfg, costs=replace(cfg.costs, maker_fee=D("0.001"), taker_fee=D("0.001")))
    e, sh = _shadow(c, tmp_path, data)
    r = asyncio.run(sh.run_day(day(69).date()))
    (out,) = r["closed"]
    assert out["reason"] == "stop" and abs(out["r"] + 1) < D("1e-9")


def test_only_one_theoretical_trade_per_coin_at_a_time(cfg, tmp_path):
    """Codex PR 25 H4: un secondo ritest mentre il primo trade teorico e aperto non e un altro trade."""
    sigs = [Signal(SOL, day(66).date(), D(100), D(90), D(104), D("89.1"), D(150), None),
            Signal(SOL, day(70).date(), D(100), D(90), D(104), D("89.1"), D(150), None)]

    class Fake:
        version = "C5-v1"
        p = SupportReclaimParams()

        def __init__(self, pairs):
            self.signals = []

        def warmup(self, candles):
            self.signals = list(sigs)

    data = {"n": setup_series() + [cdl(67 + k, 104) for k in range(6)]}
    e, sh = _shadow(cfg, tmp_path, data)
    sh.strategy_cls = Fake
    r = asyncio.run(sh.run_day(day(73).date()))
    assert [x["skipped"] for x in r["setups"]] == [None, "trade teorico gia aperto sulla moneta"]
    assert len(r["entries"]) == 1


def test_missing_data_means_retry_not_a_finished_day(cfg, tmp_path):
    """Codex PR 25 M2: una moneta senza storico: il giro non si segna fatto."""
    e, sh = _shadow(cfg, tmp_path, {"n": setup_series()})

    async def broken(pair, interval, limit):
        raise TimeoutError
    sh.history = broken
    r = asyncio.run(sh.run_day(day(67).date()))
    assert not r["complete"] and not sh.done(day(67).date())


def test_a_basket_is_not_saved_when_the_data_does_not_arrive(cfg, tmp_path):
    e, sh = _shadow(cfg, tmp_path, {"n": []}, start=None)

    async def tickers(quote="USDT"):
        return {f"C{i}/USDT": D(100 - i) for i in range(20)}

    async def broken(pair, interval, limit):
        raise TimeoutError
    sh.tickers, sh.history = tickers, broken
    with pytest.raises(RuntimeError):
        asyncio.run(sh.basket(day(67).date()))
    assert list(e.store.iter("shadow_basket")) == []


def test_unsent_messages_are_sent_again(cfg, tmp_path):
    """Codex PR 25 M7: un setup registrato senza messaggio (PC spento in mezzo) si rimanda."""
    sent = []
    e, sh = _shadow(cfg, tmp_path, {"n": []}, sent)
    e.record("shadow_setup", {"key": "SOL/USDT|2026-03-08", "symbol": SOL, "support": D(100), "stop": D(89),
                              "skipped": None})
    asyncio.run(sh._send_pending())
    asyncio.run(sh._send_pending())
    assert len(sent) == 1 and "ritest" in sent[0]


class _Stop(BaseException):
    pass


def test_a_shadow_failure_never_escapes_the_loop(cfg, tmp_path, monkeypatch):
    """Codex PR 25 H2: anche un errore fuori dal giro (lettura del registro) resta nell'ombra."""
    e, sh = _shadow(cfg, tmp_path, {"n": []})
    waits = []

    def boom(day_):
        raise RuntimeError("registro illeggibile")
    sh.done = boom

    async def sleep(sec):
        waits.append(sec)
        if len(waits) == 2:
            raise _Stop
    monkeypatch.setattr(shadow_mod.asyncio, "sleep", sleep)
    with pytest.raises(_Stop):
        asyncio.run(sh.run(clock=lambda: day(67) + timedelta(hours=1)))
    assert waits == [shadow_mod.RETRY.total_seconds()] * 2


def test_setups_before_the_shadow_started_or_outside_the_basket_do_not_count(cfg, tmp_path):
    data = {"n": setup_series()}
    e, sh = _shadow(cfg, tmp_path, data, start=80)
    assert asyncio.run(sh.run_day(day(81).date()))["setups"] == []
    e2, sh2 = _shadow(cfg, tmp_path, data, name="ev2.sqlite3", start=60, pairs=("ETH/USDT",))
    assert [x for x in asyncio.run(sh2.run_day(day(67).date()))["setups"] if x["symbol"] == SOL] == []
    # paniere di marzo scelto solo il 9 marzo: il ritest dell'8 (giorno 66) non conta
    e4, sh4 = _shadow(cfg, tmp_path, data, name="ev4.sqlite3", start=None)
    e4.record("shadow_started", {"day": day(60).date().isoformat(), "version": "C5-v1"})
    e4.record("shadow_basket", {"month": "2026-03-01", "pairs": [SOL], "effective_from": day(67).date().isoformat()})
    assert asyncio.run(sh4.run_day(day(67).date()))["setups"] == []
