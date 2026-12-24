"""Replay contracts, claims and plans."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

REPO = Path(__file__).resolve().parents[1]
for _src in sorted(REPO.glob("packages/tessera-worldsim*/src")):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

import tessera_worldsim as worldsim  # noqa: E402
from tessera_worldsim import (  # noqa: E402
    ExplicitWorld,
    LearnedRenderer,
    MetricEvidence,
    WorldSimClaim,
    WorldSimPlan,
    refusal_codes,
)

from tessera_control.plan_seals import _sealed_items  # noqa: E402
from tessera_control.research_experiments import validate_experiment_content  # noqa: E402
from tessera_control.research_modules import register_module, reset_modules  # noqa: E402

A, B, C, D = ("a" * 64, "b" * 64, "c" * 64, "d" * 64)
ACTIONS = [
    {"elapsed_seconds": 0, "kind": "camera_motion", "values": [0.0, 0.1]},
    {"elapsed_seconds": 0.5, "kind": "agent_motion", "values": [1.0]},
]
EXPLICIT = {"model_class": "explicit_world", "scene_digest": A, "scene_format": "usdz"}
RENDERER = {
    "model_class": "learned_renderer",
    "seed": 7,
    "input_frames": [A, B],
    "actions": ACTIONS,
    "model_digest": C,
}


def metric(name, value, threshold, reference=None):
    return {
        "kind": "metric",
        "metric": name,
        "value": value,
        "threshold": threshold,
        "samples": 10,
        "report_digest": D,
    } | ({"reference": {"kind": reference, "digest": B}} if reference else {})


def physics_check(scene=A, passed=True, checks=worldsim.REQUIRED_PHYSICS_CHECKS):
    return {
        "kind": "physics_check",
        "scene_digest": scene,
        "report_digest": D,
        "outcomes": [{"check": name, "passed": passed} for name in checks],
    }


PSNR = metric("worldsim.psnr", 45.0, 30.0)
TRAJECTORY = metric("worldsim.trajectory_error", 0.01, 0.05, "real_trajectory")


def claim(claim_type, world, *evidence):
    return WorldSimClaim.model_validate(
        {"claim_type": claim_type, "world": world, "evidence": list(evidence)}
    )


def refused(build, *args):
    with pytest.raises(ValidationError) as caught:
        build(*args)
    return refusal_codes(caught.value)


# -- replay ------------------------------------------------------------------------------


def test_explicit_world_replays_from_its_scene_digest():
    world = ExplicitWorld.model_validate(EXPLICIT)
    assert worldsim.replay_anchor(world) == {"model_class": "explicit_world", "scene_digest": A}
    other = ExplicitWorld.model_validate(EXPLICIT | {"scene_digest": B})
    assert worldsim.replay_mismatches(world, other) == ["scene_digest"]


@pytest.mark.parametrize("field", ["seed", "input_frames", "model_digest"])
def test_renderer_replay_needs_every_field(field):
    payload = {key: value for key, value in RENDERER.items() if key != field}
    assert refused(LearnedRenderer.model_validate, payload) == ["missing"]


def test_renderer_actions_are_a_sequence_a_digest_or_both():
    inline = LearnedRenderer.model_validate(RENDERER)
    digest = worldsim.actions_digest(inline.actions)
    bare = {key: value for key, value in RENDERER.items() if key != "actions"}
    pinned = LearnedRenderer.model_validate(bare | {"actions_digest": digest})
    assert worldsim.replay_digest(inline) == worldsim.replay_digest(pinned)
    LearnedRenderer.model_validate(RENDERER | {"actions_digest": digest})

    build = LearnedRenderer.model_validate
    assert refused(build, bare) == ["replay_actions_missing"]
    assert refused(build, RENDERER | {"actions_digest": A}) == ["replay_actions_mismatch"]
    assert refused(build, RENDERER | {"actions": ACTIONS[::-1]}) == ["replay_actions_unordered"]
    assert refused(build, RENDERER | {"input_frames": []}) == ["too_short"]


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"seed": 8}, "seed"),
        ({"input_frames": [B, A]}, "input_frames"),
        ({"actions": ACTIONS[:1]}, "actions_digest"),
        ({"model_digest": D}, "model_digest"),
        ({"model_context_digest": D}, "model_context_digest"),
    ],
)
def test_any_changed_renderer_input_is_another_replay(change, field):
    left = LearnedRenderer.model_validate(RENDERER)
    right = LearnedRenderer.model_validate(RENDERER | change)
    assert worldsim.replay_mismatches(left, right) == [field]
    assert worldsim.replay_digest(left) != worldsim.replay_digest(right)


def test_the_classes_do_not_share_anchors():
    assert "extra_forbidden" in refused(
        LearnedRenderer.model_validate, RENDERER | {"scene_digest": A}
    )
    assert refused(ExplicitWorld.model_validate, EXPLICIT | {"seed": 1}) == ["extra_forbidden"]
    left, right = ExplicitWorld(**EXPLICIT), LearnedRenderer.model_validate(RENDERER)
    assert worldsim.replay_mismatches(left, right) == ["model_class"]


# -- claims ------------------------------------------------------------------------------


@pytest.mark.parametrize("world", [EXPLICIT, RENDERER])
@pytest.mark.parametrize("claim_type", sorted(worldsim.PHYSICAL_CLAIMS))
@pytest.mark.parametrize("name", sorted(worldsim.VISUAL_ONLY_METRICS))
def test_visual_quality_never_supports_a_physical_claim(world, claim_type, name):
    # A real reference attached to a visual metric does not make it physical.
    evidence = metric(name, 0.9, 0.9, "real_trajectory")
    assert refused(claim, claim_type, world, evidence) == [
        "visual_quality_is_not_physical_evidence"
    ]


@pytest.mark.parametrize(
    "claim_type",
    [
        "visual_consistency",
        "long_horizon_stability",
        "action_controllability",
        "downstream_policy_value",
    ],
)
def test_visual_quality_supports_no_other_claim_either(claim_type):
    assert refused(claim, claim_type, RENDERER, PSNR) == ["claim_evidence_missing"]


def test_visual_metrics_beside_physical_evidence_are_context_only():
    claim("physical_accuracy", RENDERER, PSNR, TRAJECTORY)
    claim("physical_accuracy", RENDERER, metric("worldsim.psnr", 5.0, 30.0), TRAJECTORY)


@pytest.mark.parametrize("world", [EXPLICIT, RENDERER])
def test_physical_accuracy_needs_matching_real_reference_data(world):
    claim("physical_accuracy", world, TRAJECTORY)
    bare = metric("worldsim.trajectory_error", 0.01, 0.05)
    wrong = metric("worldsim.trajectory_error", 0.01, 0.05, "real_contact")
    for evidence in (bare, wrong):
        assert refused(claim, "physical_accuracy", world, evidence) == ["real_reference_required"]
    assert refused(claim, "physical_accuracy", world, physics_check()) == ["claim_evidence_missing"]


def test_every_supporting_metric_must_meet_its_threshold():
    failed = metric("worldsim.contact_agreement", 0.2, 0.9, "real_contact")
    assert refused(claim, "physical_accuracy", RENDERER, TRAJECTORY, failed) == [
        "claim_threshold_not_met"
    ]


def test_stability_claim_states_a_failure_horizon():
    drift = metric("worldsim.persistence_drift", 0.01, 0.1)
    assert refused(claim, "long_horizon_stability", RENDERER, drift) == ["failure_horizon_required"]
    claim("long_horizon_stability", RENDERER, drift, metric("worldsim.failure_horizon", 60, 30))


def test_explicit_world_stress_eligibility_needs_a_passing_check_of_that_scene():
    kind = "robotics_stress_scene_eligibility"
    claim(kind, EXPLICIT, physics_check())
    assert refused(claim, kind, EXPLICIT, TRAJECTORY) == ["physics_check_required"]
    assert refused(claim, kind, EXPLICIT, physics_check(scene=B)) == [
        "physics_check_scene_mismatch"
    ]
    partial = physics_check(checks=worldsim.REQUIRED_PHYSICS_CHECKS[:-1])
    for evidence in (physics_check(passed=False), partial):
        assert refused(claim, kind, EXPLICIT, evidence) == ["physics_check_not_passed"]


def test_renderer_is_visual_variation_only_until_physics_is_shown():
    world = LearnedRenderer.model_validate(RENDERER)
    evidence = [MetricEvidence.model_validate(item) for item in (PSNR, TRAJECTORY)]
    assert worldsim.permitted_robotics_use(world) == "visual_variation_only"
    assert worldsim.permitted_robotics_use(world, evidence[:1]) == "visual_variation_only"
    assert worldsim.permitted_robotics_use(world, evidence) == "physics_stress_scene"
    assert refused(claim, "robotics_stress_scene_eligibility", RENDERER, physics_check()) == [
        "claim_evidence_missing"
    ]
    scene = ExplicitWorld(**EXPLICIT)
    assert worldsim.permitted_robotics_use(scene) == "physics_scene_after_checks"


def test_metric_evidence_is_known_finite_and_in_range():
    build = MetricEvidence.model_validate
    assert refused(build, metric("worldsim.nope", 1, 1)) == ["metric_unknown"]
    assert refused(build, metric("worldsim.ssim", 1.5, 0.9)) == ["metric_out_of_range"]
    assert refused(build, metric("worldsim.psnr", float("nan"), 1)) == ["finite_number"]


# -- plans -------------------------------------------------------------------------------


def renderer_plan(**changes):
    return {
        "format": worldsim.PLAN_FORMAT,
        "model_class": "learned_renderer",
        "worlds": [RENDERER | {"input_frames": [A]}],
        "batteries": [
            {
                "battery": "long_horizon_stability",
                "metrics": [{"metric": "worldsim.failure_horizon", "threshold": 30}],
            },
            {
                "battery": "physical_accuracy",
                "metrics": [{"metric": "worldsim.trajectory_error", "threshold": 0.05}],
                "references": ["tracks"],
            },
            {
                "battery": "downstream_value",
                "metrics": [{"metric": "worldsim.downstream_success_delta", "threshold": 0.1}],
                "references": ["tasks"],
            },
        ],
        "reference_pins": [
            pin("tracks", "real_trajectory", B, False),
            pin("tasks", "real_task", D, True),
        ],
        "intended_claims": ["physical_accuracy", "downstream_policy_value"],
    } | changes


def pin(name, kind, digest, sealed):
    return {
        "name": name,
        "kind": kind,
        "snapshot_id": f"snap_{name}",
        "digest": digest,
        "sealed": sealed,
    }


EXPERIMENT_TEXT = (
    "question",
    "universe",
    "comparison",
    "statistic",
    "test",
    "mid_test_event_rules",
    "void_day_rules",
    "evidence_class",
    "what_a_pass_would_not_show",
)


def test_plan_seals_survive_the_core_round_trip():
    reset_modules()
    try:
        register_module(worldsim)
        content, _ = validate_experiment_content(
            {
                "kind": "plan",
                "title": "World plan",
                "dates": {"start": "2030-01-01", "end": "2030-01-31"},
                "metric_categories": ["worldsim.failure_horizon"],
                **dict.fromkeys(EXPERIMENT_TEXT, "Synthetic."),
                "extensions": {"worldsim": renderer_plan()},
            }
        )
    finally:
        reset_modules()
    stored = json.loads(json.dumps(content))["extensions"]["worldsim"]
    seals = worldsim.plan_sealed_inputs(stored)
    assert seals == [{"name": "tasks", "snapshot_id": "snap_tasks", "digest": D}]
    assert _sealed_items("tessera.worldsim", "rexp_x", seals)[0].digest == D
    assert worldsim.plan_digest(WorldSimPlan.model_validate(stored)) == worldsim.plan_digest(
        WorldSimPlan.model_validate(renderer_plan())
    )


def test_plan_without_seals_reports_none_and_an_invalid_one_raises():
    plan = {
        "format": worldsim.PLAN_FORMAT,
        "model_class": "explicit_world",
        "worlds": [EXPLICIT],
        "batteries": [
            {
                "battery": "scene_validity",
                "metrics": [{"metric": "worldsim.collision_validity", "threshold": 1}],
            }
        ],
        "intended_claims": ["robotics_stress_scene_eligibility"],
    }
    assert worldsim.plan_sealed_inputs(plan) == []
    worldsim.check_claim_against_plan(
        WorldSimPlan.model_validate(plan),
        claim("robotics_stress_scene_eligibility", EXPLICIT, physics_check()),
    )
    with pytest.raises(ValidationError):
        worldsim.plan_sealed_inputs({"format": worldsim.PLAN_FORMAT})


BATTERIES = renderer_plan()["batteries"]
PINS = renderer_plan()["reference_pins"]
SCENE_BATTERY = {
    "battery": "scene_validity",
    "metrics": [{"metric": "worldsim.scale_error", "threshold": 0.1}],
}


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"worlds": [EXPLICIT]}, "plan_model_class_mismatch"),
        ({"worlds": [RENDERER, RENDERER]}, "plan_duplicate_entry"),
        ({"batteries": BATTERIES[1:]}, "plan_primary_battery_missing"),
        ({"batteries": [*BATTERIES, SCENE_BATTERY]}, "plan_battery_not_applicable"),
        ({"reference_pins": PINS[1:]}, "plan_reference_unknown"),
        (
            {"reference_pins": [pin("tracks", "real_contact", B, False), PINS[1]]},
            "real_reference_required",
        ),
        (
            {"reference_pins": [PINS[0], pin("tasks", "real_task", D, False)]},
            "plan_real_task_not_sealed",
        ),
        (
            {"reference_pins": [*PINS, pin("copy", "real_task", D, False)]},
            "plan_reference_seal_conflict",
        ),
        ({"worlds": [RENDERER | {"input_frames": [D]}]}, "plan_sealed_reference_leak"),
        ({"intended_claims": ["visual_consistency"]}, "plan_claim_battery_missing"),
    ],
)
def test_inconsistent_plans_are_refused(changes, code):
    assert refused(WorldSimPlan.model_validate, renderer_plan(**changes)) == [code]


def test_a_visual_metric_cannot_be_planned_as_physical():
    battery = BATTERIES[1] | {"metrics": [{"metric": "worldsim.psnr", "threshold": 30}]}
    plan = renderer_plan(batteries=[BATTERIES[0], battery])
    assert refused(WorldSimPlan.model_validate, plan) == ["metric_battery_mismatch"]


def test_a_claim_must_match_the_plan():
    plan = WorldSimPlan.model_validate(renderer_plan())
    world = plan.worlds[0].model_dump(mode="json")

    def code(*args):
        with pytest.raises(ValueError) as caught:
            worldsim.check_claim_against_plan(plan, claim(*args))
        return caught.value.type

    worldsim.check_claim_against_plan(plan, claim("physical_accuracy", world, TRAJECTORY))
    horizon = metric("worldsim.failure_horizon", 60, 30)
    assert code("long_horizon_stability", world, horizon) == "claim_not_planned"
    assert code("physical_accuracy", world | {"seed": 9}, TRAJECTORY) == "claim_world_not_planned"
    looser = TRAJECTORY | {"threshold": 0.5}
    assert code("physical_accuracy", world, looser) == "claim_threshold_changed"
    contact = metric("worldsim.contact_agreement", 1, 0.9, "real_contact")
    assert code("physical_accuracy", world, contact) == "claim_metric_not_planned"
    other = TRAJECTORY | {"reference": {"kind": "real_trajectory", "digest": C}}
    assert code("physical_accuracy", world, other) == "claim_reference_not_planned"

    battery = BATTERIES[1] | {
        "metrics": [
            *BATTERIES[1]["metrics"],
            {"metric": "worldsim.contact_agreement", "threshold": 0.9},
        ],
        "references": ["tracks", "touch"],
    }
    plan = WorldSimPlan.model_validate(
        renderer_plan(
            batteries=[BATTERIES[0], battery, BATTERIES[2]],
            reference_pins=[*PINS, pin("touch", "real_contact", C, False)],
        )
    )
    assert code("physical_accuracy", world, TRAJECTORY) == "claim_metric_unreported"
