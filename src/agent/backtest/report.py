"""Report del backtest: numeri, verdetto con criteri fissati prima, pagina HTML autonoma.

Criteri (scritti prima di lanciare, non si cambiano guardando i risultati):
1. parametri congelati, quelli della configurazione: nessuna ottimizzazione;
2. un solo lancio per versione: le ripetizioni sono contate e dichiarate;
3. il metro e il gemello casuale: si passa solo battendo i gemelli al netto dei costi,
   con probabilita che sia caso sotto il 10% (test a blocchi settimanali);
4. ogni semestre per conto suo: un vantaggio tutto in un solo periodo non basta;
5. costi pieni (fee base, limit eseguito solo se il prezzo passa oltre) e lettura a costi doppi;
6. verdetto: scartata, sospesa (meno di 50 trade o incerta), oppure al live con un'aspettativa;
7. periodo tenuto da parte (dal 1 settembre 2026): fuori da tutti i numeri sopra, si apre una volta
   sola con il verdetto finale; chi era "al live" ci resta solo se li batte ancora i gemelli con
   almeno 5 trade;
8. un report che non passa i controlli di coerenza non da verdetti.
"""

from __future__ import annotations

import csv
import html
import json
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

from ..metrics import cost_stress, max_drawdown, strategy_metrics

MIN_TRADES = 50
P_MAX = 0.10
MIN_SEMESTER_TRADES = 5
# Costi per lato dell'exchange futuro, stime preliminari (giro completo BTC/EUR / 2): da verificare.
VENUES = [("Binance BTC/EUR", 0.00205), ("Coinbase Advanced (UE)", 0.00515), ("Kraken Pro", 0.00805)]
CRITERIA = [
    "Parametri congelati: quelli della configurazione, nessuna ottimizzazione.",
    "Un solo lancio per versione: le ripetizioni sono contate e dichiarate qui sotto.",
    ("Il metro e il gemello casuale: per ogni trade un gemello entra in un minuto a caso del periodo, sulla "
     "stessa moneta, per la stessa durata. Passa solo chi batte i gemelli al netto dei costi, con probabilita "
     "che sia caso sotto il 10% (test a blocchi settimanali). I minimi di trade contano solo quelli con gemello."),
    "Ogni semestre per conto suo: il vantaggio deve esserci in almeno meta dei semestri con 5 o piu trade.",
    "Costi pieni: fee base, limit eseguito solo se il prezzo passa oltre, spread sul book; lettura a costi doppi.",
    ("Verdetto: scartata se non batte i gemelli; sospesa con meno di 50 trade o risultato incerto; "
    "altrimenti al live con un'aspettativa scritta, che il live conferma o smentisce."),
    ("Periodo tenuto da parte (dal 1 settembre 2026): escluso da tutti i numeri, si apre una volta sola con il "
     "verdetto finale. Chi era al live ci resta solo se anche li batte i gemelli, con almeno 5 trade."),
    ("Monete scelte come a luglio 2024: le piu scambiate a giugno 2024, gia quotate da sei mesi, "
     "senza monete agganciate a valute o copie di altre monete."),
    "Un report che non passa i controlli di coerenza non da verdetti.",
]
HOLDOUT_MIN_TRADES = 5
# Note di metodo per versione, scritte prima dei risultati.
VERSION_NOTES = {
    "B-v2": ("regola scritta dopo aver visto quanto spesso scattava B-v1 sui dati 2024-25 (non i risultati): "
             "per giudicarla conta soprattutto il periodo di verifica, dal 1 luglio 2025"),
}
# Dichiarazione: il metro e cambiato dopo aver visto il primo risultato.
METRIC_CHANGE = (
    "Il metro dei gemelli e cambiato dopo il primo risultato (lancio di dicembre 2026). Prima il gemello entrava "
    "a caso nei 7 giorni prima del trade, con chiusure orarie: sfavoriva le strategie che entrano dopo un rialzo "
    "e, per i trade sotto l'ora, misurava solo le fee. Ora entra in un minuto a caso di tutto il periodo, stessa "
    "moneta e stessa durata, e i minimi di 50 e 5 trade contano solo i trade con gemello. La regola e stata "
    "decisa prima di rilanciare, ma dopo aver visto quei numeri: va letta sapendolo."
)
INVALID = {"code": "non-valido", "label": "Non valido: il backtest non passa i controlli di coerenza", "notes": []}


