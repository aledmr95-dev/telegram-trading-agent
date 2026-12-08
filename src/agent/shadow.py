"""Candidato 5 in ombra: l'agente registra ogni setup e cosa avrebbe fatto, senza capitale.

Ogni giorno dopo le 00:05 UTC (e all'avvio, se oggi non e ancora fatto):

1. paniere del mese: le 10 monete spot con piu volume (chiusura x volume, somma delle candele giornaliere)
   nel mese solare prima, con le esclusioni del paniere storico (monete agganciate a una valuta o a un
   bene: meno del 5% fra minimo e massimo nel mese; WBTC, WBETH, BETH, PAXG; token a leva) e almeno 61
   candele giornaliere complete. Le candidate sono le 50 con piu volume nelle ultime 24 ore, poi si
   ordinano sul mese. Si sceglie alla prima esecuzione del mese e vale per i ritest da quel giorno
   (`effective_from`); se i dati non arrivano non si registra nulla e si riprova;
2. per le monete del paniere di questo mese e del mese prima (un ritest dell'ultimo giorno del mese si
   vede il primo del mese dopo) e per quelle con un trade teorico in attesa o aperto, le ultime candele
   giornaliere chiuse; la strategia (la stessa classe che girera nel backtest) le ripercorre da zero;
3. ogni ritest dal giorno di avvio dell'ombra, su una moneta che quel giorno era nel paniere, diventa un
   setup (`shadow_setup`). Uno solo alla volta per moneta (come nella strategia vera);
4. ingresso teorico (`shadow_entry`) all'apertura del giorno dopo, ricontrollato a quel prezzo: apertura
   sotto lo stop o stop oltre il 15% = niente trade; obiettivo a 3R dall'apertura; 0,75% di rischio allo
   stop sul capitale iniziale, fee piene comprese, mai oltre il capitale (spot). Ingresso, stop,
   obiettivo, quantita e rischio restano nel registro: l'uscita si calcola da quelli, non dalla
   configurazione di oggi;
5. uscita (`shadow_closed`): prima l'apertura (sopra l'obiettivo o sotto lo stop), poi minimo e massimo
   con lo stop prima; o alla chiusura del 30esimo giorno. Un giorno mancante = non valutabile. R = esito
   diviso il rischio registrato all'ingresso (fee comprese).

Ogni setup, ingresso e chiusura va su Telegram; un messaggio non ancora segnato inviato si rimanda.
Nessun ordine, nessun capitale: il portafoglio dell'agente non cambia. Un errore dell'ombra non ferma
mai l'agente.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from .data.source import Candle
from .strategies.support_reclaim import Signal, SupportReclaim

log = logging.getLogger(__name__)

BASKET_SIZE = 10
PREFILTER = 50
HISTORY_DAYS = 200            # candele giornaliere chieste per moneta (setup + 30 giorni di trade)
MIN_DAYS = 61
RUN_AT = timedelta(minutes=5)
RETRY = timedelta(minutes=15)
EXCLUDED = {"WBTC", "WBETH", "BETH", "PAXG"}
LEVERAGED = re.compile(r".+(UP|DOWN|BULL|BEAR)$")
PEG_RANGE = Decimal("1.05")


def _month(d: date) -> date:
    return d.replace(day=1)


def _prev_month(d: date) -> date:
    m = _month(d) - timedelta(days=1)
    return m.replace(day=1)


def choose_basket(day: date, tickers: dict[str, Decimal], daily: dict[str, list[Candle]],
                  size: int = BASKET_SIZE) -> list[dict]:
    """Le `size` monete con piu volume nel mese prima di `day`, con le esclusioni. Funzione pura."""
    prev = _prev_month(day)
    rows = []
    for pair, candles in daily.items():
        base = pair.split("/")[0]
        if base in EXCLUDED or LEVERAGED.match(base):
            continue
        done = [c for c in candles if c.complete and c.open_time.date() < day]
        month = [c for c in done if _month(c.open_time.date()) == prev]
        if len(done) < MIN_DAYS or not month:
            continue
        hi, lo = max(c.high for c in month), min(c.low for c in month)
        if lo <= 0 or hi / lo < PEG_RANGE:
            continue  # agganciata a una valuta o a un bene
        rows.append({"pair": pair, "volume": sum((c.close * c.volume for c in month), Decimal(0))})
    rows.sort(key=lambda r: (-r["volume"], r["pair"]))
    return rows[:size]


def entry_for(sig: Signal, candles: list[Candle], equity: Decimal, risk: Decimal, fee_in: Decimal,
              fee_out: Decimal, max_stop: Decimal, target_r: Decimal) -> dict | None:
    """Ingresso teorico all'apertura del giorno dopo il ritest (None: quella candela non c'e ancora).

    Si ricontrolla tutto al prezzo d'ingresso vero: apertura sotto lo stop o stop oltre il 15% = niente
    trade; obiettivo a 3R da quel prezzo. Dimensione: 0,75% del capitale teorico allo stop, fee comprese,
    e mai oltre il capitale teorico (spot, senza leva). Un giorno mancante o incompleto = non valutabile."""
    want = sig.day + timedelta(days=1)
    first = next((c for c in candles if c.open_time.date() == want), None)
    if first is None:
        later = any(c.open_time.date() > want for c in candles)
        return {"skipped": "giorno d'ingresso mancante nei dati: non valutabile"} if later else None
    if not first.complete:
        return {"skipped": "giorno d'ingresso incompleto: non valutabile"}
    entry, stop = first.open, sig.stop
    if entry <= stop:
        return {"skipped": "apertura gia sotto lo stop"}
    if (entry - stop) / entry > max_stop:
        return {"skipped": f"stop oltre il {max_stop:.0%} dall'apertura"}
    per_unit = entry - stop + entry * fee_in + stop * fee_out
    qty = min(equity * risk / per_unit, equity / (entry * (1 + fee_in)))
    return {"entry_day": want.isoformat(), "entry": entry, "stop": stop,
            "target": entry + target_r * (entry - stop), "quantity": qty, "risk_amount": qty * per_unit,
            "fee_in": fee_in, "fee_out": fee_out}


def exit_for(pos: dict, candles: list[Candle], max_days: int) -> dict | None:
    """Uscita del trade teorico dai dati registrati all'ingresso (None: ancora aperto).

    Giorno d'ingresso: stop prima dell'obiettivo se li tocca entrambi (ordine ignoto). Giorni dopo:
    prima l'apertura (sopra l'obiettivo = obiettivo all'apertura, sotto lo stop = stop all'apertura),
    poi minimo e massimo con lo stop prima. Uscita a tempo alla chiusura del giorno `max_days` (il giorno
    d'ingresso e il primo). Un giorno mancante o incompleto = non valutabile, senza risultato."""
    start = date.fromisoformat(pos["entry_day"])
    by_day = {c.open_time.date(): c for c in candles}
    entry, stop, target, qty = (Decimal(str(pos[k])) for k in ("entry", "stop", "target", "quantity"))
    fee_in, fee_out = Decimal(str(pos["fee_in"])), Decimal(str(pos["fee_out"]))
    last = max(by_day) if by_day else None
    for i in range(max_days):
        d = start + timedelta(days=i)
        c = by_day.get(d)
        if c is None or not c.complete:
            if c is None and (last is None or last < d):
                return None  # non ancora chiusa
            return {"exit_day": d.isoformat(), "exit": None, "reason": "giorno mancante: non valutabile",
                    "pnl": None}
        px, why = None, ""
        if i > 0 and c.open >= target:
            px, why = c.open, "obiettivo (apertura sopra)"
        elif i > 0 and c.open <= stop:
            px, why = c.open, "stop (apertura sotto)"
        elif c.low <= stop:
            px, why = stop, "stop"
        elif c.high >= target:
            px, why = target, "obiettivo"
        elif i + 1 >= max_days:
            px, why = c.close, f"{max_days} giorni"
        if px is not None:
            pnl = qty * (px - entry) - qty * entry * fee_in - qty * px * fee_out
            return {"exit_day": d.isoformat(), "exit": px, "reason": why, "pnl": pnl}
    return None


class Shadow:
    """Giro quotidiano dell'ombra. `history(pair, "1d", n)` e `tickers(quote)` vengono dalla sorgente live."""

    def __init__(self, engine, history: Callable[..., Awaitable[list[Candle]]],
                 tickers: Callable[..., Awaitable[dict[str, Decimal]]], quote: str = "USDT"):
        self.engine = engine
        self.history, self.tickers, self.quote = history, tickers, quote
        self.strategy_cls = SupportReclaim

    # --- registro ---------------------------------------------------------------------

    def _events(self, type_: str) -> list[dict]:
        return [e.payload for e in self.engine.store.iter(type_)]

    def started(self, today: date) -> date:
        for p in self._events("shadow_started"):
            return date.fromisoformat(p["day"])
        self.engine.record("shadow_started", {"day": today.isoformat(), "version": SupportReclaim.version})
        return today

    def done(self, day: date) -> bool:
        return any(p.get("day") == day.isoformat() for p in self._events("shadow_run"))

    # --- paniere ----------------------------------------------------------------------

    async def basket(self, day: date) -> list[str]:
        """Paniere del mese di `day`: scelto una volta (alla prima esecuzione del mese) sui volumi del mese
        prima e valido dai ritest da quel giorno in poi (`effective_from`). Se i dati non arrivano non si
        registra nulla: si riprova (un paniere vuoto per un guasto non vale per tutto il mese)."""
        month = _month(day).isoformat()
        for p in self._events("shadow_basket"):
            if p.get("month") == month:
                return list(p["pairs"])
        vols = await self.tickers(self.quote)
        cands = sorted((s for s in vols if s.endswith("/" + self.quote)), key=lambda s: (-vols[s], s))
        cands = [s for s in cands if s.split("/")[0] not in EXCLUDED and not LEVERAGED.match(s.split("/")[0])]
        cands = cands[:PREFILTER]
        if len(cands) < BASKET_SIZE:
            raise RuntimeError(f"solo {len(cands)} monete in {self.quote} dai volumi a 24 ore")
        daily, failed = {}, []
        for pair in cands:
            try:
                daily[pair] = await self.history(pair, "1d", 100)
            except Exception as exc:  # noqa: BLE001
                log.warning("storico giornaliero %s non disponibile: %s", pair, type(exc).__name__)
                failed.append(pair)
        if len(failed) > len(cands) // 5:
            raise RuntimeError(f"storico non disponibile per {len(failed)} monete su {len(cands)}")
        rows = choose_basket(day, vols, daily)
        if len(rows) < BASKET_SIZE:
            raise RuntimeError(f"solo {len(rows)} monete idonee per il paniere")
        pairs = [r["pair"] for r in rows]
        self.engine.record("shadow_basket", {
            "month": month, "pairs": pairs, "volumes": {r["pair"]: r["volume"] for r in rows},
            "effective_from": day.isoformat(), "unavailable": failed,
            "rule": f"prime {BASKET_SIZE} per volume del mese prima, fra le prime {PREFILTER} a 24 ore"})
        return pairs

    def _member(self, pair: str, sig_day: date) -> bool:
        """La moneta era nel paniere del mese del ritest, gia scelto quel giorno."""
        month = _month(sig_day).isoformat()
        for p in self._events("shadow_basket"):
            if p.get("month") == month:
                eff = date.fromisoformat(p.get("effective_from") or month)
                return pair in p["pairs"] and eff <= sig_day
        return False

    # --- giro -------------------------------------------------------------------------

    async def run_day(self, day: date) -> dict:
        """Il giro del giorno `day` (dopo le 00:05 UTC): setup nuovi, ingressi, trade chiusi, poi i messaggi.

        `complete` e falso se mancava qualche dato: il giro non si segna fatto e si riprova (quanto gia
        registrato non si ripete: ogni evento ha la sua chiave)."""
        eng = self.engine
        start = self.started(day)
        basket = await self.basket(day)
        prev = next((p["pairs"] for p in self._events("shadow_basket")
                     if p.get("month") == _prev_month(day).isoformat()), [])
        setups = {p["key"]: p for p in self._events("shadow_setup")}
        entries = {p["key"]: p for p in self._events("shadow_entry")}
        closes = {p["key"]: p for p in self._events("shadow_closed")}
        waiting = {p["symbol"] for k, p in setups.items() if not p.get("skipped") and k not in entries}
        open_ = {p["symbol"] for k, p in entries.items() if "entry" in p and k not in closes}
        cfg = eng.cfg
        equity, risk = cfg.initial_equity, cfg.risk.risk_per_trade
        fee_in, fee_out = cfg.costs.taker_fee, cfg.costs.taker_fee  # teorico: si paga la fee piena
        failed: list[str] = []
        new = {"setups": [], "entries": [], "closed": []}
        for pair in sorted(set(basket) | set(prev) | waiting | open_):
            try:
                candles = [c for c in await self.history(pair, "1d", HISTORY_DAYS) if c.open_time.date() < day]
            except Exception as exc:  # noqa: BLE001
                log.warning("ombra: storico %s non disponibile: %s", pair, type(exc).__name__)
                failed.append(pair)
                continue
            strat = self.strategy_cls((pair,))
            strat.warmup(candles)
            p = strat.p
            for sig in sorted(strat.signals, key=lambda x: x.day):
                key = f"{pair}|{sig.day.isoformat()}"
                if key not in setups:
                    if sig.day < start - timedelta(days=1) or not self._member(pair, sig.day):
                        continue  # prima dell'ombra, o moneta fuori dal paniere di quel mese
                    skipped = sig.skipped
                    busy = [k for k, e in entries.items() if e.get("symbol") == pair and "entry" in e
                            and date.fromisoformat(e["entry_day"]) <= sig.day + timedelta(days=1)
                            and (k not in closes or closes[k]["exit_day"] >= (sig.day + timedelta(days=1)).isoformat())]
                    if not skipped and busy:
                        skipped = "trade teorico gia aperto sulla moneta"
                    rec = {"key": key, "symbol": pair, "version": strat.version, "retest_day": sig.day.isoformat(),
                           "support": sig.support, "deviation_low": sig.deviation_low, "close": sig.entry,
                           "stop": sig.stop, "skipped": skipped}
                    eng.record("shadow_setup", rec)
                    setups[key] = rec
                    new["setups"].append(rec)
                rec = setups[key]
                if rec.get("skipped"):
                    continue
                if key not in entries:
                    ent = entry_for(sig, candles, equity, risk, fee_in, fee_out, Decimal(str(p.max_stop)),
                                    Decimal(str(p.target_r)))
                    if ent is None:
                        continue  # l'apertura di domani non c'e ancora
                    ent = {"key": key, "symbol": pair, "risk_per_trade": risk, "equity": equity, **ent}
                    eng.record("shadow_entry", ent)
                    entries[key] = ent
                    new["entries"].append(ent)
                ent = entries[key]
                if "entry" not in ent or key in closes:
                    continue
                out = exit_for(ent, candles, p.max_days)
                if out is None:
                    continue
                risk_amt = Decimal(str(ent["risk_amount"]))
                out = {"key": key, "symbol": pair, **out,
                       "r": (out["pnl"] / risk_amt) if out["pnl"] is not None and risk_amt > 0 else None}
                eng.record("shadow_closed", out)
                closes[key] = out
                new["closed"].append(out)
        await self._send_pending()
        complete = not failed
        if complete:
            eng.record("shadow_run", {"day": day.isoformat(), "basket": basket, "setups": len(new["setups"]),
                                      "entries": len(new["entries"]), "closed": len(new["closed"])})
        else:
            eng.record("error", {"where": "shadow", "symbols": failed})
        return {"basket": basket, **new, "complete": complete, "failed": failed}

    def _message(self, type_: str, rec: dict) -> str:
        base = rec["symbol"].split("/")[0]
        q = self.quote
        if type_ == "shadow_setup":
            if rec.get("skipped"):
                return (f"Ombra candidato 5: {base} ha fatto il ritest del supporto {rec['support']}, "
                        f"ma niente trade ({rec['skipped']}).")
            return (f"Ombra candidato 5 (senza capitale): {base} ha fatto il ritest del supporto {rec['support']}; "
                    f"ingresso teorico all'apertura di domani, stop {Decimal(str(rec['stop'])):.6g}.")
        if type_ == "shadow_entry":
            if "entry" not in rec:
                return f"Ombra candidato 5: {base}, niente ingresso ({rec['skipped']})."
            qty, entry = Decimal(str(rec["quantity"])), Decimal(str(rec["entry"]))
            return (f"Ombra candidato 5 (senza capitale): {base} avrebbe comprato {qty:.6f} a {entry} "
                    f"({qty * entry:.0f} {q}), stop {Decimal(str(rec['stop'])):.6g}, "
                    f"obiettivo {Decimal(str(rec['target'])):.6g}.")
        if rec.get("pnl") is None:
            return f"Ombra candidato 5: {base}, trade teorico non valutabile ({rec['reason']})."
        r = f", {Decimal(str(rec['r'])):+.2f} R" if rec.get("r") is not None else ""
        return (f"Ombra candidato 5: {base} uscito ({rec['reason']}) a {rec['exit']}: "
                f"{Decimal(str(rec['pnl'])):+.2f} {q}{r}, senza capitale.")

    async def _send_pending(self) -> None:
        """Ogni setup, ingresso e chiusura va su Telegram; quelli non ancora segnati inviati si rimandano
        (anche dopo un riavvio). Segnato dopo l'invio: al peggio un messaggio arriva due volte, mai zero."""
        sent = {p["key"] for p in self._events("shadow_notified")}
        for type_ in ("shadow_setup", "shadow_entry", "shadow_closed"):
            for rec in self._events(type_):
                key = f"{type_}|{rec['key']}"
                if key in sent:
                    continue
                await self.engine.notify(self._message(type_, rec))
                self.engine.record("shadow_notified", {"key": key})
                sent.add(key)

    async def run(self, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        """Ciclo per sempre: un giro al giorno dopo le 00:05 UTC; se manca un dato o qualcosa fallisce si
        riprova ogni 15 minuti. Non solleva mai: l'ombra non deve fermare l'agente."""
        while True:
            wait = 60.0
            try:
                now = clock()
                day = now.date()
                due = datetime(day.year, day.month, day.day, tzinfo=UTC) + RUN_AT
                if now >= due and not self.done(day):
                    result = await self.run_day(day)
                    if not result["complete"]:
                        await asyncio.sleep(RETRY.total_seconds())
                        continue
                nxt = due + timedelta(days=1) if now >= due else due
                wait = max(30.0, min((nxt - clock()).total_seconds(), 3600.0))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - l'ombra non deve mai fermare l'agente
                log.exception("giro dell'ombra non riuscito")
                try:
                    self.engine.record("error", {"where": "shadow"})
                except Exception:  # noqa: BLE001
                    log.exception("errore dell'ombra non registrato")
                wait = RETRY.total_seconds()
            await asyncio.sleep(wait)
