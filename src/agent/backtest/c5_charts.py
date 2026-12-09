"""Controllo a occhio del candidato 5: alcuni trade del backtest disegnati su grafico giornaliero.

Legge il file dei trade dell'ultimo backtest (data/backtest/c5-<data>-trade.json) e le candele giornaliere
gia scaricate in data/storico (niente rete). Per ogni trade scelto rifa la strategia congelata sulla moneta e
disegna cosa ha visto il codice: la finestra da cui prende il supporto (da 60 a 11 giorni prima della
rottura) con il giorno che lo fissa, la linea S, la prima chiusura sotto S, il minimo D, la riconquista, il
ritest, l'ingresso, lo stop, l'obiettivo e l'uscita. Serve solo a giudicare se i livelli sono quelli che
sceglierebbe un trader: non cambia regole, registro o risultati, e non legge i mesi tenuti da parte.
"""

from __future__ import annotations

import argparse
import html
import json
import random
import sys
import webbrowser
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from ..data.source import Candle
from ..strategies.support_reclaim import Setup, Signal, SupportReclaim
from . import slow
from .c5 import load_daily

BEFORE = 75   # giorni di grafico prima della rottura: copre la finestra del supporto (60 giorni)
AFTER = 6     # giorni dopo l'uscita


@dataclass(frozen=True)
class Traced:
    signal: Signal
    started: date        # prima chiusura sotto S
    reclaimed: date      # chiusura di nuovo sopra S


class _Tracing(SupportReclaim):
    """La strategia congelata, identica: in piu si ricorda le date del setup di ogni ritest."""

    def __init__(self, symbols):
        super().__init__(symbols)
        self.traced: dict[date, Traced] = {}

    def _signal(self, c: Candle, s: Setup) -> Signal:
        sig = super()._signal(c, s)
        self.traced[sig.day] = Traced(sig, s.started, s.reclaimed)
        return sig


def trace(candles: list[Candle]) -> dict[date, Traced]:
    if not candles:
        return {}
    t = _Tracing((candles[0].symbol,))
    t.warmup(candles)
    return t.traced


def latest_trades(out: Path) -> Path | None:
    files = sorted(out.glob("c5-*-trade.json"))
    return files[-1] if files else None


