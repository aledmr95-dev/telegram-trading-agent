"""Fotografia dello stato dell'agente per la dashboard, in JSON semplice.

Legge il motore (stato vivo) e il registro eventi (storia). Il registro si legge in modo
incrementale: a ogni richiesta si aggiungono solo gli eventi nuovi.
"""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime
from decimal import Decimal

from ..metrics import strategy_metrics
from ..risk import RiskManager

MAX_CURVE_POINTS = 720   # 30 giorni di punti orari
MAX_TRADES = 200
MAX_LOG = 60

# Eventi del registro mostrati nel diario, con la frase da mostrare.
_LOG_TYPES = {"restored", "signal", "risk_decision", "fill", "position_closed", "exit_signal", "pause", "resume",
              "stop", "market_status", "entry_not_filled", "engine_started", "error"}


def _f(x) -> float | None:
    if x is None:
        return None
    return float(Decimal(str(x)))


def _ratio(a: Decimal, b: Decimal) -> float | None:
    return float(a / b - 1) if b else None


def _describe(type_: str, p: dict) -> str | None:
    s = p.get("strategy", "")
    sym = p.get("symbol", "")
    if type_ == "signal":
        return f"Segnale {s} su {sym}: {p.get('reason', '')}"
    if type_ == "risk_decision":
        if p.get("approved"):
            return f"Rischio: approvato {s} su {sym}, quantita {p.get('quantity')}"
        return f"Rischio: respinto {s} su {sym} ({'; '.join(p.get('reasons', []))})"
    if type_ == "fill":
        verb = "Comprato" if p.get("side") == "buy" else "Venduto"
        return f"{verb} {p.get('quantity')} {sym} a {p.get('price')} ({p.get('purpose')}, {s})"
    if type_ == "position_closed":
        return f"Chiusa {sym} {s}: {_f(p.get('pnl')):+.2f} netto ({p.get('exit_reason')})"
    if type_ == "exit_signal":
        return f"Uscita richiesta {s} su {sym}: {p.get('reason')}"
    if type_ == "entry_not_filled":
        return f"Ingresso {s} su {sym} scaduto senza esecuzione"
    if type_ in ("pause", "resume", "stop"):
        what = {"pause": "Pausa", "resume": "Ripresa", "stop": "Stop d'emergenza"}[type_]
        return f"{what} ({p.get('strategy') or p.get('by', '')})"
    if type_ == "market_status":
        target = "connessione" if sym == "*" else sym
        return f"Dati {target}: {'ok' if p.get('healthy') else 'problema'} ({p.get('detail')})"
    if type_ == "engine_started":
        return "Agente avviato"
    if type_ == "restored":
        if not p.get("fills"):
            return None
        return (f"Stato ripreso dal registro: patrimonio {_f(p.get('equity')):.2f}, "
                f"{len(p.get('positions', []))} posizioni aperte")
    if type_ == "error":
        return f"Errore in {p.get('where')} {sym}".strip()
    return None


