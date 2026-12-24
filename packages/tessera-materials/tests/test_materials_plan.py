from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
import tessera_materials as materials
from pydantic import ValidationError
from tessera_materials.objectives import TEMPLATES
from tessera_materials.vocabulary import METRICS, is_chemical_system

ROOT = Path(materials.__file__).parent


def test_the_shipped_schema_and_example_match_the_model():
    schema = json.loads((ROOT / "experiment.schema.json").read_text(encoding="utf-8"))
    assert schema == materials.experiment_json_schema()
    raw = json.loads((ROOT / "example_experiment.json").read_text(encoding="utf-8"))
    assert materials.validate_experiment(raw) == raw
    assert raw["status"] == "EXAMPLE" and raw["status_note"].startswith("EXAMPLE ONLY")


def test_a_locked_plan_is_accepted_and_stable(locked_plan):
    plan = locked_plan()
    assert materials.validate_experiment(plan) == plan
    del plan["sibling_packages"]
    assert "sibling_packages" not in materials.validate_experiment(plan)


def _set(path, value):
    def change(plan):
        target = plan
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return change


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_set(["cascade", "spec_digest"], "0" * 64), "placeholder digest: cascade_spec"),
        (_set(["hazard_screen", "policy_digest"], "0" * 64), "hazard_screen_policy"),
        (_set(["sealed_holdout"], {"description": "x"}), "LOCKED plan must pin"),
        (_set(["sealed_holdout", "seal_waiver"], "x"), "not both"),
        (_set(["sealed_holdout", "snapshot", "digest"], "3" * 64), "also pinned"),
        (_set(["sealed_holdout"], {"description": "x", "claim_scope": "a"}), "claim_scope"),
        (_set(["reference_set", "dated"], "2026-02-30"), "dated"),
        (_set(["reference_set", "digest"], "xyz"), "digest"),
        (_set(["split_policy", "disjoint_by"], ["chemical_system"]), "disjoint_by"),
        (_set(["split_policy", "partitions"], ["train", "sealed_holdout"]), "partitions"),
        (_set(["required_checks"], ["kill_rule"]), "required_checks"),
        (_set(["metric_categories"], ["materials.working_capacity"]), "omits"),
        (_set(["metric_categories"], ["trading.rank_ic"]), "unknown metric"),
        (_set(["sibling_packages", "numpy"], {"version": "1", "digest": "4" * 64}), "sibling"),
        (_set(["surprise"], 1), "surprise"),
        (_set(["module_id"], "tessera.trading"), "module_id"),
    ],
)
def test_bad_plans_are_refused(locked_plan, change, message):
    plan = copy.deepcopy(locked_plan())
    change(plan)
    with pytest.raises(ValidationError, match=message):
        materials.validate_experiment(plan)


@pytest.mark.parametrize(
    "field",
    ["cascade", "split_policy", "objective", "hazard_screen", "reference_set", "sealed_holdout"],
)
def test_every_part_of_a_plan_is_required(locked_plan, field):
    plan = locked_plan()
    del plan[field]
    with pytest.raises(ValidationError):
        materials.validate_experiment(plan)


def test_templates_use_only_known_metrics():
    assert set(TEMPLATES) == {
        "gas_adsorption_capture",
        "thermodynamic_discovery",
        "synthesizable_framework",
    }
    for template in TEMPLATES.values():
        assert set(template.metrics) <= set(METRICS)
        assert len(set(template.metrics)) == len(template.metrics)
        assert "materials.hazard_screen_pass" in {c.metric for c in template.constraints}
    lead = TEMPLATES["thermodynamic_discovery"].objectives[0]
    assert (lead.unit, lead.direction) == ("eV/atom", "minimize")


def _objective(locked_plan, **changes):
    return copy.deepcopy(locked_plan()["objective"]) | changes


@pytest.mark.parametrize(
    ("index", "changes", "message"),
    [
        (0, {"comparison": "ge"}, "must be bounded with le"),
        (0, {"unit": "meV/atom"}, "in eV/atom"),
        (1, {"bound": 1.5}, "cannot take"),
        (1, {"bound": float("nan")}, "finite"),
        (2, {"bound": 0.9}, "bounded at 1"),
        (0, {"metric": "materials.novelty_rate"}, "exactly one bound"),
        (0, {"metric": "materials.structural_validity"}, "exactly one bound"),
    ],
)
def test_constraint_bounds_follow_the_template(locked_plan, index, changes, message):
    objective = _objective(locked_plan)
    objective["constraints"][index] |= changes
    with pytest.raises(ValidationError, match=message):
        materials.PlannedObjective.model_validate(objective)


def test_adsorption_conditions_are_required_only_where_they_mean_something(locked_plan):
    objective = _objective(locked_plan)
    conditions = objective.pop("adsorption_conditions")
    with pytest.raises(ValidationError, match="needs adsorption_conditions"):
        materials.PlannedObjective.model_validate(objective)
    objective |= {"template": "thermodynamic_discovery"}
    objective["constraints"] = objective["constraints"][1:]
    materials.PlannedObjective.model_validate(objective)
    with pytest.raises(ValidationError, match="takes no adsorption_conditions"):
        materials.PlannedObjective.model_validate(objective | {"adsorption_conditions": conditions})


def test_chemical_system_names():
    assert is_chemical_system("C-O-Zn") and is_chemical_system("Fe")
    for bad in ("", "Zn-O", "O-O", "C-Xx", "c-o", "C--O", " C-O"):
        assert not is_chemical_system(bad)
