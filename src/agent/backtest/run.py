"""Backtest con doppio clic (backtest.bat): scarica i dati, simula, scrive il report.

Stesso codice del live: strategie e parametri dalla configurazione (congelati, niente
ottimizzazione), Engine, Risk Manager, PaperBroker, gemelli casuali e metriche. Il registro
del backtest e un file a parte in data/backtest/, mai mescolato con quello del live.

Unica differenza dichiarata: dal vivo, dopo una pausa per drawdown, serve /riprendi; nel
backtest l'agente riprende da solo il lunedi successivo, e il report conta le pause.

Tre protezioni contro l'autoinganno:
- le monete sono quelle che si sarebbero scelte a luglio 2024 (universe.py), non quelle di oggi;
- gli ultimi mesi, dal 1 settembre 2026, restano chiusi: il lancio normale si ferma prima e li
  apre solo il verdetto finale (verdetto_finale.bat), una volta, dopo il report normale;
- un report incoerente (coherence.py) non da verdetti: dice "non valido" e perche.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sys
import time
import webbrowser
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from ..config import load_config
from ..engine import Engine
from ..events import EventStore
from .data import Archive, days, download, funding_rest, minutes, months, read_funding, read_metrics
from .source import Clock, HistoricalSource

log = logging.getLogger(__name__)

START = date(2024, 7, 1)        # dati ammessi: dopo il periodo di addestramento di Kronos, e 2 anni di mercato
WARM_DAYS = 170                 # storico prima dell'inizio: 1000 candele 4h, come il warm-up dal vivo
SPLIT = date(2025, 7, 1)        # fine del periodo di sviluppo, inizio della verifica
HOLDOUT = date(2026, 9, 1)      # da qui i dati restano chiusi fino al verdetto finale (fissato il 7/12/2026)


def _ms(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp() * 1000)


def _print_progress(label: str):
    import time

    state = {"last": -1, "t0": time.monotonic(), "total": None}

    def show(done: int, total: int) -> None:
        if state["total"] != total:  # nuovo giro di scaricamento
            state.update(last=-1, t0=time.monotonic(), total=total)
        pct = done * 100 // max(total, 1)
        if pct != state["last"] and (pct % 5 == 0 or done == total):
            state["last"] = pct
            elapsed = time.monotonic() - state["t0"]
            left = elapsed / done * (total - done) if done else 0
            eta = f", ancora circa {left / 60:.0f} min" if done < total and elapsed > 20 and left >= 60 else ""
            print(f"\r{label}: {pct}% ({done}/{total} file{eta})   ", end="", flush=True)
            if done == total:
                print()

    return show


async def prepare_data(pairs: list[str], root: Path, start: date, end: date, today: date, client=None,
                       funding_pairs: list[str] | None = None):
    """Scarica (solo la prima volta) e restituisce i gruppi di file e funding e open interest."""
    arch = Archive(root, today)
    warm_start = start - timedelta(days=WARM_DAYS)
    groups = {p: arch.kline_files(p, warm_start, end) for p in pairs}
    fpairs = pairs if funding_pairs is None else funding_pairs  # funding e open interest servono solo a B
    f_months = {p: [arch.funding_month(p, m) for m in months(warm_start, end) if arch.complete_month(m)]
                for p in fpairs}
    metric_days = {p: [arch.metrics_day(p, d) for d in days(start - timedelta(days=3), min(end, today))]
                   for p in fpairs}
    files = [f for g in groups.values() for grp in g for f in grp]
    files += [f for v in f_months.values() for f in v] + [f for v in metric_days.values() for f in v]
    missing = set(await download(files, _print_progress("Scarico i dati storici"), client=client))

    # Mese non ancora in archivio come file mensile: i giornalieri.
    extra = []
    for p in pairs:
        for i, grp in enumerate(groups[p]):
            if len(grp) == 1 and grp[0] in missing and grp[0].optional:
                m = date.fromisoformat(grp[0].url.rsplit("-1m-", 1)[1][:7] + "-01")
                nxt = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
                groups[p][i] = [arch.kline_day(p, d) for d in days(m, min(nxt, end, today))]
                extra += groups[p][i]
    if extra:
        missing |= set(await download(extra, _print_progress("Scarico i giorni del mese piu recente"), client=client))

    funding: dict[str, list[tuple[int, Decimal]]] = {}
    oi: dict[str, list[tuple[int, Decimal]]] = {}
    gaps = {"minute_files": sorted(f.url for f in missing if "/klines/" in f.url and not f.optional),
            "metrics_days": 0}
    for p in fpairs:
        rows: list[tuple[int, Decimal]] = []
        covered_until = _ms(warm_start)
        for f in f_months[p]:
            if f.path.exists():
                rows += read_funding(f.path)
        if rows:
            covered_until = max(t for t, _ in rows) + 1
        try:
            rows += await funding_rest(p, datetime.fromtimestamp(covered_until / 1000, tz=UTC),
                                       datetime.combine(end, datetime.min.time(), tzinfo=UTC), client=client)
        except Exception as exc:  # noqa: BLE001 - il REST puo mancare: si dichiara il buco nel report
            log.warning("funding recente di %s non disponibile: %s", p, type(exc).__name__)
            gaps.setdefault("funding_rest", []).append(p)
        funding[p] = sorted(set(rows))
        oi_rows: list[tuple[int, Decimal]] = []
        for f in metric_days[p]:
            if f.path.exists():
                oi_rows += read_metrics(f.path)
            else:
                gaps["metrics_days"] += 1
        oi[p] = sorted(oi_rows)
    return groups, funding, oi, gaps


def auto_resume(engine, counter: dict):
    """Il lunedi alle 00:00 UTC l'agente riprende da solo dopo una pausa (dal vivo: /riprendi)."""

    def on_hour(t: datetime) -> None:
        if t.weekday() != 0 or t.hour != 0:
            return
        if engine.resume("backtest: ripresa automatica del lunedi"):  # come /riprendi dal vivo
            counter["resumes"] += 1

    return on_hour


