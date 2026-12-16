"""Backtest di sviluppo del candidato 8 (C8-v1, carry su BTC ed ETH): backtest_c8.bat.

Stesse regole della prova congelata (`Carry`, nell'impronta). Le scelte del backtest sono scritte in [backtest_c8] del
registro prove prima di qualsiasi corsa:

- dati: archivio pubblico di Binance, gli stessi tipi di file gia usati da C6, C7 e C9: candele spot da 1 ora di BTC
  ed ETH, candele da 30 minuti dei perpetui BTCUSDT ed ETHUSDT e regolamenti del funding, dal 1/1/2020 al 31/8/2026;
  i mesi tenuti da parte non si scaricano ne si leggono; un mese mancante dopo il primo presente ferma la corsa;
- un'ora alla volta: alle 00:00 il patrimonio (cassa + spot + profitto aperto dello short, all'apertura delle candele
  di quell'ora); poi il funding dei regolamenti di quell'ora sulle posizioni gia aperte; poi, a ogni regolamento,
  la decisione di `Carry.decide` e il ribilanciamento, eseguiti all'apertura delle candele dell'ora con mezzo spread
  e fee per lato su ogni gamba;
- costi: spot 10 e 25 bp per lato come le soglie comuni, perpetuo la meta (5 e 12,5 bp);
- blocchi come dal vivo con i conti separati: pausa per drawdown della strategia (10%) o del portafoglio (15%) sullo
  stesso patrimonio, limite giornaliero (3%) e settimanale (6%): fermano le aperture, mai chiusure e ribilanciamenti;
  ripresa il lunedi;
- benchmark: lo stesso carry sempre aperto (dal primo regolamento con 7 giorni di storia, mai chiuso, stessi
  ribilanciamenti e costi): misura se il filtro sul funding aggiunge qualcosa.

Ogni lancio scrive nel registro dei lanci e nel report l'impronta di C8-v1, quella di questo file e quella della
tabella [backtest_c8].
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

from ..config import load_config
from ..strategies.carry import Carry
from . import slow
from .data import ARCHIVE, Remote, _ms, _rows, _to_dt, download, months
from .source import default_spread

LOAD_FROM = date(2020, 1, 1)  # l'archivio mensile dei futures parte da gennaio 2020
TRIAL = "C8-v1"
PAIRS = ("BTC/USDT", "ETH/USDT")
COSTS_BP = (10, 25)  # spot; il perpetuo paga la meta
HOUR = timedelta(hours=1)
D0 = Decimal(0)
YEAR_SETTLEMENTS = Decimal(3 * 365)


def rules_digest(reg: dict) -> dict:
    code = Path(__file__).read_bytes().replace(b"\r\n", b"\n")
    table = json.dumps(reg.get("backtest_c8"), sort_keys=True, ensure_ascii=False, default=str).encode()
    return {"c8_py": hashlib.sha256(code).hexdigest(), "backtest_c8": hashlib.sha256(table).hexdigest()}


# --- dati ----------------------------------------------------------------------------------------

SERIES = (("spot1h", "spot/monthly/klines/{s}/1h/{s}-1h-{m:%Y-%m}.zip"),
          ("perp30m", "futures/um/monthly/klines/{s}/30m/{s}-30m-{m:%Y-%m}.zip"),
          ("funding", "futures/um/monthly/fundingRate/{s}/{s}-fundingRate-{m:%Y-%m}.zip"))


def files(root: Path, end: date) -> dict[str, list[Remote]]:
    if end > slow.HOLDOUT:
        raise slow.HoldoutError(f"fine {end} oltre il {slow.HOLDOUT}: i mesi tenuti da parte restano chiusi")
    out = {}
    for pair in PAIRS:
        s = pair.replace("/", "")
        for kind, fmt in SERIES:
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


def load(root: Path, end: date) -> dict:
    """Prezzi d'apertura per istante (spot e perpetuo) e tassi del funding; niente da `end` in poi."""
    fs = files(root, end)
    limit = datetime(end.year, end.month, end.day, tzinfo=UTC)
    out: dict = {"spot": {}, "perp": {}, "funding": {}}
    for pair in PAIRS:
        for kind, key in (("spot1h", "spot"), ("perp30m", "perp")):
            px = {}
            for f in fs[f"{kind}:{pair}"]:
                if f.path.exists():
                    for r in _rows(f.path):
                        t = _to_dt(_ms(r[0]))
                        if t < limit:
                            px[t] = Decimal(r[1])
            out[key][pair] = px
        ev = {}
        for f in fs[f"funding:{pair}"]:
            if f.path.exists():
                for r in _rows(f.path):
                    t = _to_dt(_ms(r[0])).replace(second=0, microsecond=0)
                    if t < limit:
                        ev[t] = Decimal(r[-1])
        out["funding"][pair] = sorted(ev.items())
    return out


