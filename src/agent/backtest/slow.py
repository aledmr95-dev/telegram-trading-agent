"""Backtest delle strategie lente (backtest_lenti.bat): i candidati congelati nel registro prove.

Per ogni candidato, sullo stesso motore del live (Engine, mandato, PaperBroker) e con i minuti
pubblici di Binance dal 2020:

- una corsa a 10 bp e una a 25 bp per lato (commissione maker e taker uguali, nessun altro costo
  sommato: lo spread e gia nel book simulato);
- una corsa a 10 bp per ogni moneta tolta (togli una moneta alla volta);
- NAV giornaliero (alle 00:00 UTC) contro il benchmark passivo a esposizione simile: le stesse
  monete, pesi uguali, quota investita pari all'investito medio della strategia, ribilanciate ogni
  mese, con gli stessi costi;
- le soglie di sviluppo decise prima (registro_prove.toml) e i controlli di coerenza;
- walk-forward: la stessa corsa a 10 bp tagliata anno per anno (parametri congelati, nessuna
  ottimizzazione per finestra), contro il benchmark sugli stessi giorni.

Il periodo tenuto da parte (dal 1/9/2026) resta chiuso: qui non si apre mai, nemmeno chiamando le funzioni
da sole (inizio e fine si controllano prima di pianificare i file, e un file che contiene giorni dal 1/9/2026
non si apre). Il periodo di sviluppo e quello del registro (dal 1/1/2020). Una moneta conta solo da quando e
quotata su Binance; per saperlo si guarda anche l'anno prima dello storico iniziale. Una moneta richiesta
senza dati rende la corsa non valida.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import importlib
import json
import math
import sys
import tomllib
import webbrowser
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from ..config import CostConfig, StrategyConfig, load_config
from ..engine import Engine
from ..events import EventStore
from .data import Archive, download, files_from, minutes, read_klines
from .run import HOLDOUT, _ms, _print_progress, auto_resume
from .slow_source import SOURCE_VERSION, SlowSource
from .source import Clock

START = date(2020, 1, 1)  # = periodo_sviluppo.da del registro prove (controllato in main)
WARM_DAYS = 250          # storico prima dell'inizio: oltre le 200 candele della media piu lunga
LISTING_DAYS = 365       # in piu, solo per sapere se una moneta era gia quotata da un anno
COSTS_BP = (10, 25)
MAJOR_LOSS_25 = 0.03     # a 25 bp per lato perde al massimo il 3% l'anno
COVERAGE_MIN = 0.99      # minuti presenti, da quando la moneta e quotata
ROOT = Path(__file__).resolve().parents[3]
VALIDATION_FROM = date(2025, 1, 1)  # nel report anche 2020-2024 e 2025-2026 separati (informativo)
WF_WINDOWS = 7    # walk-forward: anni solari dal 2020, l'ultimo fino al 31/8/2026 (registro prove)
WF_MIN_WINS = 4   # finestre minime con rendimento sopra il benchmark a 10 bp


class HoldoutError(ValueError):
    pass


def check_period(start: date, end: date, final: bool = False) -> None:
    """Inizio prima della fine, fine al massimo all'inizio del periodo tenuto da parte. Solo il verdetto finale
    (slow_final.py, una volta, per il solo vincitore) parte proprio dall'inizio del periodo tenuto da parte."""
    if final:
        if not start == HOLDOUT < end:
            raise HoldoutError(f"verdetto finale {start} -> {end} non ammesso: serve inizio = {HOLDOUT} < fine")
        return
    if not start < end <= HOLDOUT:
        raise HoldoutError(f"periodo {start} -> {end} non ammesso: serve inizio < fine <= {HOLDOUT} "
                           "(il periodo tenuto da parte resta chiuso)")


def check_groups(groups: dict, final: bool = False) -> None:
    """Nessun file con giorni del periodo tenuto da parte fra quelli da leggere (salvo il verdetto finale)."""
    if final:
        return
    bad = [f.url for g in groups.values() for f in files_from(g, HOLDOUT)]
    if bad:
        raise HoldoutError(f"{len(bad)} file contengono giorni dal {HOLDOUT}: non si aprono (primo: {bad[0]})")


# --- registro prove ----------------------------------------------------------------------------

def frozen_candidates(path: Path | None = None) -> list[dict]:
    """Le prove congelate a pesi (rispondono a targets): le sole che questo backtest sa far girare. Il
    candidato 5 compra e vende a trade e avra un backtest suo."""
    reg = tomllib.loads((path or ROOT / "registro_prove.toml").read_text(encoding="utf-8"))
    out = []
    for p in reg["prova"]:
        if not p.get("congelata_il"):
            continue
        if not p.get("monete"):
            continue  # paniere a rotazione (candidato 3): ha un backtest suo, a candele giornaliere (c3.py)
        module, name = p["classe"].rsplit(".", 1)
        cls = getattr(importlib.import_module(module), name)
        if getattr(cls, "side", "long") == "short":
            continue  # short sui perpetui (candidato 6): ha un backtest suo (c6.py)
        if callable(getattr(cls, "targets", None)):
            out.append(p)
    return out


def build_strategy(entry: dict, coins: tuple[str, ...], quote: str, listed: dict[str, date]):
    module, name = entry["classe"].rsplit(".", 1)
    cls = getattr(importlib.import_module(module), name)
    pairs = tuple(f"{c}/{quote}" for c in coins)
    try:
        return cls(pairs, listed=listed)
    except TypeError:
        return cls(pairs)


# --- metriche (funzioni pure) ------------------------------------------------------------------

