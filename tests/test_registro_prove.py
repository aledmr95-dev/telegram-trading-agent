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
    assert {p["id"] for p in FROZEN} == {"C1-v1", "A-v2", "C5-v1", "C3-v1", "C6-v1", "C7-v1", "C9-v1", "C8-v1"}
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


# Valori scritti a mano: le prime impronte approvate (non si cancellano ne si riscrivono) e il nucleo di
# ogni prova al congelamento (classe, regole, parametri, monete, file della strategia).
FIRST_APPROVED = {"C1-v1": "935e9239601786c38a563b8e9e8996dee131dd07807e65a29dfaeff16033f066",
                  "A-v2": "9a22e6f82cb17e3b57b59d6f6a6f72a51f62d758310a1dde032142ee515f45da",
                  "C5-v1": "8a9701241422e8b10200ffcafe9a0ccd89635c0aa739e87834ef761e9ce05b03",
                  "C3-v1": "f981195a2dbd8fbbcdcb66d71a8dfcc0dddfc0b8b5336dae06423071e7dd8b45",
                  "C6-v1": "a554f842a3799675bcbd6fc55cd2294e780443f259292f0edc8920adb5f2a5d6",
                  "C7-v1": "4071629be84e57c5f87e2e5b56c00eafe7f8dc0b5bf10f82388db86ef0bbdf5b",
                  "C9-v1": "0dd85abc20c2d22d3390704ad6c86a99b86e6ac67df1dc95dd4c2a821b37d6e7",
                  "C8-v1": "908a197ffb117d732a13c946ff24ccfd4b2a02a59220571625be3bc5f377b533"}
CORE_AT_FREEZE = {"C1-v1": "ced6b098e3dde2293282a4e1d7dd492cc3561b9f4086ba9b226ab67dacb59d19",
                  "A-v2": "6d2ac599ae9bd09f6063374700e1f4b0c9881fe2f1edb3284826051602881795",
                  "C5-v1": "786a63f21d4f2b78fdb647cb59ec364d3deaa54edfc5f6eb565c1b43ae5b41fa",
                  "C3-v1": "7ef2918943a883c1e323f05268c67da0c0b3679075111173300928cac37310dd",
                  "C6-v1": "e51ec8bcc1d5a67ab27b79a61ba82ac0346a67fb46611bb7b8a6b6135f3f6c0e",
                  "C7-v1": "45c22ca9d5310ee47ad396a2f136d4019926d20f6a421b773aacf2e62e62b232",
                  "C9-v1": "8692667f4db7bc623b7ebc11e74e78bbb7bcf792431ddf94ce73b5dce14e2f6e",
                  "C8-v1": "35adc584e074b1229e939cfef46fc6c33bf2c47d569cc3c7773a4eb387109386"}


def test_fingerprints_are_only_ever_added():
    base = tomllib.loads((ROOT / "registro_impronte.toml").read_text(encoding="utf-8"))
    ids = {p["id"] for p in REGISTRY["prova"]}
    assert {k.split("@r")[0] for k in base} <= ids  # un id approvato non sparisce
    for key, value in FIRST_APPROVED.items():
        assert base.get(key) == value, f"{key}: la prima impronta approvata e stata tolta o riscritta"


def test_a_revision_keeps_the_core_and_its_own_line():
    from agent import registry
    base = tomllib.loads((ROOT / "registro_impronte.toml").read_text(encoding="utf-8"))
    for p in FROZEN:
        assert registry.core_digest(p) == CORE_AT_FREEZE[p["id"]], f"{p['id']}: il nucleo e cambiato"
        n = int(p.get("impronta", 1))
        assert all(f"{p['id']}@r{k}" in base for k in range(2, n + 1)), p["id"]  # nessuna revisione saltata
        if n > 1:
            assert p.get(f"revisione_{n}"), f"{p['id']}: la revisione {n} va spiegata nel registro"


def test_holdout_note_is_written_before_any_run():
    note = REGISTRY["mesi_tenuti_da_parte"]
    for key in ("gia_visti", "esame_pulito_per", "esame_meno_pulito_per", "se_vince_a_v2"):
        assert note.get(key), key


