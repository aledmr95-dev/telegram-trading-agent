"""Mette il candidato 1 (C1-v1) su carta nell'agente dal vivo: attiva_c1.bat, una volta.

C1-v1 ha superato le soglie di sviluppo (corsa 2) e i mesi tenuti da parte (verdetto finale del 9/12/2026). E stato
provato da solo, con tutto il capitale della strategia: per provarlo su carta come e stato provato, config.toml
gli da tutto il budget e le altre strategie restano elencate con budget zero (spente nel codice: solo le uscite
delle posizioni gia aperte). Capitale solo virtuale, nessun ordine reale.

Cosa fa: copia config.toml in config.toml.prima-di-c1-<data>, cambia solo le righe `budget` delle strategie
elencate e aggiunge [strategies.trend_cassa] se manca, poi controlla che la configurazione nuova si legga e che C1
parta davvero dal vivo. Se qualcosa non torna non scrive nulla.
"""

from __future__ import annotations

import re
import shutil
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path

C1 = "trend_cassa"
BLOCK = """
[strategies.trend_cassa]
# Candidato 1 (C1-v1, registro prove): superate le soglie di sviluppo e i mesi tenuti da parte; su carta dal
# 9/12/2026, da solo con tutto il capitale della strategia, come nel backtest. Monete registrate: BTC ed ETH.
budget = "1"
max_positions = 2
symbols = ["BTC", "ETH"]
"""
_SECTION = re.compile(r"^\s*\[strategies\.([A-Za-z0-9_]+)\]\s*(#.*)?$")
_HEADER = re.compile(r"^\s*\[")
_BUDGET = re.compile(r"^(\s*)budget\s*=.*$")


def edit(text: str) -> str:
    """config.toml con C1 al 100% e le altre strategie a budget zero. Tocca solo le righe budget."""
    out, current = [], None
    for line in text.splitlines():
        m = _SECTION.match(line)
        if m:
            current = m.group(1)
        elif _HEADER.match(line):
            current = None
        b = _BUDGET.match(line)
        if current is not None and b:
            if current == C1:
                line = f'{b.group(1)}budget = "1"'
            else:
                line = f'{b.group(1)}budget = "0"  # spenta dal 9/12/2026 (C1 su carta): solo uscite'
        out.append(line)
    new = "\n".join(out) + "\n"
    if not any((m := _SECTION.match(x)) and m.group(1) == C1 for x in text.splitlines()):
        new += BLOCK
    return new


def check(text: str) -> list[str]:
    """Strategie che partono dal vivo con la configurazione nuova (deve esserci C1 e nessun'altra che apre)."""
    from .config import parse_config
    from .main import build_strategies

    cfg = parse_config(tomllib.loads(text))
    built = build_strategies(cfg, live=True)
    opening = [s.name for s in built if not getattr(s, "exit_only", False)]
    if opening != [C1]:
        raise ValueError(f"dal vivo aprirebbero {opening or 'nessuna strategia'}, non solo {C1}")
    if cfg.strategies[C1].budget != 1:
        raise ValueError("C1 non ha tutto il budget")
    return [s.name for s in built]


def main(argv: list[str] | None = None) -> int:
    path = Path((argv or sys.argv[1:] or ["config/config.toml"])[0])
    if not path.exists():
        example = Path("config/config.example.toml")
        shutil.copyfile(example, path)
        print(f"Creata {path} dai valori predefiniti.")
    old = path.read_text(encoding="utf-8")
    new = edit(old)
    try:
        names = check(new)
    except Exception as exc:  # noqa: BLE001 - qualunque problema: config.toml resta com'era
        print(f"Non riesco a preparare la configurazione ({exc}). config.toml non e stata cambiata.")
        return 1
    if new == old:
        print("C1 e gia su carta: config.toml non cambia.")
        return 0
    backup = path.with_name(f"{path.name}.prima-di-c1-{datetime.now(UTC):%Y%m%d-%H%M%S}")
    shutil.copyfile(path, backup)
    path.write_text(new, encoding="utf-8")
    print(f"Fatto. Copia della configurazione di prima: {backup.name}")
    print(f"Strategie dal vivo: {', '.join(names)} (solo {C1} apre posizioni, le altre solo uscite).")
    print("Riavvia l'agente con avvia.bat: C1 decide ogni giorno alle 00:05 UTC (01:05 in Italia).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
