"""Backtest di sviluppo del candidato 5 (C5-v1, deviazione e riconquista del supporto): backtest_c5.bat.

Stesse regole e stesse funzioni della prova congelata: la strategia `SupportReclaim` (file nell'impronta) per
i setup e `choose_basket` (file nell'impronta) per il paniere del mese. Le scelte del backtest sono scritte in
[backtest_c5] del registro prove prima di qualsiasi corsa:

- dati: candele giornaliere dell'archivio pubblico di Binance (file mensili 1d), dal 1/7/2019 (storico per i 61
  giorni e per il supporto a 60 giorni) al 31/8/2026; i mesi tenuti da parte non si scaricano ne si leggono;
- monete: tutte le coppie spot in USDT presenti nell'archivio in quel momento, comprese quelle tolte dopo (niente
  errore di sopravvivenza). Dal vivo il paniere parte dalle 50 con piu volume a 24 ore: qui da tutte;
- paniere: il primo del mese, le 10 monete con piu volume (chiusura x volume) del mese prima, con le esclusioni
  della prova; vale per i ritest di quel mese;
- trade, come nell'ombra (`shadow.py`): ingresso all'apertura del giorno dopo il ritest, ricontrollato a quel
  prezzo (apertura sotto lo stop o stop oltre il 15% = niente trade), obiettivo a 3R da li; nei giorni dopo
  prima l'apertura (sopra l'obiettivo o sotto lo stop), poi minimo e massimo con lo stop prima; uscita alla
  chiusura del 30esimo giorno. Un trade alla volta per moneta;
- costi: fee per lato (10 e 25 bp) e mezzo spread su ogni esecuzione (lo spread del backtest: 1 bp BTC ed ETH,
  2 bp le altre); i prezzi che fanno scattare stop e obiettivo sono quelli delle candele;
- Risk Manager attuale: 0,75% del patrimonio perso allo stop (fee comprese), mai oltre la cassa, rischio aperto
  al massimo 4%, obiettivo almeno 6 volte i costi, una posizione per moneta; pausa per drawdown del portafoglio
  (15%) o della strategia (10%) e limite settimanale (6%): niente nuovi ingressi, ripresa il lunedi come negli
  altri backtest (dal vivo: /riprendi);
- un giorno mancante con un trade aperto (o la moneta tolta dal listino): uscita allo stop (l'ultima chiusura di
  un trade aperto e sempre sopra lo stop), contata;
- dopo un'uscita, la stessa moneta non rientra lo stesso giorno (come l'ombra e il live: alle 00:00 la posizione
  c'era ancora);
- un file che l'elenco dell'archivio dice presente ma che non si scarica (dopo un secondo tentativo) ferma la
  corsa: un buco a meta storia cambierebbe setup, trade e paniere.

Limiti dichiarati: candele giornaliere, non minuti (l'ingresso dal vivo e un limit al bid alle 00:05, qui
l'apertura piu mezzo spread); il limite di perdita giornaliero (3%) non si vede con candele giornaliere; la regola
congelata dei token a leva esclude anche monete che finiscono per UP/DOWN/BULL/BEAR senza esserlo (per esempio JUP),
come nell'ombra; una moneta stabile che perde l'aggancio per un mese entra nel paniere (il report conta i mesi).

Ogni lancio scrive nel registro dei lanci e nel report l'impronta di C5-v1, quella di questo file e quella della
tabella [backtest_c5]: le regole della corsa non si possono cambiare dopo senza che si veda.
"""

from __future__ import annotations

import argparse
import asyncio
import bisect
import hashlib
import html
import json
import sys
import webbrowser
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from ..config import load_config
from ..data.source import Candle
from ..strategies.support_basket import BASKET_SIZE, choose_basket, month_of
from ..strategies.support_reclaim import SupportReclaim
from . import slow
from .data import ARCHIVE, LISTING, Remote, _ms, _rows, _to_dt, check_url, download, months
from .source import default_spread

