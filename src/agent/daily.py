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
SHOWN = 4  # monete con il motivo in una decisione tutta in cassa (il paniere ne ha 10)
NOTABLE = {"pause": "pausa", "resume": "ripresa", "stop": "stop d'emergenza", "error": "errore",
           "catch_up_failed": "ricostruzione a PC spento non riuscita"}


def _reason(detail) -> str:
    """Il motivo di una caduta dal testo dell'evento: "riconnessione tra 4s (TimeoutError: ...)" -> "TimeoutError: ..."."""
    text = str(detail or "")
    start, end = text.find("("), text.rfind(")")
    why = text[start + 1:end] if 0 <= start < end else ""
    return (why[:80] or "non indicato").strip()


def _decision_text(d: dict) -> str:
    """Quanto la strategia voleva su ogni moneta e perche, in una riga."""
    parts, all_zero = [], True
    for sym, s in sorted((d.get("symbols") or {}).items()):
        try:
            pct = Decimal(str(s.get("wanted"))) * 100
        except (ArithmeticError, ValueError, TypeError):
            parts.append(f"{sym.split('/')[0]} ?")
            all_zero = False
            continue
        all_zero = all_zero and pct == 0
        why = str(s.get("reason") or "").split(", sigma")[0]
        parts.append(f"{sym.split('/')[0]} {pct:.0f}%" + (f" ({why})" if why else ""))
    if not parts:
        return "nessuna moneta valutata (la strategia non ha deciso: storico o paniere non pronti)"
    if all_zero and len(parts) > SHOWN:  # paniere: le prime monete con il motivo, poi il conto
        return ", ".join(parts[:SHOWN]) + f" e altre {len(parts) - SHOWN} a 0% -> tutto in cassa"
    return ", ".join(parts) + (" -> tutto in cassa" if all_zero else "")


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
        # Dati di mercato: le cadute della connessione si contano come episodi con la loro durata, non come
        # tentativi di riconnessione (una rete giu per un'ora ne fa uno al minuto); le monete mute si nominano.
        drops, down_since, down = 0, None, timedelta(0)
        down_before, inside = False, False  # una caduta iniziata prima delle 24 ore conta da `since`
        muted: set[str] = set()
        decisions: dict[str, dict] = {}  # l'ultima decisione di ogni strategia, anche se piu vecchia di 24 ore
        reasons: Counter = Counter()
        for ev in e.store.iter():
            ts = datetime.fromisoformat(ev.ts)
            if ev.type == "decision":
                decisions[str(ev.payload.get("strategy", "?"))] = ev.payload
            if ts < since:
                if ev.type == "equity":
                    equity_then = Decimal(str(ev.payload["equity"]))
                elif ev.type == "market_status" and ev.payload.get("symbol") == "*":
                    down_before = not ev.payload.get("healthy", True)
                elif ev.type == "engine_started":
                    down_before = False
                continue
            if not inside:
                inside = True
                if down_before:
                    drops, down_since = 1, since
            if ev.type == "equity" and equity_then is None:
                equity_then = Decimal(str(ev.payload["equity"]))
            elif ev.type == "position_closed":
                closed.append(ev.payload)
            elif ev.type == "market_status":
                if ev.payload.get("symbol") == "*":
                    if not ev.payload.get("healthy", True):
                        reasons[_reason(ev.payload.get("detail"))] += 1
                    if not ev.payload.get("healthy", True) and down_since is None:
                        drops, down_since = drops + 1, ts
                    elif ev.payload.get("healthy", True) and down_since is not None:
                        down, down_since = down + (ts - down_since), None
                elif not ev.payload.get("healthy", True):
                    muted.add(str(ev.payload.get("symbol", "?")).split("/")[0])
            elif ev.type == "engine_started":
                down_since = None  # una caduta lasciata aperta da un agente chiuso non conta il tempo a PC spento
            elif ev.type in NOTABLE:
                notable[NOTABLE[ev.type]] += 1
        if not inside and down_before:
            drops, down_since = 1, since
        if down_since is not None:
            down += now - down_since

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
        if e.cfg.separate_accounts:
            accounts = []
            for name in sorted(e.cfg.strategies):
                b = pf.budget(name)
                if b > 0:
                    se = pf.strategy_equity(name)
                    accounts.append(f"{name} {_money(se)} ({(se - b) / b * 100:+.2f}%)")
            lines.append("Conti separati: " + " · ".join(accounts))
        if pf.positions:
            names = ", ".join(sorted(f"{s.split('/')[0]} ({st})" for st, s in pf.positions))
            lines.append(f"Posizioni aperte: {len(pf.positions)} · {names}")
        else:
            lines.append("Posizioni aperte: nessuna")
        for name, d in sorted(decisions.items()):
            lines.append(f"Decisione del {d.get('day', '?')} ({name}): " + _decision_text(d))
        if closed:
            net = sum((Decimal(t["pnl"]) for t in closed), Decimal(0))
            lines.append(f"Trade chiusi nelle ultime 24 ore: {len(closed)}, netto {_signed(net)} {q}")
        else:
            lines.append("Trade chiusi nelle ultime 24 ore: nessuno")
        silent = sorted(p.split("/")[0] for p, m in e.state.markets.items() if not m.healthy)
        lines.append("Dati di mercato: " + ("in arrivo da tutte le monete" if not silent
                                            else "fermi per " + ", ".join(silent)))
        if drops:
            mins = round(down.total_seconds() / 60)
            took = f"{mins // 60} h {mins % 60} min" if mins >= 60 else f"{mins} min"
            lines.append(f"Connessione ai dati caduta {drops} {'volta' if drops == 1 else 'volte'}, "
                         f"ferma in tutto {took}" + (" (ancora giu)" if down_since is not None else ""))
            if reasons:
                why, n = reasons.most_common(1)[0]
                lines.append(f"Motivo piu frequente: {why} ({n} {'volta' if n == 1 else 'volte'})")
        if muted - set(silent):
            lines.append("Monete rimaste mute a tratti: " + ", ".join(sorted(muted - set(silent))))
        if notable:
            lines.append("Ultimi eventi: " + ", ".join(f"{k} {n}" for k, n in notable.most_common()))
        lines.append("Se domani questo messaggio non arriva, qualcosa e fermo.")
        return "\n".join(lines)