def risk_hits(pf, r, portfolio_drawdown: Decimal, strategies, lows: dict[str, Decimal],
              highs: dict[str, Decimal]) -> tuple[bool, bool]:
    """Il minuto (tutte le monete insieme) puo far scattare un limite, o fa un nuovo massimo?

    Ordine dentro il minuto ignoto: si prende il peggiore, prima il massimo e poi il minimo. Quindi il
    minimo si confronta anche con il massimo nuovo che il massimo dello stesso minuto creerebbe (da 10.000
    a 11.000 e poi a 9.800: drawdown del 10,9% dal massimo nuovo, anche se dal vecchio e solo il 2%)."""
    if not pf.positions:
        return False, False

    def total(px):
        return pf.cash + sum((x.quantity * px.get(x.symbol, pf.marks.get(x.symbol, x.cost / x.quantity))
                              for x in pf.positions.values()), Decimal(0))

    def own(name, px):
        return pf.budget(name) + pf.realized.get(name, Decimal(0)) + sum(
            (x.quantity * px.get(x.symbol, pf.marks.get(x.symbol, x.cost / x.quantity)) - x.cost
             for x in pf.positions.values() if x.strategy == name), Decimal(0))
    lo, hi = total(lows), total(highs)
    peak = max(pf.peak_equity, hi)
    peaks = {n: max(pf.strategy_peaks.get(n, Decimal(0)), own(n, highs)) for n in strategies}
    low_hit = (lo <= pf.day_start_equity * (1 - r.daily_loss) or lo <= pf.week_start_equity * (1 - r.weekly_loss)
               or lo <= peak * (1 - portfolio_drawdown)
               or any(own(n, lows) <= peaks[n] * (1 - r.strategy_drawdown) for n in strategies))
    high_hit = hi > pf.peak_equity or any(own(n, highs) > pf.strategy_peaks.get(n, Decimal(0)) for n in strategies)
    return low_hit, high_hit


def nav_metrics(navs: list[tuple[date, float]]) -> dict:
    """Rendimento totale, annuo composto, Sharpe giornaliero annualizzato (x radice di 365), drawdown massimo."""
    if len(navs) < 2:
        return {"total_return": 0.0, "cagr": 0.0, "sharpe": 0.0, "max_dd": 0.0, "days": len(navs)}
    vals = [v for _, v in navs]
    rets = [vals[i] / vals[i - 1] - 1 for i in range(1, len(vals))]
    mean = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)) if len(rets) > 1 else 0.0
    peak, dd = vals[0], 0.0
    for v in vals:
        peak = max(peak, v)
        dd = max(dd, 1 - v / peak)
    years = (navs[-1][0] - navs[0][0]).days / 365
    total = vals[-1] / vals[0] - 1
    cagr = (vals[-1] / vals[0]) ** (1 / years) - 1 if years > 0 and vals[-1] > 0 else -1.0
    return {"total_return": total, "cagr": cagr, "sharpe": mean / sd * math.sqrt(365) if sd > 0 else 0.0,
            "max_dd": dd, "days": len(navs)}


def lagged_shares(exposure: dict[date, float]) -> dict[tuple[int, int], float]:
    """Quota investita del benchmark anno per anno, nota a ogni ribilancio (niente sguardo al futuro).

    Il mese m usa l'investito medio della strategia nel mese prima (misurato alle 02:00, a decisione
    eseguita). Il primo mese usa l'investito del primo giorno, gia noto dopo la prima decisione."""
    by_month: dict[tuple[int, int], list[float]] = {}
    for d in sorted(exposure):
        by_month.setdefault((d.year, d.month), []).append(exposure[d])
    months = sorted(by_month)
    out: dict[tuple[int, int], float] = {}
    if not months:
        return out
    first = min(exposure)
    out[months[0]] = exposure[first]
    for prev, cur in zip(months, months[1:]):
        out[cur] = sum(by_month[prev]) / len(by_month[prev])
    return out


def benchmark(closes: dict[str, dict[date, float]], days: list[date], share, cost: float,
              initial: float, spread: dict[str, float] | None = None) -> list[tuple[date, float]]:
    """Le stesse monete sempre tenute, a pesi uguali, con quota investita `share`, ribilanciate il primo
    giorno di ogni mese (e il primo giorno).

    Al giorno d (00:00 UTC) si conosce la chiusura di ieri (candela aperta il giorno d-1): valore e
    ribilancio usano quella, mai la chiusura del giorno stesso. Il valore del giorno e quello prima degli
    scambi, come per la strategia (fotografia alle 00:00, decisione alle 00:05): entrambe partono da
    `initial`. Gli scambi pagano mezzo spread (si compra sopra, si vende sotto la chiusura) e il costo per
    lato sulle quantita davvero scambiate. Una moneta entra con la prima chiusura; un giorno senza
    chiusura usa l'ultima nota."""
    spread = spread or {}
    units: dict[str, float] = {}
    last: dict[str, float] = {}
    cash = initial
    out = []
    month = None
    for d in days:
        prev = d - timedelta(days=1)
        for c, series in closes.items():
            if prev in series:
                last[c] = series[prev]
        nav = cash + sum(u * last[c] for c, u in units.items())
        out.append((d, nav))
        if (d.year, d.month) != month and last:
            month = (d.year, d.month)
            q = share.get(month, 0.0) if isinstance(share, dict) else share  # dict: quota per mese
            target = nav * q / len(last)
            for c, p in sorted(last.items()):
                half = spread.get(c, 0.0) / 2
                have = units.get(c, 0.0) * p
                if target > have:  # compra al prezzo + mezzo spread, costo sul controvalore pagato
                    qty = (target - have) / (p * (1 + half))
                    cash -= qty * p * (1 + half) * (1 + cost)
                    units[c] = units.get(c, 0.0) + qty
                elif have > target:
                    qty = (have - target) / p
                    cash += qty * p * (1 - half) * (1 - cost)
                    units[c] = units.get(c, 0.0) - qty
    return out