LOAD_FROM = date(2019, 7, 1)   # 61 chiusure e il supporto a 60 giorni prima del 1/1/2020, e il mese del paniere
RANK_EXTRA = 30                # monete in piu nella classifica del mese: servono a togliere una moneta alla volta
TRIAL = "C5-v1"
D0 = Decimal(0)
STABLES = {"USDC", "BUSD", "TUSD", "USDP", "PAX", "DAI", "FDUSD", "UST", "USTC", "SUSD", "EUR", "GBP", "AEUR",
           "EURI", "USDE", "XUSD", "BKRW", "IDRT", "BIDR"}  # solo per contare, nel report: la regola e quella congelata


class MissingFiles(RuntimeError):
    pass


def rules_digest(reg: dict) -> dict:
    """Impronte delle regole della corsa: questo file e la tabella [backtest_c5] (fuori dall'impronta di C5-v1)."""
    code = Path(__file__).read_bytes().replace(b"\r\n", b"\n")
    table = json.dumps(reg.get("backtest_c5"), sort_keys=True, ensure_ascii=False, default=str).encode()
    return {"c5_py": hashlib.sha256(code).hexdigest(), "backtest_c5": hashlib.sha256(table).hexdigest()}


# --- dati ----------------------------------------------------------------------------------------

def _daily_file(root: Path, symbol: str, m: date) -> Remote:
    url = f"{ARCHIVE}/spot/monthly/klines/{symbol}/1d/{symbol}-1d-{m:%Y-%m}.zip"
    return Remote(url, root / url.removeprefix(ARCHIVE + "/"), optional=True)


def usdt_bases(symbols: list[str]) -> list[str]:
    """Basi delle coppie in USDT dell'archivio (le esclusioni della prova le applica choose_basket)."""
    return sorted({s[:-4] for s in symbols if s.endswith("USDT") and len(s) > 4})


async def list_months(client, symbol: str) -> list[date]:
    """Mesi con il file giornaliero di una coppia nell'archivio (una richiesta per coppia, pagine da 1000)."""
    ns = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
    out, marker = [], ""
    while True:
        r = await client.get(check_url(LISTING + f"{symbol}/1d/" + (f"&marker={marker}" if marker else "")))
        r.raise_for_status()
        root = ET.fromstring(r.text)
        keys = [k.text or "" for k in root.findall("s3:Contents/s3:Key", ns)]
        for k in keys:
            name = k.rsplit("/", 1)[-1]
            if name.endswith(".zip"):
                y, m = name.removesuffix(".zip").rsplit("-", 2)[-2:]
                out.append(date(int(y), int(m), 1))
        if root.findtext("s3:IsTruncated", default="false", namespaces=ns) != "true" or not keys:
            return sorted(set(out))
        marker = root.findtext("s3:NextMarker", default="", namespaces=ns) or keys[-1]


def plan_files(root: Path, available: dict[str, list[date]], end: date) -> list[Remote]:
    """File da leggere: solo i mesi dal 1/7/2019 a prima di `end` (mai i mesi tenuti da parte)."""
    if end > slow.HOLDOUT:
        raise slow.HoldoutError(f"fine {end} oltre il {slow.HOLDOUT}: i mesi tenuti da parte restano chiusi")
    wanted = set(months(LOAD_FROM, end))
    return [_daily_file(root, s, m) for s, ms in sorted(available.items()) for m in ms if m in wanted]


def load_daily(root: Path, bases: list[str], end: date) -> dict[str, list[Candle]]:
    """Candele giornaliere chiuse di ogni coppia, dai file mensili gia scaricati; mai giorni da `end`."""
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


# --- paniere e setup -------------------------------------------------------------------------------