def test_walk_forward_threshold_in_code_matches_the_registry():
    from agent.backtest import slow
    s = REGISTRY["soglie_sviluppo"]
    assert (s["finestre_walk_forward"], s["finestre_vinte_minime"]) == (slow.WF_WINDOWS, slow.WF_MIN_WINS)
    assert "4 finestre su 7" in s["walk_forward"]
    years = range(int(REGISTRY["periodo_sviluppo"]["da"][:4]), int(REGISTRY["periodo_sviluppo"]["a_escluso"][:4]) + 1)
    assert len(years) == slow.WF_WINDOWS


def test_removing_the_walk_forward_threshold_breaks_the_fingerprint(tmp_path):
    import pytest

    from agent import registry
    text = (ROOT / "registro_prove.toml").read_text(encoding="utf-8")
    changed = tmp_path / "registro.toml"
    changed.write_text(text.replace("finestre_vinte_minime = 4", "finestre_vinte_minime = 3"), encoding="utf-8")
    with pytest.raises(registry.RegistryError):
        registry.check("C1-v1", reg_path=changed)
    old = tmp_path / "vecchio.toml"  # tornare alla riga di prima della revisione non basta
    old.write_text(text.replace("impronta = 3", "impronta = 2"), encoding="utf-8")
    with pytest.raises(registry.RegistryError):
        registry.check("C1-v1", reg_path=old)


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


DECIDED = {"quote": "USDT", "initial_equity": "10000",
           "mandate": {"total": "0.70", "major": "0.35", "other": "0.175", "majors": ["BTC", "ETH"],
                       "emergency_stop": "0.25", "threshold": "0.05", "portfolio_drawdown": "0.25"},
           "risk": {"risk_per_trade": "0.0075", "max_open_risk": "0.04", "daily_loss": "0.03", "weekly_loss": "0.06",
                    "portfolio_drawdown": "0.15", "strategy_drawdown": "0.10", "min_reward_cost_ratio": "6"}}


def test_decided_settings_are_written_by_hand_and_match_the_example_config():
    """Revisione PR 23 (N1): le impostazioni decise non si cambiano insieme a config.toml senza che un test lo dica."""
    import json
    from dataclasses import asdict

    from agent.config import load_config
    assert REGISTRY["impostazioni"] == DECIDED
    cfg = load_config(ROOT / "config" / "config.example.toml")
    effective = json.loads(json.dumps({"quote": cfg.quote, "initial_equity": cfg.initial_equity,
                                       "mandate": asdict(cfg.mandate), "risk": asdict(cfg.risk)}, default=str))
    assert effective == DECIDED


def test_candidate_5_is_counted_and_judged_only_with_30_trades():
    """Candidato 5: un tentativo in piu (budget da 3 a 4); sotto i 30 trade il backtest non giudica."""
    c5 = next(p for p in FROZEN if p["id"] == "C5-v1")
    assert REGISTRY["budget"]["tentativi_nuovi_massimi"] >= 4
    assert c5["trade_minimi"] == 30 and "meno di 30 trade" in c5["regole"] and "non giudicabile" in c5["regole"]
    assert "ombra" in c5["stato"]


def test_slow_backtest_runs_only_weight_candidates():
    """Il candidato 5 compra e vende a trade: il backtest lento a pesi non lo prende (il suo arriva dopo)."""
    from agent.backtest import slow
    assert [x["id"] for x in slow.frozen_candidates()] == ["C1-v1", "A-v2"]


def test_candidate_5_basket_rules_are_in_its_fingerprint():
    """Revisione PR 29: con monete = [] il paniere e la prova; le sue regole stanno in un file dell'impronta,
    e l'ombra usa proprio quelle."""
    from agent import shadow
    from agent.strategies import support_basket
    c5 = next(p for p in FROZEN if p["id"] == "C5-v1")
    assert c5["monete"] == [] and "src/agent/strategies/support_basket.py" in c5["file"]
    assert shadow.choose_basket is support_basket.choose_basket and shadow.candidates is support_basket.candidates
    assert (support_basket.BASKET_SIZE, support_basket.PREFILTER, support_basket.MIN_DAYS) == (10, 50, 61)