@contextmanager
def _locked(path: Path, wait: float = 60.0):
    """Un solo processo alla volta legge e riscrive `path`. Blocco del sistema operativo su un file accanto:
    se il processo viene ucciso il sistema lo libera da solo (un file di blocco rimasto non ferma i lanci
    dopo). Codex PR 24 N1."""
    lock = path.with_name(path.name + ".lock")
    fh = open(lock, "a+b")
    deadline = time.monotonic() + wait
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise RuntimeError(f"{lock} bloccato da un altro lancio: chiudi l'altra finestra e riprova")
                time.sleep(0.2)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def _write_atomic(path: Path, text: str) -> None:
    """Scrive su un file temporaneo e poi lo sostituisce: un processo ucciso a meta non tronca il registro."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def unique_stamp(out: Path, now: datetime, taken: set | None = None) -> str:
    """Nome del lancio: data e ora, piu un numero se nello stesso secondo ne e gia partito un altro (file
    gia scritti o lanci gia registrati in `taken`)."""
    base = now.strftime("%Y%m%d-%H%M%S")
    stamp, n = base, 1
    taken = taken or set()
    while stamp in taken or any(out.glob(f"*{stamp}.*")) or any(out.glob(f"*{stamp}-*")):
        n += 1
        stamp = f"{base}-{n}"
    return stamp


def _launch_log(out: Path, entry: dict) -> tuple[int, int]:
    return open_launch(out, entry)[1:]


def open_launch(out: Path, entry: dict) -> tuple[str, int, int]:
    """Registro dei lanci: quante volte e gia stato lanciato lo stesso backtest, e quante volte
    era gia stato aperto il periodo tenuto da parte (con qualsiasi versione). Lettura, conteggio e
    scrittura sotto blocco: due lanci insieme non si cancellano a vicenda."""
    path = out / "lanci.json"
    with _locked(path):
        runs = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        if "when" not in entry:  # nome scelto sotto blocco: due lanci nello stesso secondo non lo condividono
            stamp = unique_stamp(out, datetime.now(UTC), taken={r.get("when") for r in runs})
            entry = {k: (v.replace("{stamp}", stamp) if isinstance(v, str) else v) for k, v in entry.items()}
            entry["when"] = stamp
        same = [r for r in runs if r["versions"] == entry["versions"] and r["start"] == entry["start"]
                and r.get("holdout", False) == entry.get("holdout", False) and r.get("basket") == entry.get("basket")
                and r.get("config") == entry.get("config")]
        opened = [r for r in runs if r.get("holdout")]
        runs.append({"status": "iniziato", **entry})  # scritto prima di scaricare: conta anche i lanci interrotti
        _write_atomic(path, json.dumps(runs, indent=2, ensure_ascii=False))
    return entry["when"], len(same), len(opened)


def _launch_done(out: Path, when: str, **extra) -> None:
    """Segna come concluso il lancio `when` (quelli rimasti "iniziato" sono stati interrotti)."""
    path = out / "lanci.json"
    with _locked(path):
        runs = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        for r in runs:
            if r.get("when") == when:
                r.update({"status": "concluso", **extra})
        _write_atomic(path, json.dumps(runs, indent=2, ensure_ascii=False))


def config_digest(cfg, versions: dict) -> str:
    """Impronta di cio che decide i risultati: capitale, costi, rischio, allerta, strategie (budget, posizioni,
    monete), versioni delle strategie e versione del metro del report. Cambia uno di questi: e un altro esperimento."""
    from dataclasses import asdict

    from .report import METRIC_CHANGE

    from ..engine import ENGINE_VERSION

    data = {k: v for k, v in asdict(cfg).items() if k != "dashboard"}
    data["versions"], data["metric"] = versions, METRIC_CHANGE
    # sort_keys cancella l'ordine delle strategie, che il motore usa (chi prende per primo il rischio libero):
    # si scrive a parte, come lista. E la versione del motore (Codex 20-H1).
    data["order"], data["engine"] = list(cfg.strategies), ENGINE_VERSION
    raw = json.dumps(data, sort_keys=True, default=str).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def normal_report(out: Path, versions: dict, basket: dict, start: str, digest: str | None = None) -> dict | None:
    """Il report normale di riferimento per il verdetto finale: il PRIMO valido con la stessa impronta della
    configurazione, le stesse versioni, lo stesso paniere e lo stesso inizio, fermo all'inizio del periodo tenuto
    da parte. Il primo, non l'ultimo: un lancio ripetuto non puo sostituire la decisione presa leggendo il primo.
    Si cerca nel registro dei lanci, nell'ordine dei lanci (non dei nomi dei file), e il report deve avere ancora
    l'impronta sha256 registrata alla fine del lancio: un report ritoccato dopo non vale (Codex 20-H1)."""
    log = out / "lanci.json"
    runs = []
    if log.exists():
        with _locked(log):  # su Windows leggere mentre un altro lancio fa os.replace da PermissionError
            runs = json.loads(log.read_text(encoding="utf-8"))
    for run in runs:
        name = run.get("report")
        if run.get("status") != "concluso" or run.get("holdout") or not name:
            continue
        path = out / name
        try:
            text = path.read_text(encoding="utf-8")
            r = json.loads(text)
        except (OSError, ValueError):
            continue
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if sha != run.get("report_sha256"):
            continue
        if (r.get("holdout") is None and r.get("valid") and r.get("start") == start
                and r.get("end") == HOLDOUT.isoformat()
                and (digest is None or r.get("config_digest") == digest)
                and {s["name"]: s["version"] for s in r.get("strategies", [])} == versions
                and (r.get("basket") or {}).get("strategies") == basket):
            r["_file"], r["_sha256"] = path.name, sha
            return r
    return None