# --- simulazione -----------------------------------------------------------------------------------

@dataclass
class Pos:
    qty: Decimal        # stessa quantita spot e short
    short_entry: Decimal
    margin: Decimal     # USDT messi da parte come margine (fanno parte della cassa)
    opened: datetime
    funding: Decimal = D0


@dataclass
class Sim:
    navs: list[tuple[date, float]] = field(default_factory=list)
    trades: list[dict] = field(default_factory=list)
    skipped: dict[str, int] = field(default_factory=dict)
    exposure: dict[date, float] = field(default_factory=dict)
    fees: float = 0.0
    funding: float = 0.0
    rebalances: int = 0
    pauses: int = 0
    locks: int = 0
    open_rates: list[float] = field(default_factory=list)   # tassi incassati mentre la posizione e aperta
    all_rates: list[float] = field(default_factory=list)    # tutti i tassi del periodo
    problems: list[str] = field(default_factory=list)
    final: float = 0.0


def simulate(data: dict, pairs: tuple[str, ...], start: date, end: date, cost_bp: int, cfg, *,
             always_open: bool = False, strategy: Carry | None = None) -> Sim:
    st = strategy or Carry()
    p, r = st.p, cfg.risk
    fee_s = Decimal(cost_bp) / 10_000
    fee_f = fee_s / 2
    half = {x: default_spread(x) / 2 for x in pairs}
    spot, perp, funding = data["spot"], data["perp"], data["funding"]
    times = {x: [t for t, _ in funding[x]] for x in pairs}
    by_hour: dict[datetime, list[tuple[str, int]]] = {}
    for x in pairs:
        for k, (t, _) in enumerate(funding[x]):
            by_hour.setdefault(t.replace(minute=0), []).append((x, k))
    cash = Decimal(cfg.initial_equity)
    pos: dict[str, Pos] = {}
    open_idx: dict[str, int] = {}
    last_s: dict[str, Decimal] = {}
    last_f: dict[str, Decimal] = {}
    peak = day_start = week_start = cash
    paused = day_locked = week_locked = False
    sim = Sim()
    t0 = datetime(start.year, start.month, start.day, tzinfo=UTC)
    t_end = datetime(end.year, end.month, end.day, tzinfo=UTC)

    def nav() -> Decimal:
        return cash + sum((q.qty * last_s[x] + q.qty * (q.short_entry - last_f[x]) for x, q in pos.items()), D0)

    def skip(why: str) -> None:
        sim.skipped[why] = sim.skipped.get(why, 0) + 1

    def close(x: str, at: datetime, why: str) -> None:
        nonlocal cash
        q, h, s, f = pos.pop(x), half[x], last_s[x], last_f[x]
        s_fill, f_fill = s * (1 - h), f * (1 + h)
        fees = q.qty * s_fill * fee_s + q.qty * f_fill * fee_f
        cash += q.qty * s_fill + q.qty * (q.short_entry - f_fill) - fees
        sim.fees += float(fees)
        sim.trades[open_idx.pop(x)].update(closed=at.isoformat(), reason=why, funding=float(q.funding))

    t = t0
    while t < t_end:
        for x in pairs:
            if t in spot[x]:
                last_s[x] = spot[x][t]
            if t in perp[x]:
                last_f[x] = perp[x][t]
        if t.hour == 0:
            eq = nav()
            sim.navs.append((t.date(), float(eq)))
            if eq > 0:
                sim.exposure[t.date()] = float(sum((q.qty * last_s[x] for x, q in pos.items()), D0) / eq)
            day_start, day_locked = eq, False
            if t.weekday() == 0:
                week_start, week_locked = eq, False
                if paused:
                    paused, peak = False, eq
                    sim.pauses += 1
        events = by_hour.get(t, [])
        for x, k in events:  # funding sulle posizioni gia aperte
            rate = funding[x][k][1]
            sim.all_rates.append(float(rate))
            if x in pos and x in last_f:
                q = pos[x]
                got = q.qty * last_f[x] * rate
                cash += got
                q.funding += got
                sim.funding += float(got)
                sim.open_rates.append(float(rate))
        if events:
            eq = nav()
            peak = max(peak, eq)
            if not paused and (eq <= peak * (1 - r.strategy_drawdown) or eq <= peak * (1 - r.portfolio_drawdown)):
                paused = True
            if not day_locked and eq <= day_start * (1 - r.daily_loss):
                day_locked, sim.locks = True, sim.locks + 1
            if not week_locked and eq <= week_start * (1 - r.weekly_loss):
                week_locked, sim.locks = True, sim.locks + 1
        for x, k in events:  # decisioni ai regolamenti
            if x not in last_s or x not in last_f or t not in spot[x] or t not in perp[x]:
                skip("prezzo mancante al regolamento")
                continue
            at = funding[x][k][0]
            if always_open:
                ready = st.window_sum(st.recent(funding[x], times[x], at), at, p.open_days) is not None
                action = "apri" if x not in pos and ready else "resta"
            else:
                action = st.decide(st.recent(funding[x], times[x], at), at, x in pos)
            s, f, h = last_s[x], last_f[x], half[x]
            if action == "chiudi":
                close(x, t, "funding dei 3 giorni negativo")
                continue
            if action == "apri":
                if paused or day_locked or week_locked:
                    skip("in pausa per drawdown (ripresa il lunedi)" if paused else "limite di perdita giornaliero o settimanale")
                    continue
                eq = nav()
                alloc = eq * p.max_weight / 2
                s_fill, f_fill = s * (1 + h), f * (1 - h)
                qty = min(alloc / (s_fill * (1 + fee_s)), alloc * p.max_leverage / f)
                if qty * s_fill < 5:
                    skip("patrimonio troppo piccolo")
                    continue
                fees = qty * s_fill * fee_s + qty * f_fill * fee_f
                cash -= qty * s_fill + fees
                sim.fees += float(fees)
                pos[x] = Pos(qty, f_fill, alloc, t)
                open_idx[x] = len(sim.trades)
                sim.trades.append({"pair": x, "opened": t.isoformat(), "closed": None, "qty": float(qty),
                                   "spot": float(s_fill), "perp": float(f_fill), "reason": None, "funding": 0.0})
                continue
            q = pos.get(x)
            if q is None:
                continue
            m = q.margin + q.qty * (q.short_entry - f)
            if m < p.rebalance_margin * q.qty * f:  # ribilancia: gambe uguali, margine pari allo spot
                cash += q.qty * (q.short_entry - f)  # il profitto aperto dello short entra nel margine
                value = q.qty * s + m
                new = min(value / 2 / s, value / 2 * p.max_leverage / f)
                cut = q.qty - new
                fees = cut * s * h + cut * f * h + cut * s * (1 - h) * fee_s + cut * f * (1 + h) * fee_f
                cash += cut * s - fees  # vende spot; il riacquisto dello short costa solo spread e fee
                sim.fees += float(fees)
                q.qty, q.short_entry, q.margin = new, f, value / 2
                sim.rebalances += 1
        for x, q in pos.items():
            if x in last_f and q.margin + q.qty * (q.short_entry - last_f[x]) <= 0:
                sim.problems.append(f"{t}: margine esaurito su {x} (liquidazione)")
        t += HOUR
    final = nav()
    sim.navs.append((end, float(final)))
    sim.final = float(final)
    if cash < -Decimal("0.01"):
        sim.problems.append("cassa negativa alla fine")
    return sim


