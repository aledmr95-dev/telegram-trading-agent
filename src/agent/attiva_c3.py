"""Mette C3 (C3-v1) su carta accanto a C1, con 10.000 virtuali ciascuna: attiva_c3.bat, una volta.

C3-v1 ha superato le soglie di sviluppo (backtest del 15/12/2026, 8 controlli su 8); l'esame e su carta, almeno
3 mesi, con la regola scritta prima nel registro prove ([esame_carta_c3]). Decisione di Alessandro del 15/12/2026:
C1 e C3 insieme, 10.000 ciascuna, come due conti separati.

Cosa fa in config.toml (copia di prima in config.toml.prima-di-c3-<data>):
- [portfolio]: initial_equity = "20000" e separate_accounts = true (tetti, pause e limiti di perdita per conto);
- budget 0,5 a trend_cassa (C1) e a paniere_rotture (C3), zero alle altre (solo uscite);
- aggiunge [strategies.paniere_rotture] se manca: paniere = true (monete scelte ogni giorno), symbols vuoto,
  max_positions 50 (nel backtest nessun limite: le monete uscite dal paniere tengono la posizione fino allo stop).
Poi controlla che la configurazione nuova si legga e che dal vivo aprano solo C1 e C3.

Il capitale cambia (da 10.000 a 20.000): si riparte con un registro eventi nuovo. Quello di prima si sposta in
data/prima-di-c3-<data>/, solo ad agente spento e senza posizioni aperte; altrimenti non cambia nulla e lo dice.
"""

from __future__ import annotations

import re
import shutil
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path

from .attiva_c1 import fresh_start, open_positions

C1, C3 = "trend_cassa", "paniere_rotture"
CAPITAL = "20000"
BLOCK = """
[strategies.paniere_rotture]
# Candidato 3 (C3-v1, registro prove): superate le soglie di sviluppo; su carta dal 2026-12, accanto a C1, con un
# conto separato di 10.000. Monete: il paniere a rotazione (le 10 con il volume mediano a 30 giorni piu alto).
budget = "0.5"
max_positions = 50
symbols = []
paniere = true
"""
_SECTION = re.compile(r"^\s*\[([A-Za-z0-9_.]+)\]\s*(#.*)?$")
_HEADER = re.compile(r"^\s*\[")
_BUDGET = re.compile(r"^(\s*)budget\s*=.*$")
_EQUITY = re.compile(r"^(\s*)initial_equity\s*=.*$")
_SEPARATE = re.compile(r"^\s*separate_accounts\s*=.*$")


def edit(text: str) -> str:
    """config.toml con 20.000 in conti separati, C1 e C3 al 50%, le altre a zero."""
    out, current = [], None
    for line in text.splitlines():
        m = _SECTION.match(line)
        if m:
            current = m.group(1)
        elif _HEADER.match(line):
            current = None
        if current == "portfolio" and _SEPARATE.match(line):
            continue  # si riscrive sotto initial_equity
        e = _EQUITY.match(line)
        if current == "portfolio" and e:
            out.append(f'{e.group(1)}initial_equity = "{CAPITAL}"')
            out.append(f"{e.group(1)}separate_accounts = true   # C1 e C3 su carta, 10.000 ciascuna (conti separati)")
            continue
        b = _BUDGET.match(line)
        if current is not None and current.startswith("strategies.") and b:
            name = current.split(".", 1)[1]
            if name in (C1, C3):
                line = f'{b.group(1)}budget = "0.5"'
            else:
                line = f'{b.group(1)}budget = "0"  # spenta: solo uscite (C1 e C3 su carta)'
        out.append(line)
    new = "\n".join(out) + "\n"
    if not any((m := _SECTION.match(x)) and m.group(1) == f"strategies.{C3}" for x in text.splitlines()):
        new += BLOCK
    return new