def monthly_ranking(daily: dict[str, list[Candle]], start: date, end: date) -> dict[date, list[str]]:
    """Per ogni mese, le monete in ordine di paniere (le prime 10 sono il paniere; le altre servono solo a
    togliere una moneta alla volta). choose_basket guarda solo i 100 giorni prima: e la stessa scelta."""
    days = {p: [c.open_time.date() for c in cs] for p, cs in daily.items()}
    out = {}
    for m in months(start, end):
        window = {}
        for p, cs in daily.items():
            i = bisect.bisect_left(days[p], m)
            if i:
                window[p] = cs[max(0, i - 100):i]
        out[m] = [r["pair"] for r in choose_basket(m, {}, window, size=BASKET_SIZE + RANK_EXTRA)]
    return out


def baskets_without(ranking: dict[date, list[str]], excluded: frozenset[str]) -> dict[date, list[str]]:
    return {m: [p for p in r if p not in excluded][:BASKET_SIZE] for m, r in ranking.items()}


def all_signals(daily: dict[str, list[Candle]]) -> dict[str, dict[date, object]]:
    """Ritest di ogni moneta sull'intero storico (la strategia congelata, una moneta alla volta)."""
    out = {}
    for p, cs in daily.items():
        s = SupportReclaim((p,))
        s.warmup(cs)
        out[p] = {sig.day: sig for sig in s.signals}
    return out


# --- simulazione -----------------------------------------------------------------------------------

@dataclass
class Pos:
    pair: str
    entry_day: date
    entry: Decimal       # apertura del giorno (prezzo della regola)
    fill: Decimal        # prezzo pagato (apertura + mezzo spread)
    stop: Decimal
    target: Decimal
    qty: Decimal
    risk: Decimal        # perdita allo stop, fee comprese
    signal_day: date


@dataclass
class Sim:
    navs: list[tuple[date, float]] = field(default_factory=list)
    exposure: dict[date, float] = field(default_factory=dict)
    trades: list[dict] = field(default_factory=list)
    skipped: dict[str, int] = field(default_factory=dict)
    pauses: int = 0
    problems: list[str] = field(default_factory=list)
    final: float = 0.0


