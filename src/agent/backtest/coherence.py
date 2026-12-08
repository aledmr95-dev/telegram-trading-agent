"""Controlli di coerenza del backtest: un report incoerente non deve arrivare a dare un verdetto.

Nascono dal primo lancio, in cui i minuti di tutte le monete arrivavano con il nome di una sola:
un trade da -97% con uno stop all'8%, 82 pause, due strategie senza dati. Ognuno di questi
segni, da solo, basta a dire che i numeri non vanno letti.

Problemi (bloccano il verdetto: il report dice "non valido"):
1. una coppia riceve meno del 95% dei minuti attesi;
2. un salto di prezzo oltre il 20% fra due minuti consecutivi della stessa coppia;
3. un'esecuzione fuori dal minimo-massimo dell'ora di quella coppia;
4. un trade che perde piu del 25% (nessuna strategia ha uno stop oltre l'8%);
5. patrimonio finale diverso da capitale + risultato dei trade + posizioni aperte;
6. pausa che riscatta subito dopo la ripresa, tre volte o piu;
7. funding o open interest quasi assenti per una moneta della strategia B;
8. errori del motore durante il lancio (evento error): una parte della simulazione non e andata.

Avvisi (non bloccano, si leggono accanto ai numeri): minuti fra il 95% e il 99%, dati di funding
o open interest incompleti, quasi tutti i segnali respinti per lo stesso motivo.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

MIN_MINUTES_BLOCK = 0.95
MIN_MINUTES_WARN = 0.99
MAX_JUMP = 0.20
MAX_TRADE_LOSS = -0.25
PRICE_SLACK = Decimal("0.002")       # spread e arrotondamenti attorno al minimo-massimo dell'ora
RESUME_LOOP = 3
FUNDING_PER_DAY = 3                  # regolamenti ogni 8 ore (alcune monete passano a 4 ore: di piu)
OI_PER_DAY = 288                     # un dato ogni 5 minuti


def _minutes_between(start: date, end: date) -> int:
    return (end - start).days * 24 * 60


def check(store, *, start: date, end: date, pairs: list[str], stats: dict[str, dict],
          funding_counts: dict[str, int], oi_counts: dict[str, int], initial_equity: Decimal,
          final_equity: Decimal | None, open_pnl: Decimal) -> dict:
    problems: list[str] = []
    warnings: list[str] = []

    # 1-2. Minuti e salti di prezzo per coppia.
    expected = _minutes_between(start, end)
    buy_hold = {}
    for p in pairs:
        st = stats.get(p) or {"minutes": 0}
        share = st["minutes"] / expected if expected else 1.0
        if share < MIN_MINUTES_BLOCK:
            problems.append(f"{p}: ricevuti {st['minutes']:,} minuti su {expected:,} attesi ({share:.0%})")
        elif share < MIN_MINUTES_WARN:
            warnings.append(f"{p}: mancano {expected - st['minutes']:,} minuti su {expected:,}")
        if st.get("max_jump", 0) > MAX_JUMP:
            problems.append(f"{p}: salto di prezzo del {st['max_jump']:.0%} fra due minuti ({st['max_jump_at']})")
        if st.get("first") and st.get("last"):
            buy_hold[p] = float(st["last"] / st["first"]) - 1

    # 3-4. Esecuzioni dentro l'ora della loro coppia; perdite plausibili.
    hours: dict[tuple[str, datetime], tuple[Decimal, Decimal]] = {}
    for ev in store.iter("candle"):
        c = ev.payload
        if c["interval"] == "1h":
            hours[(c["symbol"], datetime.fromisoformat(c["open_time"]))] = (Decimal(c["low"]), Decimal(c["high"]))
    outside = []
    for ev in store.iter("fill"):
        f = ev.payload
        at = datetime.fromisoformat(f.get("at") or ev.ts)
        rng = hours.get((f["symbol"], at.replace(minute=0, second=0, microsecond=0)))
        if rng is None:
            continue  # ora senza candela (dati mancanti): gia contata al punto 1
        price, (lo, hi) = Decimal(f["price"]), rng
        if price < lo * (1 - PRICE_SLACK) or price > hi * (1 + PRICE_SLACK):
            outside.append(f"{f['symbol']} {f['purpose']} a {price} alle {at:%Y-%m-%d %H:%M}, ora fra {lo} e {hi}")
    if outside:
        problems.append(f"{len(outside)} esecuzioni fuori dal prezzo dell'ora, per esempio: {outside[0]}")
    pnl_total = Decimal(0)
    for ev in store.iter("position_closed"):
        t = ev.payload
        pnl_total += Decimal(t["pnl"])
        if float(t["return_pct"]) < MAX_TRADE_LOSS:
            problems.append(f"trade {t['strategy']} su {t['symbol']} del {t['opened_at'][:10]}: "
                            f"{float(t['return_pct']):.0%}, impossibile con gli stop delle strategie")

    # 5. Riconciliazione del patrimonio.
    if final_equity is not None:
        gap = final_equity - (initial_equity + pnl_total + open_pnl)
        if abs(gap) > Decimal("0.01"):
            problems.append(f"il patrimonio finale non torna con i trade: differenza di {gap:.2f}")

    # 6. Pausa che riscatta subito dopo la ripresa.
    loops = 0
    last_resume: datetime | None = None
    traded_since = False
    for ev in store.iter():
        if ev.type == "resume":
            last_resume, traded_since = datetime.fromisoformat(ev.ts), False
        elif ev.type == "fill":
            traded_since = True
        elif ev.type == "pause" and last_resume is not None:
            if not traded_since and datetime.fromisoformat(ev.ts) - last_resume < timedelta(hours=24):
                loops += 1
            last_resume = None
    if loops >= RESUME_LOOP:
        problems.append(f"la pausa e scattata di nuovo subito dopo la ripresa {loops} volte")

    # 8. Errori del motore.
    errors: dict[str, int] = defaultdict(int)
    for ev in store.iter("error"):
        errors[ev.payload.get("where", "?")] += 1
    if errors:
        detail = ", ".join(f"{k} {v}" for k, v in sorted(errors.items(), key=lambda x: -x[1]))
        problems.append(f"{sum(errors.values())} errori del motore durante il backtest ({detail})")

    # 7. Funding e open interest per le monete della strategia B.
    days = (end - start).days
    for p, n in funding_counts.items():
        want = days * FUNDING_PER_DAY
        if want and n < want * 0.5:
            problems.append(f"{p}: {n} regolamenti di funding su {want} attesi")
        elif want and n < want * 0.95:
            warnings.append(f"{p}: {n} regolamenti di funding su {want} attesi")
    for p, n in oi_counts.items():
        want = days * OI_PER_DAY
        if want and n < want * 0.5:
            problems.append(f"{p}: {n:,} dati di open interest su {want:,} attesi")
        elif want and n < want * 0.95:
            warnings.append(f"{p}: {n:,} dati di open interest su {want:,} attesi")

    # Avviso: quasi tutti i segnali respinti per lo stesso motivo.
    reasons: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    totals: dict[str, int] = defaultdict(int)
    for ev in store.iter("risk_decision"):
        d = ev.payload
        totals[d["strategy"]] += 1
        for r in d.get("reasons", []) if not d.get("approved") else []:
            if " ha gia " not in r:  # segnale ripetuto con le posizioni gia aperte: normale per A
                reasons[d["strategy"]][r] += 1
    for s, n in totals.items():
        if n >= 20 and reasons[s]:
            r, k = max(reasons[s].items(), key=lambda x: x[1])
            if k >= 0.8 * n:
                warnings.append(f"{s}: {k} segnali su {n} respinti per lo stesso motivo ({r})")

    return {"valid": not problems, "problems": problems, "warnings": warnings, "buy_hold": buy_hold}