def final_verdict(main: dict, held: dict) -> dict:
    """Verdetto dopo l'apertura del periodo tenuto da parte: puo solo confermare o togliere il live."""
    if main["code"] != "live":
        return {**main, "notes": main["notes"] + ["il periodo tenuto da parte non cambia il verdetto"]}
    if held["paired"] < HOLDOUT_MIN_TRADES:  # contano solo i trade con il loro gemello
        return {"code": "sospesa", "label": f"Sospesa: {held['paired']} trade con gemello nel periodo tenuto "
                f"da parte, ne servono {HOLDOUT_MIN_TRADES}", "notes": main["notes"]}
    if held["twin_edge"] is None or held["twin_edge"] <= 0:
        return {"code": "sospesa", "label": "Sospesa: nel periodo tenuto da parte non batte i gemelli",
                "notes": main["notes"]}
    return {**main, "label": main["label"] + " (confermata sul periodo tenuto da parte)"}


def _semester(ts: str) -> str:
    d = datetime.fromisoformat(ts)
    return f"{d.year} S{1 if d.month <= 6 else 2}"


def _block(trades: list[dict], twins: dict[str, float]) -> dict:
    m = strategy_metrics(trades, twins)
    return {"trades": m.trades, "net_pnl": m.net_pnl, "win_rate": m.win_rate, "mean_return": m.mean_return,
            "profit_factor": m.profit_factor, "twin_edge": m.twin_edge, "p_value": m.twin_p_value,
            "p_value_trade": m.twin_p_value_trade, "paired": m.paired, "weeks": m.weeks}


def _p_max(calib: dict | None) -> float:
    return min(P_MAX, calib["threshold"]) if calib else P_MAX


def verdict(overall: dict, semesters: list[dict], stress: dict, p_max: float = P_MAX) -> dict:
    """`p_max`: la soglia del p, al massimo il 10%; piu bassa se la taratura su strategie finte senza
    vantaggio dice che con il 10% i falsi positivi sarebbero di piu (twins.calibrate)."""
    # I minimi contano solo i trade appaiati a un gemello: sono quelli che entrano nel confronto.
    n, edge, p = overall["paired"], overall["twin_edge"], overall["p_value"]
    rated = [s for s in semesters if s["paired"] >= MIN_SEMESTER_TRADES and s["twin_edge"] is not None]
    good = [s for s in rated if s["twin_edge"] > 0]
    notes = []
    if stress["double_fees_spread"] < 0:
        notes.append("non regge costi doppi piu 5 punti base di spread")
    if n < MIN_TRADES:
        return {"code": "sospesa", "label": f"Sospesa: {n} trade con gemello, ne servono almeno {MIN_TRADES}",
                "notes": notes}
    if edge is None or edge <= 0:
        return {"code": "scartata", "label": "Scartata: non batte i gemelli casuali al netto dei costi", "notes": notes}
    if p is None or p >= p_max:
        pv = "n.d." if p is None else f"{p:.2f}"
        return {"code": "sospesa", "label": f"Sospesa: vantaggio sui gemelli incerto (p = {pv})", "notes": notes}
    if len(good) * 2 < len(rated):
        return {"code": "sospesa", "label": "Sospesa: il vantaggio viene da pochi periodi", "notes": notes}
    return {"code": "live", "label": f"Al live con aspettativa: {edge * 100:+.2f}% per trade sui gemelli",
            "notes": notes}


def _differences(name: str, saved: dict, now: dict, tol: float = 0.01) -> list[str]:
    """Ogni numero del report normale salvato confrontato con lo stesso calcolo rifatto in questo lancio."""
    out = []

    def walk(a, b, path):
        if isinstance(a, dict) and isinstance(b, dict):
            for k in sorted(set(a) | set(b)):
                walk(a.get(k), b.get(k), f"{path}.{k}")
        elif isinstance(a, list) and isinstance(b, list):
            if len(a) != len(b):
                out.append(f"{name}{path}: {len(a)} elementi nel report normale, {len(b)} qui")
            for i, (x, y) in enumerate(zip(a, b)):
                walk(x, y, f"{path}[{i}]")
        elif isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
            if abs(a - b) > tol:
                out.append(f"{name}{path}: {a} nel report normale, {b} qui")
        elif a != b:
            out.append(f"{name}{path}: {a!r} nel report normale, {b!r} qui")

    for k in ("overall", "periods", "semesters", "stress"):
        walk(saved.get(k), now.get(k), f".{k}")
    return out[:20]


