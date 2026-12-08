"""Registro prove: impronta di ogni prova congelata, per sapere quale esperimento ha girato davvero.

L'impronta copre tutto cio che decide il risultato: regole, parametri, universo, periodo di sviluppo,
soglie di sviluppo e dei mesi tenuti da parte, e il contenuto dei file che la prova usa (la strategia e
le sue dipendenze: serie giornaliere, indicatori, regole dei pesi). Le impronte approvate stanno in
`registro_impronte.toml`, che si allunga e non si riscrive: una prova cambiata e una prova nuova, con un
id nuovo. Unica eccezione, solo prima di qualsiasi corsa sul periodo intero: una revisione che tocca solo
cio che e comune a tutte le prove (file condivisi del motore, soglie, regole dei mesi tenuti da parte)
aggiunge una riga `id@rN` (campo `impronta = N` nella prova) e quella vecchia resta. Il nucleo della prova
(classe, regole, parametri, monete e il file della strategia) non puo cambiare in una revisione: i test lo
confrontano con valori scritti a mano al congelamento. Il backtest lento scrive l'impronta in ogni report e si rifiuta di girare se non coincide.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "registro_prove.toml"
BASELINE = ROOT / "registro_impronte.toml"


class RegistryError(RuntimeError):
    pass


def file_sha(path: str, root: Path = ROOT) -> str:
    return hashlib.sha256((root / path).read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def load(path: Path = REGISTRY) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def frozen(reg: dict) -> list[dict]:
    return [p for p in reg.get("prova", []) if p.get("congelata_il")]


def manifest(trial: dict, reg: dict, root: Path = ROOT) -> dict:
    """Tutto cio che definisce la prova, con il contenuto attuale dei suoi file."""
    return {
        "id": trial["id"], "strategia": trial.get("strategia"), "classe": trial.get("classe"),
        "monete": trial.get("monete"), "regole": trial.get("regole"), "parametri": trial.get("parametri"),
        "file": {p: file_sha(p, root) for p in sorted(trial.get("file", {}))},
        "periodo_sviluppo": reg.get("periodo_sviluppo"), "soglie_sviluppo": reg.get("soglie_sviluppo"),
        "mesi_tenuti_da_parte": reg.get("mesi_tenuti_da_parte"),
    }


def baseline_key(trial: dict) -> str:
    """Chiave in registro_impronte.toml: l'id, oppure id@rN dopo una revisione."""
    n = int(trial.get("impronta", 1))
    return trial["id"] if n == 1 else f"{trial['id']}@r{n}"


def own_file(trial: dict) -> str:
    """Il file della strategia (dalla classe): fa parte del nucleo."""
    module = trial["classe"].rsplit(".", 1)[0]
    return "src/" + module.replace(".", "/") + ".py"


def core_digest(trial: dict, root: Path = ROOT) -> str:
    """Impronta del nucleo: cio che una revisione non puo toccare."""
    core = {"id": trial["id"], "strategia": trial.get("strategia"), "classe": trial.get("classe"),
            "monete": trial.get("monete"), "regole": trial.get("regole"), "parametri": trial.get("parametri"),
            "file_strategia": file_sha(own_file(trial), root)}
    return hashlib.sha256(json.dumps(core, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def digest(trial: dict, reg: dict, root: Path = ROOT) -> str:
    text = json.dumps(manifest(trial, reg, root), sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def check(trial_id: str, reg_path: Path = REGISTRY, base_path: Path = BASELINE, root: Path = ROOT) -> str:
    """Impronta della prova, se e congelata, i suoi file non sono cambiati e coincide con quella approvata."""
    reg = load(reg_path)
    trial = next((p for p in frozen(reg) if p["id"] == trial_id), None)
    if trial is None:
        raise RegistryError(f"{trial_id}: prova non congelata nel registro")
    for path, sha in trial.get("file", {}).items():
        if file_sha(path, root) != sha:
            raise RegistryError(f"{trial_id}: {path} e cambiato dopo il congelamento (serve una prova nuova)")
    base = tomllib.loads(base_path.read_text(encoding="utf-8")) if base_path.exists() else {}
    now = digest(trial, reg, root)
    if base.get(baseline_key(trial)) != now:
        raise RegistryError(f"{trial_id}: la prova non coincide con quella approvata (registro_impronte.toml, "
                            f"{baseline_key(trial)})")
    return now
