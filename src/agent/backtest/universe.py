"""Paniere com'era a luglio 2024, contro l'errore di sopravvivenza.

Le monete della configurazione (BTC, ETH, SOL, BNB, XRP, LINK) sono quelle che conosciamo oggi:
un backtest su di esse premia il senno di poi. Qui il paniere si sceglie come lo si sarebbe
scelto il 1 luglio 2024, con una regola scritta prima di vedere i risultati:

1. tutte le coppie spot in USDT presenti nell'archivio di Binance, comprese quelle poi tolte;
2. ordinate per volume scambiato in USDT a giugno 2024, il mese prima dell'inizio;
3. escluse le monete legate a una valuta o a un bene (prezzo quasi fermo: a giugno fra minimo e
   massimo meno del 5%), quelle che replicano un'altra moneta (WBTC, WBETH, BETH) o l'oro (PAXG),
   e i vecchi token a leva (UP, DOWN, BULL, BEAR);
4. solo monete gia quotate prima dello storico di riscaldamento (mese intero di dati a dicembre
   2023), perche anche dal vivo una moneta senza storico non darebbe segnali;
5. per ogni strategia, le prime N, con N il numero di monete che ha in configurazione; per la
   strategia B solo monete con il future perpetuo (serve il funding).

Il risultato si scrive in data/backtest/paniere-2024-07.json e nel report.
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from calendar import monthrange
from datetime import date
from decimal import Decimal
from pathlib import Path

from .data import ARCHIVE, LISTING, Remote, _rows, check_url, download

log = logging.getLogger(__name__)

RANK_MONTH = date(2024, 6, 1)        # volumi del mese prima dell'inizio
LISTED_MONTH = date(2023, 12, 1)     # quotata per tutto questo mese: storico sufficiente
EXCLUDED = {"WBTC", "WBETH", "BETH", "PAXG"}
LEVERAGED = re.compile(r".+(UP|DOWN|BULL|BEAR)$")
MIN_RANGE = Decimal("1.05")          # meno del 5% fra minimo e massimo in un mese: moneta agganciata
NEEDS_PERP = {"funding_squeeze"}


async def list_symbols(client, prefix: str = "data/spot/monthly/klines/") -> list[str]:
    """Coppie spot presenti nell'archivio, anche quelle tolte dopo (pagine da 1000)."""
    out, marker = [], ""
    ns = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
    while True:
        r = await client.get(check_url(LISTING + (f"&marker={marker}" if marker else "")))
        r.raise_for_status()
        root = ET.fromstring(r.text)
        names = [p.text for p in root.findall("s3:CommonPrefixes/s3:Prefix", ns)]
        out += [n.removeprefix(prefix).strip("/") for n in names]
        if root.findtext("s3:IsTruncated", default="false", namespaces=ns) != "true" or not names:
            return out
        marker = root.findtext("s3:NextMarker", default="", namespaces=ns) or names[-1]


def _daily(root: Path, symbol: str, m: date) -> Remote:
    url = f"{ARCHIVE}/spot/monthly/klines/{symbol}/1d/{symbol}-1d-{m:%Y-%m}.zip"
    return Remote(url, root / url.removeprefix(ARCHIVE + "/"), optional=True)


def _perp(root: Path, base: str, m: date) -> Remote:
    url = f"{ARCHIVE}/futures/um/monthly/fundingRate/{base}USDT/{base}USDT-fundingRate-{m:%Y-%m}.zip"
    return Remote(url, root / url.removeprefix(ARCHIVE + "/"), optional=True)


def candidates(symbols: list[str]) -> list[str]:
    """Basi delle coppie in USDT, senza esclusi e token a leva."""
    out = []
    for s in symbols:
        if not s.endswith("USDT") or len(s) <= 4:
            continue
        base = s[:-4]
        if base in EXCLUDED or LEVERAGED.fullmatch(base):
            continue
        out.append(base)
    return sorted(set(out))


def rank(root: Path, bases: list[str]) -> list[dict]:
    """Classifica di giugno 2024 dai file gia scaricati, con il motivo di ogni esclusione."""
    rows = []
    days_listed = monthrange(LISTED_MONTH.year, LISTED_MONTH.month)[1]
    for b in bases:
        june, listed = _daily(root, f"{b}USDT", RANK_MONTH), _daily(root, f"{b}USDT", LISTED_MONTH)
        if not june.path.exists():
            continue  # non scambiata a giugno 2024
        k = list(_rows(june.path))
        volume = sum((Decimal(r[7]) for r in k), Decimal(0))
        lo, hi = min(Decimal(r[3]) for r in k), max(Decimal(r[2]) for r in k)
        note = ""
        if lo <= 0 or hi / lo < MIN_RANGE:
            note = "prezzo agganciato a una valuta o a un bene"
        elif not listed.path.exists() or len(list(_rows(listed.path))) < days_listed:
            note = "quotata da troppo poco"
        rows.append({"base": b, "volume": float(volume), "excluded": note})
    rows.sort(key=lambda r: -r["volume"])
    return rows


async def point_in_time(root: Path, wanted: dict[str, int], client=None,
                        progress: Callable[[int, int], None] = lambda a, b: None) -> dict:
    """Paniere di ogni strategia com'era a luglio 2024. wanted: strategia -> numero di monete."""
    import httpx

    own = client is None
    client = client or httpx.AsyncClient(timeout=60, follow_redirects=False)
    try:
        bases = candidates(await list_symbols(client))
        files = [f for b in bases for f in (_daily(root, f"{b}USDT", RANK_MONTH), _daily(root, f"{b}USDT", LISTED_MONTH))]
        print(f"Paniere di luglio 2024 (solo la prima volta, qualche minuto): controllo {len(bases)} monete")
        await download(files, progress, client=client)
        table = rank(root, bases)
        eligible = [r["base"] for r in table if not r["excluded"]]
        perps = [_perp(root, b, RANK_MONTH) for b in eligible[:3 * max(wanted.values(), default=0)]]
        await download(perps, progress, client=client)
        has_perp = {f.url.split("/fundingRate/")[1].split("USDT/")[0] for f in perps if f.path.exists()}
    finally:
        if own:
            await client.aclose()
    out = {}
    for name, n in wanted.items():
        pool = [b for b in eligible if name not in NEEDS_PERP or b in has_perp]
        out[name] = [f"{b}/USDT" for b in pool[:n]]
    return {"rule_month": RANK_MONTH.isoformat(), "strategies": out, "top": table[:20]}


def apply(cfg, baskets: dict[str, list[str]]):
    """Configurazione con le monete del paniere al posto di quelle di oggi (solo per il backtest)."""
    from dataclasses import replace

    strategies = {name: replace(sc, symbols=tuple(baskets.get(name, sc.symbols))) for name, sc in cfg.strategies.items()}
    return replace(cfg, strategies=strategies)
