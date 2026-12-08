"""Ripasso del periodo a PC spento: cosa sarebbe successo alle posizioni aperte.

A PC spento nessuno esegue stop e target (sono simulati qui dentro). Alla riaccensione, prima
di riprendere dal vivo, il motore scarica le candele da 1 minuto del periodo perso e lo
ripercorre in ordine, minuto per minuto, con le stesse regole del broker paper:

- apertura del minuto sotto uno stop: uscita all'apertura (gap, prezzo peggiore dello stop);
- minimo del minuto allo stop o sotto: uscita al prezzo dello stop;
- massimo STRETTAMENTE sopra il target: vendita al target;
- stop e target nello stesso minuto: conta lo stop (il caso peggiore);
- uscite delle regole (media di A, funding di B, uscite a tempo di B e C): copie delle
  strategie, scaldate con lo storico fino allo spegnimento, ricevono le candele 1h e 4h del
  periodo perso; un'uscita si esegue alla chiusura della candela che la decide.

Gli ingressi persi non si inventano. Ogni fill e chiusura ricostruiti sono segnati nel
registro ("reconstructed") e il motivo d'uscita porta "(ricostruito)". Dati mancanti o
assenza troppo lunga: niente ricostruzione, lo si dice su Telegram e nel registro.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from decimal import Decimal

from .data.candles import CandleAggregator, _bucket_start
from .data.source import BookTop, Candle, FundingInfo, Trade
from .models import Exit
from .strategies.base import FUNDING_DAYS, WARMUP_CANDLES

log = logging.getLogger(__name__)

MAX_GAP = timedelta(days=30)
MINUTE = timedelta(minutes=1)
_SPAN = {"1h": timedelta(hours=1), "4h": timedelta(hours=4)}
HUGE = Decimal("1e12")  # quantita "infinita" per lo scambio sintetico al massimo del minuto


def _book(symbol: str, price: Decimal, ts: datetime) -> BookTop:
    return BookTop(symbol, price, HUGE, price, HUGE, ts)


async def _strategy_copies(engine, source, symbols: set[str], start: datetime, now: datetime) -> list:
    """Copie delle strategie con posizioni aperte, scaldate con i dati fino a `start`."""
    names = {s for s, _ in engine.portfolio.positions}
    copies = []
    for strat in engine.strategies:
        if strat.name not in names:
            continue
        try:
            copy = type(strat)(tuple(strat.symbols), strat.p)
        except (TypeError, AttributeError):
            log.warning("strategia %s non copiabile: niente uscite di regola ricostruite", strat.name)
            continue
        mine = [s for s in strat.symbols if s in symbols]
        copy.warmup([c for s in mine for c in await source.candles_before(s, strat.interval, start, WARMUP_CANDLES)])
        copies.append(copy)
    return copies


class IncompleteData(RuntimeError):
    """L'exchange ha restituito meno minuti di quelli attesi per il periodo da ricostruire."""

    def __init__(self, missing: int, expected: int):
        super().__init__(f"{missing} minuti mancanti su {expected}")
        self.missing = missing
        self.expected = expected


GRACE = timedelta(minutes=2)  # gli ultimi minuti possono non essere ancora chiusi o pubblicati


def missing_minutes(minutes: list[Candle], symbols: set[str], start: datetime, now: datetime) -> tuple[int, int]:
    """Minuti mancanti (somma sulle monete) fra start e qualche minuto prima di now, e minuti attesi."""
    last = now.replace(second=0, microsecond=0) - GRACE
    per_symbol = max(int((last - start) / MINUTE), 0)
    seen: dict[str, set[datetime]] = {s: set() for s in symbols}
    for m in minutes:
        if m.symbol in seen and start <= m.open_time < last:
            seen[m.symbol].add(m.open_time)
    expected = per_symbol * len(symbols)
    return expected - sum(len(v) for v in seen.values()), expected