def build_report(store, cfg, strategies, start: date, end: date, split: date, meta: dict,
                 holdout: date | None = None, twins: dict[str, float] | None = None,
                 base: dict | None = None, calibration: dict[str, dict] | None = None) -> dict:
    """`twins`: trade_id -> rendimento del gemello su tutto il periodo (backtest/twins.py). Senza, si
    usano i gemelli registrati dal motore (metro vecchio, 7 giorni prima del trade).

    `base`: col verdetto finale, il report normale salvato (stesse versioni e paniere). Il verdetto prima
    del periodo tenuto da parte e il suo, non uno ricalcolato; se i numeri rifatti qui non coincidono, il
    report lo dichiara."""
    base_by_name = {x["name"]: x for x in (base or {}).get("strategies", [])}
    mismatch: list[str] = []
    trades = [ev.payload for ev in store.iter("position_closed")]
    held_out: list[dict] = []
    straddling: list[dict] = []
    cut = holdout.isoformat() if holdout is not None else None
    if cut is not None:
        # I numeri principali sono esattamente quelli del lancio normale, che finisce all'inizio del
        # periodo tenuto da parte: trade chiusi prima. Nel periodo tenuto da parte contano i trade aperti
        # da li in poi. Quelli a cavallo (aperti prima, chiusi dopo) non contano in nessuno dei due:
        # si dichiarano soltanto.
        held_out = [t for t in trades if t["opened_at"] >= cut]
        straddling = [t for t in trades if t["opened_at"] < cut <= t["closed_at"]]
        trades = [t for t in trades if t["closed_at"] < cut]

    def before(ev) -> bool:  # eventi che entrano nei numeri principali
        return cut is None or ev.ts < cut
    valid = (meta.get("coherence") or {}).get("valid", True)
    if twins is None:
        twins = {ev.payload["trade_id"]: float(ev.payload["return_pct"]) for ev in store.iter("twin_closed")}
    signals = defaultdict(int)
    approved = defaultdict(int)
    rejected: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for ev in store.iter():
        p = ev.payload
        if not before(ev):
            continue
        if ev.type == "signal":
            signals[p["strategy"]] += 1
        elif ev.type == "risk_decision":
            if p.get("approved"):
                approved[p["strategy"]] += 1
            else:
                for r in p.get("reasons", []):
                    rejected[p["strategy"]][r] += 1
    pauses = sum(1 for ev in store.iter("pause") if before(ev))
    equity = [float(ev.payload["equity"]) for ev in store.iter("equity") if before(ev)]
    held_equity = [float(ev.payload["equity"]) for ev in store.iter("equity") if not before(ev)]

    out = []
    for s in strategies:
        mine = sorted((t for t in trades if t["strategy"] == s.name), key=lambda t: t["closed_at"])
        overall = _block(mine, twins)
        split_ts = split.isoformat()
        periods = {
            "sviluppo": _block([t for t in mine if t["opened_at"] < split_ts], twins),
            "verifica": _block([t for t in mine if t["opened_at"] >= split_ts], twins),
        }
        by_sem: dict[str, list[dict]] = defaultdict(list)
        for t in mine:
            by_sem[_semester(t["opened_at"])].append(t)
        semesters = [{"name": k, **_block(v, twins)} for k, v in sorted(by_sem.items())]
        cs = cost_stress(mine)
        stress = {"net": cs.net, "double_fees": cs.double_fees, "double_fees_spread": cs.double_fees_spread,
                  "cost_per_side": cs.cost_per_side, "breakeven_per_side": cs.breakeven_per_side}
        venues = [{"name": n, "cost_per_side": c,
                   "holds": cs.breakeven_per_side is not None and cs.breakeven_per_side > c} for n, c in VENUES]
        curve, total = [], 0.0
        for t in mine:
            total += float(t["pnl"])
            curve.append((t["closed_at"], total))
        reasons = defaultdict(int)
        for t in mine:
            reasons[t["exit_reason"]] += 1
        out.append({
            "name": s.name, "version": s.version, "params": repr(getattr(s, "p", "")),
            "symbols": list(getattr(s, "symbols", ())), "signals": signals[s.name], "approved": approved[s.name],
            "rejected": dict(sorted(rejected[s.name].items(), key=lambda x: -x[1])[:5]),
            "overall": overall, "periods": periods, "semesters": semesters, "stress": stress,
            "venues": venues, "curve": curve, "exit_reasons": dict(reasons),
            "verdict": verdict(overall, semesters, stress, p_max=_p_max(calib := (calibration or {}).get(s.name))),
            "calibration": calib,
        })
        if calib is not None:
            out[-1]["verdict"]["notes"].append(
                f"taratura del p: {calib['false_positive']:.0%} di falsi positivi su {calib['tests']} strategie finte "
                f"senza vantaggio con soglia 10%; soglia usata {_p_max(calib):.3f}")
        if s.version in VERSION_NOTES:
            out[-1]["verdict"]["notes"].append(VERSION_NOTES[s.version])
        if holdout is not None:
            held = _block(sorted((t for t in held_out if t["strategy"] == s.name), key=lambda t: t["closed_at"]), twins)
            out[-1]["holdout"] = held
            saved = base_by_name.get(s.name)
            if saved is None:
                raise ValueError(f"verdetto finale senza il report normale di {s.name}")
            before = saved["verdict"]
            mismatch += _differences(s.name, saved, out[-1])
            # Prima del periodo tenuto da parte valgono i numeri salvati, non quelli rifatti qui.
            for k in ("overall", "periods", "semesters", "stress", "venues", "curve", "exit_reasons", "calibration"):
                if k in saved:
                    out[-1][k] = saved[k]
            out[-1]["verdict_before_holdout"] = before
            out[-1]["verdict"] = final_verdict(before, held)
        if not valid:
            out[-1]["verdict"] = INVALID
    return {
        "start": start.isoformat(), "end": end.isoformat(), "split": split.isoformat(),
        "exchange": cfg.exchange, "quote": cfg.quote, "capital": float(cfg.initial_equity),
        # Patrimonio finale dal motore a fine lancio (non l'ultima foto oraria); col periodo tenuto da
        # parte, quello all'inizio di quel periodo.
        "final_equity": (meta["engine_final_equity"] if cut is None and meta.get("engine_final_equity") is not None
                         else base["final_equity"] if base and base.get("final_equity") is not None
                         else (equity[-1] if equity else None)), "max_drawdown": (base["max_drawdown"] if cut is not None and base and base.get("max_drawdown") is not None
                         else max_drawdown(equity) if equity else None),
        "pauses": pauses, "criteria": CRITERIA, "strategies": out, "valid": valid,
        "holdout": holdout.isoformat() if holdout else None,
        "metric_change": METRIC_CHANGE,
        "base_report": (base or {}).get("stamp"),
        "base_mismatch": mismatch,
        "holdout_straddling": len(straddling),
        "holdout_final_equity": held_equity[-1] if held_equity else None,
        "holdout_max_drawdown": max_drawdown(equity[-1:] + held_equity) if held_equity else None,
        **meta,
    }