async def run_backtest(cfg, pairs, groups, funding, oi, start: date, end: date, out: Path, stamp: str,
                       hide_from: date | None = None, retired: frozenset[str] | None = None):
    from ..main import RETIRED, build_strategies

    warm_ms, start_ms, end_ms = _ms(start - timedelta(days=WARM_DAYS)), _ms(start), _ms(end)
    warm = {p: (lambda p=p: minutes(groups[p], warm_ms, start_ms)) for p in pairs}  # letti una volta, senza tenerli
    clock = Clock(datetime.combine(start, datetime.min.time(), tzinfo=UTC))
    store = EventStore(out / f"backtest-{stamp}.sqlite3", durable=False)
    strategies = build_strategies(cfg, RETIRED if retired is None else retired)
    engine = Engine(cfg, store, pairs, strategies=strategies, clock=clock)
    counter = {"resumes": 0}
    month = {"m": None}
    from .twins import MinutePrices

    prices = MinutePrices()
    resume = auto_resume(engine, counter)

    def on_hour(t: datetime) -> None:
        resume(t)
        if (t.year, t.month) != month["m"]:
            month["m"] = (t.year, t.month)
            if hide_from is not None and t.date() >= hide_from:  # niente numeri del periodo tenuto da parte
                print(f"\rSimulo {t:%Y-%m}  (periodo tenuto da parte)          ", end="", flush=True)
            else:
                print(f"\rSimulo {t:%Y-%m}  patrimonio {engine.portfolio.equity():,.0f} {cfg.quote}   ",
                      end="", flush=True)

    source = HistoricalSource(
        streams={p: (lambda p=p: minutes(groups[p], start_ms, end_ms)) for p in pairs},
        warm=warm, funding=funding, open_interest=oi, clock=clock,
        is_active=lambda: bool(engine.broker.open_orders()) or any(getattr(s, "setups", None) for s in strategies),
        on_hour=on_hour,
        prices=prices,
        # `bid`: il bid al minimo del minuto; lo stop e a rischio se il broker lo farebbe scattare li
        stop_at_risk=lambda pair, bid: any(o.purpose == "stop" and o.symbol == pair and o.price >= bid
                                           for o in engine.broker.open_orders()),
    )
    await engine.run(source)
    print()
    return engine, store, source, counter


