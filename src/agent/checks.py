"""Controlli della catena di misura: dati futuri, controlli positivi e negativi.

Un risultato vale solo se la catena che lo misura e sana. Qui ci sono gli attrezzi per
dimostrarlo con i test (tests/test_controlli.py), non codice che gira dal vivo.

Test anti-dati-futuri: una decisione presa all'evento t deve dipendere solo dagli eventi
fino a t. Si esegue la serie intera, poi per alcuni punti di taglio t:
- la serie troncata dopo t (il futuro non c'e);
- la serie con il futuro dopo t alterato (prezzi, flussi, funding diversi, stessi istanti).
Le uscite fino a t devono essere identiche nei tre casi. Una differenza vuol dire che la
decisione ha "visto" il futuro.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from .data.source import Candle, FundingInfo, MarketEvent, Trade

_SPAN = {"1m": timedelta(minutes=1), "1h": timedelta(hours=1), "4h": timedelta(hours=4), "1d": timedelta(days=1)}

# Esegue una serie di eventi e restituisce, per ogni evento, cio che il sistema ha prodotto.
Runner = Callable[[list[MarketEvent]], list[Any]]


def event_time(ev: MarketEvent) -> datetime:
    """Istante in cui l'evento e noto: la chiusura per una candela, l'istante per il resto."""
    if isinstance(ev, Candle):
        return ev.open_time + _SPAN[ev.interval]
    return ev.ts


@dataclass(frozen=True)
class LookaheadProblem:
    cut: int        # indice del taglio
    index: int      # primo evento con un'uscita diversa
    kind: str       # "troncata" o "futuro alterato"
    expected: Any
    got: Any


def perturb(events: Sequence[MarketEvent], seed: int = 7) -> list[MarketEvent]:
    """Stessi istanti e stesse monete, valori diversi: prezzi, volumi, flussi, funding, OI."""
    rng = random.Random(seed)

    def k() -> Decimal:
        return Decimal(str(round(rng.uniform(0.85, 1.15), 4)))

    out: list[MarketEvent] = []
    for ev in events:
        if isinstance(ev, Candle):
            f = k()
            vol = ev.volume * k()
            buy = None if ev.taker_buy_volume is None else vol * Decimal(str(round(rng.random(), 4)))
            out.append(replace(ev, open=ev.open * f, high=ev.high * f * Decimal("1.01"), low=ev.low * f * Decimal("0.99"),
                               close=ev.close * f, volume=vol, taker_buy_volume=buy))
        elif isinstance(ev, Trade):
            out.append(replace(ev, price=ev.price * k(), quantity=ev.quantity * k()))
        elif isinstance(ev, FundingInfo):
            rate = Decimal(str(round(rng.uniform(-0.001, 0.001), 6)))
            oi = None if ev.open_interest is None else ev.open_interest * k()
            settled = None if ev.settled_rate is None else rate
            out.append(replace(ev, funding_rate=rate, open_interest=oi, settled_rate=settled))
        else:
            out.append(ev)
    return out


def lookahead_check(run: Runner, events: list[MarketEvent], cuts: Sequence[int],
                    alter: Callable[[Sequence[MarketEvent]], list[MarketEvent]] = perturb) -> list[LookaheadProblem]:
    """Elenco delle differenze trovate (vuoto = nessun dato futuro usato)."""
    full = run(events)
    problems: list[LookaheadProblem] = []
    for t in cuts:
        prefix = events[: t + 1]
        variants = {
            "troncata": run(list(prefix)),
            "futuro alterato": run(list(prefix) + alter(events[t + 1:])),
        }
        for kind, got in variants.items():
            for i in range(t + 1):
                if got[i] != full[i]:
                    problems.append(LookaheadProblem(t, i, kind, full[i], got[i]))
                    break
    return problems


# --- esecutori pronti ---------------------------------------------------------------------


@dataclass
class FakePosition:
    """Posizione finta per provare anche i rami d'uscita delle strategie."""

    opened_at: datetime
    entry_price: Decimal = Decimal("100")
    stop_price: Decimal = Decimal("90")
    quantity: Decimal = Decimal("1")


def strategy_runner(make: Callable[[list[MarketEvent]], Any], position: FakePosition | None = None) -> Runner:
    """Esecutore per una strategia: candele a on_candle, il resto a on_market se c'e.

    `make` riceve la serie che verra data alla strategia: una strategia onesta la ignora;
    serve per costruire nei test una strategia che sbircia il futuro e verificare che il
    controllo la scopra.
    """

    def run(events: list[MarketEvent]) -> list[Any]:
        strat = make(events)
        has_position = (lambda s: position) if position is not None else (lambda s: None)
        out = []
        for ev in events:
            if isinstance(ev, Candle):
                sigs = strat.on_candle(ev, has_position)
            elif hasattr(strat, "on_market"):
                sigs = strat.on_market(ev, has_position)
            else:
                sigs = []
            out.append(tuple(repr(s) for s in sigs))
        return out

    return run


def aggregator_runner(intervals: tuple[str, ...] = ("1h", "4h")) -> Runner:
    """Esecutore per l'aggregatore di candele: per ogni minuto, le candele aggregate emesse."""
    from .data.candles import CandleAggregator

    def run(events: list[MarketEvent]) -> list[Any]:
        agg = CandleAggregator(intervals)
        return [tuple(agg.add(ev)) if isinstance(ev, Candle) else () for ev in events]

    return run


# --- storico iniziale (warm-up) ----------------------------------------------------------------
#
# Dal vivo la strategia parte con WARMUP_CANDLES candele di storico; nel backtest, dopo qualche
# mese, ne ha alle spalle anni. Se gli indicatori dipendono da quanto storico c'e (una media
# esponenziale ricorda da dove e partita), il live non fa quello che il backtest promette.
# Il controllo: stessa finestra di candele, preceduta da storici di lunghezza diversa; i valori
# degli indicatori devono coincidere entro una tolleranza e i segnali essere identici.


@dataclass(frozen=True)
class WarmupProblem:
    index: int          # candela della finestra
    what: str           # "segnale" o il nome del valore
    short: Any
    long: Any


def warmup_check(make: Callable[[], Any], candles: Sequence[Candle], short: int, long: int, window: int,
                 values: Callable[[Any, Candle], dict[str, Decimal | None]] | None = None,
                 rel_tol: Decimal = Decimal("0.0001")) -> list[WarmupProblem]:
    """Confronta la finestra finale di `window` candele dopo `short` e dopo `long` candele di storico."""
    if len(candles) < long + window:
        raise ValueError("servono almeno long + window candele")
    tail = list(candles[-window:])

    def run(n: int) -> list[tuple[list, dict]]:
        strat = make()
        strat.warmup(list(candles[-(window + n):-window]))
        out = []
        for c in tail:
            sig = strat.on_candle(c, lambda _s: None)
            out.append((sig, values(strat, c) if values else {}))
        return out

    a, b = run(short), run(long)
    problems = []
    for i, ((sa, va), (sb, vb)) in enumerate(zip(a, b, strict=True)):
        if sa != sb:
            problems.append(WarmupProblem(i, "segnale", sa, sb))
        for k in va:
            x, y = va[k], vb.get(k)
            if x is None or y is None:
                if x != y:
                    problems.append(WarmupProblem(i, k, x, y))
            elif y != 0 and abs(x / y - 1) > rel_tol:
                problems.append(WarmupProblem(i, k, x, y))
    return problems