class SnapshotBuilder:
    def __init__(self, engine):
        self.engine = engine
        self._seq = 0
        self.trades: deque[dict] = deque(maxlen=5000)
        self.twins: dict[str, float] = {}
        self.curve: deque[dict] = deque(maxlen=MAX_CURVE_POINTS)
        self.log: deque[dict] = deque(maxlen=MAX_LOG)
        self._metrics_cache: dict[str, tuple[int, int, dict]] = {}

    def _catch_up(self) -> None:
        for ev in self.engine.store.iter(after_seq=self._seq):
            self._seq = ev.seq
            p = ev.payload
            if ev.type == "position_closed":
                self.trades.append(p)
            elif ev.type == "twin_closed":
                self.twins[p["trade_id"]] = float(p["return_pct"])
            elif ev.type == "equity":
                self.curve.append({"ts": ev.ts, "equity": _f(p["equity"]),
                                   "strategies": {k: _f(v) for k, v in p.get("strategies", {}).items()}})
            elif ev.type == "engine_started":
                self.curve.append({"ts": ev.ts, "restart": True})
            if ev.type in _LOG_TYPES:
                if ev.type == "market_status" and ev.payload.get("symbol") != "*" and ev.payload.get("healthy"):
                    continue  # i "tutto ok" per coppia sono rumore
                text = _describe(ev.type, p)
                if text:
                    self.log.append({"ts": ev.ts, "type": ev.type, "text": text})

    def _metrics(self, name: str) -> dict:
        trades = [t for t in self.trades if t["strategy"] == name]
        key = (len(trades), len(self.twins))
        cached = self._metrics_cache.get(name)
        if cached and cached[:2] == key:
            return cached[2]
        m = strategy_metrics(trades, self.twins)
        out = {"trades": m.trades, "net_pnl": m.net_pnl, "win_rate": m.win_rate,
               "mean_return": m.mean_return, "profit_factor": m.profit_factor,
               "twin_edge": m.twin_edge, "twin_p_value": m.twin_p_value, "paired": m.paired}
        self._metrics_cache[name] = (*key, out)
        return out

    def build(self, now: datetime | None = None) -> dict:
        self._catch_up()
        e = self.engine
        now = now or datetime.now(UTC)
        cfg, pf, st = e.cfg, e.portfolio, e.state
        eq = pf.equity()
        r = cfg.risk
        state = pf.state(st.paused, st.alert)
        open_risk = RiskManager(cfg).open_risk(state)
        versions = {s.name: s.version for s in e.strategies}

        strategies = []
        for name, sc in cfg.strategies.items():
            se, budget = pf.strategy_equity(name), pf.budget(name)
            peak = pf.strategy_peaks.get(name, budget)
            strategies.append({
                "name": name, "version": versions.get(name), "active": name in versions,
                "budget": _f(budget), "equity": _f(se), "return": _ratio(se, budget),
                "drawdown": _ratio(se, peak), "paused": name in pf.strategy_paused,
                "open_positions": sum(1 for p in pf.positions.values() if p.strategy == name),
                "max_positions": sc.max_positions, "symbols": list(sc.symbols),
                "metrics": self._metrics(name),
            })

        positions = []
        for (strat, sym), p in pf.positions.items():
            mark = pf.marks.get(sym)
            value = pf.position_value(p)
            plan = e.plans.get((strat, sym))
            positions.append({
                "strategy": strat, "symbol": sym, "quantity": _f(p.quantity), "entry": _f(p.entry_price),
                "mark": _f(mark), "stop": _f(p.stop_price),
                "target": _f(plan.target_price) if plan and not plan.target_hit else None,
                "target_hit": bool(plan and plan.target_hit), "pnl": _f(value - p.cost),
                "pnl_pct": _ratio(value, p.cost), "opened_at": p.opened_at.isoformat(),
                "hours": round((now - p.opened_at).total_seconds() / 3600, 1),
            })

        pending = []
        open_orders = {o.client_id: o for o in e.broker.open_orders()}
        for cid, meta in e.orders.items():
            if meta.purpose != "entry" or cid not in open_orders:
                continue
            o = open_orders[cid]
            pending.append({"strategy": meta.strategy, "symbol": meta.symbol, "price": _f(o.price),
                            "quantity": _f(o.quantity), "stop": _f(meta.stop_price),
                            "expires_at": o.expires_at.isoformat() if o.expires_at else None})

        markets = []
        for pair, m in st.markets.items():
            mid = (m.bid + m.ask) / 2 if m.bid is not None and m.ask is not None else None
            markets.append({"pair": pair, "mid": _f(mid), "bid": _f(m.bid), "ask": _f(m.ask),
                            "funding": _f(m.funding_rate), "healthy": m.healthy,
                            "paused_by_data": pair in e.paused_by_data})

        trades = []
        for t in list(self.trades)[-MAX_TRADES:][::-1]:
            twin = self.twins.get(t["trade_id"])
            trades.append({"id": t["trade_id"], "strategy": t["strategy"], "symbol": t["symbol"],
                           "opened_at": t["opened_at"], "closed_at": t["closed_at"],
                           "entry": _f(t["entry_price"]), "exit": _f(t["exit_price"]),
                           "pnl": _f(t["pnl"]), "return": _f(t["return_pct"]), "fees": _f(t["fees"]),
                           "reason": t["exit_reason"], "twin_return": twin})

        curve = list(self.curve)
        curve.append({"ts": now.isoformat(), "equity": _f(eq),
                      "strategies": {n: _f(pf.strategy_equity(n)) for n in cfg.strategies}})

        mode = "fermato" if st.stopped else ("in pausa" if st.paused else "attivo")
        return {
            "now": now.isoformat(),
            "agent": {
                "mode": mode, "exchange": cfg.exchange, "quote": cfg.quote, "connected": st.connected,
                "started_at": st.started_at.isoformat(), "alert": st.alert.value,
                "sentinel_active": False,
                "healthy_pairs": sum(1 for m in st.markets.values() if m.healthy),
                "pairs": len(st.markets),
            },
            "portfolio": {
                "equity": _f(eq), "initial": _f(cfg.initial_equity), "cash": _f(pf.cash),
                "return": _ratio(eq, cfg.initial_equity), "today": _ratio(eq, pf.day_start_equity),
                "week": _ratio(eq, pf.week_start_equity), "peak": _f(pf.peak_equity),
                "drawdown": _ratio(eq, pf.peak_equity),
            },
            "risk": {
                "daily_loss": {"used": max(0.0, -(_ratio(eq, pf.day_start_equity) or 0)), "limit": _f(r.daily_loss)},
                "weekly_loss": {"used": max(0.0, -(_ratio(eq, pf.week_start_equity) or 0)), "limit": _f(r.weekly_loss)},
                "drawdown": {"used": max(0.0, -(_ratio(eq, pf.peak_equity) or 0)), "limit": _f(r.portfolio_drawdown)},
                "open_risk": {"used": float(open_risk / eq) if eq else 0.0, "limit": _f(r.max_open_risk)},
                "strategy_drawdown_limit": _f(r.strategy_drawdown),
                "risk_per_trade": _f(r.risk_per_trade),
            },
            "strategies": strategies,
            "positions": positions,
            "pending": pending,
            "markets": markets,
            "trades": trades,
            "curve": curve,
            "log": list(self.log)[::-1],
        }