def split_metrics(navs: list[tuple[date, float]], at: date) -> dict:
    """Le stesse metriche prima e dopo `at` (informative: le soglie valgono sul periodo intero)."""
    before = [x for x in navs if x[0] <= at]
    after = [x for x in navs if x[0] >= at]
    return {"prima": nav_metrics(before), "dopo": nav_metrics(after)}


def walk_forward(navs: list[tuple[date, float]], bench: list[tuple[date, float]]) -> list[dict]:
    """Rendimento della strategia e del benchmark in ogni anno solare del periodo (l'ultimo fino alla fine).

    Una finestra va dal NAV del primo giorno a quello del primo giorno dopo (alle 00:00 UTC del 1 gennaio
    successivo, o la fine del periodo): sono gli stessi NAV della corsa intera, tagliati, non corse nuove."""
    b = dict(bench)
    days = [d for d, _ in navs]
    if len(days) < 2:
        return []
    out = []
    for year in range(days[0].year, days[-1].year + 1):
        lo, hi = max(date(year, 1, 1), days[0]), min(date(year + 1, 1, 1), days[-1])
        seg = [(d, v) for d, v in navs if lo <= d <= hi and d in b]
        if len(seg) < 2 or seg[0][0] == seg[-1][0]:
            continue
        (d0, s0), (d1, s1) = seg[0], seg[-1]
        out.append({"window": str(year), "from": d0, "to": d1, "strategy": s1 / s0 - 1, "benchmark": b[d1] / b[d0] - 1})
    return out


def walk_forward_check(windows: list[dict]) -> tuple[bool, str]:
    """Soglia del registro: sopra il benchmark in almeno WF_MIN_WINS finestre su WF_WINDOWS, e senza la
    finestra migliore (differenza piu grande con il benchmark) la strategia composta resta davanti."""
    if len(windows) != WF_WINDOWS:
        return False, f"{len(windows)} finestre invece di {WF_WINDOWS}: vale solo sul periodo di sviluppo intero"
    wins = sum(1 for w in windows if w["strategy"] > w["benchmark"])
    best = max(windows, key=lambda w: w["strategy"] - w["benchmark"])
    rest = [w for w in windows if w is not best]
    s = math.prod(1 + w["strategy"] for w in rest) - 1
    b = math.prod(1 + w["benchmark"] for w in rest) - 1
    ok = wins >= WF_MIN_WINS and s > b
    return ok, (f"sopra il benchmark in {wins} anni su {len(windows)}; senza il {best['window']} "
                f"{s:+.1%} contro {b:+.1%}")


def sma(values: list[float], n: int) -> float | None:
    return sum(values[-n:]) / n if len(values) >= n else None


def theory(exposure: dict[date, float], btc: dict[date, float]) -> dict:
    """Esposizione media nei giorni con BTC sotto la sua SMA200 e in quelli sopra (chiusura di ieri).

    `exposure[d]` e l'investito DOPO la decisione del giorno d (alle 02:00, a ordini conclusi): si misura
    come la strategia ha risposto al segnale, non cosa teneva prima."""
    history, below, above = [], [], []
    for d in sorted(btc):
        history.append(btc[d])
        m = sma(history, 200)
        nxt = d + timedelta(days=1)  # la decisione del giorno dopo usa questa chiusura
        if m is None or nxt not in exposure:
            continue
        (below if btc[d] < m else above).append(exposure[nxt])
    avg = lambda xs: sum(xs) / len(xs) if xs else None  # noqa: E731
    return {"below": avg(below), "above": avg(above), "days_below": len(below), "days_above": len(above)}


def verdict(r10: dict, r25: dict, bench10: dict, loo10: dict[str, dict], th: dict, valid: bool,
            windows: list[dict] | None = None, full: bool = True) -> dict:
    """Le soglie di sviluppo del registro prove: tutte devono passare, e solo sul periodo esatto del registro
    (2020-01-01 -> 2026-08-31). Un altro periodo e solo diagnostica: nessun giudizio (Codex PR 23 M5)."""
    wf_ok, wf_detail = walk_forward_check(windows or [])
    checks = [
        ("Profitto netto positivo a 10 bp per lato", r10["total_return"] > 0,
         f"{r10['total_return']:+.1%} in tutto"),
        ("A 25 bp per lato perde al massimo il 3% l'anno", r25["cagr"] >= -MAJOR_LOSS_25,
         f"{r25['cagr']:+.1%} l'anno"),
        ("Sharpe piu alto del benchmark", r10["sharpe"] > bench10["sharpe"],
         f"{r10['sharpe']:.2f} contro {bench10['sharpe']:.2f}"),
        ("Drawdown piu basso del benchmark", r10["max_dd"] < bench10["max_dd"],
         f"{r10['max_dd']:.1%} contro {bench10['max_dd']:.1%}"),
        ("Togliendo una moneta alla volta, nessuna versione negativa a 10 bp",
         all(m["total_return"] >= 0 for m in loo10.values()),  # "nessuna negativa": zero va bene
         ", ".join(f"senza {c}: {m['total_return']:+.1%}" for c, m in loo10.items())),
        ("Come dice la teoria: meno investita con BTC sotto la SMA200",
         th["below"] is not None and th["above"] is not None and th["below"] < th["above"],
         f"investito medio {_pct(th['below'])} sotto, {_pct(th['above'])} sopra"),
        (f"Anno per anno: sopra il benchmark in almeno {WF_MIN_WINS} finestre su {WF_WINDOWS}, "
         "e ancora davanti senza l'anno migliore", wf_ok, wf_detail),
    ]
    if not valid:
        return {"passed": False, "label": "NON VALIDO: controlli di coerenza falliti", "checks": checks}
    if not full:
        return {"passed": False, "label": "periodo parziale: solo diagnostica, nessun giudizio", "checks": checks}
    passed = all(ok for _, ok, _ in checks)
    return {"passed": passed, "label": "supera le soglie di sviluppo" if passed else "non supera le soglie",
            "checks": checks}


