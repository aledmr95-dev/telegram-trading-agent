"""Logica del pannello Telegram, indipendente dalla libreria del bot (testabile da sola).

Regole: risponde solo al proprietario in chat privata; tutto il resto e ignorato e
registrato. Le azioni irreversibili chiedono conferma con un pulsante valido 30 secondi.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from ..engine import Engine

CONFIRM_TTL = timedelta(seconds=30)

Buttons = list[list[tuple[str, str]]]  # righe di (etichetta, dato del pulsante)

MENU: Buttons = [
    [("Stato", "stato"), ("Portafoglio", "portafoglio")],
    [("Posizioni", "posizioni"), ("Rendimento", "rendimento")],
    [("Storico", "storico"), ("Prezzi", "prezzi")],
    [("Pausa", "pausa"), ("Riprendi", "riprendi")],
    [("Stop d'emergenza", "stop")],
]


@dataclass(frozen=True)
class Reply:
    text: str
    buttons: Buttons = field(default_factory=list)


def _pct(d: Decimal) -> str:
    return f"{float(d) * 100:+.2f}%".replace(".", ",")


def _fmt(d: Decimal | None, places: int = 2) -> str:
    if d is None:
        return "n.d."
    q = Decimal(1).scaleb(-places)
    return f"{d.quantize(q):,}".replace(",", "X").replace(".", ",").replace("X", ".")


class ControlPanel:
    def __init__(
        self,
        engine: Engine,
        owner_id: int,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.engine = engine
        self.owner_id = owner_id
        self.clock = clock
        self._pending: dict[str, tuple[str, datetime]] = {}

    def _authorized(self, user_id: int, chat_type: str) -> bool:
        ok = user_id == self.owner_id and chat_type == "private"
        if not ok:
            self.engine.record("unauthorized", {"user_id": user_id, "chat_type": chat_type})
        return ok

    # --- ingressi ---------------------------------------------------------------------

    async def on_text(self, user_id: int, chat_type: str, text: str) -> Reply | None:
        if not self._authorized(user_id, chat_type):
            return None
        cmd = text.strip().split()[0].lstrip("/").split("@")[0].lower() if text.strip() else ""
        self.engine.record("command", {"text": cmd})
        if cmd in ("start", "menu", "help", "aiuto"):
            return Reply("Pannello dell'agente (capitale virtuale).", MENU)
        return self._action(cmd)

    async def on_button(self, user_id: int, chat_type: str, data: str) -> Reply | None:
        if not self._authorized(user_id, chat_type):
            return None
        self.engine.record("command", {"button": data.split(":")[0]})
        if data.startswith("conferma:"):
            return await self._confirm(data.removeprefix("conferma:"))
        if data == "annulla":
            return Reply("Annullato.", MENU)
        return self._action(data)

    # --- azioni -------------------------------------------------------------------

    def _action(self, cmd: str) -> Reply:
        if cmd == "stato":
            return Reply(self._status_text(), MENU)
        if cmd == "portafoglio":
            return Reply(self._portfolio_text(), MENU)
        if cmd == "posizioni":
            return Reply(self._positions_text(), MENU)
        if cmd == "rendimento":
            return Reply(self._performance_text(), MENU)
        if cmd == "storico":
            return Reply(self._history_text(), MENU)
        if cmd == "prezzi":
            return Reply(self._prices_text(), MENU)
        if cmd == "pausa":
            done = self.engine.pause("telegram")
            return Reply("Agente in pausa: nessun nuovo ingresso, stop e uscite restano attivi."
                         if done else "L'agente era gia in pausa.", MENU)
        if cmd == "riprendi":
            if self.engine.state.stopped:
                return Reply("L'agente e stato fermato con lo stop d'emergenza: riavvialo (doppio clic su "
                             "avvia.bat), ripartira in pausa, poi /riprendi.", MENU)
            if self.engine.pending_stop:
                return Reply("Lo stop d'emergenza di prima del riavvio non e ancora concluso: aspetto di chiudere "
                             "le posizioni rimaste, poi l'agente resta fermo.", MENU)
            done = self.engine.resume("telegram")
            return Reply("Agente attivo: il drawdown si misura di nuovo da adesso." if done
                         else "L'agente era gia attivo.", MENU)
        if cmd == "stop":
            token = secrets.token_hex(8)
            self._pending[token] = ("stop", self.clock() + CONFIRM_TTL)
            return Reply(
                "Stop d'emergenza: chiude tutte le posizioni e ferma l'agente. Confermi entro 30 secondi?",
                [[("Si, ferma tutto", f"conferma:{token}"), ("Annulla", "annulla")]],
            )
        return Reply("Comando non riconosciuto.", MENU)

    async def _confirm(self, token: str) -> Reply:
        entry = self._pending.pop(token, None)
        self._purge()
        if entry is None or entry[1] < self.clock():
            return Reply("Conferma scaduta o non valida: nessuna azione eseguita.", MENU)
        if entry[0] == "stop":
            await self.engine.stop("telegram")
            if self.engine.portfolio.positions:
                n = len(self.engine.portfolio.positions)
                return Reply(f"Agente fermato. Ordini di uscita inviati per {n} posizioni: si chiudono al "
                             "primo prezzo fresco, e lo saprai qui. Per ripartire va riavviato sul computer.")
            return Reply("Agente fermato e posizioni chiuse. Per ripartire va riavviato sul computer.")
        return Reply("Azione sconosciuta.", MENU)

    def _purge(self) -> None:
        now = self.clock()
        for t in [t for t, (_, exp) in self._pending.items() if exp < now]:
            del self._pending[t]

    # --- testi ---------------------------------------------------------------------

    def _status_text(self) -> str:
        s = self.engine.state
        if s.stopped:
            mode = "fermato"
        elif s.paused:
            mode = "in pausa"
        else:
            mode = "attivo"
        healthy = sum(1 for m in s.markets.values() if m.healthy)
        uptime = self.clock() - s.started_at
        hours = int(uptime.total_seconds() // 3600)
        lines = [
            f"Agente: {mode}",
            f"Exchange dati: {self.engine.cfg.exchange} ({self.engine.cfg.quote})",
            f"Connessione: {'ok' if s.connected else 'assente'}",
            f"Coppie con dati freschi: {healthy} su {len(s.markets)}",
            f"Allerta AI: {s.alert.value} (sentinella non ancora attiva)",
            f"Acceso da: {hours} ore",
        ]
        return "\n".join(lines)

    def _portfolio_text(self) -> str:
        q = self.engine.cfg.quote
        pf = self.engine.portfolio
        eq = pf.equity()
        start = self.engine.cfg.initial_equity
        lines = [
            f"Portafoglio virtuale: {_fmt(eq)} {q} ({_pct(eq / start - 1)} dall'inizio)",
            f"Oggi: {_pct(eq / pf.day_start_equity - 1)} · cassa {_fmt(pf.cash)} {q}",
            "Strategie (patrimonio sul budget):",
        ]
        for name in self.engine.cfg.strategies:
            se, b = pf.strategy_equity(name), pf.budget(name)
            paused = " · in pausa" if name in pf.strategy_paused else ""
            ratio = _pct(se / b - 1) if b else "spenta, budget zero"
            lines.append(f"  {name}: {_fmt(se)} su {_fmt(b)} ({ratio}){paused}")
        return "\n".join(lines)

    def _positions_text(self) -> str:
        pf = self.engine.portfolio
        if not pf.positions:
            pending = sum(1 for m in self.engine.orders.values() if m.purpose == "entry")
            return "Nessuna posizione aperta." + (f" Ingressi in attesa: {pending}." if pending else "")
        lines = []
        now = self.clock()
        for p in pf.positions.values():
            mark = pf.marks.get(p.symbol)
            pnl = pf.position_value(p) - p.cost
            hours = int((now - p.opened_at).total_seconds() // 3600)
            lines.append(
                f"{p.symbol} · {p.strategy}\n  ingresso {_fmt(p.entry_price)}, ora {_fmt(mark)}, "
                f"stop {_fmt(p.stop_price)}\n  P&L {_fmt(pnl)} {self.engine.cfg.quote} · aperta da {hours} ore"
            )
        return "\n".join(lines)

    def _closed_trades(self) -> list[dict]:
        return [e.payload for e in self.engine.store.iter("position_closed")]

    def _history_text(self) -> str:
        trades = self._closed_trades()[-10:]
        if not trades:
            return "Nessun trade chiuso finora."
        lines = []
        for t in reversed(trades):
            lines.append(f"{t['symbol']} · {t['strategy']}: {_pct(Decimal(t['return_pct']))} "
                         f"({_fmt(Decimal(t['pnl']))}), {t['exit_reason']}")
        return "\n".join(lines)

    def _performance_text(self) -> str:
        from ..metrics import strategy_metrics

        trades = self._closed_trades()
        twins = {e.payload["trade_id"]: float(e.payload["return_pct"])
                 for e in self.engine.store.iter("twin_closed")}
        lines = ["Rendimento netto per strategia:"]
        for name in self.engine.cfg.strategies:
            m = strategy_metrics([t for t in trades if t["strategy"] == name], twins)
            if m.trades == 0:
                lines.append(f"  {name}: nessun trade chiuso")
                continue
            pf = f"{m.profit_factor:.2f}" if m.profit_factor is not None else "n.d."
            edge = (f"{m.twin_edge * 100:+.2f}% a trade (p={m.twin_p_value:.2f} a blocchi settimanali, "
                    f"{m.paired} coppie in {m.weeks} settimane)"
                    if m.twin_edge is not None and m.twin_p_value is not None else "servono coppie in almeno 2 settimane")
            lines.append(
                f"  {name}: {m.trades} trade, {m.net_pnl:+.2f} {self.engine.cfg.quote}, "
                f"vinti {m.win_rate:.0%}, profit factor {pf}\n    contro i gemelli: {edge}"
            )
        lines.append("Giudizio solo dopo 12 settimane e almeno 25 trade per strategia.")
        return "\n".join(lines)

    def _prices_text(self) -> str:
        lines = []
        for pair, m in self.engine.state.markets.items():
            mid = (m.bid + m.ask) / 2 if m.bid is not None and m.ask is not None else None
            funding = f", funding {_fmt(m.funding_rate * 100, 4)}%" if m.funding_rate is not None else ""
            lines.append(f"{pair}: {_fmt(mid)}{funding}")
        return "\n".join(lines) or "Nessun prezzo ancora ricevuto."
