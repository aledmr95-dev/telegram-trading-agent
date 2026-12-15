"""Backtest di sviluppo del candidato 7 (C7-v1, rottura e retest dei livelli settimanali): backtest_c7.bat.

Stesse regole e stesse funzioni della prova congelata: `WeeklyRetest` (segnali, nell'impronta), `macro_calendar`
(finestre FOMC, CPI, NFP, nell'impronta) e `rotating_basket` (paniere del giorno, lo stesso di C3, nell'impronta).
Le scelte del backtest sono scritte in [backtest_c7] del registro prove prima di qualsiasi corsa:
- dati: candele giornaliere dell'archivio pubblico di Binance (file mensili 1d) dal 1/1/2019 per il paniere, come
  C3; candele da 1 ora (file mensili 1h) dal 1/11/2019 delle monete che entrano fra le prime 11 del paniere in
  almeno un giorno dello sviluppo (l'undicesima serve a togliere una moneta alla volta) e di BTC; sviluppo dal
  1/1/2020 al 31/8/2026; i mesi tenuti da parte non si scaricano ne si leggono;
- paniere: per una candela di retest del giorno D, il paniere alla chiusura di D-1 (C3: classifica del giorno t);
- un'ora alla volta, in quest'ordine: (1) trade aperti sulla candela dell'ora: apertura sotto lo stop = uscita
  all'apertura, minimo allo stop o sotto = uscita allo stop (lo stop prima degli obiettivi); poi meta all'obiettivo
  1,5R (all'apertura se gia sopra), con lo stop a pareggio dalla candela dopo; poi il resto all'obiettivo finale;
  poi l'uscita alla chiusura della candela che finisce 24 ore dopo l'ingresso (o la prima dopo); (2) ingressi alla
  chiusura dei retest validi dell'ora, monete in ordine alfabetico; (3) patrimonio con le chiusure;
- costi: fee per lato (10 e 25 bp) e mezzo spread a ogni esecuzione (1 bp BTC ed ETH, 2 bp le altre);
- Risk Manager attuale: 0,75% del patrimonio perso allo stop (fee comprese), mai oltre la cassa, rischio aperto
  al massimo 4%, obiettivo (1,5R) almeno 6 volte i costi, una posizione per moneta; al massimo 2 posizioni aperte
  e 2 nuovi trade al giorno (UTC, giorno dell'ingresso); una moneta rientra dopo che il suo trade e chiuso;
- conto da solo, come dal vivo con i conti separati: pausa per drawdown (10% della strategia; 15% del portafoglio,
  sullo stesso patrimonio) con ripresa il lunedi come negli altri backtest (dal vivo /riprendi); limite giornaliero
  (3%) fino a mezzanotte UTC e settimanale (6%) fino a lunedi, che fermano i nuovi ingressi;
- una moneta senza candele per 72 ore con un trade aperto: uscita all'ultima chiusura, contata.
Limiti dichiarati: candele da 1 ora, non minuti (dentro l'ora lo stop si assume prima degli obiettivi; dal vivo
l'ingresso e un ordine al prezzo del momento, qui la chiusura piu mezzo spread); un'ora mancante non si inventa.
Ogni lancio scrive nel registro dei lanci e nel report l'impronta di C7-v1, quella di questo file e quella della
tabella [backtest_c7].
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import json
import sys
import webbrowser
from array import array
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from ..config import load_config
from ..data.source import Candle
from ..strategies.rotating_basket import BASKET_SIZE
from ..strategies.weekly_retest import Signal, WeeklyRetest
from . import slow
from .c3 import daily_rankings, load_daily
from .c3 import fetch as fetch_daily
from .c5 import MissingFiles, basket_benchmark
from .data import ARCHIVE, Remote, _ms, _rows, _to_dt, download, months
from .source import default_spread

HOURLY_FROM = date(2019, 11, 1)  # 720 ore e 4 settimane prima del 1/1/2020
TRIAL = "C7-v1"
D0 = Decimal(0)
HOUR = timedelta(hours=1)
NAN = float("nan")
MUTE_HOURS = 72
BTC = "BTC/USDT"


def rules_digest(reg: dict) -> dict:
    code = Path(__file__).read_bytes().replace(b"\r\n", b"\n")
    table = json.dumps(reg.get("backtest_c7"), sort_keys=True, ensure_ascii=False, default=str).encode()
    return {"c7_py": hashlib.sha256(code).hexdigest(), "backtest_c7": hashlib.sha256(table).hexdigest()}


# --- dati ----------------------------------------------------------------------------------------

def hourly_file(root: Path, symbol: str, m: date) -> Remote:
    url = f"{ARCHIVE}/spot/monthly/klines/{symbol}/1h/{symbol}-1h-{m:%Y-%m}.zip"
    return Remote(url, root / url.removeprefix(ARCHIVE + "/"), optional=True)


def coins_for(rank: dict[date, list[str]], start: date, end: date) -> list[str]:
    """Monete fra le prime 11 della classifica in almeno un giorno che serve allo sviluppo, piu BTC."""
    out = {BTC}
    t = start - timedelta(days=1)
    while t < end:
        out |= set(rank.get(t, [])[:BASKET_SIZE + 1])
        t += timedelta(days=1)
    return sorted(out)


def plan_hourly(root: Path, pairs: list[str], available: dict[str, list[date]], end: date) -> list[Remote]:
    if end > slow.HOLDOUT:
        raise slow.HoldoutError(f"fine {end} oltre il {slow.HOLDOUT}: i mesi tenuti da parte restano chiusi")
    wanted = set(months(HOURLY_FROM, end))
    out = []
    for p in pairs:
        sym = p.replace("/", "")
        out += [hourly_file(root, sym, m) for m in available.get(sym, []) if m in wanted]
    return out


@dataclass
class Hourly:
    """Candele orarie compatte di una moneta: indice = ore dall'inizio, NaN se l'ora manca."""
    o: array
    h: array
    lo: array
    c: array

    def has(self, i: int) -> bool:
        return 0 <= i < len(self.c) and self.c[i] == self.c[i]


def load_hourly(root: Path, pair: str, end: date) -> list[Candle]:
    sym, rows = pair.replace("/", ""), {}
    for m in months(HOURLY_FROM, end):
        f = hourly_file(root, sym, m)
        if not f.path.exists():
            continue
        for r in _rows(f.path):
            t = _to_dt(_ms(r[0]))  # dal 2025 l'archivio usa i microsecondi: _ms li riporta a millisecondi
            if t.date() >= end:
                continue
            rows[t] = Candle(pair, "1h", t, Decimal(r[1]), Decimal(r[2]), Decimal(r[3]), Decimal(r[4]),
                             Decimal(r[5]), True)
    return [rows[t] for t in sorted(rows)]


def compact(cs: list[Candle], t0: datetime, n: int) -> Hourly:
    arrs = [array("d", [NAN]) * n for _ in range(4)]
    for c in cs:
        i = int((c.open_time - t0) / HOUR)
        if 0 <= i < n:
            arrs[0][i], arrs[1][i], arrs[2][i], arrs[3][i] = (float(c.open), float(c.high), float(c.low),
                                                             float(c.close))
    return Hourly(*arrs)


def _d(x: float) -> Decimal:
    return Decimal(repr(x))


# --- simulazione -----------------------------------------------------------------------------------

@dataclass
class Pos:
    pair: str
    sig: Signal
    at: datetime
    fill: Decimal
    qty: Decimal          # ancora aperta
    qty0: Decimal
    risk: Decimal         # perdita allo stop, fee comprese
    cost: Decimal         # pagato, fee comprese
    got: Decimal = D0     # incassato, fee comprese
    half_done: bool = False
    be_from: int | None = None  # indice dell'ora da cui vale lo stop a pareggio
    last_seen: int = 0


@dataclass
class Sim:
    navs: list[tuple[date, float]] = field(default_factory=list)
    exposure: dict[date, float] = field(default_factory=dict)
    trades: list[dict] = field(default_factory=list)
    skipped: dict[str, int] = field(default_factory=dict)
    pauses: int = 0
    locks: int = 0
    problems: list[str] = field(default_factory=list)
    final: float = 0.0


def simulate(hourly: dict[str, Hourly], t0: datetime, signals: dict[int, list[Signal]],
             baskets: dict[date, list[str]], start: date, end: date, cost_bp: int, cfg,
             params=None) -> Sim:
    p = params or WeeklyRetest().p
    fee = Decimal(cost_bp) / 10_000
    r = cfg.risk
    half = {x: default_spread(x) / 2 for x in hourly}
    cash = Decimal(cfg.initial_equity)
    open_: dict[str, Pos] = {}
    last: dict[str, Decimal] = {}
    sim = Sim()
    realized = D0
    peak = week_start = day_start = cash
    paused = day_locked = week_locked = False
    trades_day: dict[date, int] = {}
    day_exposure: list[float] = []

    def nav() -> Decimal:
        return cash + sum((q.qty * last.get(q.pair, q.fill) for q in open_.values()), D0)

    def skip(why: str) -> None:
        sim.skipped[why] = sim.skipped.get(why, 0) + 1

    def sell(q: Pos, qty: Decimal, px: Decimal) -> None:
        nonlocal cash
        fill = px * (1 - half[q.pair])
        got = qty * fill * (1 - fee)
        cash += got
        q.got += got
        q.qty -= qty

    def close(q: Pos, px: Decimal, when: datetime, why: str) -> None:
        nonlocal realized
        sell(q, q.qty, px)
        pnl = q.got - q.cost
        realized += pnl
        s = q.sig
        sim.trades.append({"pair": q.pair, "kind": s.kind, "entry_at": q.at.isoformat(), "exit_at": when.isoformat(),
                           "entry": float(q.fill), "stop": float(s.stop), "t1": float(s.t1), "t2": float(s.t2),
                           "half": q.half_done, "reason": why, "pnl": float(pnl),
                           "r": float(pnl / q.risk) if q.risk > 0 else 0.0, "rsi": s.rsi,
                           "volume_ratio": float(s.volume_ratio)})
        del open_[q.pair]

    first = int((datetime(start.year, start.month, start.day, tzinfo=UTC) - t0) / HOUR)
    stop_at = int((datetime(end.year, end.month, end.day, tzinfo=UTC) - t0) / HOUR)
    for i in range(first, stop_at):
        t = t0 + i * HOUR
        if t.hour == 0:
            eq = nav()
            if day_exposure:
                sim.exposure[(t - HOUR).date()] = sum(day_exposure) / len(day_exposure)
                day_exposure = []
            sim.navs.append((t.date(), float(eq)))
            day_start, day_locked = eq, False
            if t.weekday() == 0:
                week_start, week_locked = eq, False
                if paused:
                    paused, peak = False, eq
                    sim.pauses += 1
        # 1. trade aperti
        for q in sorted(open_.values(), key=lambda x: x.pair):
            hq = hourly[q.pair]
            if not hq.has(i):
                if i - q.last_seen >= MUTE_HOURS:
                    close(q, last[q.pair], t, f"moneta muta {MUTE_HOURS} ore: uscita all'ultima chiusura")
                continue
            q.last_seen = i
            o, hi, lo, c = _d(hq.o[i]), _d(hq.h[i]), _d(hq.lo[i]), _d(hq.c[i])
            s = q.sig
            stop = s.entry if (q.be_from is not None and i >= q.be_from) else s.stop
            if o <= stop:
                close(q, o, t, "stop a pareggio (apertura sotto)" if stop == s.entry else "stop (apertura sotto)")
                continue
            if lo <= stop:
                close(q, stop, t, "stop a pareggio" if stop == s.entry else "stop")
                continue
            if not q.half_done and hi >= s.t1:
                sell(q, q.qty0 / 2, max(s.t1, o))
                q.half_done, q.be_from = True, i + 1
            if q.half_done and hi >= s.t2:
                close(q, max(s.t2, o), t, "obiettivo finale")
                continue
            if t + HOUR >= q.at + timedelta(hours=p.max_hold_hours):
                close(q, c, t, "24 ore")
        # 2. ingressi alla chiusura dei retest di quest'ora
        for s in signals.get(i, ()):
            if s.skipped:
                skip(s.skipped)
                continue
            if s.pair not in baskets.get(s.candle.date() - timedelta(days=1), []):
                skip("fuori dal paniere del giorno")
                continue
            if s.pair in open_:
                skip("trade gia aperto sulla moneta")
                continue
            if len(open_) >= p.max_positions:
                skip("gia 2 posizioni aperte")
                continue
            day = s.at.date()
            if trades_day.get(day, 0) >= p.max_trades_day:
                skip("gia 2 trade oggi")
                continue
            for x, hx in hourly.items():  # patrimonio alla chiusura dell'ora, prima di comprare
                if hx.has(i):
                    last[x] = _d(hx.c[i])
            eq = nav()
            peak = max(peak, eq)
            if paused or eq <= peak * (1 - r.strategy_drawdown) or eq <= peak * (1 - r.portfolio_drawdown):
                paused = True
                skip("in pausa per drawdown (ripresa il lunedi)")
                continue
            if day_locked or eq <= day_start * (1 - r.daily_loss):
                sim.locks += 0 if day_locked else 1
                day_locked = True
                skip("perdita giornaliera oltre il limite")
                continue
            if week_locked or eq <= week_start * (1 - r.weekly_loss):
                sim.locks += 0 if week_locked else 1
                week_locked = True
                skip("perdita settimanale oltre il limite")
                continue
            entry = s.entry
            fill, stop_fill = entry * (1 + half[s.pair]), s.stop * (1 - half[s.pair])
            if s.t1 - entry < r.min_reward_cost_ratio * (entry * fee + s.t1 * fee):
                skip("obiettivo troppo vicino rispetto ai costi")
                continue
            per_unit = fill - stop_fill + fill * fee + stop_fill * fee
            qty = eq * r.risk_per_trade / per_unit
            if qty * fill * (1 + fee) > cash:
                qty = max(cash, D0) / (fill * (1 + fee))
            risk = qty * per_unit
            if qty <= 0 or qty * fill < 5:
                skip("cassa insufficiente")
                continue
            # Il rischio di un trade resta intero anche dopo la vendita di meta (prudente; con 2 posizioni allo 0,75%
            # il tetto del 4% non si raggiunge comunque).
            if sum((q.risk for q in open_.values()), D0) + risk > eq * r.max_open_risk:
                skip("rischio aperto oltre il limite")
                continue
            paid = qty * fill * (1 + fee)
            cash -= paid
            open_[s.pair] = Pos(s.pair, s, s.at, fill, qty, qty, risk, paid, last_seen=i)
            trades_day[day] = trades_day.get(day, 0) + 1
        # 3. chiusure dell'ora
        for x, hx in hourly.items():
            if hx.has(i):
                last[x] = _d(hx.c[i])
        eq = nav()
        peak = max(peak, eq)
        # Pausa e limiti valutati ogni ora sul patrimonio di chiusura, come fa il motore dal vivo, e non solo quando
        # arriva un segnale: cosi la pausa parte quando il drawdown c'e e la ripresa del lunedi arriva in tempo, e una
        # perdita oltre il limite blocca la giornata anche se poi rientra.
        if not paused and (eq <= peak * (1 - r.strategy_drawdown) or eq <= peak * (1 - r.portfolio_drawdown)):
            paused = True
        if not day_locked and eq <= day_start * (1 - r.daily_loss):
            sim.locks += 1
            day_locked = True
        if not week_locked and eq <= week_start * (1 - r.weekly_loss):
            sim.locks += 1
            week_locked = True
        if cash < -Decimal("0.01"):
            sim.problems.append(f"{t}: cassa negativa")
        day_exposure.append(float((eq - cash) / eq) if eq > 0 else 0.0)
    final = nav()
    if day_exposure:
        sim.exposure[end - timedelta(days=1)] = sum(day_exposure) / len(day_exposure)
    sim.navs.append((end, float(final)))
    sim.final = float(final)
    open_pnl = sum((q.got + q.qty * last.get(q.pair, q.fill) - q.cost for q in open_.values()), D0)
    if abs(final - Decimal(cfg.initial_equity) - realized - open_pnl) > Decimal("0.01"):
        sim.problems.append("il patrimonio finale non torna con i profitti realizzati e aperti")
    for q in open_.values():
        sim.trades.append({"pair": q.pair, "kind": q.sig.kind, "entry_at": q.at.isoformat(), "exit_at": None,
                           "reason": "aperto alla fine", "pnl": None, "r": None})
    return sim


def closed(trades: list[dict]) -> list[dict]:
    return [t for t in trades if t.get("exit_at")]


def prepare(load, pairs: list[str], t0: datetime, start: date, end: date, progress=print
            ) -> tuple[dict[str, Hourly], dict[int, list[Signal]]]:
    """Una moneta alla volta: retest con la strategia congelata, poi le candele in forma compatta (le liste di
    candele di tutte le monete insieme non starebbero in memoria). Segnali per ora della candela di retest."""
    strat = WeeklyRetest()
    btc_candles = load(BTC)
    btc = {c.open_time: c.close for c in btc_candles}
    lo = datetime(start.year, start.month, start.day, tzinfo=UTC)
    hi = datetime(end.year, end.month, end.day, tzinfo=UTC)
    n = int((hi - t0) / HOUR)
    hourly: dict[str, Hourly] = {}
    out: dict[int, list[Signal]] = {}
    for k, pair in enumerate(sorted(set(pairs) | {BTC})):
        cs = btc_candles if pair == BTC else load(pair)
        if not cs:
            continue
        for s in strat.signals(pair, cs, btc):
            if lo <= s.candle < hi:
                out.setdefault(int((s.candle - t0) / HOUR), []).append(s)
        hourly[pair] = compact(cs, t0, n)
        if k % 10 == 9:
            progress(f"  retest calcolati su {k + 1} monete")
    for v in out.values():
        v.sort(key=lambda s: s.pair)
    return hourly, out


def baskets_without(rank: dict[date, list[str]], excluded: frozenset[str]) -> dict[date, list[str]]:
    return {t: [x for x in r if x not in excluded][:BASKET_SIZE] for t, r in rank.items()}


def verdict(m10: dict, m25: dict, bench10: dict, loo: dict[str, dict], trades10: list[dict], windows: list[dict],
            min_trades: int, valid: bool, full: bool) -> dict:
    done = closed(trades10)
    avg_r = sum(t["r"] for t in done) / len(done) if done else None
    worst = min(loo.items(), key=lambda kv: kv[1]["total_return"]) if loo else None
    wf_ok, wf_detail = slow.walk_forward_check(windows)
    checks = [
        (f"Almeno {min_trades} trade nel periodo di sviluppo (altrimenti non giudicabile)", len(done) >= min_trades,
         f"{len(done)} trade chiusi"),
        ("Profitto netto positivo a 10 bp per lato", m10["total_return"] > 0, f"{m10['total_return']:+.1%} in tutto"),
        ("A 25 bp per lato perde al massimo il 3% l'anno", m25["cagr"] >= -slow.MAJOR_LOSS_25,
         f"{m25['cagr']:+.1%} l'anno"),
        ("Sharpe piu alto del benchmark", m10["sharpe"] > bench10["sharpe"],
         f"{m10['sharpe']:.2f} contro {bench10['sharpe']:.2f}"),
        ("Drawdown piu basso del benchmark", m10["max_dd"] < bench10["max_dd"],
         f"{m10['max_dd']:.1%} contro {bench10['max_dd']:.1%}"),
        ("Togliendo una moneta alla volta (ogni moneta con almeno un trade), nessuna versione negativa a 10 bp",
         all(m["total_return"] >= 0 for m in loo.values()),
         f"{len(loo)} versioni; la peggiore senza {worst[0].split('/')[0]}: {worst[1]['total_return']:+.1%}"
         if worst else "nessuna moneta con trade"),
        ("Come dice la teoria: i retest dei livelli rotti rendono in media (R medio positivo a 10 bp)",
         avg_r is not None and avg_r > 0, "n.d." if avg_r is None else f"R medio {avg_r:+.2f}"),
        (f"Anno per anno: sopra il benchmark in almeno {slow.WF_MIN_WINS} finestre su {slow.WF_WINDOWS}, "
         "e ancora davanti senza l'anno migliore", wf_ok, wf_detail),
    ]
    if not valid:
        return {"passed": False, "label": "NON VALIDO: controlli di coerenza falliti", "checks": checks}
    if not full:
        return {"passed": False, "label": "periodo parziale: solo diagnostica, nessun giudizio", "checks": checks}
    if len(done) < min_trades:
        return {"passed": False, "label": f"non giudicabile: meno di {min_trades} trade (resta solo in ombra)",
                "checks": checks}
    passed = all(ok for _, ok, _ in checks)
    return {"passed": passed, "label": "supera le soglie di sviluppo" if passed else "non supera le soglie",
            "checks": checks}


def run_all(cfg, daily: dict[str, list[Candle]], load, pairs: list[str], start: date, end: date,
            min_trades: int, progress=print) -> dict:
    progress(f"Classifiche giornaliere su {len(daily)} monete")
    rank = daily_rankings(daily, end)
    baskets = baskets_without(rank, frozenset())
    keep = {x for r in rank.values() for x in r[:BASKET_SIZE + 1]}
    daily = {x: cs for x, cs in daily.items() if x in keep}
    t0 = datetime(HOURLY_FROM.year, HOURLY_FROM.month, HOURLY_FROM.day, tzinfo=UTC)
    progress(f"Retest su {len(pairs)} monete (candele da 1 ora)")
    hourly, signals = prepare(load, pairs, t0, start, end, progress)
    problems = [f"{t}: paniere di {len(b)} monete" for t, b in baskets.items()
                if start - timedelta(days=1) <= t < end and len(b) < BASKET_SIZE]
    missing = sorted({x for t, b in baskets.items() if start - timedelta(days=1) <= t < end for x in b} - set(hourly))
    problems += [f"{x}: nel paniere ma senza candele orarie" for x in missing]
    runs = {}
    for bp in slow.COSTS_BP:
        progress(f"C7-v1: corsa a {bp} bp per lato")
        runs[bp] = simulate(hourly, t0, signals, baskets, start, end, bp, cfg)
    s10, s25 = runs[10], runs[25]
    m10, m25 = slow.nav_metrics(s10.navs), slow.nav_metrics(s25.navs)
    days = [d for d, _ in s10.navs]
    avg = sum(s10.exposure.values()) / len(s10.exposure) if s10.exposure else 0.0
    monthly = {t + timedelta(days=1): b for t, b in baskets.items() if (t + timedelta(days=1)).day == 1}
    bench = basket_benchmark(daily, monthly, days, avg, 10 / 10_000, float(cfg.initial_equity))
    bench_lag = basket_benchmark(daily, monthly, days, slow.lagged_shares(s10.exposure), 10 / 10_000,
                                 float(cfg.initial_equity))
    traded = sorted({t["pair"] for t in s10.trades})
    loo = {}
    for k, pair in enumerate(traded):
        progress(f"C7-v1: senza {pair.split('/')[0]} ({k + 1}/{len(traded)})")
        loo[pair] = slow.nav_metrics(simulate(hourly, t0, signals, baskets_without(rank, frozenset({pair})),
                                              start, end, 10, cfg).navs)
    windows = slow.walk_forward(s10.navs, bench_lag)
    all_problems = problems + s10.problems + s25.problems
    bm = slow.nav_metrics(bench)
    found = sum(len(v) for v in signals.values())
    return {"runs": runs, "metrics": {10: m10, 25: m25}, "bench": bench, "bench_metrics": bm, "avg_invested": avg,
            "loo": loo, "windows": windows, "problems": all_problems, "coins": len(hourly), "retests": found,
            "verdict": verdict(m10, m25, bm, loo, s10.trades, windows, min_trades, valid=not all_problems,
                               full=(start, end) == (slow.START, slow.HOLDOUT))}


# --- report ---------------------------------------------------------------------------------------

def write_report(res: dict, meta: dict, out: Path, stamp: str) -> Path:
    e = html.escape
    m10, m25, bm, v = res["metrics"][10], res["metrics"][25], res["bench_metrics"], res["verdict"]
    s10 = res["runs"][10]
    done = closed(s10.trades)
    reasons: dict[str, int] = {}
    for t in done:
        reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1
    rows = "".join(f"<tr><td>{label}</td><td>{fmt.format(m10[k])}</td><td>{fmt.format(m25[k])}</td>"
                   f"<td>{fmt.format(bm[k])}</td></tr>"
                   for label, k, fmt in (("Rendimento totale", "total_return", "{:+.1%}"),
                                         ("Annuo composto", "cagr", "{:+.1%}"), ("Sharpe", "sharpe", "{:.2f}"),
                                         ("Drawdown massimo", "max_dd", "{:.1%}")))
    checks = "".join(f"<li>{'&#10003;' if ok else '&#10007;'} {e(n)}: {e(dt)}</li>" for n, ok, dt in v["checks"])
    wf = "".join(f"<tr><td>{w['window']}</td><td>{w['strategy']:+.1%}</td><td>{w['benchmark']:+.1%}</td>"
                 f"<td>{(w['strategy'] - w['benchmark']):+.1%}</td></tr>" for w in res["windows"])
    per_year: dict[str, list[float]] = {}
    for t in done:
        per_year.setdefault(t["exit_at"][:4], []).append(t["r"])
    years = "".join(f"<tr><td>{y}</td><td>{len(rs)}</td><td>{sum(rs) / len(rs):+.2f}</td>"
                    f"<td>{sum(1 for x in rs if x > 0) / len(rs):.0%}</td></tr>" for y, rs in sorted(per_year.items()))
    skipped = ", ".join(f"{k} {n}" for k, n in sorted(s10.skipped.items(), key=lambda x: -x[1])) or "nessuno"
    problems = "".join(f"<li>{e(p)}</li>" for p in res["problems"][:50])
    last_trades = "".join(f"<tr><td>{e(t['pair'].split('/')[0])}</td><td>{e(t['entry_at'][:16])}</td>"
                          f"<td>{e(t['exit_at'][:16])}</td><td>{e(t['reason'])}</td><td>{t['r']:+.2f}</td></tr>"
                          for t in done[-30:])
    rules = meta.get("rules", {})
    doc = f"""<!DOCTYPE html><html lang="it"><head><meta charset="utf-8"><title>Backtest candidato 7 {e(stamp)}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:900px;margin:2em auto;padding:0 1em;color:#222}}