def _pct(x: float | None) -> str:
    return "n.d." if x is None else f"{x:.1%}"


# --- dati ----------------------------------------------------------------------------------------

async def prepare(coins: list[str], quote: str, root: Path, warm_start: date, end: date, today: date,
                  client=None, final: bool = False) -> tuple[dict, dict[str, date], list[str]]:
    """File dei minuti (scaricati la prima volta), data di quotazione di ogni moneta e buchi veri.

    Si guarda anche l'anno prima dello storico iniziale, solo per la quotazione: se c'e gia il primo mese
    di quell'anno, la moneta era quotata da oltre un anno (data = quel mese, "almeno da"); altrimenti la
    data e il primo minuto in archivio. I mesi che mancano prima della quotazione non sono buchi; dopo si.
    I file per la simulazione partono dallo storico iniziale: quelli dell'anno in piu non si rileggono."""
    check_period(warm_start + timedelta(days=WARM_DAYS), end, final)
    arch = Archive(root, today)
    pairs = [f"{c}/{quote}" for c in coins]
    probe_start = warm_start - timedelta(days=LISTING_DAYS)
    probe = {p: arch.kline_files(p, probe_start, warm_start) for p in pairs}
    groups = {p: arch.kline_files(p, warm_start, end) for p in pairs}
    check_groups(groups, final)
    files = [f for g in (*probe.values(), *groups.values()) for grp in g for f in grp]
    missing = set(await download(files, _print_progress("Scarico i minuti storici"), client=client))
    listed: dict[str, date] = {}
    gaps: list[str] = []
    for p in pairs:
        all_groups = probe[p] + groups[p]
        present = [i for i, grp in enumerate(all_groups) if all(f.path.exists() for f in grp)]
        if not present:
            gaps.append(f"{p}: nessun dato")
            continue
        first = all_groups[present[0]][0].path
        if present[0] == 0:
            listed[p] = probe_start  # gia quotata un anno prima dello storico iniziale
        else:
            t0 = next(read_klines(first)).t
            listed[p] = datetime.fromtimestamp(t0 / 1000, tz=UTC).date()
        start_i = max(present[0] - len(probe[p]), 0)
        for grp in groups[p][start_i:]:
            gaps += [f.url for f in grp if f in missing and not f.path.exists()]
    return groups, listed, gaps


# --- una corsa -----------------------------------------------------------------------------------

