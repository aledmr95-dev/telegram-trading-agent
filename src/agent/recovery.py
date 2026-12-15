"""Ripresa dopo un riavvio: lo stato si ricostruisce dal registro eventi.

Il registro e la fonte di verita. Si rileggono in ordine i fill (cassa, posizioni, profitti
realizzati per strategia), gli ordini di stop e di target (prezzo di stop corrente, piano della
posizione), le pause e i valori di equity registrati (massimi, inizio giorno e settimana).
Gli ingressi limit in attesa al momento dello spegnimento non si riaprono: la strategia li
riproporra se il segnale e ancora valido. Stop e target delle posizioni aperte si rimettono,
e il motore, all'avvio, ripercorre i minuti persi a PC spento (vedi catchup.py).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from decimal import Decimal

from .broker.base import Fill
from .portfolio import ZERO

log = logging.getLogger(__name__)
FALLBACK_STOP = Decimal("0.92")  # solo per registri vecchi senza stop: 8% sotto l'ingresso


class RecoveryError(RuntimeError):
    pass


def _d(x) -> Decimal | None:
    return None if x is None else Decimal(str(x))


# Eventi che dimostrano prezzi visti (dal vivo o ricostruiti). Un avvio senza rete scrive
# altri eventi (avvio, errori), ma non questi: cosi un tentativo fallito non sposta l'inizio
# del periodo da ricostruire.
def _seen_until(type_: str, p: dict, ts: datetime) -> datetime | None:
    if type_ in ("candle", "equity"):
        return ts
    if type_ == "fill":
        return datetime.fromisoformat(p["at"]) if p.get("at") else ts
    if type_ == "position_closed" and p.get("closed_at"):
        return datetime.fromisoformat(p["closed_at"])
    if type_ == "catch_up" and not p.get("skipped") and (p.get("covered_until") or p.get("until")):
        # fin dove il ripasso ha davvero coperto: gli ultimi minuti non pubblicati restano da fare
        return datetime.fromisoformat(p.get("covered_until") or p["until"])
    return None


def _unfinished_sells(decisions: dict[str, dict], today: date) -> dict:
    """Vendite dell'ultima decisione (di oggi, o di ieri se la nuova non c'e ancora: una vendita a cavallo
    della mezzanotte non si perde), con le unita da tenere: il motore le porta a termine se non sono
    concluse (si guarda la posizione, non si rifa la decisione). La decisione nuova le sostituisce.
    Gli acquisti non si riprendono, come gli altri ingressi in attesa. Una vendita di un registro vecchio,
    senza le unita da tenere, non si riprende: altrimenti varrebbe "tieni zero" e venderebbe tutto."""
    from .weights import Step

    out = {}
    days = {today.isoformat(), (today - timedelta(days=1)).isoformat()}
    for name, p in decisions.items():
        if p.get("day") not in days:
            continue
        for sym, rec in (p.get("symbols") or {}).items():
            if rec.get("side") != "sell":
                continue
            if "keep" not in rec:
                log.warning("vendita %s %s del %s senza unita da tenere (registro vecchio): non ripresa",
                            name, sym, p.get("day"))
                continue
            out[(name, sym)] = Step(name, sym, rec.get("action", ""), _d(rec.get("current")) or ZERO,
                                    _d(rec.get("wanted")) or ZERO, _d(rec.get("target")) or ZERO, side="sell",
                                    quantity=_d(rec.get("quantity")) or ZERO, price=_d(rec.get("price")),
                                    why=rec.get("why", ""), keep=_d(rec.get("keep")) or ZERO)
    return out


def restore(engine) -> dict:
    """Ricostruisce portafoglio, piani e pause del motore. Restituisce un riassunto."""
    from .engine import _PositionPlan

    pf = engine.portfolio
    entries: dict[str, dict] = {}       # client_id -> ordine d'ingresso registrato
    plans: dict[tuple[str, str], _PositionPlan] = {}
    paused = False
    strategy_paused: set[str] = set()
    trades = 0
    equity_points: list[tuple[datetime, dict]] = []
    loss_limits: list[dict] = []
    stop_open: set[tuple[str, str]] = set()  # posizioni che l'ultimo stop d'emergenza doveva chiudere
    peak_points: list[dict] = []  # valori da cui si misurano i massimi: si azzerano a ogni ripresa
    peaks_reset = False
    fills = 0
    covered: datetime | None = None  # fin dove i prezzi sono stati visti dal vivo o ricostruiti
    failed: dict[datetime, datetime] = {}
    gaps: dict[datetime, tuple[str, int, bool]] = {}  # periodi a PC spento non ancora ricostruiti: inizio -> fine
    capital: dict | None = None
    started_before = False           # c'e gia stato un avvio (evento restored)
    last_end: dict | None = None     # come si e chiusa l'ultima sessione (shutdown), se registrato
    last_ts: datetime | None = None  # ultimo evento scritto: l'ultimo segno di vita
    decided: dict[str, date] = {}    # ultima decisione giornaliera delle strategie a pesi
    decisions: dict[str, dict] = {}  # ultima decisione registrata per strategia (vendite da riprendere)

    for ev in engine.store.iter():
        p = ev.payload
        ts = datetime.fromisoformat(ev.ts)
        last_ts = ts
        if ev.type == "restored":
            started_before, last_end = True, None
        elif ev.type == "shutdown":
            last_end = p
        seen = _seen_until(ev.type, p, ts)
        if seen is not None and (covered is None or seen > covered):
            covered = seen
        if ev.type == "capital" and capital is None:
            capital = p
        if ev.type == "catch_up_failed" and p.get("since") and p.get("until"):
            since_t = datetime.fromisoformat(p["since"])
            failed[since_t] = datetime.fromisoformat(p["until"])
            g = p.get("gap")
            if g:  # tentativi con lo stesso buco, per non ripartire da zero dopo un riavvio
                gaps[since_t] = (g["key"], int(g["repeats"]), bool(g["small"]))
            else:
                gaps.pop(since_t, None)
        elif ev.type == "catch_up" and not p.get("skipped") and p.get("since"):
            since_t = datetime.fromisoformat(p["since"])
            failed.pop(since_t, None)  # ricostruito: periodo chiuso
            gaps.pop(since_t, None)
            if p.get("covered_until") and p.get("until") and p["covered_until"] < p["until"]:
                # coda non ancora pubblicata: resta da ripassare, dallo stesso record
                failed[datetime.fromisoformat(p["covered_until"])] = datetime.fromisoformat(p["until"])
        if ev.type == "order_submitted":
            key = (p.get("strategy"), p.get("symbol"))
            if p.get("purpose") == "entry":
                entries[p["client_id"]] = p
            elif p.get("purpose") == "stop" and key in pf.positions and p.get("price") is not None:
                pf.positions[key].stop_price = Decimal(str(p["price"]))
            elif p.get("purpose") == "target" and key in plans and p.get("price") is not None:
                plans[key].target_price = Decimal(str(p["price"]))
        elif ev.type == "fill":
            fills += 1
            key = (p["strategy"], p["symbol"])
            f = Fill(client_id=p["client_id"], strategy=p["strategy"], symbol=p["symbol"], side=p["side"],
                     quantity=Decimal(str(p["quantity"])), price=Decimal(str(p["price"])),
                     fee=Decimal(str(p["fee"])), liquidity=p.get("liquidity", ""),
                     ts=datetime.fromisoformat(p["at"]) if p.get("at") else ts,
                     purpose=p.get("purpose", ""))
            try:
                if f.side == "buy":
                    order = entries.get(f.client_id, {})
                    is_new = key not in pf.positions
                    stop = _d(order.get("stop")) or f.price * FALLBACK_STOP
                    pf.apply(f, stop_price=stop)
                    applied = _d(p.get("emergency_stop"))
                    if applied is not None or f.strategy in engine.weight_names:
                        # come dal vivo: stop d'emergenza sotto il costo medio, ricalcolato a ogni acquisto,
                        # con la percentuale registrata nel fill (registri vecchi: quella del mandato)
                        pos = pf.positions[key]
                        pos.stop_price = pos.cost / pos.quantity * (1 - (applied or engine.mandate.emergency_stop))
                    if is_new:
                        stop_open.discard(key)  # aperta dopo lo stop (registri vecchi): non e da chiudere
                        plans[key] = _PositionPlan(
                            _d(order.get("target")), _d(order.get("target_fraction")) or Decimal(1),
                            bool(order.get("breakeven")))
                else:
                    closed = pf.apply(f, exit_reason=f.purpose)
                    if closed is not None:
                        plans.pop(key, None)
                    elif f.purpose == "target" and key in plans:
                        plans[key].target_filled += f.quantity  # raggiunto solo a quantita esaurita (sotto)
            except ValueError as exc:
                raise RecoveryError(f"registro incoerente all'evento {ev.seq}: {exc}") from exc
        elif ev.type == "position_closed":
            stop_open.discard((p.get("strategy"), p.get("symbol")))
            trades += 1
        elif ev.type == "pause":
            if p.get("strategy"):
                strategy_paused.add(p["strategy"])
            else:
                paused = True
        elif ev.type == "resume":
            paused = False
            stop_open.clear()
            strategy_paused.clear()
            if "peak_equity" in p:  # i massimi ripartono dalla ripresa
                peak_points = [{"equity": p["peak_equity"], "strategies": p.get("strategy_peaks", {})}]
                peaks_reset = True
        elif ev.type == "stop":
            # Dopo lo stop d'emergenza si riparte in pausa (serve /riprendi); se le posizioni non erano
            # ancora tutte chiuse, il motore porta a termine lo stop al primo prezzo.
            paused = True
            stop_open = {tuple(k.split("|", 1)) for k in p.get("positions", [])}
            stop_open &= set(pf.positions)
        elif ev.type == "equity":
            equity_points.append((ts, p))
            peak_points.append(p)
        elif ev.type == "loss_limit":
            wk = ts.isocalendar()
            loss_limits.append({"day": ts.date().isoformat(), "week": f"{wk[0]}-W{wk[1]:02d}", **p})
        elif ev.type == "peak":
            peak_points.append(p)
        elif ev.type == "decision" and p.get("strategy") and p.get("day"):
            decided[p["strategy"]] = date.fromisoformat(p["day"])
            decisions[p["strategy"]] = p

    if capital is not None and Decimal(str(capital["initial_equity"])) != engine.cfg.initial_equity:
        raise RecoveryError(
            f"il capitale iniziale in configurazione ({engine.cfg.initial_equity}) e diverso da quello del "
            f"registro ({capital['initial_equity']}): rimetti il valore di prima in config.toml, oppure "
            "sposta data\\events.sqlite3 per ripartire da zero")

    # Massimi e riferimenti di giorno e settimana dai valori registrati.
    now = engine.clock()
    eq = pf.equity()
    if peaks_reset:  # dopo una ripresa contano solo i valori da li in poi
        pf.peak_equity = ZERO
        for name in pf.strategy_peaks:
            pf.strategy_peaks[name] = ZERO
    for p in peak_points:
        pf.peak_equity = max(pf.peak_equity, Decimal(str(p.get("peak_equity", p.get("equity", 0)))))
        for src in (p.get("strategies", {}), p.get("strategy_peaks", {})):
            for name, v in src.items():
                if name in pf.strategy_peaks:
                    pf.strategy_peaks[name] = max(pf.strategy_peaks[name], Decimal(str(v)))
    today = [p for ts, p in equity_points if ts.date() == now.date()]
    week = [p for ts, p in equity_points if ts.isocalendar()[:2] == now.isocalendar()[:2]]
    pf.roll(now)  # fissa giorno e settimana correnti
    pf.day_start_equity = Decimal(str(today[0]["equity"])) if today else eq
    pf.week_start_equity = Decimal(str(week[0]["equity"])) if week else eq
    pf.peak_equity = max(pf.peak_equity, eq)
    # Limiti di perdita gia toccati oggi o in questa settimana: restano accesi.
    # Il giorno e la settimana sono quelli scritti nell'evento (quelli in cui il limite e scattato).
    iso = now.isocalendar()
    this_week = f"{iso[0]}-W{iso[1]:02d}"
    total_limits = [x for x in loss_limits if not x.get("strategy")]
    pf.day_locked = pf.day_locked or any(x.get("period") == "day" and x.get("day") == now.date().isoformat()
                                         for x in total_limits)
    pf.week_locked = pf.week_locked or any(x.get("period") == "week" and x.get("week") == this_week
                                           for x in total_limits)
    # Conti separati: riferimenti di giorno e settimana e limiti toccati, strategia per strategia.
    for name in engine.cfg.strategies:
        own = pf.strategy_equity(name)
        first_today = next((p["strategies"][name] for p in today if name in p.get("strategies", {})), None)
        first_week = next((p["strategies"][name] for p in week if name in p.get("strategies", {})), None)
        pf.strategy_day_start[name] = Decimal(str(first_today)) if first_today is not None else own
        pf.strategy_week_start[name] = Decimal(str(first_week)) if first_week is not None else own
    for x in loss_limits:
        name = x.get("strategy")
        if not name or name not in engine.cfg.strategies:
            continue
        if x.get("period") == "day" and x.get("day") == now.date().isoformat():
            pf.strategy_day_locked.add(name)
        if x.get("period") == "week" and x.get("week") == this_week:
            pf.strategy_week_locked.add(name)

    pf.strategy_paused = {s for s in strategy_paused if s in engine.cfg.strategies}
    engine.state.paused = paused
    engine.plans = {k: v for k, v in plans.items() if k in pf.positions}
    for strategy, symbol in list(engine.plans):
        # Target completo: stesso percorso del vivo, compreso il pareggio se il PC si e spento fra
        # l'ultimo fill del target e lo spostamento dello stop.
        engine.complete_target(strategy, symbol)
    engine.pending_stop = {k for k in stop_open if k in pf.positions}
    engine.decided = decided  # dopo un riavvio non si decide due volte lo stesso giorno
    engine.session, engine.session_sent, engine.buy_until = _unfinished_sells(decisions, now.date()), set(), None
    engine.skip_trade_ids(trades)
    # Periodi da ripercorrere per le posizioni aperte: quelli rimasti senza ricostruzione (solo fino
    # alla fine di ciascuno: dopo i prezzi sono stati visti dal vivo), poi l'ultimo buco fino ad adesso.
    # Intervalli disgiunti: una finestra che parte da `covered` in poi e gia dentro l'ultimo buco (che va
    # fino ad adesso), e l'ultimo buco parte dopo la fine delle finestre: nessun tratto si ripassa due volte.
    windows = sorted((s, u) for s, u in failed.items() if covered is None or s < covered)
    engine.resume_windows = windows
    engine._catch_up_gaps = {k: v for k, v in gaps.items() if k in failed}
    engine.resume_from = max([covered] + [u for _, u in windows]) if covered is not None else covered
    for strategy, symbol in list(pf.positions):
        engine._place_stop(strategy, symbol)
        engine._place_target(strategy, symbol)

    summary = {
        "fills": fills, "trades": trades, "equity": eq, "cash": pf.cash,
        "positions": [f"{s} {sym}" for s, sym in pf.positions], "paused": paused,
        "strategies_paused": sorted(pf.strategy_paused),
        "first_start": not started_before,
        "last_seen": last_ts.isoformat() if last_ts is not None else None,
        "last_stop": (last_end or {"kind": "unknown"}) if started_before else None,
    }
    engine.record("restored", summary)
    return summary