# --- scrittura -------------------------------------------------------------------------------


def write_signals(store, path: Path) -> None:
    """Ogni segnale con istante e candela di decisione, e l'esito: serve anche alla prova di Kronos."""
    intervals = {"trend_basket": "4h", "funding_squeeze": "4h", "flow_divergence": "1h"}
    last: dict[tuple[str, str], dict] = {}
    rows = []
    for ev in store.iter():
        p = ev.payload
        key = (p.get("strategy"), p.get("symbol"))
        if ev.type == "signal":
            row = {"istante": ev.ts, "strategia": p["strategy"], "versione": p.get("version"), "simbolo": p["symbol"],
                   "intervallo": intervals.get(p["strategy"], ""), "ingresso": p.get("entry"), "stop": p.get("stop"),
                   "motivo": p.get("reason"), "esito": "nessuna decisione"}
            rows.append(row)
            last[key] = row
        elif ev.type == "risk_decision" and key in last:
            last[key]["esito"] = "approvato" if p.get("approved") else "respinto: " + "; ".join(p.get("reasons", []))
            del last[key]
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=["istante", "strategia", "versione", "simbolo", "intervallo", "ingresso",
                                           "stop", "motivo", "esito"], delimiter=";")
        w.writeheader()
        w.writerows(rows)


