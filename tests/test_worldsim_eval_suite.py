"""The suite report: metric map, digest, separate outcomes and claim evidence."""

from __future__ import annotations

import copy
import json
import sys
import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

REPO = Path(__file__).resolve().parents[1]
for _src in sorted(REPO.glob("packages/tessera-worldsim*/src")):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

from tessera_worldsim import (  # noqa: E402
    WORLDSIM_METRICS,
    WorldSimClaim,
    canonical_digest,
    refusal_codes,
)
from tessera_worldsim_eval import (  # noqa: E402
    WorldSimEvaluationReport,
    evaluate_worldsim_suite,
    metric_evidence,
)

A, B, C, D, E = ("a" * 64, "b" * 64, "c" * 64, "d" * 64, "e" * 64)
UPRIGHT = [1, 0, 0, 0]
WORLD = {
    "model_class": "learned_renderer",
    "seed": 7,
    "input_frames": [A],
    "actions_digest": A,
    "model_digest": C,
}
VISUAL = {
    "multi_view": {
        "correspondences": [{"expected_px": [0, 0], "observed_px": [1, 0]}],
        "depth_pairs": [{"reference_m": 1, "observed_m": 1}],
        "depth_inlier_tolerance": 0.1,
        "revisits": [
            {
                "object_id": "cup",
                "revisit_id": "r1",
                "expected": {"minimum": [0, 0], "maximum": [1, 1]},
                "observed": {"minimum": [0, 0], "maximum": [1, 1]},
            }
        ],
        "permanence_min_iou": 0.5,
    },
    "long_horizon": {
        "horizon_seconds": 60,
        "thresholds": {"min_object_permanence": 0.5},
        "samples": [
            {"elapsed_seconds": 0, "object_permanence": 1},
            {"elapsed_seconds": 60, "object_permanence": 0.7},
        ],
    },
    "action_response": {
        "position_tolerance_m": 0.1,
        "angular_tolerance_rad": 0.1,
        "actions": [
            {
                "action_id": "a1",
                "kind": "agent_motion",
                "commanded": {"translation_m": [1, 0, 0], "rotation": UPRIGHT},
                "observed": {"translation_m": [1, 0, 0], "rotation": UPRIGHT},
            }
        ],
    },
    "visual_quality": [{"metric": "worldsim.psnr", "value": 48, "samples": 10}],
}
PHYSICAL = {
    "reference_origin": "real_recording",
    "reference_data_digest": B,
    "source_capture_id": "capture-1",
    "predicted_data_digest": D,
    "trajectories": [
        {
            "body_id": "cube",
            "samples": [
                {"elapsed_seconds": 0, "predicted_m": [2, 0, 0], "recorded_m": [0, 0, 0]},
            ],
        }
    ],
    "contacts": {
        "time_tolerance_seconds": 0.1,
        "predicted": [{"elapsed_seconds": 1, "bodies": ["cube", "floor"]}],
        "recorded": [{"elapsed_seconds": 1, "bodies": ["floor", "cube"]}],
    },
    "rest_states": [
        {
            "body_id": "cube",
            "predicted_m": [0, 0, 0],
            "recorded_m": [0, 0, 0],
            "predicted_velocity_mps": [0, 0, 0],
            "recorded_velocity_mps": [0, 0, 0],
        }
    ],
}


def arm(digest, prefix, success):
    return {
        "policy_digest": digest,
        "trials": [
            {
                "trial_id": f"{prefix}-1",
                "task_id": "pick",
                "environment": "real",
                "success": success,
            }
        ],
    }


DOWNSTREAM = {
    "sealed_protocol_digest": D,
    "sealed_claim_id": "holdout_claim_" + "0" * 32,
    "task_data_digest": E,
    "scene_use": "stress_testing",
    "without_scenes": arm(A, "base", False),
    "with_scenes": arm(C, "aug", True),
}


def suite(**parts):
    return copy.deepcopy({"world": WORLD} | parts)


def full(**thresholds):
    return suite(
        **VISUAL,
        physical_accuracy=PHYSICAL,
        downstream_value=DOWNSTREAM,
        thresholds={f"worldsim.{name}": value for name, value in thresholds.items()},
    )


def refused(build, payload):
    with pytest.raises(ValidationError) as caught:
        build(payload)
    return refusal_codes(caught.value)