# --- giudizio -------------------------------------------------------------------------------------

def theory(s: Sim) -> tuple[bool, str]:
    """Il filtro incassa il funding quando e alto: tasso medio incassato da aperta sopra la media del periodo."""
    if not s.open_rates or not s.all_rates:
        return False, "nessun regolamento incassato"
    a = sum(s.open_rates) / len(s.open_rates) * float(YEAR_SETTLEMENTS)
    b = sum(s.all_rates) / len(s.all_rates) * float(YEAR_SETTLEMENTS)
    return a > b, f"funding medio da aperta {a:+.1%} l'anno contro {b:+.1%} di tutto il periodo"


def verdict(m10, m25, bm, loo, windows, th, opens, min_opens, valid, full) -> dict:
    wf_ok, wf_detail = slow.walk_forward_check(windows)
    worst = min(loo.items(), key=lambda kv: kv[1]["total_return"]) if loo else None
    checks = [
        ("Profitto netto positivo a 10 bp per lato (perpetuo 5)", m10["total_return"] > 0,
         f"{m10['total_return']:+.1%} in tutto"),
        ("A 25 bp per lato (perpetuo 12,5) perde al massimo il 3% l'anno", m25["cagr"] >= -slow.MAJOR_LOSS_25,
         f"{m25['cagr']:+.1%} l'anno"),
        ("Sharpe piu alto del benchmark (carry sempre aperto)", m10["sharpe"] > bm["sharpe"],
         f"{m10['sharpe']:.2f} contro {bm['sharpe']:.2f}"),
        ("Drawdown piu basso del benchmark", m10["max_dd"] < bm["max_dd"],
         f"{m10['max_dd']:.1%} contro {bm['max_dd']:.1%}"),
        ("Con una moneta sola (solo BTC, solo ETH), nessuna versione negativa a 10 bp",
         all(m["total_return"] >= 0 for m in loo.values()),
         f"la peggiore, solo {worst[0].split('/')[0]}: {worst[1]['total_return']:+.1%}" if worst else "n.d."),
        ("Come dice la teoria: incassa il funding quando e alto", th[0], th[1]),
        (f"Anno per anno: sopra il benchmark in almeno {slow.WF_MIN_WINS} finestre su {slow.WF_WINDOWS}, "
         "e ancora davanti senza l'anno migliore", wf_ok, wf_detail),
        (f"Almeno {min_opens} aperture", opens >= min_opens, f"{opens} aperture"),
    ]
    if not valid:
        return {"passed": False, "label": "NON VALIDO: controlli di coerenza falliti", "checks": checks}
    if not full:
        return {"passed": False, "label": "periodo parziale: solo diagnostica, nessun giudizio", "checks": checks}
    passed = all(ok for _, ok, _ in checks)
    return {"passed": passed, "label": "supera le soglie di sviluppo" if passed else "non supera le soglie",
            "checks": checks}


