"""Backtest con doppio clic (backtest.bat): scarica i dati, simula, scrive il report.

Stesso codice del live: strategie e parametri dalla configurazione (congelati, niente
ottimizzazione), Engine, Risk Manager, PaperBroker, gemelli casuali e metriche. Il registro
del backtest e un file a parte in data/backtest/, mai mescolato con quello del live.

Unica differenza dichiarata: dal vivo, dopo una pausa per drawdown, serve /riprendi; nel
backtest l'agente riprende da solo il lunedi successivo, e il report conta le pause.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import webbrowser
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
WARM_DAYS = 91                  # storico per scaldare indicatori e gemelli prima dell'inizio
SPLIT = date(2025, 7, 1)        # fine del periodo di sviluppo, inizio della verifica


def _ms(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp() * 1000)


def _print_progress(label: str):
    state = {"last": -1}

    def show(done: int, total: int) -> None:
        pct = done * 100 // max(total, 1)
        if pct != state["last"] and (pct % 5 == 0 or done == total):
            state["last"] = pct
            print(f"\r{label}: {pct}% ({done}/{total} file)", end="", flush=True)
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
        if engine.state.paused or engine.portfolio.strategy_paused:
            counter["resumes"] += 1
            engine.state.paused = False
            engine.portfolio.strategy_paused.clear()
            engine.record("resume", {"by": "backtest: ripresa automatica del lunedi"})

    return on_hour


def _launch_log(out: Path, entry: dict) -> int:
    """Registro dei lanci: quante volte e gia stato lanciato lo stesso backtest."""
    path = out / "lanci.json"
    runs = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    same = [r for r in runs if r["versions"] == entry["versions"] and r["start"] == entry["start"]]
    runs.append(entry)
    path.write_text(json.dumps(runs, indent=2, ensure_ascii=False), encoding="utf-8")
    return len(same)


async def run_backtest(cfg, pairs, groups, funding, oi, start: date, end: date, out: Path, stamp: str):
    from ..main import build_strategies

    warm_ms, start_ms, end_ms = _ms(start - timedelta(days=WARM_DAYS)), _ms(start), _ms(end)
    warm = {p: (lambda p=p: minutes(groups[p], warm_ms, start_ms)) for p in pairs}  # letti una volta, senza tenerli
    clock = Clock(datetime.combine(start, datetime.min.time(), tzinfo=UTC))
    store = EventStore(out / f"backtest-{stamp}.sqlite3", durable=False)
    strategies = build_strategies(cfg)
    engine = Engine(cfg, store, pairs, strategies=strategies, clock=clock)
    counter = {"resumes": 0}
    month = {"m": None}
    resume = auto_resume(engine, counter)

    def on_hour(t: datetime) -> None:
        resume(t)
        if (t.year, t.month) != month["m"]:
            month["m"] = (t.year, t.month)
            print(f"\rSimulo {t:%Y-%m}  patrimonio {engine.portfolio.equity():,.0f} {cfg.quote}   ",
                  end="", flush=True)

    source = HistoricalSource(
        streams={p: (lambda p=p: minutes(groups[p], start_ms, end_ms)) for p in pairs},
        warm=warm, funding=funding, open_interest=oi, clock=clock,
        is_active=lambda: bool(engine.broker.open_orders()) or any(getattr(s, "setups", None) for s in strategies),
        on_hour=on_hour,
    )
    await engine.run(source)
    print()
    return engine, store, source, counter


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Backtest delle strategie con il motore del live")
    ap.add_argument("config", nargs="?", default="config/config.toml")
    ap.add_argument("--da", default=START.isoformat(), help="inizio (AAAA-MM-GG)")
    ap.add_argument("--a", default=None, help="fine esclusa (AAAA-MM-GG), predefinita: oggi")
    ap.add_argument("--non-aprire", action="store_true", help="non aprire il report nel browser")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        cfg_path = Path("config/config.example.toml")
    cfg = load_config(cfg_path)
    today = datetime.now(UTC).date()
    start = date.fromisoformat(args.da)
    end = date.fromisoformat(args.a) if args.a else today
    pairs = sorted({p for s in cfg.strategies.values() for p in s.symbols})
    root, out = Path("data/storico"), Path("data/backtest")
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")

    print(f"Backtest {start} -> {end} su {', '.join(pairs)} (capitale virtuale, dati pubblici Binance)")
    squeeze = cfg.strategies.get("funding_squeeze")
    funding_pairs = sorted(squeeze.symbols) if squeeze else []
    groups, funding, oi, gaps = asyncio.run(prepare_data(pairs, root, start, end, today,
                                                         funding_pairs=funding_pairs))
    engine, store, source, counter = asyncio.run(
        run_backtest(cfg, pairs, groups, funding, oi, start, end, out, stamp))

    from .report import build_report, write_report

    versions = {s.name: s.version for s in engine.strategies}
    repeats = _launch_log(out, {"when": stamp, "versions": versions, "start": start.isoformat(),
                                "end": end.isoformat(), "file": f"backtest-{stamp}.sqlite3"})
    report = build_report(store, cfg, engine.strategies, start=start, end=end, split=SPLIT, meta={
        "stamp": stamp, "pairs": pairs, "gaps": gaps, "resumes": counter["resumes"], "repeats": repeats,
        "minutes": source.minutes, "active_minutes": source.active_minutes,
        "spread": {p: str(v) for p, v in source.spread.items()},
    })
    html_path = write_report(report, out, stamp, store)
    print(f"Report: {html_path.resolve()}")
    for s in report["strategies"]:
        print(f"  {s['name']} ({s['version']}): {s['verdict']['label']}")
    if not args.non_aprire:
        webbrowser.open(html_path.resolve().as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