def write_report(report: dict, out: Path, stamp: str, store) -> Path:
    (out / f"report-{stamp}.json").write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str),
                                              encoding="utf-8")
    write_signals(store, out / f"segnali-{stamp}.csv")
    page = render_html(report)
    path = out / f"report-{stamp}.html"
    path.write_text(page, encoding="utf-8")
    (out / "ultimo.html").write_text(page, encoding="utf-8")  # quello che mostra la dashboard
    return path


# --- pagina ----------------------------------------------------------------------------------

_CSS = """
:root{--page:#f9f9f9;--surface:#fff;--border:#e4e4e4;--grid:#ececec;--ink:#191919;--ink-2:#666;
--s1:#257de0;--s2:#f47230;--s3:#00b894;--good:#006c10;--bad:#c62f30;--warn-bg:#fff4d6;--warn-ink:#7a5300}
@media (prefers-color-scheme:dark){:root{--page:#0b0b0b;--surface:#191919;--border:#2c2c2c;--grid:#262626;
--ink:#efefef;--ink-2:#9c9c9c;--s1:#338ced;--s2:#e76624;--s3:#00a888;--good:#4cc760;--bad:#f07a7b;
--warn-bg:#3a2e10;--warn-ink:#fbcf6a}}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1100px;margin:0 auto;padding:24px 16px 64px}
h1{font-size:24px;margin:0 0 4px}h2{font-size:18px;margin:32px 0 8px}h3{font-size:15px;margin:20px 0 6px}
.sub{color:var(--ink-2);margin:0 0 16px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:16px;margin:12px 0}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{text-align:right;padding:6px 8px;border-bottom:1px solid var(--grid);white-space:nowrap}
th:first-child,td:first-child{text-align:left}th{color:var(--ink-2);font-weight:600}
.scroll{overflow-x:auto}.pos{color:var(--good)}.neg{color:var(--bad)}
.verdict{font-weight:600;padding:8px 12px;border-radius:6px;display:inline-block}
.v-live{background:color-mix(in srgb,var(--good) 14%,transparent);color:var(--good)}
.v-scartata{background:color-mix(in srgb,var(--bad) 14%,transparent);color:var(--bad)}
.v-sospesa{background:var(--warn-bg);color:var(--warn-ink)}
.v-non-valido,.invalid{background:color-mix(in srgb,var(--bad) 14%,transparent);color:var(--bad)}
.legend{display:flex;gap:16px;flex-wrap:wrap;color:var(--ink-2);font-size:13px;margin:4px 0}
.legend i{display:inline-block;width:12px;height:3px;border-radius:2px;margin-right:6px;vertical-align:middle}
ol li,ul li{margin:4px 0}.small{font-size:13px;color:var(--ink-2)}
"""

_SERIES = ["var(--s1)", "var(--s2)", "var(--s3)"]


def _pct(x, digits=2) -> str:
    if x is None:
        return "n.d."
    cls = "pos" if x > 0 else "neg" if x < 0 else ""
    return f'<span class="{cls}">{x * 100:+.{digits}f}%</span>'


def _money(x) -> str:
    if x is None:
        return "n.d."
    cls = "pos" if x > 0 else "neg" if x < 0 else ""
    return f'<span class="{cls}">{x:+,.2f}</span>'


def _p(x) -> str:
    return "n.d." if x is None else f"{x:.3f}"


def _row(name: str, b: dict) -> str:
    wins = "n.d." if b["win_rate"] is None else f"{b['win_rate'] * 100:.0f}%"
    return (f"<tr><td>{html.escape(name)}</td><td>{b['trades']}</td><td>{_money(b['net_pnl'])}</td>"
            f"<td>{_pct(b['mean_return'])}</td><td>{_pct(b['twin_edge'])}</td><td>{_p(b['p_value'])}</td>"
            f"<td>{_p(b['p_value_trade'])}</td><td>{wins}</td></tr>")


_HEAD = ("<tr><th>Periodo</th><th>Trade</th><th>Netto</th><th>Medio per trade</th><th>Sui gemelli</th>"
         "<th>p settimane</th><th>p trade</th><th>Vinti</th></tr>")