def test_candidate_3_basket_rules_are_in_its_fingerprint_and_the_budget_counts_it():
    """Candidato 3 (15/12/2026): paniere a rotazione nell'impronta, backtest con regole scritte prima, budget a 5."""
    from agent.strategies import breakout_basket, rotating_basket
    c3 = next(p for p in FROZEN if p["id"] == "C3-v1")
    assert REGISTRY["budget"]["tentativi_nuovi_massimi"] >= 5
    assert c3["monete"] == [] and "src/agent/strategies/rotating_basket.py" in c3["file"]
    assert "src/agent/weights.py" in c3["file"] and c3["trade_minimi"] == 30
    assert breakout_basket.ranking is rotating_basket.ranking
    assert (rotating_basket.BASKET_SIZE, rotating_basket.VOLUME_DAYS, rotating_basket.MIN_HISTORY_DAYS) == (10, 30, 365)
    assert REGISTRY["backtest_c3"]["dati"].startswith("candele giornaliere")


def test_candidate_6_is_a_short_with_its_own_backtest_and_the_budget_counts_it():
    """Candidato 6 (15/12/2026): short sui perpetui, fuori dal backtest lento spot; quinto tentativo."""
    from agent.strategies.trend_short import TrendShort
    c6 = next(p for p in FROZEN if p["id"] == "C6-v1")
    assert REGISTRY["budget"]["tentativi_nuovi_massimi"] >= 5
    assert c6["monete"] == ["BTC", "ETH"] and TrendShort.side == "short"
    assert "funding" in REGISTRY["backtest_c6"]["dati"] and "leva al massimo 1" in c6["regole"].lower()


def test_candidate_7_trades_retests_on_its_own_basket_and_fills_the_budget_of_6():
    """Candidato 7 (15/12/2026): retest dei livelli settimanali a 1 ora, paniere C3, calendario macro nell'impronta;
    Alessandro ha alzato il limite a 6 (settimo tentativo contando C9 dopo il limite a 8)."""
    from agent.backtest import slow
    from agent.strategies.weekly_retest import WeeklyRetest
    c7 = next(p for p in FROZEN if p["id"] == "C7-v1")
    assert REGISTRY["budget"]["tentativi_nuovi_massimi"] >= 6
    assert c7["monete"] == [] and WeeklyRetest.interval == "1h"
    for f in ("weekly_retest.py", "macro_calendar.py", "rotating_basket.py"):
        assert f"src/agent/strategies/{f}" in c7["file"]
    assert c7["trade_minimi"] == 30 and REGISTRY["backtest_c7"]["trade_minimi"] == 30
    assert "C7-v1" not in {p["id"] for p in slow.frozen_candidates()}


def test_candidate_9_trades_the_last_half_hour_of_btc_and_the_budget_is_8():
    """Candidato 9 (15/12/2026): ultima mezz'ora di BTC sul perpetuo, backtest con costi del perpetuo dichiarati;
    Alessandro ha alzato il limite a 8 (C9 e poi C8)."""
    from agent.backtest import slow
    from agent.strategies.last_half_hour import LastHalfHour
    c9 = next(p for p in FROZEN if p["id"] == "C9-v1")
    assert REGISTRY["budget"]["tentativi_nuovi_massimi"] == 8 and len(FROZEN) >= 7
    assert c9["monete"] == ["BTC"] and LastHalfHour.side == "both" and LastHalfHour.interval == "30m"
    assert list(c9["file"]) == ["src/agent/strategies/last_half_hour.py"] and c9["trade_minimi"] == 30
    assert "5 bp per lato" in REGISTRY["backtest_c9"]["costi"] and "raddoppiati" in REGISTRY["backtest_c9"]["costi"]
    assert "C9-v1" not in {p["id"] for p in slow.frozen_candidates()}


def test_candidate_8_is_a_carry_on_btc_and_eth_and_fills_the_budget_of_8():
    """Candidato 8 (16/12/2026): carry spot + perpetuo, backtest con i file gia usati; con lui il budget di 8 e pieno."""
    from agent.backtest import slow
    from agent.strategies.carry import Carry
    c8 = next(p for p in FROZEN if p["id"] == "C8-v1")
    assert REGISTRY["budget"]["tentativi_nuovi_massimi"] == 8 and len(FROZEN) == 8
    assert c8["monete"] == ["BTC", "ETH"] and Carry.side == "both" and c8["aperture_minime"] == 10
    assert list(c8["file"]) == ["src/agent/strategies/carry.py"]
    assert "perpetuo la meta" in REGISTRY["backtest_c8"]["costi"]
    assert "C8-v1" not in {p["id"] for p in slow.frozen_candidates()}
    for trial in ("C7-v1", "C9-v1"):
        assert next(p for p in FROZEN if p["id"] == trial)["stato"].startswith("congelata e scartata")