def pick(trades: list[dict], n: int, seed: str) -> list[dict]:
    """Meta vincenti e meta perdenti, a caso ma sempre gli stessi per lo stesso file (seme = nome del file)."""
    done = [t for t in trades if t.get("exit_day") and t.get("r") is not None]
    rnd = random.Random(seed)
    won = [t for t in done if t["r"] > 0]
    lost = [t for t in done if t["r"] <= 0]
    k = min(len(won), n // 2)
    chosen = rnd.sample(won, k) + rnd.sample(lost, min(len(lost), n - k))
    return sorted(chosen, key=lambda t: t["entry_day"])


def support_day(by_day: dict[date, Candle], started: date, support: Decimal) -> date | None:
    """Il giorno della finestra (da 60 a 11 giorni prima della rottura) con la chiusura che fa da supporto."""
    for k in range(11, 61):
        d = started - timedelta(days=k)
        c = by_day.get(d)
        if c is not None and c.close == support:
            return d
    return None


def _f(x) -> float:
    return float(x)


def chart(candles: list[Candle], tr: Traced, trade: dict) -> str:
    """SVG di un trade: candele (piene se scendono, vuote se salgono) e i livelli del codice."""
    sig = tr.signal
    by_day = {c.open_time.date(): c for c in candles}
    entry_day = date.fromisoformat(trade["entry_day"])
    exit_day = date.fromisoformat(trade["exit_day"])
    lo_day, hi_day = tr.started - timedelta(days=BEFORE), exit_day + timedelta(days=AFTER)
    days = [d for d in sorted(by_day) if lo_day <= d <= hi_day]
    entry_c = by_day.get(entry_day)
    entry = _f(entry_c.open) if entry_c else trade["entry"]
    stop = _f(sig.stop)
    target = entry + 3 * (entry - stop)
    s = _f(sig.support)
    prices = [_f(by_day[d].low) for d in days] + [_f(by_day[d].high) for d in days] + [stop, target, s]
    pmin, pmax = min(prices), max(prices)
    pad = (pmax - pmin) * 0.04 or 1
    pmin, pmax = pmin - pad, pmax + pad
    w, h, left, right, top, bottom = 920, 380, 64, 120, 16, 34
    step = (w - left - right) / max(len(days), 1)

    def x(d: date) -> float:
        return left + ((d - days[0]).days + 0.5) * step

    def y(p: float) -> float:
        return top + (pmax - p) / (pmax - pmin) * (h - top - bottom)

    out = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="{html.escape(sig.symbol)} {sig.day}">']
    # finestra del supporto
    a, b = tr.started - timedelta(days=60), tr.started - timedelta(days=11)
    out.append(f'<rect x="{x(a) - step / 2:.1f}" y="{top}" width="{(b - a).days * step + step:.1f}" '
               f'height="{h - top - bottom}" class="win"><title>Finestra del supporto: da {a} a {b}</title></rect>')
    out.append(f'<text x="{x(a) - step / 2 + 4:.1f}" y="{top + 12}" class="lab">finestra del supporto</text>')
    # griglia dei prezzi
    for i in range(5):
        p = pmin + (pmax - pmin) * i / 4
        out.append(f'<line x1="{left}" x2="{w - right}" y1="{y(p):.1f}" y2="{y(p):.1f}" class="grid"/>'
                   f'<text x="{left - 6}" y="{y(p) + 4:.1f}" class="ax" text-anchor="end">{p:.4g}</text>')
    # date sull'asse
    for d in days:
        if d.day == 1:
            out.append(f'<text x="{x(d):.1f}" y="{h - 12}" class="ax" text-anchor="middle">{d:%b %y}</text>')
    # candele
    bw = max(step * 0.6, 1.5)
    for d in days:
        c = by_day[d]
        o, hi, lo, cl = _f(c.open), _f(c.high), _f(c.low), _f(c.close)
        up = cl >= o
        y1, y2 = y(max(o, cl)), y(min(o, cl))
        tip = f"{d}: apertura {o:.6g}, massimo {hi:.6g}, minimo {lo:.6g}, chiusura {cl:.6g}"
        out.append(f'<g class="{"up" if up else "dn"}"><title>{tip}</title>'
                   f'<line x1="{x(d):.1f}" x2="{x(d):.1f}" y1="{y(hi):.1f}" y2="{y(lo):.1f}"/>'
                   f'<rect x="{x(d) - bw / 2:.1f}" y="{y1:.1f}" width="{bw:.1f}" height="{max(y2 - y1, 1):.1f}"/>'
                   f'<rect x="{x(d) - step / 2:.1f}" y="{top}" width="{step:.1f}" height="{h - top - bottom}" '
                   f'class="hit"/></g>')

    def hline(p: float, d0: date, d1: date, cls: str, label: str) -> None:
        out.append(f'<line x1="{x(d0):.1f}" x2="{x(d1):.1f}" y1="{y(p):.1f}" y2="{y(p):.1f}" class="{cls}"/>'
                   f'<text x="{x(d1) + 6:.1f}" y="{y(p) + 4:.1f}" class="lab">{label}</text>')

    def mark(d: date, p: float, label: str, below: bool = False) -> None:
        dy = 16 if below else -9
        out.append(f'<circle cx="{x(d):.1f}" cy="{y(p):.1f}" r="4" class="pt"/>'
                   f'<text x="{x(d):.1f}" y="{y(p) + dy:.1f}" class="lab" text-anchor="middle">{label}</text>')

    sd = support_day(by_day, tr.started, sig.support)
    hline(s, sd or a, exit_day, "sup", f"S {s:.4g}")
    hline(stop, entry_day, exit_day, "stop", f"stop {stop:.4g}")
    hline(target, entry_day, exit_day, "tgt", f"obiettivo {target:.4g}")
    if sd:
        mark(sd, s, "fissa S", below=True)
    mark(tr.started, _f(by_day[tr.started].close), "1")
    low_day = min((d for d in days if tr.started <= d <= tr.reclaimed), key=lambda d: by_day[d].low)
    mark(low_day, _f(by_day[low_day].low), "D", below=True)
    mark(tr.reclaimed, _f(by_day[tr.reclaimed].close), "2")
    mark(sig.day, _f(by_day[sig.day].low), "3", below=True)
    mark(entry_day, entry, "4")
    mark(exit_day, trade["exit"], "5")
    out.append("</svg>")
    return "".join(out)


CSS = """
body{font:15px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;margin:24px auto;max-width:960px;color:#1f2328;
 background:#fff;padding:0 12px}
h1{font-size:22px;margin:0 0 4px} h2{font-size:17px;margin:28px 0 4px} p{margin:6px 0}
.meta{color:#59636e;font-size:14px} svg{width:100%;height:auto;display:block;margin-top:6px}
.win{fill:#f2f4f7} .grid{stroke:#e6e8eb} .ax{font-size:11px;fill:#59636e} .lab{font-size:11px;fill:#1f2328}
.up line,.dn line{stroke:#57606a;stroke-width:1} .up rect:not(.hit){fill:#fff;stroke:#57606a}
.dn rect:not(.hit){fill:#57606a} .hit{fill:transparent} g:hover rect:not(.hit){stroke:#1f2328;stroke-width:1.5}
.sup{stroke:#2563eb;stroke-width:2} .stop{stroke:#b42318;stroke-width:2;stroke-dasharray:6 4}
.tgt{stroke:#1a7f37;stroke-width:2;stroke-dasharray:6 4} .pt{fill:#1f2328;stroke:#fff;stroke-width:2}
ul.legend{list-style:none;font-size:14px;color:#3d444d;padding-left:20px}
@media (prefers-color-scheme:dark){body{background:#0f1115;color:#e6e8eb}.win{fill:#1a1d23}.grid{stroke:#262a31}
 .ax,.meta{fill:#9aa4af;color:#9aa4af}.lab{fill:#e6e8eb}.up line,.dn line{stroke:#9aa4af}
 .up rect:not(.hit){fill:#0f1115;stroke:#9aa4af}.dn rect:not(.hit){fill:#9aa4af}.pt{fill:#e6e8eb;stroke:#0f1115}
 ul.legend{list-style:none;color:#c9d1d9}.sup{stroke:#6ea8fe}.stop{stroke:#ff7b72}.tgt{stroke:#56d364}}
"""

LEGEND = """<ul class="legend">
<li><b>1</b> prima chiusura sotto il supporto S (la rottura). S e la chiusura piu bassa della finestra grigia
(da 60 a 11 giorni prima della rottura); il punto "fissa S" e il giorno di quella chiusura.</li>
<li><b>D</b> minimo piu basso dalla rottura alla riconquista: lo stop sta l'1% sotto.</li>
<li><b>2</b> riconquista: una chiusura di nuovo sopra S, entro 10 giorni.</li>
<li><b>3</b> ritest: un minimo entro il 2% sopra S con chiusura sopra S, entro 10 giorni dalla riconquista.</li>
<li><b>4</b> ingresso all'apertura del giorno dopo; obiettivo a 3 volte la distanza dello stop.</li>
<li><b>5</b> uscita (stop, obiettivo o 30 giorni). Passa il mouse su una candela per i prezzi.</li>
</ul>"""


def page(items: list[tuple[dict, str]], source: str) -> str:
    parts = [f"<!DOCTYPE html><html lang=it><head><meta charset=utf-8><meta name=viewport "
             f"content='width=device-width,initial-scale=1'><title>Candidato 5 a occhio</title><style>{CSS}</style>"
             f"</head><body><h1>Candidato 5: i livelli del codice, trade per trade</h1>"
             f"<p class=meta>{len(items)} trade del backtest scelti a caso, meta vincenti e meta perdenti "
             f"(file {html.escape(source)}). Candele giornaliere: piene se il giorno scende, vuote se sale.</p>"
             f"<p class=meta>C5-v1 non si ritocca dopo il risultato: un'idea nata da questi grafici (un altro S, "
             f"un'altra finestra) e un tentativo nuovo, con le regole scritte prima di qualsiasi corsa.</p>"
             f"{LEGEND}"]
    for i, (t, svg) in enumerate(items, 1):
        r = t["r"]
        parts.append(f"<h2>{i}. {html.escape(t['pair'].split('/')[0])} · ingresso {t['entry_day']} · "
                     f"uscita {t['exit_day']} ({html.escape(t['reason'])}) · {r:+.2f} R</h2>"
                     f"<p class=meta>Domanda: il supporto S e quello che avresti scelto tu? Se no, dove l'avresti "
                     f"messo?</p>{svg}")
    parts.append("</body></html>")
    return "".join(parts)


def build(trades_path: Path, root: Path, n: int) -> tuple[str, list[str]]:
    trades = json.loads(trades_path.read_text(encoding="utf-8"))
    chosen = pick(trades, n, trades_path.name)
    bases = sorted({t["pair"].split("/")[0] for t in chosen})
    daily = load_daily(root, bases, slow.HOLDOUT)
    items, problems = [], []
    traced = {p: trace(cs) for p, cs in daily.items()}
    for t in chosen:
        tr = traced.get(t["pair"], {}).get(date.fromisoformat(t["signal_day"]))
        if tr is None:
            problems.append(f"{t['pair']} {t['signal_day']}: setup non ritrovato nelle candele salvate")
            continue
        items.append((t, chart(daily[t["pair"]], tr, t)))
    return page(items, trades_path.name), problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Trade del candidato 5 su grafico, per un controllo a occhio")
    ap.add_argument("trade", nargs="?", help="file c5-<data>-trade.json (di solito l'ultimo)")
    ap.add_argument("--quanti", type=int, default=10)
    ap.add_argument("--non-aprire", action="store_true")
    args = ap.parse_args(argv)
    out = Path("data/backtest")
    src = Path(args.trade) if args.trade else latest_trades(out)
    if src is None or not src.exists():
        print("Non trovo il file dei trade del backtest (data/backtest/c5-...-trade.json): lancia prima backtest_c5.bat.")
        return 1
    text, problems = build(src, Path("data/storico"), args.quanti)
    for p in problems:
        print(f"Attenzione: {p}")
    path = out / f"grafici-{src.name.removesuffix('-trade.json')}.html"
    path.write_text(text, encoding="utf-8")
    print(f"Grafici: {path.resolve()}")
    if not args.non_aprire:
        webbrowser.open(path.resolve().as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
