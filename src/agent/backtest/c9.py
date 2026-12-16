"""Backtest di sviluppo del candidato 9 (C9-v1, momentum dell'ultima mezz'ora di BTC): backtest_c9.bat.

Stesse regole della prova congelata (`LastHalfHour`, nell'impronta). Le scelte del backtest sono scritte in
[backtest_c9] del registro prove prima di qualsiasi corsa:

- dati: archivio pubblico di Binance, candele da 30 minuti del perpetuo BTCUSDT e regolamenti del funding dal
  1/1/2020 (il primo mese dell'archivio mensile dei futures) al 31/8/2026; i mesi tenuti da parte non si scaricano
  ne si leggono; un mese mancante ferma la corsa; il 1/1/2020 resta senza trade (manca la chiusura delle 17:00 di
  New York del 31/12/2019) ed e contato fra i giorni senza candele;
- un giorno di New York alla volta, dal 1/1/2020 al 31/8/2026: P(T) = chiusura della candela da 30 minuti che
  finisce a T; decisione alle 16:30 con `LastHalfHour.direction`; ingresso a P(16:30) e uscita a P(17:00) con mezzo
  spread e fee per lato sul controvalore; funding sulla posizione per ogni regolamento dopo l'ingresso e fino
  all'uscita compresa (con i regolamenti di Binance alle 0, 8 e 16 UTC non capita mai: il controllo resta);
- costi: 5 bp per lato (taker sui futures) piu mezzo spread; stress con i costi raddoppiati (10 bp e lo spread
  intero);
- blocchi come dal vivo con i conti separati: pausa per drawdown della strategia (10%) o del portafoglio (15%) sullo
  stesso patrimonio, con ripresa il lunedi; limite settimanale (6%) fino a lunedi (il giornaliero non scatta mai
  prima del trade, che e uno al giorno, ma si conta);
- benchmark: lo stesso perpetuo comprato ogni giorno alle 16:30 e venduto alle 17:00, sempre long, 35%, stessi
  costi e stessi blocchi: misura se il segnale aggiunge qualcosa all'effetto dell'ora.

Ogni lancio scrive nel registro dei lanci e nel report l'impronta di C9-v1, quella di questo file e quella della
tabella [backtest_c9].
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
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from ..config import load_config
from ..strategies.last_half_hour import LastHalfHour
from . import slow
from .data import ARCHIVE, Remote, _ms, _rows, _to_dt, download, months
from .source import default_spread

LOAD_FROM = date(2020, 1, 1)  # l'archivio mensile dei futures parte da gennaio 2020
TRIAL = "C9-v1"
PAIR = "BTC/USDT"
COSTS_BP = (5, 10)  # base e stress (costi raddoppiati: anche lo spread intero)
D0 = Decimal(0)
BAR = timedelta(minutes=30)
MAX_SKIPPED = 0.01  # giorni senza le candele necessarie: oltre l'1% la corsa non e valida


def rules_digest(reg: dict) -> dict:
    code = Path(__file__).read_bytes().replace(b"\r\n", b"\n")
    table = json.dumps(reg.get("backtest_c9"), sort_keys=True, ensure_ascii=False, default=str).encode()
    return {"c9_py": hashlib.sha256(code).hexdigest(), "backtest_c9": hashlib.sha256(table).hexdigest()}


# --- dati ----------------------------------------------------------------------------------------

def files(root: Path, end: date) -> dict[str, list[Remote]]:
    if end > slow.HOLDOUT:
        raise slow.HoldoutError(f"fine {end} oltre il {slow.HOLDOUT}: i mesi tenuti da parte restano chiusi")
    s = PAIR.replace("/", "")
    out = {}
    for kind, fmt in (("perp30m", "futures/um/monthly/klines/{s}/30m/{s}-30m-{m:%Y-%m}.zip"),
                      ("funding", "futures/um/monthly/fundingRate/{s}/{s}-fundingRate-{m:%Y-%m}.zip")):
        urls = [f"{ARCHIVE}/" + fmt.format(s=s, m=m) for m in months(LOAD_FROM, end)]
        out[kind] = [Remote(u, root / u.removeprefix(ARCHIVE + "/"), optional=True) for u in urls]
    return out


def gaps(series: dict[str, list[Remote]]) -> list[str]:
    """Ogni mese serve, da gennaio 2020 (il primo mese dell'archivio mensile dei futures)."""
    return [f"{name}: manca {f.url.rsplit('/', 1)[-1]}" for name, fs in series.items() for f in fs if not f.path.exists()]


def load(root: Path, end: date) -> dict:
    """{"close": {fine della candela: chiusura}, "funding": [(istante, tasso)]}; niente oltre `end`."""
    fs = files(root, end)
    limit = datetime(end.year, end.month, end.day, tzinfo=UTC)
    close: dict[datetime, Decimal] = {}
    for f in fs["perp30m"]:
        if f.path.exists():
            for r in _rows(f.path):
                t = _to_dt(_ms(r[0]))
                if t + BAR <= limit:
                    close[t + BAR] = Decimal(r[4])
    funding = {}
    for f in fs["funding"]:
        if f.path.exists():
            for r in _rows(f.path):
                t = _to_dt(_ms(r[0])).replace(second=0, microsecond=0)
                if t < limit:
                    funding[t] = Decimal(r[-1])
    return {"close": close, "funding": sorted(funding.items())}


# --- simulazione -----------------------------------------------------------------------------------

@dataclass
class Sim:
    navs: list[tuple[date, float]] = field(default_factory=list)
    trades: list[dict] = field(default_factory=list)
    skipped: dict[str, int] = field(default_factory=dict)
    missing_days: int = 0
    days: int = 0
    pauses: int = 0
    locks: int = 0
    fees: float = 0.0
    funding: float = 0.0
    funding_events: int = 0
    problems: list[str] = field(default_factory=list)
    final: float = 0.0


def simulate(data: dict, start: date, end: date, cost_bp: int, cfg, *, stress: bool = False, only: int = 0,
             always_long: bool = False, strategy: LastHalfHour | None = None) -> Sim:
    """`only` = 1 o -1 tiene solo i long o solo gli short; `always_long` e il benchmark."""
    st = strategy or LastHalfHour()
    p, r = st.p, cfg.risk
    fee = Decimal(cost_bp) / 10_000
    half = default_spread(PAIR) * (1 if stress else Decimal("0.5"))
    close, funding = data["close"], data["funding"]
    f_times = [t for t, _ in funding]
    cash = Decimal(cfg.initial_equity)
    peak = week_start = day_start = cash
    paused = week_locked = False
    sim = Sim()
    d = start
    while d < end:
        sim.days += 1
        sim.navs.append((d, float(cash)))
        day_start = cash
        if d.weekday() == 0:
            week_start, week_locked = cash, False
            if paused:
                paused, peak = False, cash
                sim.pauses += 1
        d, today = d + timedelta(days=1), d
        pl = st.plan(today)
        px = [close.get(t) for t in (pl.prev_close, pl.first, pl.last_from, pl.entry, pl.exit)]
        if None in px:
            sim.missing_days += 1
            continue
        prev, first, last_from, entry, out = px
        way = 1 if always_long else st.direction(prev, first, last_from, entry)
        if way == 0:
            sim.skipped["segnali discordi"] = sim.skipped.get("segnali discordi", 0) + 1
            continue
        if only and way != only:
            continue
        peak = max(peak, cash)
        if paused or cash <= peak * (1 - r.strategy_drawdown) or cash <= peak * (1 - r.portfolio_drawdown):
            paused = True
            sim.skipped["in pausa per drawdown (ripresa il lunedi)"] = sim.skipped.get(
                "in pausa per drawdown (ripresa il lunedi)", 0) + 1
            continue
        if cash <= day_start * (1 - r.daily_loss):
            sim.locks += 1
            sim.skipped["perdita giornaliera oltre il limite"] = sim.skipped.get("perdita giornaliera oltre il limite", 0) + 1
            continue
        if week_locked or cash <= week_start * (1 - r.weekly_loss):
            sim.locks += 0 if week_locked else 1
            week_locked = True
            sim.skipped["perdita settimanale oltre il limite"] = sim.skipped.get("perdita settimanale oltre il limite", 0) + 1
            continue
        notional = min(cash * p.weight, cash * p.max_leverage)
        fill_in = entry * (1 + way * half)
        fill_out = out * (1 - way * half)
        qty = notional / fill_in
        fees = qty * fill_in * fee + qty * fill_out * fee
        gross = way * qty * (fill_out - fill_in)
        fund = D0
        for k in range(bisect.bisect_right(f_times, pl.entry), bisect.bisect_right(f_times, pl.exit)):
            fund -= way * qty * entry * funding[k][1]  # il long paga il tasso positivo, lo short lo incassa
            sim.funding_events += 1
        pnl = gross - fees + fund
        cash += pnl
        sim.fees += float(fees)
        sim.funding += float(fund)
        sim.trades.append({"day": today.isoformat(), "side": "long" if way > 0 else "short",
                           "entry_at": pl.entry.isoformat(), "exit_at": pl.exit.isoformat(),
                           "entry": float(entry), "exit": float(out), "raw": float(way * (out / entry - 1)),
                           "pnl": float(pnl)})
        peak = max(peak, cash)
        if cash <= week_start * (1 - r.weekly_loss) and not week_locked:
            sim.locks += 1
            week_locked = True
        if not paused and (cash <= peak * (1 - r.strategy_drawdown) or cash <= peak * (1 - r.portfolio_drawdown)):
            paused = True
        if cash <= 0:
            sim.problems.append(f"{today}: patrimonio a zero")
            break
    sim.navs.append((end, float(cash)))
    sim.final = float(cash)
    total = sum((Decimal(str(t["pnl"])) for t in sim.trades), D0)
    if abs(cash - Decimal(cfg.initial_equity) - total) > Decimal("0.05"):
        sim.problems.append("il patrimonio finale non torna con la somma dei trade")
    if sim.days and sim.missing_days / sim.days > MAX_SKIPPED:
        sim.problems.append(f"{sim.missing_days} giorni su {sim.days} senza le candele necessarie")
    return sim


# --- giudizio -------------------------------------------------------------------------------------

def theory(trades: list[dict]) -> tuple[bool, str]:
    """Il segnale prevede il verso dell'ultima mezz'ora: rendimento medio lordo dei trade (senza costi) positivo."""
    if not trades:
        return False, "nessun trade"
    raw = [t["raw"] for t in trades]
    avg = sum(raw) / len(raw)
    hit = sum(1 for x in raw if x > 0) / len(raw)
    return avg > 0, f"medio lordo {avg * 10_000:+.2f} bp a trade, nel verso giusto {hit:.1%}"


def verdict(m5, m10, bm, sides, windows, th, n_trades, min_trades, valid, full) -> dict:
    wf_ok, wf_detail = slow.walk_forward_check(windows)
    checks = [
        ("Profitto netto positivo a 5 bp per lato", m5["total_return"] > 0, f"{m5['total_return']:+.1%} in tutto"),
        ("Con i costi raddoppiati perde al massimo il 3% l'anno", m10["cagr"] >= -slow.MAJOR_LOSS_25,
         f"{m10['cagr']:+.1%} l'anno"),
        ("Sharpe piu alto del benchmark (sempre long nella stessa mezz'ora)", m5["sharpe"] > bm["sharpe"],
         f"{m5['sharpe']:.2f} contro {bm['sharpe']:.2f}"),
        ("Drawdown piu basso del benchmark", m5["max_dd"] < bm["max_dd"], f"{m5['max_dd']:.1%} contro {bm['max_dd']:.1%}"),
        ("Solo i long e solo gli short, ciascuno non negativo a 5 bp",
         all(m["total_return"] >= 0 for m in sides.values()),
         ", ".join(f"{k} {m['total_return']:+.1%}" for k, m in sides.items())),
        ("Come dice la teoria: rendimento medio lordo dei trade positivo", th[0], th[1]),
        (f"Anno per anno: sopra il benchmark in almeno {slow.WF_MIN_WINS} finestre su {slow.WF_WINDOWS}, "
         "e ancora davanti senza l'anno migliore", wf_ok, wf_detail),
        (f"Almeno {min_trades} trade", n_trades >= min_trades, f"{n_trades} trade"),
    ]
    if not valid:
        return {"passed": False, "label": "NON VALIDO: controlli di coerenza falliti", "checks": checks}
    if not full:
        return {"passed": False, "label": "periodo parziale: solo diagnostica, nessun giudizio", "checks": checks}
    passed = all(ok for _, ok, _ in checks)
    return {"passed": passed, "label": "supera le soglie di sviluppo" if passed else "non supera le soglie",
            "checks": checks}


def run_all(cfg, data: dict, start: date, end: date, min_trades: int = 30, progress=print) -> dict:
    progress("C9-v1: corsa a 5 bp per lato")
    s5 = simulate(data, start, end, 5, cfg)
    progress("C9-v1: costi raddoppiati")
    s10 = simulate(data, start, end, 10, cfg, stress=True)
    progress("C9-v1: benchmark, solo long, solo short")
    bench = simulate(data, start, end, 5, cfg, always_long=True)
    sides = {"solo long": slow.nav_metrics(simulate(data, start, end, 5, cfg, only=1).navs),
             "solo short": slow.nav_metrics(simulate(data, start, end, 5, cfg, only=-1).navs)}
    m5, m10, bm = slow.nav_metrics(s5.navs), slow.nav_metrics(s10.navs), slow.nav_metrics(bench.navs)
    windows = slow.walk_forward(s5.navs, bench.navs)
    th = theory(s5.trades)
    problems = s5.problems + s10.problems + bench.problems
    return {"runs": {5: s5, 10: s10}, "bench": bench, "metrics": {5: m5, 10: m10}, "bench_metrics": bm,
            "sides": sides, "windows": windows, "theory": th, "problems": problems,
            "verdict": verdict(m5, m10, bm, sides, windows, th, len(s5.trades), min_trades, valid=not problems,
                               full=(start, end) == (slow.START, slow.HOLDOUT))}


# --- report ---------------------------------------------------------------------------------------

def write_report(res: dict, meta: dict, out: Path, stamp: str) -> Path:
    e = html.escape
    m5, m10, bm, v = res["metrics"][5], res["metrics"][10], res["bench_metrics"], res["verdict"]
    s5 = res["runs"][5]
    rows = "".join(f"<tr><td>{label}</td><td>{fmt.format(m5[k])}</td><td>{fmt.format(m10[k])}</td>"
                   f"<td>{fmt.format(bm[k])}</td></tr>"
                   for label, k, fmt in (("Rendimento totale", "total_return", "{:+.1%}"), ("Annuo composto", "cagr", "{:+.1%}"),
                                         ("Sharpe", "sharpe", "{:.2f}"), ("Drawdown massimo", "max_dd", "{:.1%}")))
    checks = "".join(f"<li>{'&#10003;' if ok else '&#10007;'} {e(n)}: {e(dt)}</li>" for n, ok, dt in v["checks"])
    wf = "".join(f"<tr><td>{w['window']}</td><td>{w['strategy']:+.1%}</td><td>{w['benchmark']:+.1%}</td>"
                 f"<td>{(w['strategy'] - w['benchmark']):+.1%}</td></tr>" for w in res["windows"])
    longs = sum(1 for t in s5.trades if t["side"] == "long")
    skipped = ", ".join(f"{k} {n}" for k, n in sorted(s5.skipped.items(), key=lambda x: -x[1])) or "nessuno"
    problems = "".join(f"<li>{e(p)}</li>" for p in res["problems"][:50])
    doc = f"""<!DOCTYPE html><html lang="it"><head><meta charset="utf-8"><title>Backtest candidato 9 {e(stamp)}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:900px;margin:2em auto;padding:0 1em;color:#222}}
table{{border-collapse:collapse;margin:.5em 0}}td,th{{border-bottom:1px solid #ddd;padding:4px 10px;text-align:right}}
td:first-child,th:first-child{{text-align:left}}</style></head><body>
<h1>Backtest del candidato 9 (C9-v1, ultima mezz'ora di BTC): {e(v['label'])}</h1>
<p>Periodo {e(meta['start'])} &rarr; {e(meta['end'])} (i mesi dal {e(meta['holdout'])} restano chiusi). Candele da 30
minuti del perpetuo BTCUSDT e funding dall'archivio Binance. Impronta {e(meta['fingerprint'][:12])}. Capitale virtuale
{e(meta['equity'])} USDT; regole del backtest in [backtest_c9] (impronta
{e(meta.get('rules', {}).get('backtest_c9', 'n.d.')[:12])}, codice {e(meta.get('rules', {}).get('c9_py', 'n.d.')[:12])}).
Lanci finora: {meta.get('launches', 'n.d.')}.</p>
<table><tr><th></th><th>5 bp</th><th>Costi raddoppiati</th><th>Benchmark 5 bp</th></tr>{rows}</table>
<p>Trade {len(s5.trades)} ({longs} long, {len(s5.trades) - longs} short) su {s5.days} giorni; giorni senza candele
{s5.missing_days}; saltati: {e(skipped)}. Fee {s5.fees:,.0f} USDT, funding {s5.funding:+,.0f} USDT
({s5.funding_events} regolamenti). Pause {s5.pauses}, limiti di perdita {s5.locks}. {e(res['theory'][1])}.</p>
<h3>Soglie di sviluppo (decise prima del backtest)</h3><ul>{checks}</ul>
{f'<h3>Controlli di coerenza falliti</h3><ul>{problems}</ul>' if problems else ''}
<h3>Anno per anno (benchmark sempre long nella stessa mezz'ora)</h3>
<table><tr><th>Anno</th><th>Strategia</th><th>Benchmark</th><th>Differenza</th></tr>{wf}</table>
{slow._chart([("C9-v1 a 5 bp", s5.navs, "#2a6fdb"), ("Sempre long 16:30-17:00", res["bench"].navs, "#999999")])}
</body></html>"""
    path = out / f"c9-{stamp}.html"
    path.write_text(doc, encoding="utf-8")
    return path


# --- lancio ---------------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    from .. import registry

    ap = argparse.ArgumentParser(description="Backtest di sviluppo del candidato 9 (C9-v1)")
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
    if not reg.get("backtest_c9"):
        print("Le regole del backtest del candidato 9 non sono scritte nel registro ([backtest_c9]): niente corsa.")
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
    print(f"Backtest del candidato 9 {start} -> {end} (i mesi dal {slow.HOLDOUT} restano chiusi)")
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
        print(f"\n{len(holes)} mesi mancanti (primo: {holes[0]}): il risultato non sarebbe valido.")
        return 1
    log_path = out / "lanci-c9.json"
    log = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
    rules = rules_digest(reg)
    log.append({"when": stamp, "trial": TRIAL, "fingerprint": fingerprint, "rules": rules, "settings": effective,
                "start": start.isoformat(), "end": end.isoformat()})
    log_path.write_text(json.dumps(log, indent=2), encoding="utf-8")
    res = run_all(cfg, load(root, end), start, end, int(trial.get("trade_minimi", 30)))
    meta = {"start": start.isoformat(), "end": end.isoformat(), "holdout": slow.HOLDOUT.isoformat(),
            "fingerprint": fingerprint, "equity": str(cfg.initial_equity), "launches": len(log), "rules": rules}
    path = write_report(res, meta, out, stamp)
    (out / f"c9-{stamp}-trade.json").write_text(json.dumps(res["runs"][5].trades, indent=1), encoding="utf-8")
    print(f"\nReport: {path.resolve()}\n  C9-v1: {res['verdict']['label']}")
    if not args.non_aprire:
        webbrowser.open(path.resolve().as_uri())
    return 0 if not res["problems"] else 3


if __name__ == "__main__":
    sys.exit(main())
