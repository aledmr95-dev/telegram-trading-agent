"""Backtest di sviluppo del candidato 6 (C6-v1, trend al ribasso con short sui perpetui): backtest_c6.bat.

Stesse regole e stesse funzioni della prova congelata: `TrendShort` (pesi short) e `weights.plan` (tetti del mandato
e soglia dei 5 punti sulla grandezza dell'esposizione), nell'impronta. Le scelte del backtest sono scritte in
[backtest_c6] del registro prove prima di qualsiasi corsa:

- dati: archivio pubblico di Binance, candele giornaliere spot di BTC ed ETH dal 1/1/2019 (il segnale, come C1),
  candele giornaliere dei perpetui BTCUSDT ed ETHUSDT (esecuzione e valore) e regolamenti del funding, fino al
  31/8/2026; i mesi tenuti da parte non si scaricano ne si leggono; un mese mancante dopo il primo presente ferma
  la corsa;
- un giorno alla volta: alle 00:00 il patrimonio (cassa + profitto aperto degli short alla chiusura del perpetuo di
  ieri); il funding delle 00:00 sulla posizione di ieri; decisione sulla chiusura spot di ieri con `targets` e
  `weights.plan` (prezzo = chiusura del perpetuo di ieri); all'apertura del perpetuo prima le ricoperture poi le
  nuove vendite, con mezzo spread e fee per lato, mai oltre la leva 1; poi lo stop d'emergenza 25% sopra il prezzo
  medio di vendita (apertura sopra lo stop: ricopertura all'apertura; massimo allo stop o sopra: allo stop); poi
  il funding delle altre ore del giorno sulla posizione rimasta, al prezzo di apertura;
- blocchi come dal vivo: pausa per drawdown del portafoglio (25%) o della strategia (10%) e limite settimanale (6%)
  fermano aperture e aumenti dello short, non riduzioni; ripresa il lunedi.

Limiti dichiarati: candele giornaliere, non minuti; funding valutato all'apertura del giorno e non al prezzo mark;
nessuna liquidazione (con leva al massimo 0,7 e stop al 25% non si arriva al margine); fee uguali allo spot.

Ogni lancio scrive nel registro dei lanci e nel report l'impronta di C6-v1, quella di questo file e quella della
tabella [backtest_c6].
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import json
import sys
import webbrowser
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .. import weights as W
from ..config import load_config
from ..data.source import Candle
from ..engine import DEFAULT_RULES
from ..strategies.trend_short import TrendShort
from . import slow
from .data import ARCHIVE, Remote, _ms, _rows, _to_dt, download, months
from .source import default_spread

LOAD_FROM = date(2019, 1, 1)
TRIAL = "C6-v1"
PAIRS = ("BTC/USDT", "ETH/USDT")
D0 = Decimal(0)


def rules_digest(reg: dict) -> dict:
    code = Path(__file__).read_bytes().replace(b"\r\n", b"\n")
    table = json.dumps(reg.get("backtest_c6"), sort_keys=True, ensure_ascii=False, default=str).encode()
    return {"c6_py": hashlib.sha256(code).hexdigest(), "backtest_c6": hashlib.sha256(table).hexdigest()}


# --- dati ----------------------------------------------------------------------------------------

def _sym(pair: str) -> str:
    return pair.replace("/", "")


def files(root: Path, end: date) -> dict[str, list[Remote]]:
    """File di ogni serie: spot 1d, perpetuo 1d, funding; mesi dal 1/1/2019 a prima di `end`."""
    if end > slow.HOLDOUT:
        raise slow.HoldoutError(f"fine {end} oltre il {slow.HOLDOUT}: i mesi tenuti da parte restano chiusi")
    out: dict[str, list[Remote]] = {}
    for pair in PAIRS:
        s = _sym(pair)
        for kind, fmt in (("spot", "spot/monthly/klines/{s}/1d/{s}-1d-{m:%Y-%m}.zip"),
                          ("perp", "futures/um/monthly/klines/{s}/1d/{s}-1d-{m:%Y-%m}.zip"),
                          ("funding", "futures/um/monthly/fundingRate/{s}/{s}-fundingRate-{m:%Y-%m}.zip")):
            urls = [f"{ARCHIVE}/" + fmt.format(s=s, m=m) for m in months(LOAD_FROM, end)]
            out[f"{kind}:{pair}"] = [Remote(u, root / u.removeprefix(ARCHIVE + "/"), optional=True) for u in urls]
    return out


def gaps(series: dict[str, list[Remote]]) -> list[str]:
    """Mesi mancanti dopo il primo presente: un buco a meta storia non e ammesso."""
    out = []
    for name, fs in series.items():
        present = [f.path.exists() for f in fs]
        if True not in present:
            out.append(f"{name}: nessun file")
            continue
        first = present.index(True)
        out += [f"{name}: manca {fs[i].url.rsplit('/', 1)[-1]}" for i in range(first, len(fs)) if not present[i]]
    return out


def _candles(fs: list[Remote], pair: str, end: date) -> list[Candle]:
    rows = {}
    for f in fs:
        if not f.path.exists():
            continue
        for r in _rows(f.path):
            t = _to_dt(_ms(r[0]))
            if t.date() < end:
                rows[t] = Candle(pair, "1d", t, Decimal(r[1]), Decimal(r[2]), Decimal(r[3]), Decimal(r[4]),
                                 Decimal(r[5]), True, complete=True)
    return [rows[t] for t in sorted(rows)]


def load(root: Path, end: date) -> dict:
    fs = files(root, end)
    spot = {p: _candles(fs[f"spot:{p}"], p, end) for p in PAIRS}
    perp = {p: _candles(fs[f"perp:{p}"], p, end) for p in PAIRS}
    funding: dict[str, list[tuple[datetime, Decimal]]] = {}
    for p in PAIRS:
        ev = {}
        for f in fs[f"funding:{p}"]:
            if f.path.exists():
                for r in _rows(f.path):
                    t = _to_dt(_ms(r[0])).replace(second=0, microsecond=0)
                    if t.date() < end:
                        ev[t] = Decimal(r[-1])
        funding[p] = sorted(ev.items())
    return {"spot": spot, "perp": perp, "funding": funding}


# --- simulazione -----------------------------------------------------------------------------------

@dataclass
class Short:
    qty: Decimal          # unita vendute
    avg: Decimal          # prezzo medio di vendita
    opened: date


@dataclass
class Sim:
    navs: list[tuple[date, float]] = field(default_factory=list)
    exposure: dict[date, float] = field(default_factory=dict)
    trades: list[dict] = field(default_factory=list)
    actions: dict[str, int] = field(default_factory=dict)
    blocked: dict[str, int] = field(default_factory=dict)
    funding: float = 0.0
    fees: float = 0.0
    stops: int = 0
    pauses: int = 0
    max_leverage: float = 0.0
    problems: list[str] = field(default_factory=list)


def simulate(data: dict, pairs: tuple[str, ...], start: date, end: date, cost_bp: int, cfg) -> Sim:
    fee = Decimal(cost_bp) / 10_000
    mandate, risk = cfg.mandate, cfg.risk
    spot = {p: {c.open_time.date(): c for c in data["spot"][p]} for p in pairs}
    perp = {p: {c.open_time.date(): c for c in data["perp"][p]} for p in pairs}
    fund: dict[date, list[tuple[str, datetime, Decimal]]] = {}
    for p in pairs:
        for t, rate in data["funding"][p]:
            fund.setdefault(t.date(), []).append((p, t, rate))
    half = {p: default_spread(p) / 2 for p in pairs}
    strat = TrendShort(pairs)
    name = strat.name
    cash = Decimal(cfg.initial_equity)
    pos: dict[str, Short] = {}
    mark: dict[str, Decimal] = {}
    sim = Sim()
    rows: dict[str, dict] = {}
    peak = strat_peak = week_start = cash
    paused = False
    flows = {"realized": D0, "sell_fees": D0, "funding": D0}  # per il controllo finale dei conti

    def nav() -> Decimal:
        return cash + sum((s.qty * (s.avg - mark[p]) for p, s in pos.items()), D0)

    def count(bucket: dict, key: str) -> None:
        bucket[key] = bucket.get(key, 0) + 1

    def cover(p: str, qty: Decimal, px: Decimal, day: date, why: str) -> None:
        nonlocal cash
        s = pos[p]
        qty = min(qty, s.qty)
        fill = px * (1 + half[p])
        pnl = qty * (s.avg - fill) - qty * fill * fee
        cash += pnl
        flows["realized"] += pnl
        sim.fees += float(qty * fill * fee)
        rows[p]["pnl"] += float(pnl)
        s.qty -= qty
        if s.qty <= 0:
            rows.pop(p).update(exit_day=day.isoformat(), reason=why)
            del pos[p]

    def sell(p: str, value: Decimal, px: Decimal, day: date, eq: Decimal) -> None:
        nonlocal cash
        s = pos.get(p)
        have = s.qty * px if s is not None else D0
        fill = px * (1 - half[p])
        room = eq * strat.p.max_leverage - sum((x.qty * px_of(q) for q, x in pos.items()), D0)
        notional = min(value - have, room)
        qty = W._floor(notional / fill, DEFAULT_RULES.lot_step) if notional > 0 else D0
        if qty <= 0 or qty * fill < DEFAULT_RULES.min_notional:
            count(sim.blocked, "vendita sotto il minimo o oltre la leva 1")
            return
        cash -= qty * fill * fee
        flows["sell_fees"] += qty * fill * fee
        sim.fees += float(qty * fill * fee)
        if s is None:
            pos[p] = Short(qty, fill, day)
            rows[p] = {"pair": p, "entry_day": day.isoformat(), "exit_day": None, "reason": None, "pnl": 0.0}
            sim.trades.append(rows[p])
            rows[p]["pnl"] -= float(qty * fill * fee)
        else:
            s.avg = (s.avg * s.qty + fill * qty) / (s.qty + qty)
            s.qty += qty
            rows[p]["pnl"] -= float(qty * fill * fee)

    today_open: dict[str, Decimal] = {}

    def px_of(p: str) -> Decimal:
        return today_open.get(p, mark[p])

    def pay_funding(day: date, at_midnight: bool) -> None:
        nonlocal cash
        for p, t, rate in fund.get(day, []):
            if (t.hour == 0 and t.minute == 0) != at_midnight or p not in pos:
                continue
            px = mark[p] if at_midnight else px_of(p)
            amount = pos[p].qty * px * rate  # lo short incassa un tasso positivo e paga uno negativo
            cash += amount
            flows["funding"] += amount
            sim.funding += float(amount)
            rows[p]["pnl"] += float(amount)

    d = LOAD_FROM + timedelta(days=1)
    while d < end:
        t = d - timedelta(days=1)
        for p in pairs:
            c = spot[p].get(t)
            if c is not None:
                strat.on_candle(c, None)
            if t in perp[p]:
                mark[p] = perp[p][t].close
        today_open.clear()
        if d < start or any(p not in mark for p in pairs):
            d += timedelta(days=1)
            continue
        eq = nav()
        sim.navs.append((d, float(eq)))
        pay_funding(d, at_midnight=True)
        if d.weekday() == 0:
            week_start = eq
            if paused:
                paused, peak, strat_peak = False, eq, eq
                sim.pauses += 1
        peak, strat_peak = max(peak, eq), max(strat_peak, eq)
        if eq <= peak * (1 - mandate.portfolio_drawdown) or eq <= strat_peak * (1 - risk.strategy_drawdown):
            paused = True
        week_locked = eq <= week_start * (1 - risk.weekly_loss)
        targets = {x.symbol: x.weight for x in strat.targets(d, {})}
        holdings = [W.Holding(name, p, targets.get(p), pos[p].qty if p in pos else D0, mark[p], mark[p])
                    for p in pairs if p in targets or p in pos]

        def blocked(key, opening, paused=paused, week_locked=week_locked):
            if paused:
                return "pausa per drawdown"
            if week_locked:
                return "perdita settimanale oltre il limite"
            return None

        steps = W.plan(holdings, {name: eq}, eq, mandate, lambda s: DEFAULT_RULES, blocked=blocked,
                       max_positions={name: len(pairs)})
        for st in steps:
            if st.action == W.NONE and "bloccato" in st.why:
                count(sim.blocked, st.why.split(": ", 1)[-1])
        for p in pairs:
            if d in perp[p]:
                today_open[p] = perp[p][d].open
        for st in steps:  # prima le ricoperture (il "sell" del piano riduce l'esposizione)
            if st.side != "sell" or st.symbol not in today_open or st.symbol not in pos:
                continue
            count(sim.actions, st.action)
            cover(st.symbol, pos[st.symbol].qty - st.keep, today_open[st.symbol], d, f"decisione: {st.why}")
        for st in steps:  # poi le vendite (il "buy" del piano aumenta l'esposizione)
            if st.side != "buy" or st.symbol not in today_open:
                continue
            count(sim.actions, st.action)
            sell(st.symbol, st.value, today_open[st.symbol], d, nav())
        for p in sorted(pos):
            c = perp[p].get(d)
            if c is None:
                continue
            stop = pos[p].avg * (1 + strat.p.emergency_stop)
            if c.open >= stop:
                cover(p, pos[p].qty, c.open, d, "stop d'emergenza (apertura sopra)")
                sim.stops += 1
            elif c.high >= stop:
                cover(p, pos[p].qty, stop, d, "stop d'emergenza")
                sim.stops += 1
        pay_funding(d, at_midnight=False)
        closes = {p: (perp[p][d].close if d in perp[p] else mark[p]) for p in pos}
        short = sum((s.qty * closes[p] for p, s in pos.items()), D0)
        tot = cash + sum((s.qty * (s.avg - closes[p]) for p, s in pos.items()), D0)
        if tot > 0:
            sim.exposure[d] = float(short / tot)
            sim.max_leverage = max(sim.max_leverage, float(short / tot))
        else:
            sim.problems.append(f"{d}: patrimonio a zero o sotto")
        d += timedelta(days=1)
    t = end - timedelta(days=1)
    for p in pairs:
        if t in perp[p]:
            mark[p] = perp[p][t].close
    final = nav()
    sim.navs.append((end, float(final)))
    open_pnl = sum((s.qty * (s.avg - mark[p]) for p, s in pos.items()), D0)
    expected = Decimal(cfg.initial_equity) + flows["realized"] - flows["sell_fees"] + flows["funding"] + open_pnl
    if abs(final - expected) > Decimal("0.01"):
        sim.problems.append("il patrimonio finale non torna con profitti realizzati, fee, funding e profitto aperto")
    if sim.max_leverage > float(strat.p.max_leverage) + 0.05:
        sim.problems.append(f"leva massima {sim.max_leverage:.2f} oltre 1")
    return sim


def short_benchmark(data: dict, pairs: tuple[str, ...], days: list[date], share, cost: float,
                    initial: float) -> list[tuple[date, float]]:
    """Le stesse monete sempre vendute short a pesi uguali, quota `share` (o per mese), ribilanciate il primo giorno
    del mese alla chiusura del perpetuo di ieri, con mezzo spread, costo per lato e funding."""
    closes = {p: {c.open_time.date(): float(c.close) for c in data["perp"][p]} for p in pairs}
    fund: dict[date, list[tuple[str, float]]] = {}
    for p in pairs:
        for t, rate in data["funding"][p]:
            fund.setdefault(t.date(), []).append((p, float(rate)))
    half = {p: float(default_spread(p)) / 2 for p in pairs}
    units: dict[str, float] = {}
    entry: dict[str, float] = {}
    last: dict[str, float] = {}
    cash, out, month = initial, [], None
    for d in days:
        prev = d - timedelta(days=1)
        for p in pairs:
            if prev in closes[p]:
                last[p] = closes[p][prev]
        nav = cash + sum(u * (entry[p] - last[p]) for p, u in units.items())
        out.append((d, nav))
        for p, rate in fund.get(d, []):
            if p in units:
                cash += units[p] * last[p] * rate
        if (d.year, d.month) != month:
            month = (d.year, d.month)
            q = share.get(month, 0.0) if isinstance(share, dict) else share
            members = [p for p in pairs if p in last]
            for p in members:
                px, h = last[p], half[p]
                want = nav * q / len(members)
                have = units.get(p, 0.0) * px
                if p in units:  # realizza il profitto aperto e riparte dal prezzo di oggi
                    cash += units[p] * (entry[p] - px)
                    entry[p] = px
                if want > have:
                    qty = (want - have) / (px * (1 - h))
                    cash -= qty * px * cost
                    units[p] = units.get(p, 0.0) + qty
                    entry[p] = (px * (units[p] - qty) + px * (1 - h) * qty) / units[p]
                elif have > want:
                    qty = (have - want) / px
                    cash -= qty * px * h + qty * px * (1 + h) * cost
                    units[p] -= qty
    return out


# --- giudizio -------------------------------------------------------------------------------------

def theory(exposure: dict[date, float], btc: list[Candle]) -> tuple[bool, str]:
    """Trend al ribasso: piu short con BTC sotto la sua SMA200 (chiusura spot di ieri) che sopra."""
    closes = {c.open_time.date(): c.close for c in btc}
    days = sorted(closes)
    at = {t: i for i, t in enumerate(days)}
    below, above = [], []
    for d, x in exposure.items():
        t = d - timedelta(days=1)
        i = at.get(t, -1)
        if i < 199:
            continue
        sma = sum((closes[days[j]] for j in range(i - 199, i + 1)), D0) / 200
        (above if closes[t] > sma else below).append(x)
    if not below or not above:
        return False, "BTC sempre dallo stesso lato della SMA200 nel periodo"
    b, a = sum(below) / len(below), sum(above) / len(above)
    return b > a, f"short medio {b:.1%} con BTC sotto la SMA200, {a:.1%} sopra"


def verdict(m10, m25, bm, loo, windows, th, valid, full) -> dict:
    worst = min(loo.items(), key=lambda kv: kv[1]["total_return"]) if loo else None
    wf_ok, wf_detail = slow.walk_forward_check(windows)
    checks = [
        ("Profitto netto positivo a 10 bp per lato", m10["total_return"] > 0, f"{m10['total_return']:+.1%} in tutto"),
        ("A 25 bp per lato perde al massimo il 3% l'anno", m25["cagr"] >= -slow.MAJOR_LOSS_25,
         f"{m25['cagr']:+.1%} l'anno"),
        ("Sharpe piu alto del benchmark (short passivo)", m10["sharpe"] > bm["sharpe"],
         f"{m10['sharpe']:.2f} contro {bm['sharpe']:.2f}"),
        ("Drawdown piu basso del benchmark (short passivo)", m10["max_dd"] < bm["max_dd"],
         f"{m10['max_dd']:.1%} contro {bm['max_dd']:.1%}"),
        ("Togliendo una moneta alla volta, nessuna versione negativa a 10 bp",
         all(m["total_return"] >= 0 for m in loo.values()),
         f"la peggiore senza {worst[0].split('/')[0]}: {worst[1]['total_return']:+.1%}" if worst else "n.d."),
        ("Come dice la teoria: piu short con BTC sotto la SMA200 che sopra", th[0], th[1]),
        (f"Anno per anno: sopra il benchmark in almeno {slow.WF_MIN_WINS} finestre su {slow.WF_WINDOWS}, "
         "e ancora davanti senza l'anno migliore", wf_ok, wf_detail),
    ]
    if not valid:
        return {"passed": False, "label": "NON VALIDO: controlli di coerenza falliti", "checks": checks}
    if not full:
        return {"passed": False, "label": "periodo parziale: solo diagnostica, nessun giudizio", "checks": checks}
    passed = all(ok for _, ok, _ in checks)
    return {"passed": passed, "label": "supera le soglie di sviluppo" if passed else "non supera le soglie",
            "checks": checks}


def run_all(cfg, data: dict, start: date, end: date, progress=print) -> dict:
    runs = {}
    for bp in slow.COSTS_BP:
        progress(f"C6-v1: corsa a {bp} bp per lato")
        runs[bp] = simulate(data, PAIRS, start, end, bp, cfg)
    s10, s25 = runs[10], runs[25]
    m10, m25 = slow.nav_metrics(s10.navs), slow.nav_metrics(s25.navs)
    days = [d for d, _ in s10.navs]
    avg = sum(s10.exposure.values()) / len(s10.exposure) if s10.exposure else 0.0
    bench = short_benchmark(data, PAIRS, days, avg, 10 / 10_000, float(cfg.initial_equity))
    bench_lag = short_benchmark(data, PAIRS, days, slow.lagged_shares(s10.exposure), 10 / 10_000,
                                float(cfg.initial_equity))
    loo = {}
    for pair in PAIRS:
        progress(f"C6-v1: senza {pair.split('/')[0]}")
        rest = tuple(p for p in PAIRS if p != pair)
        loo[pair] = slow.nav_metrics(simulate(data, rest, start, end, 10, cfg).navs)
    windows = slow.walk_forward(s10.navs, bench_lag)
    th = theory(s10.exposure, data["spot"]["BTC/USDT"])
    problems = s10.problems + s25.problems
    bm = slow.nav_metrics(bench)
    return {"runs": runs, "metrics": {10: m10, 25: m25}, "bench": bench, "bench_metrics": bm, "avg_invested": avg,
            "loo": loo, "windows": windows, "problems": problems, "theory": th,
            "verdict": verdict(m10, m25, bm, loo, windows, th, valid=not problems,
                               full=(start, end) == (slow.START, slow.HOLDOUT))}


# --- report ---------------------------------------------------------------------------------------

def write_report(res: dict, meta: dict, out: Path, stamp: str) -> Path:
    e = html.escape
    m10, m25, bm, v = res["metrics"][10], res["metrics"][25], res["bench_metrics"], res["verdict"]
    s10 = res["runs"][10]
    rows = "".join(f"<tr><td>{label}</td><td>{fmt.format(m10[k])}</td><td>{fmt.format(m25[k])}</td>"
                   f"<td>{fmt.format(bm[k])}</td></tr>"
                   for label, k, fmt in (("Rendimento totale", "total_return", "{:+.1%}"), ("Annuo composto", "cagr", "{:+.1%}"),
                                         ("Sharpe", "sharpe", "{:.2f}"), ("Drawdown massimo", "max_dd", "{:.1%}")))
    checks = "".join(f"<li>{'&#10003;' if ok else '&#10007;'} {e(n)}: {e(dt)}</li>" for n, ok, dt in v["checks"])
    wf = "".join(f"<tr><td>{w['window']}</td><td>{w['strategy']:+.1%}</td><td>{w['benchmark']:+.1%}</td>"
                 f"<td>{(w['strategy'] - w['benchmark']):+.1%}</td></tr>" for w in res["windows"])
    acts = ", ".join(f"{k} {n}" for k, n in sorted(s10.actions.items())) or "nessuna"
    blocked = ", ".join(f"{k} {n}" for k, n in sorted(s10.blocked.items(), key=lambda x: -x[1])) or "nessuno"
    problems = "".join(f"<li>{e(p)}</li>" for p in res["problems"][:50])
    doc = f"""<!DOCTYPE html><html lang="it"><head><meta charset="utf-8"><title>Backtest candidato 6 {e(stamp)}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:900px;margin:2em auto;padding:0 1em;color:#222}}