async def run_one(cfg, entry: dict, coins: tuple[str, ...], cost_bp: int, groups: dict, listed: dict[str, date],
                  start: date, end: date, store_path: Path, full: bool = False,
                  identity: dict | None = None, final: bool = False) -> dict:
    check_period(start, end, final)
    quote = cfg.quote
    strat = build_strategy(entry, coins, quote, listed)
    market = getattr(getattr(strat, "p", None), "market_symbol", None)
    required = sorted({f"{c}/{quote}" for c in coins} | ({market} if market else set()))
    use = {p: groups.get(p, []) for p in required}
    check_groups(use, final)
    pairs = required
    fee = Decimal(cost_bp) / 10_000
    params = getattr(strat, "p", None)
    c = replace(cfg, costs=CostConfig(fee, fee), strategies={strat.name: StrategyConfig(
        strat.name, Decimal(1), getattr(params, "max_positions", len(coins)),
        tuple(f"{x}/{quote}" for x in coins))})
    clock = Clock(datetime.combine(start, datetime.min.time(), tzinfo=UTC))
    store = EventStore(store_path, durable=False)
    engine = Engine(c, store, pairs, strategies=[strat], clock=clock)
    # Primo evento del registro della corsa: quale prova (con la revisione) e con quale impronta.
    engine.record("run_identity", {**(identity or {}), "source": SOURCE_VERSION, "coins": list(coins), "cost_bp": cost_bp,
                                   "start": start.isoformat(), "end": end.isoformat()})
    counter = {"resumes": 0}
    resume = auto_resume(engine, counter)
    snaps: list[tuple[date, float, float]] = []  # giorno, patrimonio alle 00:00, investito alle 00:00
    after: dict[date, float] = {}  # investito alle 02:00, a decisione eseguita

    def invested() -> float:
        pf = engine.portfolio
        eq = pf.equity()
        inv = sum((pf.position_value(x) for x in pf.positions.values()), Decimal(0))
        return float(inv / eq) if eq > 0 else 0.0

    def on_day(d: date) -> None:
        snaps.append((d, float(engine.portfolio.equity()), invested()))

    def on_hour(t: datetime) -> None:
        resume(t)
        if t.hour == 2:
            after[t.date()] = invested()

    def busy(pair: str) -> bool:
        return any(o.symbol == pair and o.purpose != "stop" for o in engine.broker.open_orders())

    def at_risk(pair: str, low_bid: Decimal) -> bool:
        return any(o.symbol == pair and o.purpose == "stop" and o.price >= low_bid for o in engine.broker.open_orders())

    def waiting() -> bool:
        """La decisione di oggi non e ancora presa, o un suo acquisto e ancora da inviare."""
        now = clock.t
        if any(engine.decided.get(n) != now.date() for n in engine.weight_names):
            return True
        return engine.buy_until is not None and now < engine.buy_until and any(
            st.side == "buy" and k not in engine.session_sent for k, st in engine.session.items())

    def sync(books) -> None:
        """Prezzi dei minuti saltati, senza eventi: come i book, ma senza conti (in quei minuti non scatta nulla)."""
        for b in books:
            m = engine.state.markets.get(b.symbol)
            if m is None:
                continue
            if engine._live_since is None and not engine.reconstructing:
                engine._live_since = b.ts
            m.bid, m.ask, m.last_update, m.healthy = b.bid, b.ask, b.ts, True
            engine.portfolio.mark(b.symbol, (b.bid + b.ask) / 2)
            engine._live_marks[b.symbol] = (b.bid + b.ask) / 2
            engine.broker._book[b.symbol] = b

    def risk(lows: dict[str, Decimal], highs: dict[str, Decimal]) -> tuple[bool, bool]:
        return risk_hits(engine.portfolio, c.risk, engine.risk.portfolio_drawdown, c.strategies, lows, highs)

    s_ms, e_ms = _ms(start), _ms(end)
    w_ms = _ms(start - timedelta(days=WARM_DAYS))
    source = SlowSource(
        streams={p: (lambda p=p: minutes(use[p], s_ms, e_ms)) for p in pairs},
        warm={p: (lambda p=p: minutes(use[p], w_ms, s_ms)) for p in pairs},
        clock=clock, busy=busy, stop_at_risk=at_risk, on_day=on_day, on_hour=on_hour, risk=risk, full=full,
        waiting=waiting, sync=sync, warm_until=s_ms)
    if market and market not in strat.symbols:  # il filtro di mercato serve anche senza BTC nell'universo
        strat.warmup(await source.history(market, "1d", 1000))
    await engine.run(source)
    pf = engine.portfolio
    final = pf.equity()
    snaps.append((end, float(final), invested()))
    navs = [(d, v) for d, v, _ in snaps]
    fills = [e.payload for e in store.iter("fill")]
    decision_events = list(store.iter("decision"))
    decisions = [e.payload for e in decision_events]
    decided_at = {e.payload["day"]: datetime.fromisoformat(e.ts) for e in decision_events}
    errors = [e.payload for e in store.iter("error")]
    problems = coherence(c, pf, decisions, fills, source.stats, listed, required, start, end, decided_at, errors)
    trades = sum(1 for _ in store.iter("position_closed"))
    timeline = [(e.type, e.ts) for e in store.iter() if e.type in ("loss_limit", "pause", "decision", "fill")]
    locks = [e.payload for e in store.iter("loss_limit")]
    pauses = [e.payload for e in store.iter("pause")]
    refreshes = sum(1 for _ in store.iter("daily_refresh"))
    store.close()
    return {
        "coins": list(coins), "cost_bp": cost_bp, "navs": navs, "metrics": nav_metrics(navs),
        "split": split_metrics(navs, VALIDATION_FROM),
        "exposure": after, "avg_invested": sum(x for _, _, x in snaps) / len(snaps),
        "fees": sum(float(f["fee"]) for f in fills), "fills": len(fills),
        "trades": trades, "locks": len(locks), "pauses": len(pauses), "timeline": timeline,
        "decisions": len(decisions), "resumes": counter["resumes"], "problems": problems,
        "closes": {p.split("/")[0]: {d: float(v) for d, v in source.closes[p].items()} for p in pairs},
        "spread": {p.split("/")[0]: float(source.spread[p]) for p in pairs},
        "minutes": source.stats.minutes, "detailed": source.stats.detailed, "risk_minutes": source.stats.risk,
        "incomplete_days": dict(source.stats.incomplete), "daily_refreshes": refreshes,
        "peak": float(pf.peak_equity), "final": float(final),
    }


def coherence(cfg, pf, decisions: list[dict], fills: list[dict], stats, listed: dict[str, date],
              pairs: list[str], start: date, end: date, decided_at: dict[str, datetime] | None = None,
              errors: list[dict] | None = None) -> list[str]:
    """Controlli che rendono il report valido o no."""
    from ..engine import WEIGHT_ENTRY_TTL

    problems = []
    for p in pairs:
        if p not in listed:
            problems.append(f"{p}: nessun dato in archivio (moneta richiesta dalla prova)")
    for e in errors or []:
        problems.append(f"errore del motore: {e.get('where', '?')} {e.get('event', '')}".strip())
    open_pnl = sum((pf.position_value(x) - x.cost + x.realized for x in pf.positions.values()), Decimal(0))
    closed_pnl = sum(pf.realized.values(), Decimal(0)) - sum((x.realized for x in pf.positions.values()), Decimal(0))
    if abs(pf.equity() - cfg.initial_equity - closed_pnl - open_pnl) > Decimal("0.01"):
        problems.append("il patrimonio finale non torna con i profitti realizzati e aperti")
    m = cfg.mandate
    for dec in decisions:
        total = Decimal(0)
        for sym, st in dec.get("symbols", {}).items():
            t = Decimal(str(st["target"]))
            total += t
            if t > m.coin_cap(sym) + Decimal("1e-9"):
                problems.append(f"{dec['day']} {sym}: peso {t} oltre il tetto per moneta")
        if total > m.total + Decimal("1e-9"):
            problems.append(f"{dec['day']}: pesi in tutto {total} oltre il {m.total:.0%}")
    # Una decisione per ogni giorno simulato (le strategie qui sono una per corsa).
    # Sempre, anche con zero decisioni (Codex PR 23 M4), e una sola per giorno.
    decided_at = decided_at or {}
    expected = {(start + timedelta(days=i)).isoformat() for i in range((end - start).days)}
    missing = sorted(expected - {d["day"] for d in decisions} - set(decided_at))
    if missing:
        problems.append(f"{len(missing)} giorni senza decisione (primo: {missing[0]})")
    per_day: dict[str, int] = {}
    for d in decisions:
        per_day[d["day"]] = per_day.get(d["day"], 0) + 1
    twice = sorted(k for k, n in per_day.items() if n > 1)
    if twice:
        problems.append(f"{len(twice)} giorni con piu di una decisione (primo: {twice[0]})")
    for f in fills:
        if f["side"] != "buy":
            continue
        t = datetime.fromisoformat(f["at"])
        at = decided_at.get(t.date().isoformat())
        if at is None or not at <= t < at + WEIGHT_ENTRY_TTL:  # il broker scade a now >= scadenza
            problems.append(f"acquisto fuori dall'ora dopo la decisione: {f['symbol']} {f['at']}")
    for p in pairs:
        if p not in listed:
            continue
        frm = max(start, listed[p])
        expected_min = max((end - frm).days, 0) * 1440
        got = stats.per_pair.get(p, 0)
        if expected_min and got / expected_min < COVERAGE_MIN:
            problems.append(f"{p}: minuti presenti {got / expected_min:.2%} da quando e quotata (minimo {COVERAGE_MIN:.0%})")
    return problems[:50]