def simulate(daily: dict[str, list[Candle]], signals: dict[str, dict], baskets: dict[date, list[str]],
             start: date, end: date, cost_bp: int, cfg) -> Sim:
    """Un giorno alla volta: uscite all'apertura, ingressi all'apertura, poi minimo e massimo, poi la chiusura."""
    fee = Decimal(cost_bp) / 10_000
    r = cfg.risk
    by_day = {p: {c.open_time.date(): c for c in cs} for p, cs in daily.items()}
    half = {p: default_spread(p) / 2 for p in daily}
    cash = Decimal(cfg.initial_equity)
    last: dict[str, Decimal] = {}
    open_: dict[str, Pos] = {}
    sim = Sim()
    peak = strat_peak = week_start = cash
    paused = False
    realized = D0

    def nav() -> Decimal:
        return cash + sum((p.qty * last.get(p.pair, p.entry) for p in open_.values()), D0)

    def skip(why: str) -> None:
        sim.skipped[why] = sim.skipped.get(why, 0) + 1

    exited: set[str] = set()  # monete uscite oggi: non rientrano lo stesso giorno

    def close(p: Pos, day: date, px: Decimal, why: str) -> None:
        nonlocal cash, realized
        exited.add(p.pair)
        fill = px * (1 - half[p.pair])
        cash += p.qty * fill * (1 - fee)
        pnl = p.qty * fill * (1 - fee) - p.qty * p.fill * (1 + fee)
        realized += pnl
        sim.trades.append({"pair": p.pair, "signal_day": p.signal_day.isoformat(), "entry_day": p.entry_day.isoformat(),
                           "exit_day": day.isoformat(), "entry": float(p.fill), "exit": float(fill),
                           "reason": why, "pnl": float(pnl), "r": float(pnl / p.risk) if p.risk > 0 else 0.0})
        del open_[p.pair]

    d = start
    while d < end:
        # 00:00 di d: valore con le chiusure di ieri; il lunedi la ripresa automatica e una settimana nuova
        eq = nav()
        sim.navs.append((d, float(eq)))
        if d.weekday() == 0:
            week_start = eq
            if paused:
                paused, peak, strat_peak = False, eq, eq
                sim.pauses += 1
        peak, strat_peak = max(peak, eq), max(strat_peak, eq)
        exited.clear()
        # 1. uscite all'apertura (dal secondo giorno del trade) e giorni mancanti
        for p in sorted(open_.values(), key=lambda x: x.pair):
            c = by_day[p.pair].get(d)
            if c is None:
                close(p, d, min(last.get(p.pair, p.stop), p.stop), "giorno mancante: uscita allo stop")
                continue
            if d > p.entry_day and c.open >= p.target:
                close(p, d, c.open, "obiettivo (apertura sopra)")
            elif d > p.entry_day and c.open <= p.stop:
                close(p, d, c.open, "stop (apertura sotto)")
        # 2. ingressi all'apertura: i ritest di ieri delle monete del paniere del mese del ritest
        y = d - timedelta(days=1)
        basket = baskets.get(month_of(y), [])
        for pair in basket:
            sig = signals.get(pair, {}).get(y)
            if sig is None:
                continue
            if sig.skipped:
                skip(sig.skipped)
                continue
            if pair in open_ or pair in exited:
                skip("trade gia aperto sulla moneta")
                continue
            c = by_day[pair].get(d)
            if c is None:
                skip("giorno d'ingresso mancante")
                continue
            entry, stop = c.open, sig.stop
            if entry <= stop:
                skip("apertura gia sotto lo stop")
                continue
            if (entry - stop) / entry > Decimal("0.15"):
                skip("stop oltre il 15% dall'apertura")
                continue
            target = entry + 3 * (entry - stop)
            eq = nav()
            if paused or eq <= peak * (1 - r.portfolio_drawdown) or eq <= strat_peak * (1 - r.strategy_drawdown):
                if not paused:
                    paused = True
                skip("in pausa per drawdown (ripresa il lunedi)")
                continue
            if eq <= week_start * (1 - r.weekly_loss):
                skip("perdita settimanale oltre il limite")
                continue
            fill, stop_fill = entry * (1 + half[pair]), stop * (1 - half[pair])
            if target - entry < r.min_reward_cost_ratio * (entry * fee + target * fee):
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
            if sum((p.risk for p in open_.values()), D0) + risk > eq * r.max_open_risk:
                skip("rischio aperto oltre il limite")
                continue
            cash -= qty * fill * (1 + fee)
            open_[pair] = Pos(pair, d, entry, fill, stop, target, qty, risk, y)
        # 3. nel giorno: stop prima dell'obiettivo, poi l'uscita a tempo alla chiusura del 30esimo giorno
        for p in sorted(open_.values(), key=lambda x: x.pair):
            c = by_day[p.pair][d]
            if c.low <= p.stop:
                close(p, d, p.stop, "stop")
            elif c.high >= p.target:
                close(p, d, p.target, "obiettivo")
            elif (d - p.entry_day).days + 1 >= 30:
                close(p, d, c.close, "30 giorni")
        for pair, days_ in by_day.items():
            c = days_.get(d)
            if c is not None:
                last[pair] = c.close
        if cash < -Decimal("0.01"):
            sim.problems.append(f"{d}: cassa negativa")
        eq = nav()
        sim.exposure[d] = float((eq - cash) / eq) if eq > 0 else 0.0
        d += timedelta(days=1)
    final = nav()
    sim.navs.append((end, float(final)))
    sim.final = float(final)
    open_pnl = sum((p.qty * last.get(p.pair, p.entry) - p.qty * p.fill * (1 + fee) for p in open_.values()), D0)
    if abs(final - Decimal(cfg.initial_equity) - realized - open_pnl) > Decimal("0.01"):
        sim.problems.append("il patrimonio finale non torna con i profitti realizzati e aperti")
    for p in open_.values():
        sim.trades.append({"pair": p.pair, "signal_day": p.signal_day.isoformat(), "entry_day": p.entry_day.isoformat(),
                           "exit_day": None, "reason": "aperto alla fine", "pnl": None, "r": None})
    return sim