def run_all(cfg, data: dict, start: date, end: date, min_opens: int = 10, progress=print) -> dict:
    runs = {}
    for bp in COSTS_BP:
        progress(f"C8-v1: corsa a {bp} bp per lato")
        runs[bp] = simulate(data, PAIRS, start, end, bp, cfg)
    progress("C8-v1: benchmark e monete da sole")
    bench = simulate(data, PAIRS, start, end, 10, cfg, always_open=True)
    loo = {x: slow.nav_metrics(simulate(data, (x,), start, end, 10, cfg).navs) for x in PAIRS}
    m10, m25, bm = (slow.nav_metrics(s.navs) for s in (runs[10], runs[25], bench))
    windows = slow.walk_forward(runs[10].navs, bench.navs)
    th = theory(runs[10])
    problems = runs[10].problems + runs[25].problems + bench.problems
    avg = sum(runs[10].exposure.values()) / len(runs[10].exposure) if runs[10].exposure else 0.0
    return {"runs": runs, "bench": bench, "metrics": {10: m10, 25: m25}, "bench_metrics": bm, "loo": loo,
            "windows": windows, "theory": th, "problems": problems, "avg_spot": avg,
            "verdict": verdict(m10, m25, bm, loo, windows, th, len(runs[10].trades), min_opens,
                               valid=not problems, full=(start, end) == (slow.START, slow.HOLDOUT))}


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
    skipped = ", ".join(f"{k} {n}" for k, n in sorted(s10.skipped.items(), key=lambda x: -x[1])) or "nessuno"
    by = {x: sum(1 for tr in s10.trades if tr["pair"] == x) for x in PAIRS}
    problems = "".join(f"<li>{e(p)}</li>" for p in res["problems"][:50])
    doc = f"""<!DOCTYPE html><html lang="it"><head><meta charset="utf-8"><title>Backtest candidato 8 {e(stamp)}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:900px;margin:2em auto;padding:0 1em;color:#222}}
table{{border-collapse:collapse;margin:.5em 0}}td,th{{border-bottom:1px solid #ddd;padding:4px 10px;text-align:right}}
td:first-child,th:first-child{{text-align:left}}</style></head><body>
<h1>Backtest del candidato 8 (C8-v1, carry su BTC ed ETH): {e(v['label'])}</h1>
<p>Periodo {e(meta['start'])} &rarr; {e(meta['end'])} (i mesi dal {e(meta['holdout'])} restano chiusi). Spot da 1 ora,
perpetui da 30 minuti e funding dall'archivio Binance. Impronta {e(meta['fingerprint'][:12])}. Capitale virtuale
{e(meta['equity'])} USDT; regole del backtest in [backtest_c8] (impronta
{e(meta.get('rules', {}).get('backtest_c8', 'n.d.')[:12])}, codice {e(meta.get('rules', {}).get('c8_py', 'n.d.')[:12])}).
Lanci finora: {meta.get('launches', 'n.d.')}.</p>
<table><tr><th></th><th>10 bp</th><th>25 bp</th><th>Benchmark 10 bp</th></tr>{rows}
<tr><td>Spot medio</td><td>{res['avg_spot']:.1%}</td><td></td><td></td></tr></table>
<p>Aperture {len(s10.trades)} ({', '.join(f'{x.split("/")[0]} {n}' for x, n in by.items())}); ribilanciamenti
{s10.rebalances}. Funding incassato {s10.funding:+,.0f} USDT, fee e spread {s10.fees:,.0f} USDT. Pause {s10.pauses},
limiti di perdita {s10.locks}. Saltati: {e(skipped)}. {e(res['theory'][1])}.</p>
<h3>Soglie di sviluppo (decise prima del backtest)</h3><ul>{checks}</ul>
{f'<h3>Controlli di coerenza falliti</h3><ul>{problems}</ul>' if problems else ''}
<h3>Anno per anno (benchmark: carry sempre aperto)</h3>
<table><tr><th>Anno</th><th>Strategia</th><th>Benchmark</th><th>Differenza</th></tr>{wf}</table>
{slow._chart([("C8-v1 a 10 bp", s10.navs, "#2a6fdb"), ("Carry sempre aperto", res["bench"].navs, "#999999")])}
</body></html>"""
    path = out / f"c8-{stamp}.html"
    path.write_text(doc, encoding="utf-8")
    return path


