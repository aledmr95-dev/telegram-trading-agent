"""Backtest di sviluppo del candidato 3 (C3-v1, paniere a rottura dei massimi): backtest_c3.bat.

Stesse regole e stesse funzioni della prova congelata: `BreakoutBasket` (sotto-sistemi e pesi), `rotating_basket`
(paniere del giorno) e `weights.plan` (tetti del mandato e soglia dei 5 punti), tutti nell'impronta. Le scelte del
backtest sono scritte in [backtest_c3] del registro prove prima di qualsiasi corsa:

- dati: candele giornaliere dell'archivio pubblico di Binance (file mensili 1d), dal 1/1/2019 (365 giorni di
  storia per il paniere, 121 chiusure per i sotto-sistemi) al 31/8/2026; i mesi tenuti da parte non si scaricano
  ne si leggono;
- monete: tutte le coppie spot in USDT dell'archivio in quel momento, comprese quelle tolte dopo;
- un giorno alla volta: alle 00:00 il patrimonio con le chiusure di ieri; decisione sulla chiusura di ieri con
  `targets` e `weights.plan` (prezzo e bid = chiusura di ieri); esecuzione all'apertura del giorno, prima le
  vendite e poi gli acquisti (mezzo spread e fee per lato), gli acquisti fino al controvalore voluto e mai oltre
  la cassa; poi lo stop d'emergenza (25% sotto il prezzo medio di carico): apertura sotto lo stop = uscita
  all'apertura, minimo allo stop o sotto = uscita allo stop;
- blocchi come dal vivo: pausa per drawdown del portafoglio (25%) o della strategia (10%) e limite settimanale
  (6%) fermano aperture e aumenti, non riduzioni e uscite; ripresa il lunedi come negli altri backtest;
- moneta tolta dal listino con una posizione aperta: si vende all'ultima chiusura (contata nel report);
- una moneta senza la candela del giorno non si scambia quel giorno.

Limiti dichiarati: candele giornaliere, non minuti (dal vivo limit al bid alle 00:05 per un'ora, qui l'apertura
piu mezzo spread, sempre eseguito); il limite di perdita giornaliero non si vede; volume in USDT = chiusura x
volume.

Ogni lancio scrive nel registro dei lanci e nel report l'impronta di C3-v1, quella di questo file e quella della
tabella [backtest_c3].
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
from ..strategies.breakout_basket import BreakoutBasket
from ..strategies.rotating_basket import BASKET_SIZE, VolumeBook, ranking
from . import slow
from .c5 import MissingFiles, _daily_file, basket_benchmark, list_months, usdt_bases
from .data import _ms, _rows, _to_dt, download, months
from .source import default_spread

LOAD_FROM = date(2019, 1, 1)   # 365 giorni di storia al 1/1/2020 per il paniere
RANK_EXTRA = 30                # monete in piu nella classifica: servono a togliere una moneta alla volta
TRIAL = "C3-v1"
MAX_POSITIONS = 10
D0 = Decimal(0)


def rules_digest(reg: dict) -> dict:
    code = Path(__file__).read_bytes().replace(b"\r\n", b"\n")
    table = json.dumps(reg.get("backtest_c3"), sort_keys=True, ensure_ascii=False, default=str).encode()
    return {"c3_py": hashlib.sha256(code).hexdigest(), "backtest_c3": hashlib.sha256(table).hexdigest()}


# --- dati ----------------------------------------------------------------------------------------

def plan_files(root: Path, available: dict[str, list[date]], end: date) -> list:
    if end > slow.HOLDOUT:
        raise slow.HoldoutError(f"fine {end} oltre il {slow.HOLDOUT}: i mesi tenuti da parte restano chiusi")
    wanted = set(months(LOAD_FROM, end))
    return [_daily_file(root, s, m) for s, ms in sorted(available.items()) for m in ms if m in wanted]


def load_daily(root: Path, bases: list[str], end: date) -> dict[str, list[Candle]]:
    out: dict[str, list[Candle]] = {}
    for b in bases:
        pair, sym, rows = f"{b}/USDT", f"{b}USDT", {}
        for m in months(LOAD_FROM, end):
            f = _daily_file(root, sym, m)
            if not f.path.exists():
                continue
            for r in _rows(f.path):
                t = _to_dt(_ms(r[0]))
                if t.date() >= end:
                    continue
                rows[t] = Candle(pair, "1d", t, Decimal(r[1]), Decimal(r[2]), Decimal(r[3]), Decimal(r[4]),
                                 Decimal(r[5]), True, complete=True)
        if rows:
            out[pair] = [rows[t] for t in sorted(rows)]
    return out


def daily_rankings(daily: dict[str, list[Candle]], end: date) -> dict[date, list[str]]:
    """Per ogni giorno t, le monete in ordine di paniere (le prime 10 sono il paniere)."""
    by_day: dict[date, list[Candle]] = {}
    for cs in daily.values():
        for c in cs:
            by_day.setdefault(c.open_time.date(), []).append(c)
    book, out = VolumeBook(), {}
    t = LOAD_FROM
    while t < end:
        for c in by_day.get(t, []):
            book.add(c)
        out[t] = ranking(book, t, size=BASKET_SIZE + RANK_EXTRA)
        t += timedelta(days=1)
    return out


def baskets_without(rank: dict[date, list[str]], excluded: frozenset[str]) -> dict[date, list[str]]:
    return {t: [p for p in r if p not in excluded][:BASKET_SIZE] for t, r in rank.items()}


# --- simulazione -----------------------------------------------------------------------------------

@dataclass
class Lot:
    qty: Decimal
    avg: Decimal          # prezzo medio di carico (prezzi pagati, senza fee)
    cost: Decimal         # pagato in tutto, fee comprese, per la parte ancora tenuta
    opened: date


@dataclass
class Sim:
    navs: list[tuple[date, float]] = field(default_factory=list)
    exposure: dict[date, float] = field(default_factory=dict)
    trades: list[dict] = field(default_factory=list)   # una riga per posizione, dall'apertura a zero
    actions: dict[str, int] = field(default_factory=dict)
    blocked: dict[str, int] = field(default_factory=dict)
    turnover: float = 0.0
    pauses: int = 0
    delisted: int = 0
    stops: int = 0
    problems: list[str] = field(default_factory=list)
    final: float = 0.0


def simulate(daily: dict[str, list[Candle]], baskets: dict[date, list[str]], start: date, end: date,
             cost_bp: int, cfg) -> Sim:
    fee = Decimal(cost_bp) / 10_000
    mandate, risk = cfg.mandate, cfg.risk
    by_day = {p: {c.open_time.date(): c for c in cs} for p, cs in daily.items()}
    feed: dict[date, list[Candle]] = {}
    for cs in daily.values():
        for c in cs:
            feed.setdefault(c.open_time.date(), []).append(c)
    last_day = {p: cs[-1].open_time.date() for p, cs in daily.items()}
    half = {p: default_spread(p) / 2 for p in daily}
    strat = BreakoutBasket()
    name = strat.name
    cash = Decimal(cfg.initial_equity)
    lots: dict[str, Lot] = {}
    last: dict[str, Decimal] = {}
    sim = Sim()
    realized = D0
    rows: dict[str, dict] = {}  # posizione aperta di ogni moneta, nel report
    peak = strat_peak = week_start = cash
    paused = False

    def nav() -> Decimal:
        return cash + sum((lot.qty * last[p] for p, lot in lots.items()), D0)

    def count(bucket: dict, key: str) -> None:
        bucket[key] = bucket.get(key, 0) + 1

    def sell(pair: str, qty: Decimal, px: Decimal, day: date, why: str) -> None:
        nonlocal cash, realized
        lot = lots[pair]
        qty = min(qty, lot.qty)
        fill = px * (1 - half[pair])
        got = qty * fill * (1 - fee)
        part = lot.cost * qty / lot.qty
        cash += got
        realized += got - part
        sim.turnover += float(qty * fill)
        lot.qty -= qty
        lot.cost -= part
        rows[pair]["pnl"] += float(got - part)
        if lot.qty <= 0:
            rows.pop(pair).update(exit_day=day.isoformat(), reason=why)
            del lots[pair]

    def buy(pair: str, value: Decimal, px: Decimal, day: date) -> None:
        nonlocal cash
        lot = lots.get(pair)
        have = lot.qty * px if lot is not None else D0
        fill = px * (1 + half[pair])
        notional = min(value - have, max(cash, D0) / (1 + fee))
        qty = W._floor(notional / fill, DEFAULT_RULES.lot_step) if notional > 0 else D0
        if qty <= 0 or qty * fill < DEFAULT_RULES.min_notional:
            count(sim.blocked, "acquisto sotto il minimo o senza cassa")
            return
        paid = qty * fill * (1 + fee)
        cash -= paid
        sim.turnover += float(qty * fill)
        if lot is None:
            lots[pair] = Lot(qty, fill, paid, day)
            rows[pair] = {"pair": pair, "entry_day": day.isoformat(), "exit_day": None, "reason": None, "pnl": 0.0}
            sim.trades.append(rows[pair])
        else:
            lot.avg = (lot.avg * lot.qty + fill * qty) / (lot.qty + qty)
            lot.qty += qty
            lot.cost += paid

    d = LOAD_FROM + timedelta(days=1)
    while d < end:
        t = d - timedelta(days=1)
        for c in feed.get(t, []):
            strat.on_candle(c, None)
            last[c.symbol] = c.close
        basket = baskets.get(t, [])
        if d < start:
            strat.step(t, basket)  # storico: sotto-sistemi e paniere senza scambi
            d += timedelta(days=1)
            continue
        # moneta tolta dal listino: nessuna candela da oggi in poi
        for pair in sorted(p for p in lots if last_day[p] < d):
            sell(pair, lots[pair].qty, last[pair], d, "tolta dal listino: venduta all'ultima chiusura")
            sim.delisted += 1
        eq = nav()
        sim.navs.append((d, float(eq)))
        if d.weekday() == 0:
            week_start = eq
            if paused:
                paused, peak, strat_peak = False, eq, eq
                sim.pauses += 1
        peak, strat_peak = max(peak, eq), max(strat_peak, eq)
        if eq <= peak * (1 - mandate.portfolio_drawdown) or eq <= strat_peak * (1 - risk.strategy_drawdown):
            paused = True
        week_locked = eq <= week_start * (1 - risk.weekly_loss)
        current = {p: lot.qty * last[p] / eq for p, lot in lots.items()} if eq > 0 else {}
        targets = {x.symbol: x.weight for x in strat.targets(d, current, basket)}
        holdings = [W.Holding(name, p, targets.get(p), lots[p].qty if p in lots else D0, last.get(p), last.get(p))
                    for p in sorted(set(targets) | set(lots)) if p in last]

        def blocked(key, opening, paused=paused, week_locked=week_locked):
            if paused:
                return "pausa per drawdown"
            if week_locked:
                return "perdita settimanale oltre il limite"
            return None

        steps = W.plan(holdings, {name: eq}, eq, mandate, lambda s: DEFAULT_RULES, blocked=blocked,
                       max_positions={name: MAX_POSITIONS})
        for st in steps:
            if st.action == W.NONE and "bloccato" in st.why:
                count(sim.blocked, st.why.split(": ", 1)[-1])
        for st in steps:  # prima le vendite, all'apertura
            c = by_day[st.symbol].get(d)
            if st.side != "sell" or c is None or st.symbol not in lots:
                continue
            count(sim.actions, st.action)
            sell(st.symbol, lots[st.symbol].qty - st.keep, c.open, d, f"decisione: {st.why}")
        for st in steps:
            c = by_day[st.symbol].get(d)
            if st.side != "buy" or c is None:
                continue
            count(sim.actions, st.action)
            buy(st.symbol, st.value, c.open, d)
        # stop d'emergenza nel giorno
        for pair in sorted(lots):
            c = by_day[pair].get(d)
            if c is None:
                continue
            stop = lots[pair].avg * (1 - mandate.emergency_stop)
            if c.open <= stop:
                sell(pair, lots[pair].qty, c.open, d, "stop d'emergenza (apertura sotto)")
                sim.stops += 1
            elif c.low <= stop:
                sell(pair, lots[pair].qty, stop, d, "stop d'emergenza")
                sim.stops += 1
        if cash < -Decimal("0.01"):
            sim.problems.append(f"{d}: cassa negativa")
        closes = {p: (by_day[p][d].close if d in by_day[p] else last[p]) for p in lots}
        inv = sum((lot.qty * closes[p] for p, lot in lots.items()), D0)
        tot = cash + inv
        sim.exposure[d] = float(inv / tot) if tot > 0 else 0.0
        if tot > 0 and inv / tot > mandate.total + Decimal("0.10"):
            sim.problems.append(f"{d}: investito {inv / tot:.0%} oltre il tetto con margine")
        d += timedelta(days=1)
    t = end - timedelta(days=1)
    for c in feed.get(t, []):
        last[c.symbol] = c.close
    final = nav()
    sim.navs.append((end, float(final)))
    sim.final = float(final)
    open_pnl = sum((lot.qty * last[p] - lot.cost for p, lot in lots.items()), D0)
    if abs(final - Decimal(cfg.initial_equity) - realized - open_pnl) > Decimal("0.01"):
        sim.problems.append("il patrimonio finale non torna con i profitti realizzati e aperti")
    return sim


# --- giudizio -------------------------------------------------------------------------------------

def theory(exposure: dict[date, float], btc: list[Candle]) -> tuple[bool, str]:
    """Trend following: investe meno quando BTC e sotto la sua SMA200 (chiusura di ieri) che quando e sopra."""
    closes = {c.open_time.date(): c.close for c in btc}
    days = sorted(closes)
    pos = {t: i for i, t in enumerate(days)}
    below, above = [], []
    for d, x in exposure.items():
        t = d - timedelta(days=1)
        i = pos.get(t, -1)
        if i < 199:
            continue
        sma = sum((closes[days[j]] for j in range(i - 199, i + 1)), D0) / 200
        (above if closes[t] > sma else below).append(x)
    if not below or not above:
        return False, "BTC sempre dallo stesso lato della SMA200 nel periodo"
    b, a = sum(below) / len(below), sum(above) / len(above)
    return b < a, f"investito medio {b:.1%} con BTC sotto la SMA200, {a:.1%} sopra"


def verdict(m10: dict, m25: dict, bench10: dict, loo: dict[str, dict], s10: Sim, windows: list[dict],
            th: tuple[bool, str], min_trades: int, valid: bool, full: bool) -> dict:
    openings = len(s10.trades)
    worst = min(loo.items(), key=lambda kv: kv[1]["total_return"]) if loo else None
    wf_ok, wf_detail = slow.walk_forward_check(windows)
    checks = [
        (f"Almeno {min_trades} aperture nel periodo di sviluppo (altrimenti non giudicabile)", openings >= min_trades,
         f"{openings} aperture"),
        ("Profitto netto positivo a 10 bp per lato", m10["total_return"] > 0, f"{m10['total_return']:+.1%} in tutto"),
        ("A 25 bp per lato perde al massimo il 3% l'anno", m25["cagr"] >= -slow.MAJOR_LOSS_25,
         f"{m25['cagr']:+.1%} l'anno"),
        ("Sharpe piu alto del benchmark", m10["sharpe"] > bench10["sharpe"],
         f"{m10['sharpe']:.2f} contro {bench10['sharpe']:.2f}"),
        ("Drawdown piu basso del benchmark", m10["max_dd"] < bench10["max_dd"],
         f"{m10['max_dd']:.1%} contro {bench10['max_dd']:.1%}"),
        ("Togliendo una moneta alla volta (ogni moneta con almeno una posizione), nessuna versione negativa a 10 bp",
         all(m["total_return"] >= 0 for m in loo.values()),
         f"{len(loo)} versioni; la peggiore senza {worst[0].split('/')[0]}: {worst[1]['total_return']:+.1%}"
         if worst else "nessuna moneta con posizioni"),
        ("Come dice la teoria: investe meno con BTC sotto la SMA200 che sopra", th[0], th[1]),
        (f"Anno per anno: sopra il benchmark in almeno {slow.WF_MIN_WINS} finestre su {slow.WF_WINDOWS}, "
         "e ancora davanti senza l'anno migliore", wf_ok, wf_detail),
    ]
    if not valid:
        return {"passed": False, "label": "NON VALIDO: controlli di coerenza falliti", "checks": checks}
    if not full:
        return {"passed": False, "label": "periodo parziale: solo diagnostica, nessun giudizio", "checks": checks}
    if openings < min_trades:
        return {"passed": False, "label": f"non giudicabile: meno di {min_trades} aperture", "checks": checks}
    passed = all(ok for _, ok, _ in checks)
    return {"passed": passed, "label": "supera le soglie di sviluppo" if passed else "non supera le soglie",
            "checks": checks}


def run_all(cfg, daily: dict[str, list[Candle]], start: date, end: date, min_trades: int, progress=print) -> dict:
    coins = len(daily)
    progress(f"Classifiche giornaliere su {coins} monete")
    rank = daily_rankings(daily, end)
    baskets = baskets_without(rank, frozenset())
    keep = {p for r in rank.values() for p in r}
    btc = daily.get("BTC/USDT", [])
    daily = {p: cs for p, cs in daily.items() if p in keep}
    problems = [f"{t}: paniere di {len(b)} monete" for t, b in baskets.items() if start <= t and len(b) < BASKET_SIZE]
    runs = {}
    for bp in slow.COSTS_BP:
        progress(f"C3-v1: corsa a {bp} bp per lato")
        runs[bp] = simulate(daily, baskets, start, end, bp, cfg)
    s10, s25 = runs[10], runs[25]
    m10, m25 = slow.nav_metrics(s10.navs), slow.nav_metrics(s25.navs)
    days = [d for d, _ in s10.navs]
    avg = sum(s10.exposure.values()) / len(s10.exposure) if s10.exposure else 0.0
    # benchmark: il paniere alla chiusura dell'ultimo giorno del mese prima, tenuto per tutto il mese
    monthly = {t + timedelta(days=1): b for t, b in baskets.items() if (t + timedelta(days=1)).day == 1}
    bench = basket_benchmark(daily, monthly, days, avg, 10 / 10_000, float(cfg.initial_equity))
    bench_lag = basket_benchmark(daily, monthly, days, slow.lagged_shares(s10.exposure), 10 / 10_000,
                                 float(cfg.initial_equity))
    traded = sorted({t["pair"] for t in s10.trades})
    loo = {}
    for i, pair in enumerate(traded):
        progress(f"C3-v1: senza {pair.split('/')[0]} ({i + 1}/{len(traded)})")
        loo[pair] = slow.nav_metrics(simulate(daily, baskets_without(rank, frozenset({pair})), start, end, 10,
                                              cfg).navs)
    windows = slow.walk_forward(s10.navs, bench_lag)
    th = theory(s10.exposure, btc)
    all_problems = problems + s10.problems + s25.problems
    bm = slow.nav_metrics(bench)
    return {"runs": runs, "metrics": {10: m10, 25: m25}, "bench": bench, "bench_metrics": bm, "avg_invested": avg,
            "loo": loo, "windows": windows, "problems": all_problems, "coins": coins, "theory": th,
            "verdict": verdict(m10, m25, bm, loo, s10, windows, th, min_trades, valid=not all_problems,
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
    done = [t for t in s10.trades if t["exit_day"] is not None]
    by_coin: dict[str, list[float]] = {}
    for t in s10.trades:
        by_coin.setdefault(t["pair"].split("/")[0], []).append(t["pnl"])
    coins = "".join(f"<tr><td>{e(c)}</td><td>{len(p)}</td><td>{sum(p):+,.0f}</td></tr>"
                    for c, p in sorted(by_coin.items(), key=lambda kv: -sum(kv[1]))[:25])
    acts = ", ".join(f"{k} {n}" for k, n in sorted(s10.actions.items())) or "nessuna"
    blocked = ", ".join(f"{k} {n}" for k, n in sorted(s10.blocked.items(), key=lambda x: -x[1])) or "nessuno"
    problems = "".join(f"<li>{e(p)}</li>" for p in res["problems"][:50])
    years = (s10.navs[-1][0] - s10.navs[0][0]).days / 365 if len(s10.navs) > 1 else 1
    doc = f"""<!DOCTYPE html><html lang="it"><head><meta charset="utf-8"><title>Backtest candidato 3 {e(stamp)}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:900px;margin:2em auto;padding:0 1em;color:#222}}