def test_the_metric_map_covers_every_battery_the_suite_runs():
    report = evaluate_worldsim_suite(full())
    values = {name.removeprefix("worldsim."): item.value for name, item in report.metrics.items()}
    assert values == {
        "reprojection_error": 1,
        "depth_agreement": 1,
        "object_permanence": 1,
        "failure_horizon": 60,
        "persistence_drift": pytest.approx(0.3 / 60),
        "action_response_error": 0,
        "action_response_rate": 1,
        "psnr": 48,
        "trajectory_error": 2,
        "contact_agreement": 1,
        "rest_state_error": 0,
        "downstream_success_delta": 1,
    }
    assert set(report.metrics) <= set(WORLDSIM_METRICS)
    assert report.metrics["worldsim.trajectory_error"].reference_digest == B
    assert report.metrics["worldsim.downstream_success_delta"].reference_digest == E


def test_the_digest_is_deterministic_and_covers_the_inputs():
    first, second = evaluate_worldsim_suite(full()), evaluate_worldsim_suite(full())
    assert first == second and first.report_digest == second.report_digest
    body = first.model_dump(mode="json")
    assert body.pop("report_digest") == canonical_digest(body)
    changed = full()
    changed["world"]["seed"] = 8
    assert evaluate_worldsim_suite(changed).report_digest != first.report_digest
    # A tolerance that changes no score is still a different evaluation.
    changed = full()
    changed["multi_view"]["permanence_min_iou"] = 0.6
    assert evaluate_worldsim_suite(changed).report_digest != first.report_digest


def test_a_report_round_trips_and_a_changed_one_is_refused():
    report = evaluate_worldsim_suite(full(trajectory_error=0.5))
    text = report.model_dump_json()
    assert WorldSimEvaluationReport.model_validate_json(text) == report

    payload = json.loads(text)
    payload["inputs_digest"] = A
    assert refused(WorldSimEvaluationReport.model_validate, payload) == ["report_digest_mismatch"]
    payload = json.loads(text)
    payload["physical_accuracy"] |= {"status": "thresholds_met", "missed": []}
    # Even with a matching digest, an outcome must follow from the results.
    payload["report_digest"] = canonical_digest(
        {key: value for key, value in payload.items() if key != "report_digest"}
    )
    assert refused(WorldSimEvaluationReport.model_validate, payload) == ["report_inconsistent"]


@pytest.mark.parametrize("names", [["cube", "ball"], ["cube", "cube"]])
def test_a_report_lists_its_bodies_in_one_order(names):
    payload = evaluate_worldsim_suite(full()).model_dump(mode="json")
    payload["results"]["physical_accuracy"]["trajectory"]["body_ids"] = names
    assert refused(WorldSimEvaluationReport.model_validate, payload) == ["report_inconsistent"]


def test_good_visuals_do_not_become_physical_truth():
    report = evaluate_worldsim_suite(
        suite(**VISUAL, thresholds={"worldsim.psnr": 30, "worldsim.reprojection_error": 2})
    )
    assert report.visual_only.status == "thresholds_met"
    assert not report.visual_only.is_physical_evidence
    assert report.physical_accuracy.status == "not_evaluated"
    assert report.downstream_value.status == "not_evaluated"
    evidence = metric_evidence(report)
    for claim_type in ("physical_accuracy", "robotics_stress_scene_eligibility"):
        with pytest.raises(ValidationError):
            WorldSimClaim(claim_type=claim_type, world=report.world, evidence=evidence)


def test_the_three_outcomes_are_independent():
    report = evaluate_worldsim_suite(
        full(psnr=30, trajectory_error=0.5, contact_agreement=0.9, downstream_success_delta=0.1)
    )
    assert report.visual_only.status == "thresholds_met"
    assert report.physical_accuracy.status == "thresholds_missed"
    assert report.physical_accuracy.is_physical_evidence
    assert report.physical_accuracy.missed == ("worldsim.trajectory_error",)
    assert report.physical_accuracy.met == ("worldsim.contact_agreement",)
    assert report.physical_accuracy.without_threshold == ("worldsim.rest_state_error",)
    assert report.downstream_value.status == "thresholds_met"
    assert not {"score", "passed", "overall", "status"} & set(type(report).model_fields)


@pytest.mark.parametrize("before", range(10))
def test_equal_gains_meet_the_same_threshold(before):
    def policy(digest, prefix, wins):
        (trial,) = arm(digest, prefix, True)["trials"][:1]
        trials = [
            trial | {"trial_id": f"{prefix}-{number}", "success": number < wins}
            for number in range(10)
        ]
        return {"policy_digest": digest, "trials": trials}

    # One more success in ten, wherever it starts from.
    value = DOWNSTREAM | {
        "without_scenes": policy(A, "base", before),
        "with_scenes": policy(C, "aug", before + 1),
    }
    report = evaluate_worldsim_suite(
        suite(downstream_value=value, thresholds={"worldsim.downstream_success_delta": 0.1})
    )
    assert report.metrics["worldsim.downstream_success_delta"].value == 0.1
    assert report.downstream_value.status == "thresholds_met"