def basket_benchmark(daily: dict[str, list[Candle]], baskets: dict[date, list[str]], days: list[date], share,
                     cost: float, initial: float) -> list[tuple[date, float]]:
    """Il paniere del mese sempre tenuto, a pesi uguali, con quota investita `share` (o per mese), ribilanciato
    il primo giorno di ogni mese con le chiusure di ieri; mezzo spread e costo sulle quantita scambiate."""
    closes = {p: {c.open_time.date(): float(c.close) for c in cs} for p, cs in daily.items()}
    half = {p: float(default_spread(p)) / 2 for p in daily}
    units: dict[str, float] = {}
    last: dict[str, float] = {}
    cash, out, month = initial, [], None
    for d in days:
        prev = d - timedelta(days=1)
        for p in set(units) | set(baskets.get(month_of(d), [])):
            if prev in closes.get(p, {}):
                last[p] = closes[p][prev]
        nav = cash + sum(u * last[p] for p, u in units.items())
        out.append((d, nav))
        if month_of(d) != month:
            month = month_of(d)
            q = share.get((d.year, d.month), 0.0) if isinstance(share, dict) else share
            members = [p for p in baskets.get(month, []) if p in last]
            target = {p: nav * q / len(members) for p in members} if members else {}
            for p in sorted(set(units) | set(target)):
                px, h = last[p], half.get(p, 0.0)
                have, want = units.get(p, 0.0) * px, target.get(p, 0.0)
                if want > have:
                    qty = (want - have) / (px * (1 + h))
                    cash -= qty * px * (1 + h) * (1 + cost)
                    units[p] = units.get(p, 0.0) + qty
                elif have > want:
                    qty = (have - want) / px
                    cash += qty * px * (1 - h) * (1 - cost)
                    units[p] = units.get(p, 0.0) - qty
    return out


# --- giudizio -------------------------------------------------------------------------------------