def check(text: str) -> list[str]:
    """Strategie che partono dal vivo con la configurazione nuova: aprono solo C1 e C3, 10.000 ciascuna."""
    from .config import parse_config
    from .main import build_strategies

    cfg = parse_config(tomllib.loads(text))
    built = build_strategies(cfg, live=True)
    opening = sorted(s.name for s in built if not getattr(s, "exit_only", False))
    if opening != sorted([C1, C3]):
        raise ValueError(f"dal vivo aprirebbero {opening or 'nessuna strategia'}, non C1 e C3")
    if not cfg.separate_accounts or cfg.initial_equity != 20000:
        raise ValueError("servono 20.000 e i conti separati")
    for name in (C1, C3):
        if cfg.strategies[name].budget * cfg.initial_equity != 10000:
            raise ValueError(f"{name} deve avere 10.000")
    if cfg.strategies[C1].max_positions != 2 or not cfg.strategies[C3].rotating:
        raise ValueError("C1 con 2 posizioni e C3 con il paniere, come nei backtest")
    return [s.name for s in built]


def main(argv: list[str] | None = None) -> int:
    path = Path((argv or sys.argv[1:] or ["config/config.toml"])[0])
    if not path.exists():
        shutil.copyfile(Path("config/config.example.toml"), path)
        print(f"Creata {path} dai valori predefiniti.")
    old = path.read_text(encoding="utf-8")
    new = edit(old)
    try:
        names = check(new)
    except Exception as exc:  # noqa: BLE001 - qualunque problema: config.toml resta com'era
        print(f"Non riesco a preparare la configurazione ({exc}). config.toml non e stata cambiata.")
        return 1
    if new == old:
        print("C1 e C3 sono gia su carta: config.toml non cambia.")
        return 0
    from .instance_lock import AlreadyRunning, InstanceLock

    try:
        lock = InstanceLock().acquire()
    except AlreadyRunning:
        print("L'agente e acceso: chiudi la sua finestra e rilancia attiva_c3.bat. Non ho cambiato nulla.")
        return 1
    try:
        data = Path("data")
        try:
            still_open = open_positions(data / "events.sqlite3", old)
        except Exception as exc:  # noqa: BLE001 - senza saperlo non si sposta nulla
            print(f"Non riesco a leggere il registro eventi ({type(exc).__name__}: {exc}). Non ho cambiato nulla.")
            return 1
        if still_open:
            print(f"Ci sono ancora posizioni aperte: {', '.join(still_open)}. La partenza pulita aspetta che si "
                  "chiudano: riavvia l'agente con avvia.bat e rilancia attiva_c3.bat piu avanti. Non ho cambiato nulla.")
            return 1
        stamp = f"{datetime.now(UTC):%Y%m%d-%H%M%S}"
        backup = path.with_name(f"{path.name}.prima-di-c3-{stamp}")
        shutil.copyfile(path, backup)
        path.write_text(new, encoding="utf-8")
        try:
            moved = fresh_start(data, stamp, "prima-di-c3")
        except Exception as exc:  # noqa: BLE001 - senza partenza pulita resta tutto com'era
            path.write_text(old, encoding="utf-8")
            print(f"Non riesco a spostare il registro eventi ({type(exc).__name__}: {exc}). "
                  "Ho rimesso config.toml com'era: non e cambiato nulla.")
            return 1
    finally:
        lock.release()
    print(f"Fatto. Copia della configurazione di prima: {backup.name}")
    if moved is not None:
        print(f"Partenza pulita: il registro di prima e in {moved}.")
    print(f"Strategie dal vivo: {', '.join(names)} (aprono solo {C1} e {C3}, 10.000 ciascuna; le altre solo uscite).")
    print("Riavvia l'agente con avvia.bat. Al primo avvio C3 scarica lo storico di tutte le monete (qualche minuto);")
    print("poi ogni giorno prepara il paniere alle 00:01 UTC e decide alle 00:05 UTC (01:05 in Italia), come C1.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