table{{border-collapse:collapse;margin:.5em 0}}td,th{{border-bottom:1px solid #ddd;padding:4px 10px;text-align:right}}
td:first-child,th:first-child{{text-align:left}}</style></head><body>
<h1>Backtest del candidato 3 (C3-v1): {e(v['label'])}</h1>
<p>Periodo {e(meta['start'])} &rarr; {e(meta['end'])} (i mesi dal {e(meta['holdout'])} restano chiusi). Candele giornaliere
dell'archivio Binance, {res['coins']} coppie in USDT comprese quelle tolte dopo. Impronta {e(meta['fingerprint'][:12])}.
Capitale virtuale {e(meta['equity'])} USDT, mandato al 70%; regole del backtest in [backtest_c3] del registro (impronta
{e(meta.get('rules', {}).get('backtest_c3', 'n.d.')[:12])}, codice {e(meta.get('rules', {}).get('c3_py', 'n.d.')[:12])}).
Lanci del backtest del candidato 3 finora: {meta.get('launches', 'n.d.')}.</p>
<table><tr><th></th><th>10 bp</th><th>25 bp</th><th>Benchmark 10 bp</th></tr>{rows}
<tr><td>Investito medio</td><td>{res['avg_invested']:.1%}</td><td></td><td>uguale</td></tr></table>
<p>Posizioni aperte {len(s10.trades)} (chiuse {len(done)}); azioni: {e(acts)}. Scambiato in un anno circa
{s10.turnover / years / float(meta['equity']):.1f} volte il capitale iniziale. Stop d'emergenza {s10.stops}; monete
tolte dal listino con posizione {s10.delisted}; pause per drawdown {s10.pauses}. Acquisti bloccati: {e(blocked)}.</p>
<h3>Soglie di sviluppo (decise prima del backtest)</h3><ul>{checks}</ul>
{f'<h3>Controlli di coerenza falliti</h3><ul>{problems}</ul>' if problems else ''}
<h3>Anno per anno (benchmark con la quota investita del mese prima)</h3>
<table><tr><th>Anno</th><th>Strategia</th><th>Benchmark</th><th>Differenza</th></tr>{wf}</table>
{slow._chart([("C3-v1 a 10 bp", s10.navs, "#2a6fdb"), ("Paniere del mese, passivo", res["bench"], "#999999")])}
<h3>Risultato per moneta (le prime 25)</h3><table><tr><th>Moneta</th><th>Posizioni</th><th>Netto USDT</th></tr>{coins}</table>
</body></html>"""
    path = out / f"c3-{stamp}.html"
    path.write_text(doc, encoding="utf-8")
    return path


# --- lancio ---------------------------------------------------------------------------------------

async def fetch(root: Path, end: date, client=None, progress=print) -> list[str]:
    """Elenco delle coppie in USDT dell'archivio, mesi presenti e file giornalieri dal 1/1/2019."""
    import httpx

    from .universe import list_symbols

    own = client is None
    client = client or httpx.AsyncClient(timeout=60, follow_redirects=False)
    try:
        bases = usdt_bases(await list_symbols(client))
        progress(f"Archivio: {len(bases)} coppie in USDT, controllo i mesi presenti")
        cache = root / "c5-mesi.json"  # stesso elenco dei mesi del backtest del candidato 5
        known = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else {}
        sem = asyncio.Semaphore(8)

        async def one(b: str) -> None:
            async with sem:
                known[b] = [m.isoformat() for m in await list_months(client, f"{b}USDT")]
        await asyncio.gather(*(one(b) for b in bases if b not in known))
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(known), encoding="utf-8")
        available = {f"{b}USDT": [date.fromisoformat(m) for m in known.get(b, [])] for b in bases}
        files = plan_files(root, available, end)
        missing = await download(files, slow._print_progress("Scarico le candele giornaliere"), client=client)
        if missing:
            missing = await download(missing, slow._print_progress("Riprovo i file mancanti"), client=client)
        missing = [f for f in missing if not f.path.exists()]
        if missing:
            raise MissingFiles(f"{len(missing)} file dell'archivio non scaricati (primo: {missing[0].url})")
    finally:
        if own:
            await client.aclose()
    return bases


def main(argv: list[str] | None = None) -> int:
    from .. import registry

    ap = argparse.ArgumentParser(description="Backtest di sviluppo del candidato 3 (C3-v1)")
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
    if not reg.get("backtest_c3"):
        print("Le regole del backtest del candidato 3 non sono scritte nel registro ([backtest_c3]): niente corsa.")
        return 2
    try:
        fingerprint = registry.check(TRIAL)
    except registry.RegistryError as exc:
        print(f"Registro prove: {exc}. Niente corsa.")
        return 2
    trial = next(p for p in reg["prova"] if p.get("id") == TRIAL)
    start, end = slow.START, slow.HOLDOUT
    root, out = Path("data/storico"), Path("data/backtest")
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    print(f"Backtest del candidato 3 {start} -> {end} (i mesi dal {slow.HOLDOUT} restano chiusi)")
    try:
        bases = asyncio.run(fetch(root, end))
    except MissingFiles as exc:
        print(f"\n{exc}: con buchi a meta storia il risultato non sarebbe valido. Controlla la connessione e rilancia.")
        return 1
    except Exception as exc:  # noqa: BLE001 - senza l'elenco completo il paniere avrebbe l'errore di sopravvivenza
        print(f"\nNon riesco a leggere l'archivio di Binance ({type(exc).__name__}). Controlla la connessione e rilancia.")
        return 1
    log_path = out / "lanci-c3.json"
    log = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
    rules = rules_digest(reg)
    log.append({"when": stamp, "trial": TRIAL, "fingerprint": fingerprint, "rules": rules, "settings": effective,
                "start": start.isoformat(), "end": end.isoformat()})
    log_path.write_text(json.dumps(log, indent=2), encoding="utf-8")
    daily = load_daily(root, bases, end)
    res = run_all(cfg, daily, start, end, int(trial.get("trade_minimi", 30)))
    meta = {"start": start.isoformat(), "end": end.isoformat(), "holdout": slow.HOLDOUT.isoformat(),
            "fingerprint": fingerprint, "equity": str(cfg.initial_equity), "launches": len(log), "rules": rules}
    path = write_report(res, meta, out, stamp)
    (out / f"c3-{stamp}-posizioni.json").write_text(json.dumps(res["runs"][10].trades, indent=1), encoding="utf-8")
    print(f"\nReport: {path.resolve()}\n  C3-v1: {res['verdict']['label']}")
    if not args.non_aprire:
        webbrowser.open(path.resolve().as_uri())
    return 0 if not res["problems"] else 3


if __name__ == "__main__":
    sys.exit(main())