def closed(trades: list[dict]) -> list[dict]:
    return [t for t in trades if t["pnl"] is not None]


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
        ("Come dice la teoria: i ritest del supporto riconquistato rendono in media (R medio positivo a 10 bp)",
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


def run_all(cfg, daily: dict[str, list[Candle]], start: date, end: date, min_trades: int, progress=print) -> dict:
    coins = len(daily)
    progress(f"Classifiche mensili e setup su {coins} monete")
    ranking = monthly_ranking(daily, start, end)
    baskets = baskets_without(ranking, frozenset())
    # Solo le monete che entrano in una classifica possono avere trade o stare nel benchmark.
    keep = {p for r in ranking.values() for p in r}
    daily = {p: cs for p, cs in daily.items() if p in keep}
    signals = all_signals(daily)
    problems = [f"{m}: paniere di {len(b)} monete" for m, b in baskets.items() if len(b) < BASKET_SIZE]
    runs = {}
    for bp in slow.COSTS_BP:
        progress(f"C5-v1: corsa a {bp} bp per lato")
        runs[bp] = simulate(daily, signals, baskets, start, end, bp, cfg)
    s10, s25 = runs[10], runs[25]
    m10, m25 = slow.nav_metrics(s10.navs), slow.nav_metrics(s25.navs)
    days = [d for d, _ in s10.navs]
    avg = sum(s10.exposure.values()) / len(s10.exposure) if s10.exposure else 0.0
    bench = basket_benchmark(daily, baskets, days, avg, 10 / 10_000, float(cfg.initial_equity))
    bench_lag = basket_benchmark(daily, baskets, days, slow.lagged_shares(s10.exposure), 10 / 10_000,
                                 float(cfg.initial_equity))
    traded = sorted({t["pair"] for t in s10.trades})
    loo = {}
    for i, pair in enumerate(traded):
        progress(f"C5-v1: senza {pair.split('/')[0]} ({i + 1}/{len(traded)})")
        loo[pair] = slow.nav_metrics(simulate(daily, signals, baskets_without(ranking, frozenset({pair})),
                                              start, end, 10, cfg).navs)
    windows = slow.walk_forward(s10.navs, bench_lag)
    all_problems = problems + s10.problems + s25.problems
    bm = slow.nav_metrics(bench)
    stable_months = sum(1 for b in baskets.values() if any(p.split("/")[0] in STABLES for p in b))
    return {"baskets": {m.isoformat(): b for m, b in baskets.items()}, "runs": runs, "stable_months": stable_months, "metrics": {10: m10, 25: m25},
            "bench": bench, "bench_metrics": bm, "avg_invested": avg, "loo": loo, "windows": windows,
            "problems": all_problems, "coins": coins,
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
                   for label, k, fmt in (("Rendimento totale", "total_return", "{:+.1%}"), ("Annuo composto", "cagr", "{:+.1%}"),
                                         ("Sharpe", "sharpe", "{:.2f}"), ("Drawdown massimo", "max_dd", "{:.1%}")))
    checks = "".join(f"<li>{'&#10003;' if ok else '&#10007;'} {e(n)}: {e(dt)}</li>" for n, ok, dt in v["checks"])
    wf = "".join(f"<tr><td>{w['window']}</td><td>{w['strategy']:+.1%}</td><td>{w['benchmark']:+.1%}</td>"
                 f"<td>{(w['strategy'] - w['benchmark']):+.1%}</td></tr>" for w in res["windows"])
    per_year: dict[str, list[float]] = {}
    for t in done:
        per_year.setdefault(t["exit_day"][:4], []).append(t["r"])
    years = "".join(f"<tr><td>{y}</td><td>{len(rs)}</td><td>{sum(rs) / len(rs):+.2f}</td>"
                    f"<td>{sum(1 for x in rs if x > 0) / len(rs):.0%}</td></tr>" for y, rs in sorted(per_year.items()))
    skipped = ", ".join(f"{k} {n}" for k, n in sorted(s10.skipped.items(), key=lambda x: -x[1])) or "nessuno"
    problems = "".join(f"<li>{e(p)}</li>" for p in res["problems"][:50])
    last_trades = "".join(f"<tr><td>{e(t['pair'].split('/')[0])}</td><td>{t['entry_day']}</td><td>{t['exit_day']}</td>"
                          f"<td>{e(t['reason'])}</td><td>{t['r']:+.2f}</td></tr>" for t in done[-30:])
    doc = f"""<!DOCTYPE html><html lang="it"><head><meta charset="utf-8"><title>Backtest candidato 5 {e(stamp)}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:900px;margin:2em auto;padding:0 1em;color:#222}}
table{{border-collapse:collapse;margin:.5em 0}}td,th{{border-bottom:1px solid #ddd;padding:4px 10px;text-align:right}}
td:first-child,th:first-child{{text-align:left}}</style></head><body>
<h1>Backtest del candidato 5 (C5-v1): {e(v['label'])}</h1>
<p>Periodo {e(meta['start'])} &rarr; {e(meta['end'])} (i mesi dal {e(meta['holdout'])} restano chiusi). Candele giornaliere
dell'archivio Binance, {res['coins']} coppie in USDT comprese quelle tolte dopo. Impronta {e(meta['fingerprint'][:12])}.
Capitale virtuale {e(meta['equity'])} USDT; 0,75% a rischio per trade; regole del backtest in [backtest_c5] del registro
(impronta {e(meta.get('rules', {}).get('backtest_c5', 'n.d.')[:12])}, codice {e(meta.get('rules', {}).get('c5_py', 'n.d.')[:12])}).
Lanci del backtest del candidato 5 finora: {meta.get('launches', 'n.d.')}. Mesi con una moneta stabile nel paniere
(informativo, la regola e quella congelata): {res.get('stable_months', 0)}.</p>
<table><tr><th></th><th>10 bp</th><th>25 bp</th><th>Benchmark 10 bp</th></tr>{rows}
<tr><td>Investito medio</td><td>{res['avg_invested']:.1%}</td><td></td><td>uguale</td></tr></table>
<p>Trade chiusi {len(done)}: {e(', '.join(f'{k} {n}' for k, n in sorted(reasons.items())))}. Pause per drawdown
{s10.pauses}. Ritest senza trade: {e(skipped)}.</p>
<h3>Soglie di sviluppo (decise prima del backtest)</h3><ul>{checks}</ul>
{f'<h3>Controlli di coerenza falliti</h3><ul>{problems}</ul>' if problems else ''}
<h3>Anno per anno (benchmark con la quota investita del mese prima)</h3>
<table><tr><th>Anno</th><th>Strategia</th><th>Benchmark</th><th>Differenza</th></tr>{wf}</table>
<h3>Trade per anno di uscita</h3><table><tr><th>Anno</th><th>Trade</th><th>R medio</th><th>Vinti</th></tr>{years}</table>
{slow._chart([("C5-v1 a 10 bp", s10.navs, "#2a6fdb"), ("Paniere del mese, passivo", res["bench"], "#999999")])}
<h3>Ultimi 30 trade</h3><table><tr><th>Moneta</th><th>Ingresso</th><th>Uscita</th><th>Motivo</th><th>R</th></tr>{last_trades}</table>
</body></html>"""
    path = out / f"c5-{stamp}.html"
    path.write_text(doc, encoding="utf-8")
    return path


# --- lancio ---------------------------------------------------------------------------------------

async def fetch(root: Path, end: date, client=None, progress=print) -> list[str]:
    """Elenco delle coppie in USDT dell'archivio, mesi presenti e file giornalieri (solo la prima volta)."""
    import httpx

    from .universe import list_symbols

    own = client is None
    client = client or httpx.AsyncClient(timeout=60, follow_redirects=False)
    try:
        bases = usdt_bases(await list_symbols(client))
        progress(f"Archivio: {len(bases)} coppie in USDT, controllo i mesi presenti (solo la prima volta)")
        cache = root / "c5-mesi.json"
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
        if missing:  # l'elenco li dice presenti: un secondo tentativo, poi la corsa si ferma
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

    ap = argparse.ArgumentParser(description="Backtest di sviluppo del candidato 5 (C5-v1)")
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
    if not reg.get("backtest_c5"):
        print("Le regole del backtest del candidato 5 non sono scritte nel registro ([backtest_c5]): niente corsa.")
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
    print(f"Backtest del candidato 5 {start} -> {end} (i mesi dal {slow.HOLDOUT} restano chiusi)")
    try:
        bases = asyncio.run(fetch(root, end))
    except MissingFiles as exc:
        print(f"\n{exc}: con buchi a meta storia il risultato non sarebbe valido. Controlla la connessione e rilancia.")
        return 1
    except Exception as exc:  # noqa: BLE001 - senza l'elenco completo il paniere avrebbe l'errore di sopravvivenza
        print(f"\nNon riesco a leggere l'archivio di Binance ({type(exc).__name__}). Controlla la connessione e rilancia.")
        return 1
    log_path = out / "lanci-c5.json"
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
    (out / f"c5-{stamp}-trade.json").write_text(json.dumps(res["runs"][10].trades, indent=1), encoding="utf-8")
    print(f"\nReport: {path.resolve()}\n  C5-v1: {res['verdict']['label']}")
    if not args.non_aprire:
        webbrowser.open(path.resolve().as_uri())
    return 0 if not res["problems"] else 3


if __name__ == "__main__":
    sys.exit(main())