table{{border-collapse:collapse;margin:.5em 0}}td,th{{border-bottom:1px solid #ddd;padding:4px 10px;text-align:right}}
td:first-child,th:first-child{{text-align:left}}</style></head><body>
<h1>Backtest del candidato 6 (C6-v1, short sui perpetui): {e(v['label'])}</h1>
<p>Periodo {e(meta['start'])} &rarr; {e(meta['end'])} (i mesi dal {e(meta['holdout'])} restano chiusi). Segnale sulle
candele giornaliere spot di BTC ed ETH, esecuzione sui perpetui, funding dall'archivio Binance. Impronta
{e(meta['fingerprint'][:12])}. Capitale virtuale {e(meta['equity'])} USDT; regole del backtest in [backtest_c6] (impronta
{e(meta.get('rules', {}).get('backtest_c6', 'n.d.')[:12])}, codice {e(meta.get('rules', {}).get('c6_py', 'n.d.')[:12])}).
Lanci finora: {meta.get('launches', 'n.d.')}.</p>
<table><tr><th></th><th>10 bp</th><th>25 bp</th><th>Benchmark 10 bp</th></tr>{rows}
<tr><td>Short medio</td><td>{res['avg_invested']:.1%}</td><td></td><td>uguale</td></tr></table>
<p>Posizioni short aperte {len(s10.trades)}; azioni: {e(acts)}. Funding netto {s10.funding:+,.0f} USDT, fee
{s10.fees:,.0f} USDT. Leva massima {s10.max_leverage:.2f}. Stop d'emergenza {s10.stops}; pause {s10.pauses}. Aumenti
bloccati: {e(blocked)}.</p>
<h3>Soglie di sviluppo (decise prima del backtest)</h3><ul>{checks}</ul>
{f'<h3>Controlli di coerenza falliti</h3><ul>{problems}</ul>' if problems else ''}
<h3>Anno per anno (benchmark short con la quota del mese prima)</h3>
<table><tr><th>Anno</th><th>Strategia</th><th>Benchmark</th><th>Differenza</th></tr>{wf}</table>
{slow._chart([("C6-v1 a 10 bp", s10.navs, "#2a6fdb"), ("Short passivo", res["bench"], "#999999")])}
</body></html>"""
    path = out / f"c6-{stamp}.html"
    path.write_text(doc, encoding="utf-8")
    return path


# --- lancio ---------------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    from .. import registry

    ap = argparse.ArgumentParser(description="Backtest di sviluppo del candidato 6 (C6-v1)")
    ap.add_argument("config", nargs="?", default="config/config.toml")
    ap.add_argument("--non-aprire", action="store_true")
    args = ap.parse_args(argv)
    cfg_path = Path(args.config)
    cfg = load_config(cfg_path if cfg_path.exists() else Path("config/config.example.toml"))
    reg = registry.load()
    effective, diff = slow.settings_check(cfg, reg)
    if diff:
        print(f"Impostazioni diverse da quelle decise nel registro prove ({', '.join(diff)}): niente corsa ufficiale.")
        return 2
    if not reg.get("backtest_c6"):
        print("Le regole del backtest del candidato 6 non sono scritte nel registro ([backtest_c6]): niente corsa.")
        return 2
    try:
        fingerprint = registry.check(TRIAL)
    except registry.RegistryError as exc:
        print(f"Registro prove: {exc}. Niente corsa.")
        return 2
    start, end = slow.START, slow.HOLDOUT
    root, out = Path("data/storico"), Path("data/backtest")
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    print(f"Backtest del candidato 6 {start} -> {end} (i mesi dal {slow.HOLDOUT} restano chiusi)")
    series = files(root, end)
    try:
        wanted = [f for fs in series.values() for f in fs]
        missing = asyncio.run(download(wanted, slow._print_progress("Scarico i dati")))
        if missing:  # i mesi prima della quotazione non esistono: un secondo tentativo per gli altri
            asyncio.run(download(missing, slow._print_progress("Riprovo i file mancanti")))
    except Exception as exc:  # noqa: BLE001
        print(f"\nNon riesco a scaricare dall'archivio di Binance ({type(exc).__name__}). Controlla la connessione.")
        return 1
    holes = gaps(series)
    if holes:
        print(f"\n{len(holes)} mesi mancanti a meta storia (primo: {holes[0]}): il risultato non sarebbe valido.")
        return 1
    log_path = out / "lanci-c6.json"
    log = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
    rules = rules_digest(reg)
    log.append({"when": stamp, "trial": TRIAL, "fingerprint": fingerprint, "rules": rules, "settings": effective,
                "start": start.isoformat(), "end": end.isoformat()})
    log_path.write_text(json.dumps(log, indent=2), encoding="utf-8")
    res = run_all(cfg, load(root, end), start, end)
    meta = {"start": start.isoformat(), "end": end.isoformat(), "holdout": slow.HOLDOUT.isoformat(),
            "fingerprint": fingerprint, "equity": str(cfg.initial_equity), "launches": len(log), "rules": rules}
    path = write_report(res, meta, out, stamp)
    (out / f"c6-{stamp}-posizioni.json").write_text(json.dumps(res["runs"][10].trades, indent=1), encoding="utf-8")
    print(f"\nReport: {path.resolve()}\n  C6-v1: {res['verdict']['label']}")
    if not args.non_aprire:
        webbrowser.open(path.resolve().as_uri())
    return 0 if not res["problems"] else 3


if __name__ == "__main__":
    sys.exit(main())
