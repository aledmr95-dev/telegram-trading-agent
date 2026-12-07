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
    [("Posizioni", "posizioni"), ("Prezzi", "prezzi")],
    [("Pausa", "pausa"), ("Riprendi", "riprendi")],
    [("Stop d'emergenza", "stop")],
]


@dataclass(frozen=True)
class Reply:
    text: str
    buttons: Buttons = field(default_factory=list)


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

    def on_text(self, user_id: int, chat_type: str, text: str) -> Reply | None:
        if not self._authorized(user_id, chat_type):
            return None
        cmd = text.strip().split()[0].lstrip("/").split("@")[0].lower() if text.strip() else ""
        self.engine.record("command", {"text": cmd})
        if cmd in ("start", "menu", "help", "aiuto"):
            return Reply("Pannello dell'agente (capitale virtuale).", MENU)
        return self._action(cmd)

    def on_button(self, user_id: int, chat_type: str, data: str) -> Reply | None:
        if not self._authorized(user_id, chat_type):
            return None
        self.engine.record("command", {"button": data.split(":")[0]})
        if data.startswith("conferma:"):
            return self._confirm(data.removeprefix("conferma:"))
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
            return Reply("Nessuna posizione aperta. Le strategie arrivano con la tappa 2.", MENU)
        if cmd == "prezzi":
            return Reply(self._prices_text(), MENU)
        if cmd == "pausa":
            done = self.engine.pause("telegram")
            return Reply("Agente in pausa: nessun nuovo ingresso, stop e uscite restano attivi."
                         if done else "L'agente era gia in pausa.", MENU)
        if cmd == "riprendi":
            if self.engine.state.stopped:
                return Reply("L'agente e stato fermato con lo stop d'emergenza: va riavviato.", MENU)
            done = self.engine.resume("telegram")
            return Reply("Agente attivo." if done else "L'agente era gia attivo.", MENU)
        if cmd == "stop":
            token = secrets.token_hex(8)
            self._pending[token] = ("stop", self.clock() + CONFIRM_TTL)
            return Reply(
                "Stop d'emergenza: chiude tutte le posizioni e ferma l'agente. Confermi entro 30 secondi?",
                [[("Si, ferma tutto", f"conferma:{token}"), ("Annulla", "annulla")]],
            )
        return Reply("Comando non riconosciuto.", MENU)

    def _confirm(self, token: str) -> Reply:
        entry = self._pending.pop(token, None)
        self._purge()
        if entry is None or entry[1] < self.clock():
            return Reply("Conferma scaduta o non valida: nessuna azione eseguita.", MENU)
        if entry[0] == "stop":
            self.engine.stop("telegram")
            return Reply("Agente fermato. Per ripartire va riavviato sul computer.")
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
        lines = [f"Portafoglio virtuale: {_fmt(self.engine.state.equity)} {q}", "Budget:"]
        for name, sc in self.engine.cfg.strategies.items():
            lines.append(f"  {name}: {_fmt(self.engine.cfg.initial_equity * sc.budget)} {q}")
        return "\n".join(lines)

    def _prices_text(self) -> str:
        lines = []
        for pair, m in self.engine.state.markets.items():
            mid = (m.bid + m.ask) / 2 if m.bid is not None and m.ask is not None else None
            funding = f", funding {_fmt(m.funding_rate * 100, 4)}%" if m.funding_rate is not None else ""
            lines.append(f"{pair}: {_fmt(mid)}{funding}")
        return "\n".join(lines) or "Nessun prezzo ancora ricevuto."