# --- un candidato ------------------------------------------------------------------------------

async def run_candidate(cfg, entry: dict, groups: dict, listed: dict[str, date], start: date, end: date,
                        out: Path, stamp: str, progress=print, fingerprint: str | None = None) -> dict:
    from ..registry import baseline_key

    coins = tuple(entry["monete"])
    tag = baseline_key(entry)  # id con la revisione (C1-v1@r2): nomi dei file, registri e risultati
    identity = {"trial": tag, "fingerprint": fingerprint}
    runs: dict[str, dict] = {}
    for bp in COSTS_BP:
        progress(f"{tag}: corsa a {bp} bp per lato")
        runs[f"{bp}"] = await run_one(cfg, entry, coins, bp, groups, listed, start, end,
                                      out / f"lenti-{stamp}-{tag.replace('@', '-')}-{bp}bp.sqlite3",
                                      identity=identity)
    loo = {}
    if len(coins) > 1:
        for coin in coins:
            progress(f"{tag}: senza {coin} (10 bp)")
            rest = tuple(c for c in coins if c != coin)
            loo[coin] = await run_one(cfg, entry, rest, 10, groups, listed, start, end,
                                      out / f"lenti-{stamp}-{tag.replace('@', '-')}-senza-{coin}.sqlite3",
                                      identity=identity)
    r10, r25 = runs["10"], runs["25"]
    days = [d for d, _ in r10["navs"]]
    closes = {c: v for c, v in r10["closes"].items() if c in coins}
    bench = {bp: benchmark(closes, days, runs[f"{bp}"]["avg_invested"], bp / 10_000, float(cfg.initial_equity),
                           spread=r10["spread"])
             for bp in COSTS_BP}
    bench_m = {bp: nav_metrics(v) for bp, v in bench.items()}
    th = theory(r10["exposure"], r10["closes"].get("BTC", {}))
    # Anno per anno il benchmark non puo usare l'investito medio di tutto il periodo (conterrebbe gli anni
    # dopo): quota del mese = investito medio della strategia nel mese prima (Codex PR 26-01).
    bench_lag = benchmark(closes, days, lagged_shares(r10["exposure"]), 10 / 10_000, float(cfg.initial_equity),
                          spread=r10["spread"])
    windows = walk_forward(r10["navs"], bench_lag)
    problems = r10["problems"] + r25["problems"] + [p for r in loo.values() for p in r["problems"]]
    return {
        "id": tag, "trial_id": entry["id"], "fingerprint": fingerprint, "name": entry["nome"], "coins": list(coins), "runs": runs, "loo": loo,
        "loo_ids": {c: f"{tag} senza {c}" for c in loo}, "bench_split": split_metrics(bench[10], VALIDATION_FROM),
        "bench": bench, "bench_metrics": bench_m, "theory": th, "problems": problems, "walk_forward": windows,
        "bench_lagged": bench_lag,
        "verdict": verdict(r10["metrics"], r25["metrics"], bench_m[10], {c: r["metrics"] for c, r in loo.items()},
                           th, valid=not problems, windows=windows, full=(start, end) == (START, HOLDOUT)),
    }


# --- report --------------------------------------------------------------------------------------

