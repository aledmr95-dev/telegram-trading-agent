"""Messaggio quotidiano "sono vivo" con il riepilogo del giorno.

Ogni mattina (dalle 8, ora del PC) l'agente manda su Telegram stato, patrimonio, risultato delle
ultime 24 ore, posizioni aperte e ultimi eventi. Se un giorno il messaggio non arriva, qualcosa
e fermo: PC spento, programma bloccato o dati che non arrivano piu. Il silenzio non deve
sembrare normalita.

Il messaggio parte con i prezzi: se i dati di mercato si fermano, si ferma anche lui. Ogni
invio entra nel registro, cosi dopo un riavvio non si ripete nello stesso giorno. A PC acceso
dopo le 8 parte al primo prezzo.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, tzinfo
from decimal import Decimal

DAYS = ["lunedi", "martedi", "mercoledi", "giovedi", "venerdi", "sabato", "domenica"]
MONTHS = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre",
          "ottobre", "novembre", "dicembre"]
STARTUP_WAIT = timedelta(minutes=10)
NOTABLE = {"pause": "pausa", "resume": "ripresa", "stop": "stop d'emergenza", "error": "errore",
           "catch_up_failed": "ricostruzione a PC spento non riuscita", "market_status": "dati di mercato interrotti"}


def _money(x: Decimal) -> str:
    return f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _signed(x: Decimal) -> str:
    return ("+" if x >= 0 else "-") + _money(abs(x))


class DailySummary:
    def __init__(self, engine, hour: int = 8, tz: tzinfo | None = None):
        self.engine = engine
        self.hour = hour
        self.tz = tz  # None: fuso orario del PC
        self._last: str | None = None
        self._first_check: datetime | None = None
        last = None
        for ev in engine.store.iter("daily_summary"):
            last = ev.payload.get("day")
        self._last = last

    def _local(self, t: datetime) -> datetime:
        return t.astimezone(self.tz)

    def due(self, now: datetime) -> bool:
        local = self._local(now)
        if local.hour < self.hour or self._last == local.date().isoformat():
            return False
        # All'avvio si aspetta che arrivino i prezzi di tutte le monete (al massimo 10 minuti),
        # per non dare per ferme quelle che non hanno ancora mandato il primo dato.
        self._first_check = self._first_check or now
        markets = self.engine.state.markets.values()
        return all(m.last_update is not None for m in markets) or now - self._first_check >= STARTUP_WAIT

    async def maybe_send(self, now: datetime) -> bool:
        if self.engine.reconstructing or not self.due(now):
            return False
        day = self._local(now).date().isoformat()
        self._last = day
        text = self.text(now)
        self.engine.record("daily_summary", {"day": day})
        await self.engine.notify(text)
        return True

    def text(self, now: datetime) -> str:
        e = self.engine
        pf = e.portfolio
        q = e.cfg.quote
        local = self._local(now)
        since = now - timedelta(hours=24)
        equity_then: Decimal | None = None
        closed, notable = [], Counter()
        for ev in e.store.iter():
            ts = datetime.fromisoformat(ev.ts)
            if ts < since:
                if ev.type == "equity":
                    equity_then = Decimal(str(ev.payload["equity"]))
                continue
            if ev.type == "equity" and equity_then is None:
                equity_then = Decimal(str(ev.payload["equity"]))
            elif ev.type == "position_closed":
                closed.append(ev.payload)
            elif ev.type in NOTABLE and not (ev.type == "market_status" and ev.payload.get("healthy", True)):
                notable[NOTABLE[ev.type]] += 1

        eq = pf.equity()
        if e.state.stopped:
            state = "fermo (stop d'emergenza)"
        elif e.state.paused:
            state = "in pausa"
        elif pf.strategy_paused:
            state = "attivo, in pausa: " + ", ".join(sorted(pf.strategy_paused))
        else:
            state = "attivo"
        lines = [f"Sono vivo · {DAYS[local.weekday()]} {local.day} {MONTHS[local.month - 1]}, {local:%H:%M}",
                 f"Stato: {state} (capitale virtuale)"]
        line = f"Patrimonio: {_money(eq)} {q}"
        if equity_then:
            change = eq - equity_then
            line += f" · ultime 24 ore {_signed(change)} ({change / equity_then * 100:+.2f}%)"
        lines.append(line)
        if pf.positions:
            names = ", ".join(sorted(f"{s.split('/')[0]} ({st})" for st, s in pf.positions))
            lines.append(f"Posizioni aperte: {len(pf.positions)} · {names}")
        else:
            lines.append("Posizioni aperte: nessuna")
        if closed:
            net = sum((Decimal(t["pnl"]) for t in closed), Decimal(0))
            lines.append(f"Trade chiusi nelle ultime 24 ore: {len(closed)}, netto {_signed(net)} {q}")
        else:
            lines.append("Trade chiusi nelle ultime 24 ore: nessuno")
        silent = sorted(p.split("/")[0] for p, m in e.state.markets.items() if not m.healthy)
        lines.append("Dati di mercato: " + ("in arrivo da tutte le monete" if not silent
                                            else "fermi per " + ", ".join(silent)))
        if notable:
            lines.append("Ultimi eventi: " + ", ".join(f"{k} {n}" for k, n in notable.most_common()))
        lines.append("Se domani questo messaggio non arriva, qualcosa e fermo.")
        return "\n".join(lines)