# --- lancio ---------------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    from .. import registry

    ap = argparse.ArgumentParser(description="Backtest di sviluppo del candidato 8 (C8-v1)")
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
    if not reg.get("backtest_c8"):
        print("Le regole del backtest del candidato 8 non sono scritte nel registro ([backtest_c8]): niente corsa.")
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
    print(f"Backtest del candidato 8 {start} -> {end} (i mesi dal {slow.HOLDOUT} restano chiusi)")
    series = files(root, end)
    try:
        wanted = [f for fs in series.values() for f in fs]
        missing = asyncio.run(download(wanted, slow._print_progress("Scarico i dati")))
        if missing:
            asyncio.run(download(missing, slow._print_progress("Riprovo i file mancanti")))
    except Exception as exc:  # noqa: BLE001
        print(f"\nNon riesco a scaricare dall'archivio di Binance ({type(exc).__name__}). Controlla la connessione.")
        return 1
    holes = gaps(series)
    if holes:
        print(f"\n{len(holes)} mesi mancanti a meta storia (primo: {holes[0]}): il risultato non sarebbe valido.")
        return 1
    log_path = out / "lanci-c8.json"
    log = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
    rules = rules_digest(reg)
    log.append({"when": stamp, "trial": TRIAL, "fingerprint": fingerprint, "rules": rules, "settings": effective,
                "start": start.isoformat(), "end": end.isoformat()})
    log_path.write_text(json.dumps(log, indent=2), encoding="utf-8")
    print("Leggo i file (qualche minuto)...")
    res = run_all(cfg, load(root, end), start, end, int(trial.get("aperture_minime", 10)))
    meta = {"start": start.isoformat(), "end": end.isoformat(), "holdout": slow.HOLDOUT.isoformat(),
            "fingerprint": fingerprint, "equity": str(cfg.initial_equity), "launches": len(log), "rules": rules}
    path = write_report(res, meta, out, stamp)
    (out / f"c8-{stamp}-aperture.json").write_text(json.dumps(res["runs"][10].trades, indent=1), encoding="utf-8")
    print(f"\nReport: {path.resolve()}\n  C8-v1: {res['verdict']['label']}")
    if not args.non_aprire:
        webbrowser.open(path.resolve().as_uri())
    return 0 if not res["problems"] else 3


if __name__ == "__main__":
    sys.exit(main())
