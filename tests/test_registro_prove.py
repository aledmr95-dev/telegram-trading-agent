"""Il registro prove e il codice dicono la stessa cosa: una prova congelata non cambia di nascosto."""
import dataclasses
import hashlib
import importlib
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = tomllib.loads((ROOT / "registro_prove.toml").read_text(encoding="utf-8"))
FROZEN = [p for p in REGISTRY["prova"] if p.get("congelata_il")]


def _sha(path: str) -> str:
    return hashlib.sha256((ROOT / path).read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _class(dotted: str):
    module, name = dotted.rsplit(".", 1)
    return getattr(importlib.import_module(module), name)


def test_both_candidates_are_frozen_before_any_run():
    assert {p["id"] for p in FROZEN} == {"C1-v1", "A-v2"}
    assert all(p["stato"].startswith("congelata") for p in FROZEN)


def test_frozen_files_are_unchanged():
    for p in FROZEN:
        for path, digest in p["file"].items():
            assert _sha(path) == digest, f"{p['id']}: {path} e cambiato dopo il congelamento"


def test_code_parameters_match_the_registry():
    for p in FROZEN:
        cls = _class(p["classe"])
        assert (cls.name, cls.version) == (p["strategia"], p["id"])
        params = dataclasses.asdict(cls(tuple(f"{b}/USDT" for b in p["monete"])).p)
        as_text = {k: (list(v) if isinstance(v, tuple) else v if isinstance(v, int) else str(v))
                   for k, v in params.items()}
        assert as_text == p["parametri"], p["id"]


def test_new_attempts_within_budget():
    assert len(FROZEN) <= REGISTRY["budget"]["tentativi_nuovi_massimi"]


def test_every_frozen_trial_matches_its_approved_fingerprint():
    from agent import registry
    for p in FROZEN:
        registry.check(p["id"])  # file, regole, parametri, monete, periodo e soglie come approvati


def test_fingerprints_are_only_ever_added():
    base = tomllib.loads((ROOT / "registro_impronte.toml").read_text(encoding="utf-8"))
    assert set(base) <= {p["id"] for p in REGISTRY["prova"]}  # un id approvato non sparisce


def test_any_substantive_change_needs_a_new_trial_id(tmp_path):
    import pytest

    from agent import registry
    text = (ROOT / "registro_prove.toml").read_text(encoding="utf-8")
    for old, new in (("costi_bp_per_lato = [10, 25]", "costi_bp_per_lato = [10, 15]"),
                     ('monete = ["BTC", "ETH"]', 'monete = ["BTC"]'),
                     ('a_escluso = "2026-09-01"', 'a_escluso = "2027-01-01"')):
        assert old in text
        changed = tmp_path / "registro.toml"
        changed.write_text(text.replace(old, new), encoding="utf-8")
        with pytest.raises(registry.RegistryError):
            registry.check("C1-v1", reg_path=changed)
