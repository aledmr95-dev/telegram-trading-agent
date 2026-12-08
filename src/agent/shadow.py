"""Candidato 5 in ombra: l'agente registra ogni setup e cosa avrebbe fatto, senza capitale.

Ogni giorno dopo le 00:05 UTC (e all'avvio, se oggi non e ancora fatto):

1. paniere del mese: le 10 monete spot in USDT con piu volume (chiusura x volume, somma delle
   candele giornaliere) nel mese solare prima, con le esclusioni del paniere storico (monete agganciate
   a una valuta o a un bene: meno del 5% fra minimo e massimo nel mese; WBTC, WBETH, BETH, PAXG; token
   a leva) e almeno 61 candele giornaliere complete. Le candidate sono le 30 con piu volume nelle ultime
   24 ore, poi si ordinano sul mese. Si calcola una volta al mese e resta nel registro (`shadow_basket`);
2. per ogni moneta del paniere, e per quelle con un trade in ombra ancora aperto, le ultime candele
   giornaliere chiuse dall'exchange; la strategia (la stessa classe che girera nel backtest) le
   ripercorre da zero, cosi un riavvio o un PC spento non cambiano nulla;
3. ogni ritest dal giorno di avvio dell'ombra, su una moneta che quel mese era nel paniere, diventa un
   setup (`shadow_setup`): ingresso all'apertura del giorno dopo (00:00 UTC, prima delle 00:05), stop,
   obiettivo e dimensione teorica (0,75% di rischio allo stop sul capitale iniziale, fee comprese).
   Uno scartato (stop oltre il 15%) si registra con il motivo;
4. un trade in ombra si chiude (`shadow_closed`) allo stop (all'apertura se ci salta sotto), all'obiettivo
   (se nello stesso giorno toccherebbe entrambi conta lo stop) o alla chiusura dopo 30 giorni, con
   maker all'ingresso e taker all'uscita.

Ogni setup e ogni chiusura vanno anche su Telegram, una volta sola (la chiave sta nel registro).
Nessun ordine, nessun capitale: il portafoglio dell'agente non cambia.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from .data.source import Candle
from .strategies.support_reclaim import Signal, SupportReclaim

log = logging.getLogger(__name__)

BASKET_SIZE = 10
PREFILTER = 30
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


@dataclass(frozen=True)
class ShadowTrade:
    signal: Signal
    entry_day: date
    entry: Decimal
    quantity: Decimal
    exit_day: date | None = None
    exit: Decimal | None = None
    why: str = ""
    pnl: Decimal | None = None


def simulate(sig: Signal, candles: list[Candle], equity: Decimal, risk: Decimal, maker: Decimal,
             taker: Decimal, max_days: int) -> ShadowTrade | None:
    """Il trade che il setup avrebbe fatto, sulle candele giornaliere dopo il ritest (None: ancora nessuna)."""
    after = sorted((c for c in candles if c.open_time.date() > sig.day), key=lambda c: c.open_time)
    if not after or sig.target is None:
        return None
    first = after[0]
    entry = first.open
    per_unit = entry - sig.stop + entry * maker + sig.stop * taker
    qty = (equity * risk / per_unit) if per_unit > 0 else Decimal(0)
    base = dict(signal=sig, entry_day=first.open_time.date(), entry=entry, quantity=qty)
    if entry <= sig.stop:
        return ShadowTrade(**base, exit_day=first.open_time.date(), exit=entry, why="apertura gia sotto lo stop",
                           pnl=_pnl(qty, entry, entry, maker, taker))
    for i, c in enumerate(after):
        if c.low <= sig.stop:
            px = min(c.open, sig.stop) if i > 0 else sig.stop
            return ShadowTrade(**base, exit_day=c.open_time.date(), exit=px, why="stop",
                               pnl=_pnl(qty, entry, px, maker, taker))
        if c.high >= sig.target:
            px = max(c.open, sig.target) if i > 0 else sig.target
            return ShadowTrade(**base, exit_day=c.open_time.date(), exit=px, why="obiettivo",
                               pnl=_pnl(qty, entry, px, maker, taker))
        if i + 1 >= max_days:
            return ShadowTrade(**base, exit_day=c.open_time.date(), exit=c.close, why=f"{max_days} giorni",
                               pnl=_pnl(qty, entry, c.close, maker, taker))
    return ShadowTrade(**base)


def _pnl(qty: Decimal, entry: Decimal, exit: Decimal, maker: Decimal, taker: Decimal) -> Decimal:
    return qty * (exit - entry) - qty * entry * maker - qty * exit * taker


class Shadow:
    """Giro quotidiano dell'ombra. `history(pair, "1d", n)` e `tickers()` vengono dalla sorgente live."""

    def __init__(self, engine, history: Callable[..., Awaitable[list[Candle]]],
                 tickers: Callable[[], Awaitable[dict[str, Decimal]]], quote: str = "USDT"):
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

    # --- giro -------------------------------------------------------------------------

    async def basket(self, day: date) -> list[str]:
        month = _month(day).isoformat()
        for p in self._events("shadow_basket"):
            if p.get("month") == month:
                return list(p["pairs"])
        vols = await self.tickers()
        cands = sorted((s for s in vols if s.endswith("/" + self.quote)), key=lambda s: (-vols[s], s))[:PREFILTER * 2]
        cands = [s for s in cands if s.split("/")[0] not in EXCLUDED and not LEVERAGED.match(s.split("/")[0])]
        cands = cands[:PREFILTER]
        daily = {}
        for pair in cands:
            try:
                daily[pair] = await self.history(pair, "1d", 100)
            except Exception as exc:  # noqa: BLE001 - una moneta senza storico resta fuori
                log.warning("storico giornaliero %s non disponibile: %s", pair, type(exc).__name__)
        rows = choose_basket(day, vols, daily)
        pairs = [r["pair"] for r in rows]
        self.engine.record("shadow_basket", {"month": month, "pairs": pairs,
                                             "volumes": {r["pair"]: r["volume"] for r in rows},
                                             "rule": f"prime {BASKET_SIZE} per volume del mese prima"})
        return pairs

    async def run_day(self, day: date) -> dict:
        """Il giro del giorno `day` (dopo le 00:05 UTC): setup nuovi e trade chiusi."""
        eng = self.engine
        start = self.started(day)
        basket = await self.basket(day)
        members = {p["month"]: set(p["pairs"]) for p in self._events("shadow_basket")}
        seen_setups = {p["key"] for p in self._events("shadow_setup")}
        seen_closed = {p["key"] for p in self._events("shadow_closed")}
        open_pairs = {p["symbol"] for p in self._events("shadow_setup")
                      if p.get("target") is not None and p["key"] not in seen_closed}
        cfg = eng.cfg
        equity, risk = cfg.initial_equity, cfg.risk.risk_per_trade
        maker, taker = cfg.costs.maker_fee, cfg.costs.taker_fee
        new_setups, closed = [], []
        for pair in sorted(set(basket) | open_pairs):
            try:
                candles = [c for c in await self.history(pair, "1d", HISTORY_DAYS) if c.open_time.date() < day]
            except Exception as exc:  # noqa: BLE001
                log.warning("ombra: storico %s non disponibile: %s", pair, type(exc).__name__)
                eng.record("error", {"where": "shadow", "symbol": pair})
                continue
            strat = self.strategy_cls((pair,))
            strat.warmup(candles)
            for sig in strat.signals:
                if sig.day < start - timedelta(days=1) or pair not in members.get(_month(sig.day).isoformat(), set()):
                    continue  # prima dell'ombra, o moneta fuori dal paniere di quel mese
                key = f"{pair}|{sig.day.isoformat()}"
                trade = simulate(sig, candles, equity, risk, maker, taker, strat.p.max_days)
                if key not in seen_setups:
                    rec = {"key": key, "symbol": pair, "version": strat.version, "retest_day": sig.day.isoformat(),
                           "support": sig.support, "deviation_low": sig.deviation_low, "entry_ref": sig.entry,
                           "stop": sig.stop, "target": sig.target, "skipped": sig.skipped}
                    if trade is not None:
                        rec |= {"entry_day": trade.entry_day.isoformat(), "entry": trade.entry,
                                "quantity": trade.quantity, "notional": trade.quantity * trade.entry}
                    eng.record("shadow_setup", rec)
                    seen_setups.add(key)
                    new_setups.append(rec)
                if trade is not None and trade.exit_day is not None and key not in seen_closed:
                    risk_amt = trade.quantity * (trade.entry - sig.stop)
                    rec = {"key": key, "symbol": pair, "exit_day": trade.exit_day.isoformat(), "exit": trade.exit,
                           "reason": trade.why, "pnl": trade.pnl,
                           "r": (trade.pnl / risk_amt) if risk_amt > 0 else None}
                    eng.record("shadow_closed", rec)
                    seen_closed.add(key)
                    closed.append(rec)
        eng.record("shadow_run", {"day": day.isoformat(), "basket": basket, "setups": len(new_setups),
                                  "closed": len(closed)})
        for rec in new_setups:
            base = rec["symbol"].split("/")[0]
            if rec["skipped"]:
                await eng.notify(f"Ombra candidato 5: {base} ha fatto il ritest del supporto {rec['support']}, "
                                 f"ma niente trade ({rec['skipped']}).")
            elif "entry" in rec:
                await eng.notify(f"Ombra candidato 5 (senza capitale): {base} avrebbe comprato "
                                 f"{rec['quantity']:.6f} a {rec['entry']} ({rec['notional']:.0f} {self.quote}), "
                                 f"stop {rec['stop']:.6g}, obiettivo {rec['target']:.6g}.")
            else:
                await eng.notify(f"Ombra candidato 5 (senza capitale): {base} ritest del supporto {rec['support']}; "
                                 f"ingresso teorico all'apertura di oggi, stop {rec['stop']:.6g}, "
                                 f"obiettivo {rec['target']:.6g}.")
        for rec in closed:
            base = rec["symbol"].split("/")[0]
            r = f", {rec['r']:+.2f} R" if rec["r"] is not None else ""
            await eng.notify(f"Ombra candidato 5: {base} uscito ({rec['reason']}) a {rec['exit']}: "
                             f"{rec['pnl']:+.2f} {self.quote}{r}, senza capitale.")
        return {"basket": basket, "setups": new_setups, "closed": closed}

    async def run(self, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        """Ciclo per sempre: un giro al giorno dopo le 00:05 UTC; se fallisce si riprova ogni 15 minuti."""
        while True:
            now = clock()
            day = now.date()
            due = datetime(day.year, day.month, day.day, tzinfo=UTC) + RUN_AT
            if now >= due and not self.done(day):
                try:
                    await self.run_day(day)
                except Exception:  # noqa: BLE001 - l'ombra non deve mai fermare l'agente
                    log.exception("giro dell'ombra non riuscito")
                    self.engine.record("error", {"where": "shadow"})
                    await asyncio.sleep(RETRY.total_seconds())
                    continue
            nxt = due + timedelta(days=1) if now >= due else due
            await asyncio.sleep(max(30.0, min((nxt - clock()).total_seconds(), 3600.0)))
