"""The module contract, run through core's real registry, plan seals and experiment checks."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys

import pytest
import tessera_materials as materials

from tessera_control import research_modules
from tessera_control.evaluation_models import registered_metric_categories
from tessera_control.plan_seals import plan_sealed_digests, plan_sealed_windows, plan_seals
from tessera_control.research_checks import KNOWN_CHECKS, verifiable_checks
from tessera_control.research_experiments import (
    create_experiment_definition_schema,
    validate_experiment_content,
)
from tessera_control.research_module_state import validate_module_config
from tessera_control.research_modules import (
    InstanceConfigRefused,
    content_pins,
    discover_all,
    discover_installed,
    instance_config_refusal,
    load_plugin,
    register_module,
    unregister_module,
)

REF = "rexp_" + "a" * 32 + "@" + "b" * 64


def config_for(plan, **changes):
    return {
        "experiment_ref": REF,
        "hazard_screen_policy": plan["hazard_screen"],
        "reference_set": plan["reference_set"],
        **changes,
    }


def resolver(plan):
    def resolve(experiment_id, digest, namespace):
        assert (f"{experiment_id}@{digest}", namespace) == (REF, "materials")
        return plan

    return resolve


def test_manifest():
    manifest = materials.manifest()
    assert (manifest.module_id, manifest.domain) == ("tessera.materials", "materials")
    assert {entry.name for entry in manifest.metric_vocabulary} == {
        "materials.energy_above_hull",
        "materials.adsorption_uptake",
        "materials.adsorption_selectivity",
        "materials.working_capacity",
        "materials.synthesis_phase_match",
        "materials.structural_validity",
        "materials.novelty_rate",
        "materials.hazard_screen_pass",
    }
    assert all(entry.unit for entry in manifest.metric_vocabulary)


def test_every_required_check_is_one_core_can_verify():
    import tessera_control.research_experiment_checks  # noqa: F401 - registers the verifiers

    assert set(materials.REQUIRED_CHECKS) <= set(verifiable_checks())


def test_core_accepts_the_manifest_as_declared():
    declared = materials.manifest()
    assert set(declared.required_checks) <= set(KNOWN_CHECKS)
    # Core has no group-disjoint split kind, so the manifest must not claim the interface.
    assert "SplitPolicy" not in declared.interfaces
    assert materials.SplitPolicy().kind not in research_modules.SPLIT_POLICY_KINDS
    effective, model = research_modules.effective_manifest(materials)
    assert effective.required_checks == declared.required_checks
    assert model is materials.MaterialsModuleConfig


def test_discovery_and_registration_touch_only_the_materials_namespace(installed):
    assert [item["broken"] for item in discover_all()] == [None]
    (item,) = discover_installed()
    assert item["plugin_name"] == "materials"
    before, guard = registered_metric_categories(), research_modules._guard_snapshot()
    recorded = load_plugin("materials")
    assert recorded.digest == item["digest"]
    added = set(registered_metric_categories()) - set(before)
    assert added == set(recorded.categories) == set(materials.METRICS)
    assert all(name.startswith("materials.") for name in added)
    assert research_modules._guard_snapshot() == guard
    assert load_plugin("materials") is recorded
    with pytest.raises(ValueError, match="already registered"):
        register_module(materials)
    unregister_module("tessera.materials")
    assert registered_metric_categories() == before


def test_the_digest_covers_config_and_every_packaged_file(clean_registry):
    recorded = register_module(materials)
    pins = recorded.manifest.content_pins
    assert pins == content_pins(materials)
    assert {"hazard.py", "splits.py", "experiment.schema.json", "example_experiment.json"} <= set(
        pins
    )
    assert recorded.manifest.config_schema == materials.MaterialsModuleConfig.model_json_schema()


def test_core_accepts_the_config_and_runs_the_instance_hook(locked_plan):
    plan = locked_plan()
    canonical, digest = validate_module_config(materials.config_model(), config_for(plan))
    assert canonical["split_policy"]["kind"] == "group_disjoint_holdout"
    assert validate_module_config(materials.config_model(), canonical) == (canonical, digest)
    materials.validate_instance_config(canonical, resolve=resolver(plan))
    for missing in ("experiment_ref", "hazard_screen_policy", "reference_set"):
        short = {key: value for key, value in canonical.items() if key != missing}
        with pytest.raises(ValueError):
            validate_module_config(materials.config_model(), short)


def test_the_instance_hook_refuses_unlocked_or_mismatched_plans(locked_plan):
    plan = locked_plan()
    config = config_for(plan)
    other_hazard = plan["hazard_screen"] | {"policy_version": "2"}
    other_set = plan["reference_set"] | {"version": "2"}
    cases = [
        (config, materials.example_experiment(), "plan_status_example"),
        (config, locked_plan(status="DRAFT"), "plan_status_not_locked"),
        (config | {"hazard_screen_policy": other_hazard}, plan, "plan_hazard_screen_mismatch"),
        (config | {"reference_set": other_set}, plan, "plan_reference_set_mismatch"),
    ]
    for value, extension, code in cases:
        with pytest.raises(InstanceConfigRefused) as caught:
            materials.validate_instance_config(value, resolve=resolver(extension))
        assert caught.value.code == code
    with pytest.raises(ValueError):
        materials.load_experiment(None)


def _database(*extensions):
    db = sqlite3.connect(":memory:")
    create_experiment_definition_schema(db)
    now = "2026-01-01T00:00:00Z"
    for number, extension in enumerate(extensions):
        experiment_id = "rexp_" + f"{number:032x}"
        db.execute(
            "INSERT INTO experiment_definitions VALUES (?, 'plan', 't', 'org_local', ?, 'p')",
            (experiment_id, now),
        )
        content = {"kind": "plan", "title": "t", "extensions": {"materials": extension}}
        db.execute(
            """INSERT INTO experiment_definition_versions
            (id, experiment_id, version, status, content_json, content_digest, proposal_digest,
             created_at, created_by, created_org_id, decided_at)
            VALUES (?,?,1,'locked',?,?,?,?,'p','org_local',?)""",
            (f"rexver_{number:032x}", experiment_id, json.dumps(content), "c" * 64, "c" * 64)
            + (now, now),
        )
    return db


def test_core_reads_the_plan_seal(installed, locked_plan):
    waived = locked_plan(
        sealed_holdout={"description": "Synthetic.", "seal_waiver": "No holdout is claimed."}
    )
    db = _database(locked_plan(), waived)
    (seal,) = plan_seals(db)
    assert (seal.module_id, seal.snapshot_id, seal.digest) == (
        "tessera.materials",
        "snap_example",
        "5" * 64,
    )
    assert plan_sealed_windows(db) == []


def test_ordinary_pins_are_required_inputs_and_never_sealed(installed, locked_plan):
    # A sealed digest is refused as an input to every ordinary stage, so these must not be.
    plan = locked_plan()
    pins = materials.gate_pinned_inputs(config_for(plan), resolve=resolver(plan))
    assert pins == {
        "cascade_spec": "1" * 64,
        "hazard_screen_policy": "2" * 64,
        "reference_set": "3" * 64,
        "sibling:tessera-materials-structures": "4" * 64,
    }
    assert plan_sealed_digests(_database(plan)).isdisjoint(pins.values())


def test_the_seal_hook_fails_closed_on_an_invalid_plan():
    for bad in ({}, {"sealed_holdout": None}, None):
        with pytest.raises(ValueError):
            materials.plan_sealed_inputs(bad)


def test_core_validates_a_governed_experiment_with_the_extension(clean_registry, locked_plan):
    register_module(materials)
    content = {
        "kind": "plan",
        "title": "Do the selected frameworks beat the baseline?",
        "question": "Does the selection raise working capacity over the baseline?",
        "universe": "Synthetic candidates.",
        "dates": {"start": "2026-12-01", "end": "2026-12-31"},
        "comparison": "Against the baseline selection.",
        "statistic": "Difference in mean working capacity.",
        "test": "One-sided bootstrap.",
        "mid_test_event_rules": "None.",
        "void_day_rules": "None.",
        "evidence_class": "confirmatory",
        "what_a_pass_would_not_show": "That a candidate can be made.",
        "metric_categories": ["materials.working_capacity"],
        "kill_conditions": [
            {"metric": "materials.working_capacity", "comparison": "le", "threshold": 0.0}
        ],
        "extensions": {"materials": locked_plan()},
    }
    value, digest = validate_experiment_content(content)
    # Reading the stored form again gives the same content.
    assert validate_experiment_content(value) == (value, digest)
    with pytest.raises(ValueError):
        validate_experiment_content(content | {"extensions": {"materials": {"status": "LOCKED"}}})


def test_the_instance_hook_reports_its_code_through_core(locked_plan, monkeypatch):
    from tessera_control import research_experiments

    monkeypatch.setattr(
        research_experiments,
        "locked_experiment_extension",
        lambda connection, *names: locked_plan(status="DRAFT"),
    )
    db = sqlite3.connect(":memory:")
    refusal = instance_config_refusal(materials, config_for(locked_plan()), db)
    assert refusal is not None and refusal[0] == "config_refused:plan_status_not_locked"


def test_importing_the_package_loads_no_simulator():
    code = (
        f"import sys; sys.path[:0] = {sys.path!r}; import tessera_materials;"
        "heavy = {'pymatgen', 'ase', 'jax', 'torch', 'scipy', 'numpy'};"
        "print(sorted(heavy & set(sys.modules)))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"