def _chart(strategies: list[dict], start: str, end: str) -> str:
    series = [(s["name"], s["curve"]) for s in strategies if s["curve"]]
    if not series:
        return '<p class="small">Nessun trade chiuso.</p>'
    w, h, pad_l, pad_b, pad_t = 900, 260, 64, 24, 12
    t0, t1 = datetime.fromisoformat(start + "T00:00:00+00:00"), datetime.fromisoformat(end + "T00:00:00+00:00")
    vals = [v for _, c in series for _, v in c] + [0.0]
    lo, hi = min(vals), max(vals)
    if hi == lo:
        hi = lo + 1

    def x(ts: str) -> float:
        return pad_l + (datetime.fromisoformat(ts) - t0).total_seconds() / max((t1 - t0).total_seconds(), 1) * (w - pad_l - 8)

    def y(v: float) -> float:
        return pad_t + (hi - v) / (hi - lo) * (h - pad_t - pad_b)

    parts = [f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="Profitto cumulato per strategia">']
    for k in range(5):
        v = lo + (hi - lo) * k / 4
        parts.append(f'<line x1="{pad_l}" x2="{w - 8}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="var(--grid)"/>'
                     f'<text x="{pad_l - 6}" y="{y(v) + 4:.1f}" text-anchor="end" font-size="11" fill="var(--ink-2)">{v:,.0f}</text>')
    parts.append(f'<line x1="{pad_l}" x2="{w - 8}" y1="{y(0):.1f}" y2="{y(0):.1f}" stroke="var(--ink-2)" stroke-width="1"/>')
    for i, (name, c) in enumerate(series):
        pts = [(x(start + "T00:00:00+00:00"), y(0))] + [(x(ts), y(v)) for ts, v in c]
        d = " ".join(f"{a:.1f},{b:.1f}" for a, b in pts)
        parts.append(f'<polyline fill="none" stroke="{_SERIES[i % 3]}" stroke-width="2" points="{d}"/>')
    parts.append(f'<text x="{pad_l}" y="{h - 6}" font-size="11" fill="var(--ink-2)">{start}</text>'
                 f'<text x="{w - 8}" y="{h - 6}" font-size="11" fill="var(--ink-2)" text-anchor="end">{end}</text></svg>')
    legend = "".join(f'<span><i style="background:{_SERIES[i % 3]}"></i>{html.escape(n)}</span>'
                     for i, (n, _) in enumerate(series))
    return f'<div class="legend">{legend}</div>' + "".join(parts)


def render_html(r: dict) -> str:
    q = html.escape(r.get("quote") or "")
    e = html.escape
    rows = []
    for s in r["strategies"]:
        v = s["verdict"]
        rows.append(f"<tr><td>{e(s['name'])} <span class='small'>{e(s['version'])}</span></td>"
                    f"<td>{s['overall']['trades']}</td><td>{_money(s['overall']['net_pnl'])}</td>"
                    f"<td>{_pct(s['overall']['twin_edge'])}</td><td>{_p(s['overall']['p_value'])}</td>"
                    f"<td style='text-align:left'><span class='verdict v-{v['code']}'>{e(v['label'])}</span></td></tr>")
    body = [(f"<h1>Backtest delle strategie</h1><p class='sub'>Dal {r['start']} al {r['end']} · dati pubblici "
            f"{e(r['exchange'])} · capitale virtuale in {q} · stesso motore del live</p>")]
    coh = r.get("coherence") or {}
    if coh and not coh.get("valid", True):
        items = "".join(f"<li>{e(x)}</li>" for x in coh["problems"])
        body.append("<div class='card invalid'><strong>Report non valido: questi numeri non vanno letti.</strong> "
                    f"Il backtest non passa i controlli di coerenza:<ul>{items}</ul></div>")
    if r.get("holdout"):
        body.append(f"<div class='card'><strong>Verdetto finale.</strong> Questo lancio apre il periodo tenuto da parte "
                    f"(dal {e(r['holdout'])}): i numeri principali restano quelli di prima, il periodo nuovo ha la sua riga "
                    "e puo solo confermare o togliere il live. I numeri principali (trade chiusi prima, patrimonio, "
                    "drawdown, pause, segnali) sono gli stessi del lancio normale; nel periodo nuovo contano i trade "
                    f"aperti da li in poi. Trade a cavallo, aperti prima e chiusi dopo, esclusi da entrambi: "
                    f"{r.get('holdout_straddling', 0)}."
                    + (f" Patrimonio alla fine del periodo tenuto da parte {r['holdout_final_equity']:,.2f} {q}"
                       if r.get("holdout_final_equity") is not None else "")
                    + (f", drawdown massimo da lì {r['holdout_max_drawdown'] * 100:.1f}%"
                       if r.get("holdout_max_drawdown") is not None else "")
                    + (f". Verdetti di partenza dal report normale del {e(r['base_report'])}, non ricalcolati."
                       if r.get("base_report") else ".")
                    + "</div>")
        if r.get("base_mismatch"):
            items = "".join(f"<li>{e(x)}</li>" for x in r["base_mismatch"])
            body.append("<div class='card v-sospesa'><strong>Attenzione:</strong> rifatti qui, i numeri di prima "
                        f"del periodo tenuto da parte non coincidono con il report normale:<ul>{items}</ul></div>")
        if r.get("holdout_opened_before"):
            body.append(f"<div class='card v-sospesa'>Attenzione: il periodo tenuto da parte era gia stato aperto "
                        f"{r['holdout_opened_before']} {'volta' if r['holdout_opened_before'] == 1 else 'volte'}. "
                        "Non e piu una prova pulita: conta solo la prima apertura.</div>")
    elif r.get("holdout_start"):
        body.append(f"<p class='small'>Il periodo dal {e(r['holdout_start'])} e tenuto da parte: non e in questi numeri e "
                    "si apre una volta sola con il verdetto finale.</p>")
    if r.get("metric_change"):
        body.append(f"<div class='card v-sospesa'><strong>Metro cambiato.</strong> {e(r['metric_change'])}</div>")
    if r.get("repeats"):
        body.append(f"<div class='card v-sospesa'>Attenzione: questo backtest era gia stato lanciato "
                    f"{r['repeats']} {'volta' if r['repeats'] == 1 else 'volte'} con le stesse versioni. Conta il primo lancio.</div>")
    body.append("<div class='card scroll'><table><tr><th>Strategia</th><th>Trade</th><th>Netto</th>"
                f"<th>Sui gemelli</th><th>p settimane</th><th style='text-align:left'>Verdetto</th></tr>{''.join(rows)}</table>"
                + (f"<p class='small'>Patrimonio finale {r['final_equity']:,.2f} {q}, drawdown massimo "
                   f"{r['max_drawdown'] * 100:.1f}%, pause per drawdown {r['pauses']} (dal vivo serve /riprendi; "
                   f"qui ripresa automatica il lunedi: {r.get('resumes', 0)} volte).</p>"
                   if r.get("final_equity") and r.get("max_drawdown") is not None else "")
                + "</div>")
    body.append("<h2>Profitto cumulato</h2><div class='card'>" + _chart(r["strategies"], r["start"], r["end"]) + "</div>")
    for s in r["strategies"]:
        v = s["verdict"]
        body.append(f"<h2>{e(s['name'])} · {e(s['version'])}</h2>")
        body.append(f"<p><span class='verdict v-{v['code']}'>{e(v['label'])}</span>"
                    + "".join(f" <span class='small'>· {e(n)}</span>" for n in v["notes"]) + "</p>")
        body.append(f"<p class='small'>Monete: {e(', '.join(s['symbols']))}. Segnali {s['signals']}, approvati dal "
                    f"rischio {s['approved']}, trade chiusi {s['overall']['trades']}.</p>")
        per = [_row("Tutto il periodo", s["overall"]), _row(f"Sviluppo (fino al {r['split']})", s["periods"]["sviluppo"]),
               _row(f"Verifica (dal {r['split']})", s["periods"]["verifica"])]
        per += [_row(x["name"], x) for x in s["semesters"]]
        if s.get("holdout") is not None:
            per.append(_row(f"Tenuto da parte (dal {r['holdout']})", s["holdout"]))
        body.append(f"<div class='card scroll'><table>{_HEAD}{''.join(per)}</table></div>")
        st = s["stress"]
        cps = "n.d." if st["cost_per_side"] is None else f"{st['cost_per_side'] * 100:.3f}%"
        bps = "n.d." if st["breakeven_per_side"] is None else f"{st['breakeven_per_side'] * 100:.3f}%"
        venues = "".join(f"<tr><td>{e(x['name'])}</td><td>{x['cost_per_side'] * 100:.3f}%</td>"
                         f"<td>{'regge' if x['holds'] else 'non regge'}</td></tr>" for x in s["venues"])
        body.append(
            "<div class='card scroll'><h3>Costi</h3><table><tr><th>Scenario</th><th>Netto</th></tr>"
            f"<tr><td>Costi del backtest</td><td>{_money(st['net'])}</td></tr>"
            f"<tr><td>Commissioni doppie</td><td>{_money(st['double_fees'])}</td></tr>"
            f"<tr><td>Commissioni doppie + 5 punti base di spread per lato</td><td>{_money(st['double_fees_spread'])}</td></tr>"
            f"</table><p class='small'>Costo pagato per lato {cps}; costo per lato che azzererebbe il risultato {bps}.</p>"
            "<table><tr><th>Exchange in EUR (stime preliminari, da verificare)</th><th>Costo per lato</th><th>Esito</th></tr>"
            f"{venues}</table></div>")
        if s["rejected"]:
            items = "".join(f"<li>{e(k)}: {n}</li>" for k, n in s["rejected"].items())
            body.append(f"<p class='small'>Segnali respinti dal rischio, motivi principali:</p><ul class='small'>{items}</ul>")
        if s["exit_reasons"]:
            items = ", ".join(f"{e(k)} {n}" for k, n in sorted(s["exit_reasons"].items(), key=lambda x: -x[1]))
            body.append(f"<p class='small'>Uscite: {items}.</p>")
        body.append(f"<p class='small'>Parametri: <code>{e(s['params'])}</code></p>")
    crit = "".join(f"<li>{e(c)}</li>" for c in r["criteria"])
    gaps = r.get("gaps") or {}
    notes = [
        ("Spread simulato in punti base: "
         + ", ".join(f"{k.split('/')[0]} {float(v) * 10000:.0f}" for k, v in (r.get("spread") or {}).items())
         + "; nel minuto il prezzo passa da apertura, minimo e massimo nell'ordine naturale della candela, "
         "poi chiusura."),
        "Funding previsto: senza storico, si usa l'ultimo regolato.",
        f"Giorni di open interest mancanti nell'archivio: {gaps.get('metrics_days', 0)}.",
    ]
    if gaps.get("minute_files"):
        notes.append(f"File di candele mancanti: {len(gaps['minute_files'])}.")
    if gaps.get("funding_rest"):
        notes.append("Funding dell'ultimo mese non scaricato per: " + ", ".join(gaps["funding_rest"]) + ".")
    basket = r.get("basket") or {}
    if basket:
        today = r.get("today_symbols") or {}
        rows_b = "".join(
            f"<tr><td>{e(n)}</td><td style='text-align:left'>{e(', '.join(x.split('/')[0] for x in syms))}</td>"
            f"<td style='text-align:left'>{e(', '.join(x.split('/')[0] for x in today.get(n, [])))}</td></tr>"
            for n, syms in basket.get("strategies", {}).items())
        bh = coh.get("buy_hold") or {}
        hold = ", ".join(f"{k.split('/')[0]} {v * 100:+.0f}%" for k, v in sorted(bh.items()))
        body.append("<h2>Monete</h2><div class='card scroll'><table><tr><th>Strategia</th>"
                    "<th style='text-align:left'>Scelte come a luglio 2024</th><th style='text-align:left'>In configurazione oggi</th></tr>"
                    f"{rows_b}</table><p class='small'>Le piu scambiate a giugno 2024, gia quotate da sei mesi; il backtest usa "
                    "queste e non quelle di oggi, per non premiare il senno di poi."
                    + (f" Comprare e tenere nello stesso periodo: {e(hold)}." if hold else "") + "</p></div>")
    if coh.get("warnings"):
        items = "".join(f"<li>{e(x)}</li>" for x in coh["warnings"])
        body.append(f"<h2>Avvisi sui dati</h2><div class='card'><ul class='small'>{items}</ul></div>")
    body.append(f"<h2>Criteri fissati prima del lancio</h2><div class='card'><ol>{crit}</ol></div>")
    body.append("<h2>Ipotesi e limiti</h2><div class='card'><ul>" + "".join(f"<li>{e(n)}</li>" for n in notes)
                + "</ul><p class='small'>Il backtest usa un passato gia visto: puo scartare, non promuovere. "
                "Il giudizio per il denaro reale resta alle 12 settimane di live.</p></div>")
    return ("<!DOCTYPE html><html lang='it'><head><meta charset='utf-8'><meta name='viewport' "
            "content='width=device-width,initial-scale=1'><title>Backtest</title>"
            f"<style>{_CSS}</style></head><body><main>{''.join(body)}</main></body></html>")