def saved_basket(path: Path, wanted: dict[str, int]) -> dict | None:
    """Paniere gia calcolato, se c'e e ha le stesse strategie con lo stesso numero di monete."""
    if not path.exists():
        return None
    try:
        b = json.loads(path.read_text(encoding="utf-8"))
        ok = set(b["strategies"]) == set(wanted) and all(len(b["strategies"][k]) == n for k, n in wanted.items())
    except (ValueError, KeyError, TypeError):
        return None
    return b if ok else None


def open_pnl(pf) -> Decimal:
    """Risultato delle posizioni ancora aperte: valore meno costo residuo, piu quanto gia realizzato con
    vendite parziali (in cassa, ma non ancora in un trade chiuso)."""
    return sum((pf.position_value(x) - x.cost + x.realized for x in pf.positions.values()), Decimal(0))


def with_holdout_check(coherence: dict, store, groups, funding, oi, pairs, funding_pairs, cut: date, end: date,
                       cfg, pf) -> dict:
    """Il periodo tenuto da parte si controlla da solo: una buona copertura prima non nasconde buchi dopo.
    Se non passa, tutto il report e non valido (nessuna conferma)."""
    from .coherence import check

    h_ms, e_ms = _ms(cut), _ms(end)
    hstats = {p: {"minutes": sum(1 for _ in minutes(groups[p], h_ms, e_ms)), "max_jump": 0.0} for p in pairs}
    held = check(
        store, start=cut, end=end, pairs=pairs, stats=hstats,
        funding_counts={p: sum(1 for t, _ in funding.get(p, []) if h_ms <= t < e_ms) for p in funding_pairs},
        oi_counts={p: sum(1 for t, _ in oi.get(p, []) if h_ms <= t < e_ms) for p in funding_pairs},
        initial_equity=cfg.initial_equity, final_equity=pf.equity(), open_pnl=open_pnl(pf),
    )
    out = {**coherence, "holdout": held}
    if not held["valid"]:
        out["valid"] = False
        out["problems"] = list(coherence["problems"]) + [f"periodo tenuto da parte: {x}" for x in held["problems"]]
    return out


def backtest_end(today: date, requested: date | None, final: bool) -> date:
    """Fine del backtest: senza verdetto finale mai oltre l'inizio del periodo tenuto da parte."""
    end = requested or today
    return end if final else min(end, HOLDOUT)


