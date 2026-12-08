"""Fotografia dello stato dell'agente per la dashboard, in JSON semplice.

Legge il motore (stato vivo) e il registro eventi (storia). Il registro si legge in modo
incrementale: a ogni richiesta si aggiungono solo gli eventi nuovi.
"""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime
from decimal import Decimal

from ..metrics import cost_stress, strategy_metrics

MAX_CURVE_POINTS = 720   # 30 giorni di punti orari
MAX_TRADES = 200
MAX_LOG = 60
MAX_DECISIONS = 100

# Eventi del registro mostrati nel diario, con la frase da mostrare.
_LOG_TYPES = {"restored", "signal", "risk_decision", "fill", "position_closed", "exit_signal", "pause", "resume",
              "stop", "market_status", "entry_not_filled", "engine_started", "error", "catch_up"}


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
    if type_ == "catch_up":
        if p.get("skipped"):
            return f"Periodo a PC spento non ricostruito: {p['skipped']}"
        return (f"Ripercorso il periodo a PC spento ({p.get('minutes')} minuti): "
                f"{p.get('exits')} posizioni chiuse come sarebbe successo dal vivo")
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
        self.decisions: deque[dict] = deque(maxlen=MAX_DECISIONS)
        self.counts = {"signals": 0, "approved": 0, "rejected": 0, "not_filled": 0, "filled": 0}
        self._last_signal: dict[tuple[str, str], dict] = {}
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
            elif ev.type == "signal":
                self.counts["signals"] += 1
                self._last_signal[(p.get("strategy"), p.get("symbol"))] = p
            elif ev.type == "risk_decision":
                if p.get("approved"):
                    self.counts["approved"] += 1
                else:
                    self.counts["rejected"] += 1
                    self._decision(ev.ts, p, "respinto dal rischio", "; ".join(p.get("reasons", [])))
            elif ev.type == "entry_not_filled":
                self.counts["not_filled"] += 1
                self._decision(ev.ts, p, "ingresso scaduto",
                               "il prezzo non e tornato al limit prima della scadenza")
            elif ev.type == "fill" and p.get("side") == "buy" and p.get("purpose") == "entry":
                self.counts["filled"] += 1
            if ev.type in _LOG_TYPES:
                if ev.type == "market_status" and ev.payload.get("symbol") != "*" and ev.payload.get("healthy"):
                    continue  # i "tutto ok" per coppia sono rumore
                text = _describe(ev.type, p)
                if text:
                    self.log.append({"ts": ev.ts, "type": ev.type, "text": text})

    def _decision(self, ts: str, p: dict, outcome: str, why: str) -> None:
        sig = self._last_signal.get((p.get("strategy"), p.get("symbol")), {})
        self.decisions.append({"ts": ts, "strategy": p.get("strategy"), "symbol": p.get("symbol"),
                               "outcome": outcome, "why": why, "signal": sig.get("reason", ""),
                               "entry": _f(sig.get("entry")), "stop": _f(sig.get("stop"))})

    def _summary(self) -> dict:
        trades = list(self.trades)
        pnls = [float(t["pnl"]) for t in trades]
        rets = [float(t["return_pct"]) for t in trades]
        diffs = [float(t["return_pct"]) - self.twins[t["trade_id"]] for t in trades if t["trade_id"] in self.twins]
        wins = [x for x in pnls if x > 0]
        losses = [x for x in pnls if x <= 0]
        n = len(trades)
        return {
            "trades": n, "wins": len(wins), "losses": len(losses),
            "win_rate": len(wins) / n if n else None,
            "net_pnl": sum(pnls), "fees": sum(float(t["fees"]) for t in trades),
            "avg_return": sum(rets) / n if n else None,
            "best": max(pnls) if pnls else None, "worst": min(pnls) if pnls else None,
            "avg_win": sum(wins) / len(wins) if wins else None,
            "avg_loss": sum(losses) / len(losses) if losses else None,
            "twin_diff": sum(diffs) / len(diffs) if diffs else None, "paired": len(diffs),
        }

    def trades_csv(self) -> str:
        """Registro completo dei trade chiusi, per Excel (separatore punto e virgola, virgola decimale)."""
        self._catch_up()
        head = ["id", "strategia", "coppia", "aperto", "chiuso", "quantita", "ingresso", "uscita",
                "commissioni", "netto", "rendimento_pct", "gemello_pct", "motivo"]
        rows = [";".join(head)]
        for t in self.trades:
            twin = self.twins.get(t["trade_id"])
            vals = [t["trade_id"], t["strategy"], t["symbol"], t["opened_at"], t["closed_at"], t["quantity"],
                    t["entry_price"], t["exit_price"], t["fees"], t["pnl"],
                    f"{float(t['return_pct']) * 100:.4f}", "" if twin is None else f"{twin * 100:.4f}",
                    t["exit_reason"]]
            rows.append(";".join(str(v).replace(";", ",").replace(".", ",") if i not in (0, 3, 4, 12)
                                 else str(v).replace(";", ",") for i, v in enumerate(vals)))
        return "\ufeff" + "\r\n".join(rows) + "\r\n"

    def _metrics(self, name: str) -> dict:
        trades = [t for t in self.trades if t["strategy"] == name]
        key = (len(trades), len(self.twins))
        cached = self._metrics_cache.get(name)
        if cached and cached[:2] == key:
            return cached[2]
        m = strategy_metrics(trades, self.twins)
        out = {"trades": m.trades, "net_pnl": m.net_pnl, "win_rate": m.win_rate,
               "mean_return": m.mean_return, "profit_factor": m.profit_factor,
               "twin_edge": m.twin_edge, "twin_p_value": m.twin_p_value, "paired": m.paired,
               "twin_p_value_trade": m.twin_p_value_trade, "weeks": m.weeks}
        c = cost_stress(trades)
        out["costs"] = {"net": c.net, "double_fees": c.double_fees, "double_fees_spread": c.double_fees_spread,
                        "extra_spread": c.extra_spread, "cost_per_side": c.cost_per_side,
                        "breakeven_per_side": c.breakeven_per_side}
        self._metrics_cache[name] = (*key, out)
        return out

    def _cumulative(self) -> list[dict]:
        """Risultato netto cumulato, un punto per trade chiuso, totale e per strategia."""
        out, total, per = [], 0.0, {}
        for t in self.trades:
            pnl = float(t["pnl"])
            total += pnl
            per[t["strategy"]] = per.get(t["strategy"], 0.0) + pnl
            out.append({"ts": t["closed_at"], "total": total, "strategies": dict(per)})
        return out[-1000:]

    def build(self, now: datetime | None = None) -> dict:
        self._catch_up()
        e = self.engine
        now = now or datetime.now(UTC)
        cfg, pf, st = e.cfg, e.portfolio, e.state
        eq = pf.equity()
        r = cfg.risk
        state = pf.state(st.paused, st.alert)
        open_risk = e.risk.open_risk(state)  # senza le strategie a pesi, come il Risk Manager del motore
        versions = {s.name: s.version for s in e.strategies}

        strategies = []
        for name, sc in cfg.strategies.items():
            se, budget = pf.strategy_equity(name), pf.budget(name)
            peak = pf.strategy_peaks.get(name, budget)
            strategies.append({
                "name": name, "version": versions.get(name),
                "active": name in versions and name not in e.risk.retired,
                "exit_only": name in e.risk.retired,  # spenta: capitale da impegnare zero, solo uscite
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
                           "quantity": _f(t["quantity"]),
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
                "drawdown": {"used": max(0.0, -(_ratio(eq, pf.peak_equity) or 0)), "limit": _f(e.risk.portfolio_drawdown)},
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
            "summary": self._summary(),
            "cumulative": self._cumulative(),
            "decisions": list(self.decisions)[::-1],
            "decision_counts": dict(self.counts),
            "log": list(self.log)[::-1],
        }
