"""Verdetto finale delle strategie lente (verdetto_finale_lenti.bat): apre i mesi tenuti da parte, una volta.

Regole scritte in [verdetto_finale_lenti] del registro prove PRIMA di aprire: quale prova (il solo vincitore),
quale periodo, quali costi e quale benchmark. Le soglie sono quelle di [mesi_tenuti_da_parte], decise prima di
qualsiasi backtest: drawdown massimo, al massimo N punti peggio del benchmark, ordini e pesi coerenti.

Una volta sola: prima si scaricano i dati (scaricare non mostra risultati; con un file mancante ci si ferma senza
aprire nulla), poi l'apertura si scrive, prima di simulare, in data/backtest/verdetto-lenti.json e anche fuori dalla
cartella del progetto (~/.telegram-trading-agent/verdetto-lenti.json, creato in esclusiva): un secondo lancio si
rifiuta, anche da un'altra copia del progetto o se il primo e stato interrotto, e anche quando il registro ha gia
l'esito (aperto_il in [verdetto_finale_lenti]). La prova deve avere ancora l'impronta approvata.
Capitale virtuale nuovo all'inizio del periodo, storico iniziale dei giorni prima: come un avvio dal vivo.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import json
import os
import sys
import webbrowser
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from ..config import load_config
from . import slow
from .slow_source import SOURCE_VERSION

FINAL_LOG = "verdetto-lenti.json"


class FinalError(ValueError):
    pass


def final_rules(reg: dict, today: date) -> dict:
    """Le regole scritte nel registro prima di aprire, controllate."""
    sec = reg.get("verdetto_finale_lenti")
    if not sec:
        raise FinalError("il registro prove non dice ancora quale prova apre i mesi tenuti da parte "
                         "([verdetto_finale_lenti])")
    start, end = date.fromisoformat(sec["da"]), date.fromisoformat(sec["a_escluso"])
    if start != slow.HOLDOUT:
        raise FinalError(f"il verdetto finale parte dal {slow.HOLDOUT}, non dal {start}")
    if not start < end <= today:
        raise FinalError(f"fine {end} non ammessa: dopo il {start} e non oltre oggi ({today})")
    held = reg.get("mesi_tenuti_da_parte") or {}
    return {"prova": sec["prova"], "start": start, "end": end, "cost_bp": int(sec["costi_bp_per_lato"]),
            "max_dd": float(held["drawdown_massimo"]),
            "points": float(held["peggio_del_benchmark_al_massimo_punti"]) / 100}


def judge(m10: dict, bench10: dict, problems: list[str], rules: dict) -> dict:
    """Le tre soglie di [mesi_tenuti_da_parte]: tutte devono passare."""
    checks = [
        (f"Drawdown massimo al piu {rules['max_dd']:.1%}", m10["max_dd"] <= rules["max_dd"],
         f"{m10['max_dd']:.1%}"),
        (f"Al massimo {rules['points'] * 100:.0f} punti peggio del benchmark",
         m10["total_return"] >= bench10["total_return"] - rules["points"],
         f"{m10['total_return']:+.1%} contro {bench10['total_return']:+.1%} "
         f"({(m10['total_return'] - bench10['total_return']) * 100:+.1f} punti)"),
        ("Ordini e pesi coerenti con le regole", not problems,
         "nessun controllo fallito" if not problems else f"{len(problems)} controlli falliti"),
    ]
    passed = all(ok for _, ok, _ in checks)
    return {"passed": passed, "checks": checks,
            "label": "SUPERA il verdetto finale" if passed else "NON SUPERA il verdetto finale"}


def home_dir() -> Path:
    """Fuori dalla cartella del progetto: vale per tutte le copie del progetto sullo stesso PC."""
    return Path.home() / ".telegram-trading-agent"


def opened_before(out: Path, reg: dict | None = None) -> list[dict]:
    """Aperture gia fatte: nel registro (esito scritto), fuori dal progetto o in data/backtest."""
    found = []
    sec = (reg or {}).get("verdetto_finale_lenti") or {}
    if sec.get("aperto_il"):
        found.append({"when": sec["aperto_il"], "prova": sec.get("prova"), "where": "registro prove"})
    for path in (home_dir() / FINAL_LOG, out / FINAL_LOG):
        if path.exists():
            try:
                found += [{**x, "where": str(path)} for x in json.loads(path.read_text(encoding="utf-8") or "[]")]
            except ValueError:
                found.append({"when": "?", "prova": "?", "where": str(path)})  # file rovinato: conta lo stesso
    return found


def record_opening(out: Path, entry: dict) -> None:
    """Scrive l'apertura fuori dal progetto (in esclusiva: due finestre insieme non aprono due volte) e in
    data/backtest. Solleva FileExistsError se un'altra apertura e arrivata prima."""
    home = home_dir()
    home.mkdir(parents=True, exist_ok=True)
    fd = os.open(home / FINAL_LOG, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    text = json.dumps([entry], indent=2)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    (out / FINAL_LOG).write_text(text, encoding="utf-8")


def update_opening(out: Path, **fields) -> None:
    for path in (home_dir() / FINAL_LOG, out / FINAL_LOG):
        log = json.loads(path.read_text(encoding="utf-8"))
        log[-1].update(fields)
        path.write_text(json.dumps(log, indent=2), encoding="utf-8")


async def run_final(cfg, entry: dict, rules: dict, groups: dict, listed: dict, out: Path, stamp: str,
                    fingerprint: str, progress=print) -> dict:
    from ..registry import baseline_key

    coins = tuple(entry["monete"])
    tag = baseline_key(entry)
    identity = {"trial": tag, "fingerprint": fingerprint, "final": True}
    runs = {}
    for bp in sorted({rules["cost_bp"], 25}):
        progress(f"{tag}: mesi tenuti da parte a {bp} bp per lato")
        runs[bp] = await slow.run_one(cfg, entry, coins, bp, groups, listed, rules["start"], rules["end"],
                                      out / f"verdetto-lenti-{stamp}-{tag.replace('@', '-')}-{bp}bp.sqlite3",
                                      identity=identity, final=True)
    ref = runs[rules["cost_bp"]]
    days = [d for d, _ in ref["navs"]]
    closes = {c: v for c, v in ref["closes"].items() if c in coins}
    # Benchmark: la definizione delle soglie di sviluppo (quota = investito medio della strategia nel periodo),
    # non quella anno per anno con la quota del mese prima, che in tre mesi resterebbe indietro di un mese.
    bench = slow.benchmark(closes, days, ref["avg_invested"], rules["cost_bp"] / 10_000, float(cfg.initial_equity),
                           spread=ref["spread"])
    m, bm = ref["metrics"], slow.nav_metrics(bench)
    problems = [p for r in runs.values() for p in r["problems"]]
    return {"id": tag, "trial_id": entry["id"], "fingerprint": fingerprint, "name": entry["nome"],
            "coins": list(coins), "start": rules["start"].isoformat(), "end": rules["end"].isoformat(),
            "runs": {str(bp): {k: v for k, v in r.items() if k not in ("timeline",)} for bp, r in runs.items()},
            "bench": bench, "bench_metrics": bm, "problems": problems,
            "verdict": judge(m, bm, problems, rules)}


def write_final_report(res: dict, rules: dict, out: Path, stamp: str) -> tuple[Path, str]:
    e = html.escape
    ref = res["runs"][str(rules["cost_bp"])]
    bm, v = res["bench_metrics"], res["verdict"]
    rows = [f"<tr><td>{label}</td>" + "".join(f"<td>{fmt.format(r['metrics'][key])}</td>" for r in res["runs"].values())
            + f"<td>{fmt.format(bm[key])}</td></tr>"
            for label, key, fmt in (("Rendimento", "total_return", "{:+.1%}"), ("Sharpe", "sharpe", "{:.2f}"),
                                    ("Drawdown massimo", "max_dd", "{:.1%}"))]
    checks = "".join(f"<li>{'&#10003;' if ok else '&#10007;'} {e(name)}: {e(detail)}</li>" for name, ok, detail in v["checks"])
    problems = "".join(f"<li>{e(p)}</li>" for p in res["problems"])
    doc = f"""<!DOCTYPE html><html lang="it"><head><meta charset="utf-8"><title>Verdetto finale {e(res['id'])}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:860px;margin:2em auto;padding:0 1em;color:#222}}
table{{border-collapse:collapse}}td,th{{border-bottom:1px solid #ddd;padding:4px 10px;text-align:right}}
td:first-child,th:first-child{{text-align:left}}</style></head><body>
<h1>Verdetto finale: {e(res['name'])} ({e(res['id'])})</h1>
<h2>{e(v['label'])}</h2>
<p>Mesi tenuti da parte {e(res['start'])} &rarr; {e(res['end'])} (fine esclusa), aperti una volta sola. Impronta
{e(res['fingerprint'][:12])}, sorgente {e(SOURCE_VERSION)}. Capitale virtuale nuovo all'inizio del periodo. Giudizio a
{rules['cost_bp']} bp per lato; benchmark: stesse monete, pesi uguali, quota pari all'investito medio della strategia
nel periodo ({ref['avg_invested']:.1%}), ribilanciate ogni mese (regole scritte nel registro prima di aprire).</p>
<table><tr><th></th>{''.join(f'<th>{bp} bp</th>' for bp in res['runs'])}<th>Benchmark {rules['cost_bp']} bp</th></tr>
{''.join(rows)}</table>
<h3>Soglie dei mesi tenuti da parte (decise prima di qualsiasi backtest)</h3><ul>{checks}</ul>
{f'<h3>Controlli di coerenza falliti</h3><ul>{problems}</ul>' if problems else ''}
{slow._chart([(f"{res['id']} a {rules['cost_bp']} bp", ref['navs'], '#2a6fdb'), ('Benchmark passivo', res['bench'], '#999999')])}
</body></html>"""
    path = out / f"verdetto-lenti-{stamp}.html"
    path.write_text(doc, encoding="utf-8")
    return path, hashlib.sha256(doc.encode("utf-8")).hexdigest()


def refuse_if_opened(out: Path, reg: dict) -> bool:
    """True se i mesi non sono mai stati aperti; altrimenti spiega dove risulta l'apertura e da False."""
    before = opened_before(out, reg)
    if not before:
        return True
    first = before[0]
    print(f"I mesi tenuti da parte sono gia stati aperti il {first.get('when')} per {first.get('prova')} "
          f"({first.get('where')}): non si riaprono. Il report e in data\\backtest, file verdetto-lenti-*.html.")
    return False


def main(argv: list[str] | None = None) -> int:
    from .. import registry

    ap = argparse.ArgumentParser(description="Verdetto finale delle strategie lente: mesi tenuti da parte, una volta")
    ap.add_argument("config", nargs="?", default="config/config.toml")
    ap.add_argument("--non-aprire", action="store_true")
    args = ap.parse_args(argv)
    cfg_path = Path(args.config)
    cfg = load_config(cfg_path if cfg_path.exists() else Path("config/config.example.toml"))
    reg = registry.load()
    today = datetime.now(UTC).date()
    try:
        rules = final_rules(reg, today)
    except (FinalError, KeyError, ValueError) as exc:
        print(f"Verdetto finale non possibile: {exc}.")
        return 2
    effective, diff = slow.settings_check(cfg, reg)
    if diff:
        print(f"Impostazioni diverse da quelle decise nel registro prove ({', '.join(diff)}): niente verdetto. "
              "Riporta config.toml ai valori di [impostazioni] in registro_prove.toml.")
        return 2
    entry = next((x for x in slow.frozen_candidates() if x["id"] == rules["prova"]), None)
    if entry is None:
        print(f"{rules['prova']}: non e una prova congelata a pesi del registro. Niente verdetto.")
        return 2
    try:
        fingerprint = registry.check(entry["id"])
    except registry.RegistryError as exc:
        print(f"Registro prove: {exc}. Niente verdetto.")
        return 2
    root, out = Path("data/storico"), Path("data/backtest")
    out.mkdir(parents=True, exist_ok=True)
    if not refuse_if_opened(out, reg):
        return 2
    # Prima i dati: scaricare non mostra risultati. Con un file mancante ci si ferma senza aprire nulla.
    coins = sorted(set(entry["monete"]) | {"BTC"})
    print(f"Verdetto finale di {entry['id']}: preparo i dati (nessun risultato finche non sono tutti presenti)")
    groups, listed, gaps = asyncio.run(slow.prepare(coins, cfg.quote, root,
                                                    rules["start"] - timedelta(days=slow.WARM_DAYS), rules["end"],
                                                    today, final=True))
    missing = gaps + [f"{c}/{cfg.quote}: nessun dato" for c in coins if f"{c}/{cfg.quote}" not in listed]
    if missing:
        print(f"Dati incompleti ({len(missing)}; primo: {missing[0]}): verdetto NON aperto, i mesi restano chiusi. "
              "Controlla la connessione e rilancia.")
        return 2
    if not refuse_if_opened(out, reg):  # un'altra finestra puo aver aperto mentre si scaricava
        return 2
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    # L'apertura si scrive prima di simulare: da qui un tentativo interrotto conta lo stesso.
    try:
        record_opening(out, {"when": stamp, "prova": entry["id"], "key": registry.baseline_key(entry),
                             "fingerprint": fingerprint, "start": rules["start"].isoformat(),
                             "end": rules["end"].isoformat(), "settings": effective, "source": SOURCE_VERSION})
    except FileExistsError:
        refuse_if_opened(out, reg)
        return 2
    print(f"VERDETTO FINALE di {entry['id']}: mesi tenuti da parte {rules['start']} -> {rules['end']} (fine esclusa)")
    res = asyncio.run(run_final(cfg, entry, rules, groups, listed, out, stamp, fingerprint))
    path, sha = write_final_report(res, rules, out, stamp)
    update_opening(out, report=path.name, report_sha256=sha, passed=res["verdict"]["passed"])
    print(f"\nReport: {path.resolve()}\n  {res['id']}: {res['verdict']['label']}")
    if not args.non_aprire:
        webbrowser.open(path.resolve().as_uri())
    return 0 if not res["problems"] else 3


if __name__ == "__main__":
    sys.exit(main())