def legacy_refusal(cfg) -> str | None:
    """Questo backtest giudica le strategie a trade contro i gemelli. Le strategie a pesi (i candidati del
    registro prove) hanno criteri propri, benchmark passivo, 25 bp e prova senza una moneta: si provano
    con backtest_lenti.bat. Qui niente verdetto per loro, ne periodo tenuto da parte."""
    from ..config import ConfigError
    from ..engine import is_weight_strategy
    from ..main import build_strategies

    from ..main import RETIRED

    try:
        built = build_strategies(cfg)
    except ConfigError as exc:
        return f"Configurazione non valida: {exc}"
    weight = [s.name for s in built if is_weight_strategy(s)]
    if not [s for s in built if s.name not in RETIRED]:
        return ("Nessuna strategia attiva da provare: quelle in config.toml sono spente (solo uscite). "
                "Un report senza strategie ne dati non direbbe nulla.")
    if weight:
        return (f"{', '.join(weight)}: strategie a pesi, si provano con backtest_lenti.bat (criteri del registro "
                "prove). Toglile da config.toml per questo backtest.")
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Backtest delle strategie con il motore del live")
    ap.add_argument("config", nargs="?", default="config/config.toml")
    ap.add_argument("--da", default=START.isoformat(), help="inizio (AAAA-MM-GG)")
    ap.add_argument("--a", default=None, help=f"fine esclusa (AAAA-MM-GG), al massimo {HOLDOUT} senza verdetto finale")
    ap.add_argument("--verdetto-finale", action="store_true",
                    help="apre anche il periodo tenuto da parte: si fa una volta sola, dopo il report normale")
    ap.add_argument("--non-aprire", action="store_true", help="non aprire il report nel browser")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        cfg_path = Path("config/config.example.toml")
    cfg = load_config(cfg_path)
    refused = legacy_refusal(cfg)
    if refused:
        print(refused)
        return 1
    today = datetime.now(UTC).date()
    start = date.fromisoformat(args.da)
    final = args.verdetto_finale
    end = backtest_end(today, date.fromisoformat(args.a) if args.a else None, final)
    root, out = Path("data/storico"), Path("data/backtest")
    out.mkdir(parents=True, exist_ok=True)
    if final and not start < HOLDOUT < end:
        print(f"\nIl verdetto finale deve partire prima del {HOLDOUT} e finire dopo: altrimenti non apre nulla "
              "e consumerebbe un'apertura per niente.")
        return 1

    from .universe import apply, point_in_time

    wanted = {name: len(sc.symbols) for name, sc in cfg.strategies.items()}
    saved = out / "paniere-2024-07.json"
    basket = saved_basket(saved, wanted)  # la regola da sempre lo stesso risultato: si calcola una volta
    if basket is None:
        try:
            basket = asyncio.run(point_in_time(root, wanted, progress=_print_progress("Paniere di luglio 2024")))
        except Exception as exc:  # noqa: BLE001 - senza paniere storico il backtest sarebbe ottimista
            print(f"\nNon riesco a ricostruire il paniere di luglio 2024 ({type(exc).__name__}). "
                  "Controlla la connessione e rilancia.")
            return 1
        saved.write_text(json.dumps(basket, indent=2, ensure_ascii=False), encoding="utf-8")
    print("Monete come a luglio 2024: " + "; ".join(
        f"{k} {', '.join(x.split('/')[0] for x in v)}" for k, v in basket["strategies"].items()))
    today_symbols = {name: list(sc.symbols) for name, sc in cfg.strategies.items()}
    cfg = apply(cfg, basket["strategies"])

    from ..main import build_strategies

    versions = {s.name: s.version for s in build_strategies(cfg)}
    # Dati e controlli solo per le strategie che girano: una spenta non rende invalido il report.
    pairs = sorted({p for n, s in cfg.strategies.items() if n in versions for p in s.symbols})
    digest = config_digest(cfg, versions)
    base = None
    if final:
        base = normal_report(out, versions, basket["strategies"], start.isoformat(), digest)
        if base is None:
            print("\nPer il verdetto finale serve prima un report normale valido con le stesse versioni e lo "
                  f"stesso paniere, fermo al {HOLDOUT}: lancia backtest.bat, leggilo, poi torna qui.")
            return 1
    # L'apertura si registra prima di scaricare e simulare: un tentativo interrotto conta lo stesso.
    stamp, repeats, opened = open_launch(out, {"versions": versions, "start": start.isoformat(),
                                        "end": end.isoformat(), "holdout": final, "basket": basket["strategies"],
                                        "file": "backtest-{stamp}.sqlite3", "config": digest,
                                        **({"base": base["_file"], "base_sha256": base["_sha256"]} if base else {})})
    if base:
        print(f"Report normale di riferimento: {base['_file']} (impronta {base['_sha256'][:12]})")
    label = "VERDETTO FINALE, con il periodo tenuto da parte" if final else f"periodo tenuto da parte dal {HOLDOUT} escluso"
    print(f"Backtest {start} -> {end} ({label}) su {', '.join(pairs)} (capitale virtuale, dati pubblici Binance)")
    squeeze = cfg.strategies.get("funding_squeeze") if "funding_squeeze" in versions else None
    funding_pairs = sorted(squeeze.symbols) if squeeze else []
    groups, funding, oi, gaps = asyncio.run(prepare_data(pairs, root, start, end, today,
                                                         funding_pairs=funding_pairs))
    engine, store, source, counter = asyncio.run(
        run_backtest(cfg, pairs, groups, funding, oi, start, end, out, stamp, hide_from=HOLDOUT if final else None))

    from .coherence import check
    from .report import build_report, write_report

    s_ms, e_ms = _ms(start), _ms(end)
    pf = engine.portfolio
    coherence = check(
        store, start=start, end=end, pairs=pairs, stats=source.stats,
        funding_counts={p: sum(1 for t, _ in funding.get(p, []) if s_ms <= t < e_ms) for p in funding_pairs},
        oi_counts={p: sum(1 for t, _ in oi.get(p, []) if s_ms <= t < e_ms) for p in funding_pairs},
        initial_equity=cfg.initial_equity, final_equity=pf.equity(),
        open_pnl=open_pnl(pf),
    )
    if final:
        coherence = with_holdout_check(coherence, store, groups, funding, oi, pairs, funding_pairs, HOLDOUT, end,
                                       cfg, pf)
    from .twins import full_period_twins

    closed = [ev.payload for ev in store.iter("position_closed")]
    detail = full_period_twins(closed, source.prices, start, end, HOLDOUT, cfg.costs.maker_fee, cfg.costs.taker_fee)
    for d in detail.values():  # nel registro del lancio, con la versione del metro: si ricontrollano a mano
        store.append("twin_minute", d)
    twins = {k: d["return_pct"] for k, d in detail.items()}
    from .twins import calibrate

    print("Taratura del p-value su strategie finte senza vantaggio...")
    main_end = min(end, HOLDOUT)
    calibration = {}
    for s in engine.strategies:
        mine = [t for t in closed if t["strategy"] == s.name and t["closed_at"] < main_end.isoformat()]
        c = calibrate(source.prices, mine, start, main_end, cfg.costs.maker_fee, cfg.costs.taker_fee)
        if c is not None:
            calibration[s.name] = c
    report = build_report(store, cfg, engine.strategies, start=start, end=end, split=SPLIT,
                          holdout=HOLDOUT if final else None, twins=twins, base=base,
                          calibration=calibration, meta={
        "stamp": stamp, "pairs": pairs, "gaps": gaps, "resumes": counter["resumes"], "repeats": repeats,
        "holdout_opened_before": opened if final else 0, "holdout_start": HOLDOUT.isoformat(),
        "minutes": source.minutes, "active_minutes": source.active_minutes,
        "engine_final_equity": float(pf.equity()),
        "spread": {p: str(v) for p, v in source.spread.items()},
        "basket": basket, "today_symbols": today_symbols, "coherence": coherence, "config_digest": digest,
    })
    html_path = write_report(report, out, stamp, store)
    name = f"report-{stamp}.json"
    _launch_done(out, stamp, valid=coherence["valid"], report=name,
                 report_sha256=hashlib.sha256((out / name).read_text(encoding="utf-8").encode("utf-8")).hexdigest())
    print(f"Report: {html_path.resolve()}")
    if not coherence["valid"]:
        print("\nREPORT NON VALIDO: i numeri non vanno letti. Mandami questa schermata.")
        for p in coherence["problems"]:
            print(f"  - {p}")
    for s in report["strategies"]:
        print(f"  {s['name']} ({s['version']}): {s['verdict']['label']}")
    if not args.non_aprire:
        webbrowser.open(html_path.resolve().as_uri())
    return 0 if coherence["valid"] else 2


if __name__ == "__main__":
    sys.exit(main())