async def catch_up(engine, source, since: datetime, now: datetime, allow_missing: int = 0) -> dict:
    positions = list(engine.portfolio.positions)
    summary: dict = {"since": since, "until": now, "positions": len(positions), "exits": 0, "minutes": 0}
    if not positions or now <= since:
        return summary
    if not hasattr(source, "candles_between"):
        summary["skipped"] = "sorgente senza storico per intervallo"
        engine.record("catch_up", summary)
        return summary
    if now - since > MAX_GAP:
        summary["skipped"] = "assenza oltre 30 giorni"
        engine.record("catch_up", summary)
        await engine.notify("PC spento per oltre 30 giorni: il periodo non si ricostruisce, le posizioni "
                            "aperte seguono i prezzi da adesso.")
        return summary

    symbols = {sym for _, sym in positions}
    # Si parte dall'inizio della candela 4h in corso allo spegnimento, cosi le candele aggregate
    # del periodo sono complete; stop e target si controllano solo dai minuti dopo `since`.
    start = _bucket_start(since, 240)
    minutes: list[Candle] = []
    for sym in sorted(symbols):
        minutes += await source.candles_between(sym, "1m", start, now)
    # Copertura minuto per minuto: una risposta vuota o bucata non vale come periodo ricostruito,
    # perche uno stop toccato nei minuti mancanti non scatterebbe mai.
    missing, expected = missing_minutes(minutes, symbols, start, now)
    if missing > allow_missing:
        raise IncompleteData(missing, expected)
    summary["missing_minutes"] = missing
    copies = await _strategy_copies(engine, source, symbols, start, now)
    funding: list[FundingInfo] = []
    if any(hasattr(c, "on_market") for c in copies) and hasattr(source, "funding_between"):
        for sym in sorted(symbols):
            # 31 giorni: B-v2 confronta il funding con la sua mediana degli ultimi 30 giorni, come dal vivo
            funding += await source.funding_between(sym, start - timedelta(days=FUNDING_DAYS), now)

    # Un'unica sequenza in ordine di tempo: minuti alla loro chiusura, funding al suo istante.
    # A parita di istante prima il minuto: il regolamento delle 00, 08 e 16 si conosce solo dopo la
    # chiusura della candela 4h di quell'ora, come dal vivo.
    stream: list[tuple[datetime, int, object]] = [(f.ts, 1, f) for f in funding]
    stream += [(m.open_time + MINUTE, 0, m) for m in minutes]
    stream.sort(key=lambda x: (x[0], x[1]))

    aggregator = CandleAggregator(("1h", "4h"))
    closed_before = len(list(engine.store.iter("position_closed")))
    engine.reconstructing = True
    try:
        for t, _, ev in stream:
            if isinstance(ev, FundingInfo):
                for copy in copies:
                    on_market = getattr(copy, "on_market", None)
                    if on_market is not None:
                        on_market(ev, lambda s, n=copy.name: engine.portfolio.positions.get((n, s)))
                continue
            m: Candle = ev
            engine._now = t
            if m.open_time >= since and any(
                    sym == m.symbol and p.opened_at <= m.open_time
                    for (_, sym), p in engine.portfolio.positions.items()):
                summary["minutes"] += 1
                await _minute(engine, m, t)
            for c in aggregator.add(m):
                if c.open_time + _SPAN[c.interval] <= since:
                    continue  # candela chiusa quando il PC era ancora acceso
                await _rule_exits(engine, copies, c, t)
    finally:
        engine.reconstructing = False
    summary["exits"] = len(list(engine.store.iter("position_closed"))) - closed_before
    engine.record("catch_up", summary)
    if summary["exits"]:
        await engine.notify(f"Ricostruito il periodo a PC spento (dalle {since:%d/%m %H:%M} UTC): "
                            f"{summary['exits']} posizioni chiuse come sarebbe successo dal vivo.")
    return summary


async def _minute(engine, m: Candle, t: datetime) -> None:
    """Stop prima del target (caso peggiore), poi il target, poi il book alla chiusura.

    Vale solo per le posizioni che esistevano gia all'inizio del minuto: gli ordini di una
    posizione aperta dopo, e gli ingressi in attesa, si tolgono per un momento dal broker e
    poi si rimettono.
    """
    broker = engine.broker
    working = getattr(broker, "_orders", None)
    young = {}
    if working is not None:
        for cid, meta in engine.orders.items():
            if cid not in working or meta.symbol != m.symbol:
                continue
            pos = engine.portfolio.positions.get((meta.strategy, meta.symbol))
            # Fuori dal ripasso: gli ordini di posizioni aperte dopo il minuto e gli ingressi in attesa
            # (piazzati dal vivo, magari durante un nuovo tentativo): i prezzi passati non li toccano.
            if meta.purpose == "entry" or (pos is not None and pos.opened_at > m.open_time):
                young[cid] = working.pop(cid)
    try:
        await _minute_path(engine, m, t)
    finally:
        if working is not None:
            working.update(young)


async def _minute_path(engine, m: Candle, t: datetime) -> None:
    broker = engine.broker
    await engine._broker_events(broker.on_market(_book(m.symbol, m.open, t)))
    stops = sorted((o.price for o in broker.open_orders()
                    if o.symbol == m.symbol and o.purpose == "stop" and o.price is not None and m.low <= o.price),
                   reverse=True)
    for price in stops:
        await engine._broker_events(broker.on_market(_book(m.symbol, price, t)))
    await engine._broker_events(broker.on_market(Trade(m.symbol, m.high, HUGE, False, t)))
    await engine._broker_events(broker.on_market(_book(m.symbol, m.close, t)))
    engine.portfolio.mark(m.symbol, m.close)


async def _rule_exits(engine, copies: list, c: Candle, t: datetime) -> None:
    for copy in copies:
        if copy.interval != c.interval:
            continue
        close = c.open_time + _SPAN[c.interval]

        def lookup(s, n=copy.name, close=close):
            pos = engine.portfolio.positions.get((n, s))
            return pos if pos is not None and pos.opened_at <= close else None  # solo se c'era gia
        exits = [s for s in copy.on_candle(c, lookup) if isinstance(s, Exit)]
        for ex in exits:
            await engine._exit(ex)
        if exits:  # uscita a mercato alla chiusura della candela che la decide
            await engine._broker_events(engine.broker.on_market(_book(c.symbol, c.close, t)))