def test_without_thresholds_a_track_is_only_measured():
    report = evaluate_worldsim_suite(full())
    assert {
        report.visual_only.status,
        report.physical_accuracy.status,
        report.downstream_value.status,
    } == {"measured"}


def test_a_threshold_without_a_measurement_leaves_the_track_incomplete():
    physical = {key: value for key, value in PHYSICAL.items() if key != "contacts"}
    report = evaluate_worldsim_suite(
        suite(
            physical_accuracy=physical,
            thresholds={"worldsim.trajectory_error": 5, "worldsim.contact_agreement": 0.9},
        )
    )
    assert report.physical_accuracy.status == "incomplete"
    assert report.physical_accuracy.unmeasured == ("worldsim.contact_agreement",)


def test_the_failure_horizon_metric_is_exact_or_a_lower_bound():
    stable = evaluate_worldsim_suite(full()).metrics["worldsim.failure_horizon"]
    assert (stable.value, stable.bound) == (60, "lower")
    payload = full()
    payload["long_horizon"]["samples"].insert(1, {"elapsed_seconds": 20, "object_permanence": 0.1})
    failed = evaluate_worldsim_suite(payload).metrics["worldsim.failure_horizon"]
    assert (failed.value, failed.bound) == (20, "exact")


def test_evidence_supports_the_claims_it_should():
    report = evaluate_worldsim_suite(
        full(
            trajectory_error=3,
            failure_horizon=30,
            action_response_rate=0.9,
            reprojection_error=2,
            downstream_success_delta=0.1,
        )
    )
    evidence = metric_evidence(report)
    assert {item.report_digest for item in evidence} == {report.report_digest}
    for claim_type in (
        "visual_consistency",
        "long_horizon_stability",
        "action_controllability",
        "physical_accuracy",
        "downstream_policy_value",
    ):
        WorldSimClaim(claim_type=claim_type, world=report.world, evidence=evidence)
    missed = metric_evidence(evaluate_worldsim_suite(full(trajectory_error=1)))
    with pytest.raises(ValidationError) as caught:
        WorldSimClaim(claim_type="physical_accuracy", world=report.world, evidence=missed)
    assert refusal_codes(caught.value) == ["claim_threshold_not_met"]


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({}, "suite_empty"),
        (
            {"visual_quality": [{"metric": "worldsim.trajectory_error", "value": 0, "samples": 1}]},
            "metric_not_visual",
        ),
        ({**VISUAL, "thresholds": {"worldsim.nope": 1}}, "metric_unknown"),
        ({**VISUAL, "thresholds": {"worldsim.scale_error": 1}}, "metric_not_evaluated_here"),
        ({**VISUAL, "thresholds": {"worldsim.depth_agreement": 2}}, "metric_out_of_range"),
        (
            {"physical_accuracy": PHYSICAL | {"reference_origin": "synthetic"}},
            "synthetic_reference_refused",
        ),
        (
            {"physical_accuracy": PHYSICAL | {"reference_data_digest": A}},
            "reference_not_independent",
        ),
        (
            {"downstream_value": DOWNSTREAM | {"sealed_claim_id": None}},
            "sealed_evaluation_required",
        ),
        ({"downstream_value": DOWNSTREAM | {"task_data_digest": C}}, "reference_not_independent"),
    ],
)
def test_the_suite_refuses_what_its_parts_refuse(changes, code):
    assert refused(evaluate_worldsim_suite, suite(**changes)) == [code]


def test_an_explicit_world_can_be_evaluated_too():
    world = {"model_class": "explicit_world", "scene_digest": A, "scene_format": "usdz"}
    report = evaluate_worldsim_suite(suite(physical_accuracy=PHYSICAL) | {"world": world})
    assert report.world.model_class == "explicit_world"


def test_the_package_is_a_light_library():
    project = tomllib.loads(
        (REPO / "packages" / "tessera-worldsim-eval" / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]
    assert "entry-points" not in project
    assert project["dependencies"] == [
        "tessera-worldsim",
        "tessera-worldsim-scenes",
        "pydantic>=2,<3",
    ]