table{{border-collapse:collapse;margin:.5em 0}}td,th{{border-bottom:1px solid #ddd;padding:4px 10px;text-align:right}}
td:first-child,th:first-child{{text-align:left}}</style></head><body>
<h1>Backtest del candidato 7 (C7-v1): {e(v['label'])}</h1>
<p>Periodo {e(meta['start'])} &rarr; {e(meta['end'])} (i mesi dal {e(meta['holdout'])} restano chiusi). Paniere dalle
candele giornaliere dell'archivio Binance (come C3); trade sulle candele da 1 ora di {res['coins']} monete.
Impronta {e(meta['fingerprint'][:12])}. Capitale virtuale {e(meta['equity'])} USDT; 0,75% a rischio per trade; regole del
backtest in [backtest_c7] del registro (impronta {e(rules.get('backtest_c7', 'n.d.')[:12])}, codice
{e(rules.get('c7_py', 'n.d.')[:12])}). Lanci del backtest del candidato 7 finora: {meta.get('launches', 'n.d.')}.</p>
<table><tr><th></th><th>10 bp</th><th>25 bp</th><th>Benchmark 10 bp</th></tr>{rows}
<tr><td>Investito medio</td><td>{res['avg_invested']:.1%}</td><td></td><td>uguale</td></tr></table>
<p>Retest trovati {res['retests']}; trade chiusi {len(done)}: {e(', '.join(f'{k} {n}' for k, n in sorted(reasons.items())))}.
Pause per drawdown {s10.pauses}, limiti di perdita scattati {s10.locks}. Retest senza trade: {e(skipped)}.</p>
<h3>Soglie di sviluppo (decise prima del backtest)</h3><ul>{checks}</ul>
{f'<h3>Controlli di coerenza falliti</h3><ul>{problems}</ul>' if problems else ''}
<h3>Anno per anno (benchmark con la quota investita del mese prima)</h3>
<table><tr><th>Anno</th><th>Strategia</th><th>Benchmark</th><th>Differenza</th></tr>{wf}</table>
<h3>Trade per anno di uscita</h3><table><tr><th>Anno</th><th>Trade</th><th>R medio</th><th>Vinti</th></tr>{years}</table>
{slow._chart([("C7-v1 a 10 bp", s10.navs, "#2a6fdb"), ("Paniere del mese, passivo", res["bench"], "#999999")])}
<h3>Ultimi 30 trade</h3><table><tr><th>Moneta</th><th>Ingresso</th><th>Uscita</th><th>Motivo</th><th>R</th></tr>{last_trades}</table>
</body></html>"""
    path = out / f"c7-{stamp}.html"
    path.write_text(doc, encoding="utf-8")
    return path


# --- lancio ---------------------------------------------------------------------------------------

async def fetch_hourly(root: Path, pairs: list[str], end: date, client=None) -> None:
    import httpx

    cache = root / "c5-mesi.json"  # mesi presenti per coppia (elenco del candidato 5 e di C3)
    known = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else {}
    available = {f"{b}USDT": [date.fromisoformat(m) for m in ms] for b, ms in known.items()}
    files = plan_hourly(root, pairs, available, end)
    own = client is None
    client = client or httpx.AsyncClient(timeout=60, follow_redirects=False)
    try:
        missing = await download(files, slow._print_progress("Scarico le candele da 1 ora"), client=client)
        if missing:
            missing = await download(missing, slow._print_progress("Riprovo i file mancanti"), client=client)
    finally:
        if own:
            await client.aclose()
    missing = [f for f in missing if not f.path.exists()]
    if missing:
        raise MissingFiles(f"{len(missing)} file orari dell'archivio non scaricati (primo: {missing[0].url})")


def main(argv: list[str] | None = None) -> int:
    from .. import registry

    ap = argparse.ArgumentParser(description="Backtest di sviluppo del candidato 7 (C7-v1)")
    ap.add_argument("config", nargs="?", default="config/config.toml")
    ap.add_argument("--non-aprire", action="store_true")
    args = ap.parse_args(argv)
    cfg_path = Path(args.config)
    cfg = load_config(cfg_path if cfg_path.exists() else Path("config/config.example.toml"))
    reg = registry.load()
    effective, diff = slow.settings_check(cfg, reg)
    if diff:
        print(f"Impostazioni diverse da quelle decise nel registro prove ({', '.join(diff)}): niente corsa "
              "ufficiale. Riporta config.toml ai valori di [impostazioni] in registro_prove.toml.")
        return 2
    if not reg.get("backtest_c7"):
        print("Le regole del backtest del candidato 7 non sono scritte nel registro ([backtest_c7]): niente corsa.")
        return 2
    try:
        fingerprint = registry.check(TRIAL)
    except registry.RegistryError as exc:
        print(f"Registro prove: {exc}. Niente corsa.")
        return 2
    trial = next(x for x in reg["prova"] if x.get("id") == TRIAL)
    start, end = slow.START, slow.HOLDOUT
    root, out = Path("data/storico"), Path("data/backtest")
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    print(f"Backtest del candidato 7 {start} -> {end} (i mesi dal {slow.HOLDOUT} restano chiusi)")
    try:
        bases = asyncio.run(fetch_daily(root, end))
        daily = load_daily(root, bases, end)
        pairs = coins_for(daily_rankings(daily, end), start, end)
        print(f"Monete del paniere da scaricare a 1 ora: {len(pairs)}")
        asyncio.run(fetch_hourly(root, pairs, end))
    except MissingFiles as exc:
        print(f"\n{exc}: con buchi a meta storia il risultato non sarebbe valido. Controlla la connessione e rilancia.")
        return 1
    except Exception as exc:  # noqa: BLE001 - senza l'elenco completo il paniere avrebbe l'errore di sopravvivenza
        print(f"\nNon riesco a leggere l'archivio di Binance ({type(exc).__name__}). Controlla la connessione e rilancia.")
        return 1
    log_path = out / "lanci-c7.json"
    log = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
    rules = rules_digest(reg)
    log.append({"when": stamp, "trial": TRIAL, "fingerprint": fingerprint, "rules": rules, "settings": effective,
                "start": start.isoformat(), "end": end.isoformat()})
    log_path.write_text(json.dumps(log, indent=2), encoding="utf-8")
    res = run_all(cfg, daily, lambda x: load_hourly(root, x, end), pairs, start, end,
                  int(trial.get("trade_minimi", 30)))
    meta = {"start": start.isoformat(), "end": end.isoformat(), "holdout": slow.HOLDOUT.isoformat(),
            "fingerprint": fingerprint, "equity": str(cfg.initial_equity), "launches": len(log), "rules": rules}
    path = write_report(res, meta, out, stamp)
    (out / f"c7-{stamp}-trade.json").write_text(json.dumps(res["runs"][10].trades, indent=1), encoding="utf-8")
    print(f"\nReport: {path.resolve()}\n  C7-v1: {res['verdict']['label']}")
    if not args.non_aprire:
        webbrowser.open(path.resolve().as_uri())
    return 0 if not res["problems"] else 3


if __name__ == "__main__":
    sys.exit(main())