def _chart(series: list[tuple[str, list[tuple[date, float]], str]], w: int = 760, h: int = 260) -> str:
    """Linee del NAV (una per serie), con legenda e asse in scala logaritmica."""
    pts = [v for _, s, _ in series for _, v in s if v > 0]
    if not pts:
        return ""
    lo, hi = math.log(min(pts)), math.log(max(pts))
    days = [d for _, s, _ in series for d, _ in s]
    d0, d1 = min(days), max(days)
    span = max((d1 - d0).days, 1)
    x = lambda d: 50 + (w - 70) * (d - d0).days / span  # noqa: E731
    y = lambda v: 20 + (h - 50) * (1 - (math.log(v) - lo) / ((hi - lo) or 1))  # noqa: E731
    parts = [f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="NAV giornaliero">',
             f'<line x1="50" y1="{h - 30}" x2="{w - 20}" y2="{h - 30}" stroke="#ccc"/>']
    for year in range(d0.year + 1, d1.year + 1):
        xx = x(date(year, 1, 1))
        parts.append(f'<line x1="{xx:.1f}" y1="20" x2="{xx:.1f}" y2="{h - 30}" stroke="#eee"/>'
                     f'<text x="{xx:.1f}" y="{h - 12}" font-size="11" text-anchor="middle" fill="#555">{year}</text>')
    for v in (min(pts), max(pts)):
        parts.append(f'<text x="45" y="{y(v) + 4:.1f}" font-size="11" text-anchor="end" fill="#555">{v:,.0f}</text>')
    for i, (label, s, color) in enumerate(series):
        path = " ".join(f"{x(d):.1f},{y(v):.1f}" for d, v in s if v > 0)
        parts.append(f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{path}"/>')
        parts.append(f'<rect x="{60 + i * 230}" y="4" width="12" height="3" fill="{color}"/>'
                     f'<text x="{76 + i * 230}" y="10" font-size="12" fill="#333">{html.escape(label)}</text>')
    parts.append("</svg>")
    return "".join(parts)


def write_report(results: list[dict], meta: dict, out: Path, stamp: str) -> Path:
    # Ogni risultato porta la sua prova e impronta: devono coincidere con quelle del lancio (nei due sensi).
    got = {r["id"]: r.get("fingerprint") for r in results}  # id con la revisione, come nel lancio
    if got != meta["fingerprints"]:
        raise ValueError(f"risultati e impronte del lancio non coincidono: {got} contro {meta['fingerprints']}")
    e = html.escape
    rows = []
    for r in results:
        v = r["verdict"]
        m10, m25 = r["runs"]["10"]["metrics"], r["runs"]["25"]["metrics"]
        b10 = r["bench_metrics"][10]
        rows.append(f"<h2>{e(r['name'])} ({e(r['id'])}): {e(v['label'])}</h2>")
        rows.append("<table><tr><th></th><th>10 bp</th><th>25 bp</th><th>Benchmark 10 bp</th></tr>")
        for label, key, fmt in (("Rendimento totale", "total_return", "{:+.1%}"), ("Annuo composto", "cagr", "{:+.1%}"),
                                ("Sharpe", "sharpe", "{:.2f}"), ("Drawdown massimo", "max_dd", "{:.1%}")):
            rows.append(f"<tr><td>{label}</td><td>{fmt.format(m10[key])}</td><td>{fmt.format(m25[key])}</td>"
                        f"<td>{fmt.format(b10[key])}</td></tr>")
        r10 = r["runs"]["10"]
        rows.append(f"<tr><td>Investito medio</td><td>{r10['avg_invested']:.1%}</td>"
                    f"<td>{r['runs']['25']['avg_invested']:.1%}</td><td>uguale</td></tr>")
        rows.append(f"<tr><td>Operazioni chiuse / fill / costi pagati</td><td>{r10['trades']} / {r10['fills']} / "
                    f"{r10['fees']:,.0f}</td><td>{r['runs']['25']['trades']} / {r['runs']['25']['fills']} / "
                    f"{r['runs']['25']['fees']:,.0f}</td><td></td></tr></table>")
        sp, bs = r10["split"], r["bench_split"]
        rows.append("<p>Informativo (le soglie valgono sul periodo intero): 2020-2024 "
                    f"{sp['prima']['total_return']:+.1%} (benchmark {bs['prima']['total_return']:+.1%}), "
                    f"2025-2026 {sp['dopo']['total_return']:+.1%} (benchmark {bs['dopo']['total_return']:+.1%}). "
                    f"Limiti di perdita scattati {r10['locks']}, pause {r10['pauses']}, giornate con minuti mancanti "
                    f"nell'archivio {sum(r10['incomplete_days'].values())}, serie rifatte dallo storico "
                    f"giornaliero come dal vivo {r10.get('daily_refreshes', 0)}.</p>")
        rows.append(_chart([(f"{r['id']} a 10 bp", r10["navs"], "#2a6fdb"),
                            ("Benchmark passivo a 10 bp", r["bench"][10], "#999999")]))
        if r.get("walk_forward"):
            rows.append("<h3>Anno per anno (stessa corsa a 10 bp, parametri congelati; benchmark con la quota "
                        "investita del mese prima, nota a ogni ribilancio)</h3>"
                        "<table><tr><th>Anno</th><th>Strategia</th><th>Benchmark</th><th>Differenza</th></tr>")
            for w in r["walk_forward"]:
                diff = w["strategy"] - w["benchmark"]
                rows.append(f"<tr><td>{e(w['window'])}</td><td>{w['strategy']:+.1%}</td><td>{w['benchmark']:+.1%}</td>"
                            f"<td>{diff:+.1%}</td></tr>")
            rows.append("</table>")
        rows.append("<h3>Soglie di sviluppo (decise prima del backtest)</h3><ul>")
        for label, ok, detail in v["checks"]:
            rows.append(f"<li>{'&#10003;' if ok else '&#10007;'} {e(label)}: {e(detail)}</li>")
        rows.append("</ul>")
        if r["problems"]:
            rows.append("<h3>Controlli di coerenza falliti</h3><ul>" +
                        "".join(f"<li>{e(p)}</li>" for p in r["problems"]) + "</ul>")
    page = f"""<!DOCTYPE html><html lang="it"><head><meta charset="utf-8"><title>Backtest strategie lente {stamp}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:820px;margin:2em auto;color:#222}}
table{{border-collapse:collapse}}td,th{{border-bottom:1px solid #ddd;padding:4px 10px;text-align:right}}
td:first-child,th:first-child{{text-align:left}}</style></head><body>
<h1>Backtest delle strategie lente</h1>
<p>Periodo {e(meta['start'])} &rarr; {e(meta['end'])} (il periodo tenuto da parte dal {e(meta['holdout'])} resta
chiuso). Capitale virtuale {e(meta['equity'])} {e(meta['quote'])}, dati pubblici Binance al minuto. Costi uguali per
acquisti e vendite, per lato; lo spread e nel book simulato. NAV alle 00:00 UTC.</p>
<p>Quotazione su Binance (primo minuto in archivio): {e(', '.join(f"{p.split('/')[0]} {d}" for p, d in meta['listed'].items()))}.
Buchi nei file: {len(meta['gaps'])}. Sorgente {e(meta.get('source', 'precedente'))}. Prove: {e(', '.join(f"{k} impronta {v[:12]}" for k, v in meta['fingerprints'].items()))}.</p>
<p>Regole dell'exchange generiche per tutte le monete (passo 0,00001, minimo 5 {e(meta['quote'])}): le quantita
reali sarebbero arrotondate a passi propri di ogni moneta, non verificati qui. E una semplificazione, e il
suo effetto sul risultato non e stato misurato.</p>
{''.join(rows)}
</body></html>"""
    path = out / f"lenti-{stamp}.html"
    path.write_text(page, encoding="utf-8")
    js = {"meta": meta, "results": [{k: v for k, v in r.items() if k not in ("runs", "loo", "bench", "bench_lagged")}
                                    | {"metrics": {bp: x["metrics"] for bp, x in r["runs"].items()},
                                       "loo": {c: x["metrics"] for c, x in r["loo"].items()}}
                                    for r in results]}
    (out / f"lenti-{stamp}.json").write_text(json.dumps(js, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    return path


# --- lancio --------------------------------------------------------------------------------------

def _as_numbers(value):
    """Impostazioni con i numeri scritti come testo resi confrontabili come numeri (Decimal)."""
    if isinstance(value, dict):
        return {k: _as_numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_as_numbers(v) for v in value]
    if isinstance(value, str):
        try:
            return Decimal(value)
        except ArithmeticError:
            return value
    return value


def settings_check(cfg, reg: dict) -> tuple[dict, list[str]]:
    """Impostazioni della corsa e differenze da quelle decise in [impostazioni] del registro prove."""
    from dataclasses import asdict
    effective = json.loads(json.dumps({"quote": cfg.quote, "initial_equity": cfg.initial_equity,
                                       "mandate": asdict(cfg.mandate), "risk": asdict(cfg.risk)}, default=str))
    decided = reg.get("impostazioni") or {}
    # come numeri, non come testi: "0.7" e "0.70" sono lo stesso mandato
    now_n, decided_n = _as_numbers(effective), _as_numbers(decided)
    return effective, sorted(k for k in set(now_n) | set(decided_n) if now_n.get(k) != decided_n.get(k))


def main(argv: list[str] | None = None) -> int:
    from .. import registry

    ap = argparse.ArgumentParser(description="Backtest delle strategie lente (candidati del registro prove)")
    ap.add_argument("config", nargs="?", default="config/config.toml")
    ap.add_argument("--da", default=START.isoformat())
    ap.add_argument("--a", default=HOLDOUT.isoformat(), help=f"fine esclusa, al massimo {HOLDOUT}")
    ap.add_argument("--solo", default=None, help="un solo candidato (C1-v1 o A-v2)")
    ap.add_argument("--non-aprire", action="store_true")
    args = ap.parse_args(argv)
    cfg_path = Path(args.config)
    cfg = load_config(cfg_path if cfg_path.exists() else Path("config/config.example.toml"))
    start, end = date.fromisoformat(args.da), date.fromisoformat(args.a)
    try:
        check_period(start, end)  # prima di pianificare file, registri o lanci
    except HoldoutError as exc:
        print(f"Periodo non ammesso: {exc}.")
        return 2
    period = registry.load().get("periodo_sviluppo", {})
    if period.get("a_escluso") != HOLDOUT.isoformat() or period.get("da") != START.isoformat():
        print("Il periodo di sviluppo del registro prove non coincide con quello del backtest: niente corsa.")
        return 2
    effective, diff = settings_check(cfg, registry.load())
    if diff:
        print(f"Impostazioni diverse da quelle decise nel registro prove ({', '.join(diff)}): niente corsa "
              "ufficiale. Riporta config.toml ai valori di [impostazioni] in registro_prove.toml.")
        return 2
    entries = [x for x in frozen_candidates() if args.solo in (None, x["id"])]
    if not entries:
        print(f"Nessun candidato congelato con id {args.solo!r} (ci sono: "
              f"{', '.join(x['id'] for x in frozen_candidates())}).")
        return 2
    try:
        fingerprints = {registry.baseline_key(x): registry.check(x["id"]) for x in entries}
    except registry.RegistryError as exc:
        print(f"Registro prove: {exc}. Niente corsa.")
        return 2
    today = datetime.now(UTC).date()
    root, out = Path("data/storico"), Path("data/backtest")
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    coins = sorted({c for x in entries for c in x["monete"]} | {"BTC"})
    print(f"Backtest strategie lente {start} -> {end}: {', '.join(x['id'] for x in entries)}")
    groups, listed, gaps = asyncio.run(prepare(coins, cfg.quote, root, start - timedelta(days=WARM_DAYS), end, today))
    log_path = out / "lanci-lenti.json"
    log = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
    log.append({"when": stamp, "ids": [x["id"] for x in entries], "fingerprints": fingerprints,
                "settings": effective, "source": SOURCE_VERSION,
                "start": start.isoformat(), "end": end.isoformat()})
    log_path.write_text(json.dumps(log, indent=2), encoding="utf-8")
    results = [asyncio.run(run_candidate(cfg, x, groups, listed, start, end, out, stamp,
                                         fingerprint=fingerprints[registry.baseline_key(x)])) for x in entries]
    meta = {"start": start.isoformat(), "end": end.isoformat(), "holdout": HOLDOUT.isoformat(),
            "equity": str(cfg.initial_equity), "quote": cfg.quote, "listed": {p: str(d) for p, d in listed.items()},
            "gaps": gaps, "launches": len(log), "fingerprints": fingerprints, "fallback_rules": True,
            "settings": effective, "source": SOURCE_VERSION}
    path = write_report(results, meta, out, stamp)
    print(f"\nReport: {path.resolve()}")
    for r in results:
        print(f"  {r['id']}: {r['verdict']['label']}")
    if not args.non_aprire:
        webbrowser.open(path.resolve().as_uri())
    return 0 if all(not r["problems"] for r in results) else 3


if __name__ == "__main__":
    sys.exit(main())
