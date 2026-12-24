"""The five evaluators. Expected values are worked out by hand."""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

REPO = Path(__file__).resolve().parents[1]
for _src in sorted(REPO.glob("packages/tessera-worldsim*/src")):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

from tessera_worldsim import refusal_codes  # noqa: E402
from tessera_worldsim_eval import (  # noqa: E402
    drift_sample,
    evaluate_action_response,
    evaluate_downstream_value,
    evaluate_long_horizon_stability,
    evaluate_multiview_consistency,
    evaluate_physical_accuracy,
)

A, B, C, D = ("a" * 64, "b" * 64, "c" * 64, "d" * 64)
CLAIM_ID = "holdout_claim_" + "0" * 32
UPRIGHT = [1, 0, 0, 0]


def codes(evaluate, payload):
    with pytest.raises(ValueError) as caught:
        evaluate(payload)
    error = caught.value
    return refusal_codes(error) if isinstance(error, ValidationError) else [error.type]


# -- multi-view consistency ----------------------------------------------------------------


def pixels(*errors):
    return [{"expected_px": [10, 10], "observed_px": [10 + error, 10]} for error in errors]


def box(x, y, size=10):
    return {"minimum": [x, y], "maximum": [x + size, y + size]}


def revisit(name, observed):
    return {"object_id": name, "revisit_id": "r1", "expected": box(0, 0), "observed": observed}


def test_reprojection_error():
    score = evaluate_multiview_consistency({"correspondences": pixels(*range(1, 21))}).reprojection
    assert (score.samples, score.mean_px, score.max_px, score.p95_px) == (20, 10.5, 20, 19)
    diagonal = {"expected_px": [0, 0], "observed_px": [3, 4]}
    assert evaluate_multiview_consistency({"correspondences": [diagonal]}).reprojection.p95_px == 5


def test_depth_agreement():
    pairs = [
        {"reference_m": 2, "observed_m": 2},
        {"reference_m": 2, "observed_m": 2.5},
        {"reference_m": 4, "observed_m": 2},
        {"reference_m": 1, "observed_m": 1},
    ]
    score = evaluate_multiview_consistency(
        {"depth_pairs": pairs, "depth_inlier_tolerance": 0.25}
    ).depth
    assert score.rmse_m == pytest.approx(math.sqrt((0.25 + 4) / 4))
    assert score.abs_rel_error == pytest.approx((0.25 + 0.5) / 4)
    assert score.inlier_rate == 0.75  # an error equal to the tolerance is an inlier


def test_object_permanence_after_leaving_and_returning():
    score = evaluate_multiview_consistency(
        {
            "revisits": [
                revisit("cup", box(0, 0)),
                revisit("bowl", box(5, 0)),  # there, but moved: IoU 50 / 150
                revisit("spoon", None),  # gone
                revisit("plate", box(50, 50)),  # there, but elsewhere
            ],
            "permanence_min_iou": 0.5,
        }
    ).permanence
    assert score.presence_ratio == 0.75
    assert score.mean_iou == pytest.approx((1 + 1 / 3) / 4)
    assert score.permanence_rate == 0.25


def test_an_unmeasured_part_has_no_score():
    result = evaluate_multiview_consistency({"correspondences": pixels(1)})
    assert result.depth is None and result.permanence is None


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({}, "samples_missing"),
        ({"depth_pairs": [{"reference_m": 1, "observed_m": 1}]}, "tolerance_missing"),
        ({"revisits": [revisit("cup", None)]}, "tolerance_missing"),
        ({"revisits": [revisit("cup", None)] * 2, "permanence_min_iou": 0.5}, "duplicate_entry"),
        ({"correspondences": pixels(math.nan)}, "finite_number"),
        (
            {
                "depth_pairs": [{"reference_m": 0, "observed_m": 1}],
                "depth_inlier_tolerance": 0.1,
            },
            "greater_than",
        ),
    ],
)
def test_unusable_multiview_inputs_are_refused(payload, code):
    assert codes(evaluate_multiview_consistency, payload) == [code]


# -- long-horizon stability ----------------------------------------------------------------


def drift(times, pixels, depth=None, permanence=None, horizon=None, **thresholds):
    rows = []
    for index, time in enumerate(times):
        row = {"elapsed_seconds": time, "reprojection_error_px": pixels[index]}
        if depth:
            row["depth_abs_rel_error"] = depth[index]
        if permanence:
            row["object_permanence"] = permanence[index]
        rows.append(row)
    return {
        "horizon_seconds": horizon or times[-1],
        "thresholds": thresholds or {"max_reprojection_error_px": 4},
        "samples": rows,
    }


def test_failure_horizon_is_the_first_breach_mid_horizon():
    result = evaluate_long_horizon_stability(
        drift(
            [0, 10, 20, 30, 40],
            [1, 2, 4, 5, 1],  # 4 meets the limit; the recovery at 40 s changes nothing
            depth=[0, 0, 0, 0, 0.9],
            max_reprojection_error_px=4,
            max_depth_abs_rel_error=0.5,
        )
    )
    assert result.failure_horizon_seconds == 30
    assert result.last_stable_seconds == 20
    assert result.failed_metrics == ("reprojection_error_px",)
    assert not result.stable
    assert [point.breached for point in result.curve] == [
        (),
        (),
        (),
        ("reprojection_error_px",),
        ("depth_abs_rel_error",),
    ]


def test_a_stable_world_has_no_failure_horizon():
    result = evaluate_long_horizon_stability(drift([0, 30, 60], [1, 2, 3]))
    assert result.stable and result.failure_horizon_seconds is None
    assert result.failed_metrics == ()
    assert result.last_stable_seconds == result.observed_seconds == 60


def test_failure_at_the_first_sample_and_on_permanence():
    result = evaluate_long_horizon_stability(
        drift([0, 1], [9, 9], permanence=[0.5, 0.4], min_object_permanence=0.6)
    )
    assert result.failure_horizon_seconds == 0 and result.last_stable_seconds is None
    # Reprojection is recorded, but has no threshold, so it cannot set the horizon.
    assert result.failed_metrics == ("object_permanence",)


def test_area_under_uneven_drift_curves():
    result = evaluate_long_horizon_stability(drift([0, 10, 40], [0, 2, 4], permanence=[1, 1, 0.5]))
    pixels_area, loss_area = result.areas
    assert (pixels_area.metric, pixels_area.area) == ("reprojection_error_px", 10 + 90)
    assert pixels_area.time_mean == 2.5
    assert (loss_area.metric, loss_area.area) == ("object_permanence", 7.5)
    assert result.permanence_loss_per_second == pytest.approx(0.5 / 40)


def test_a_short_rollout_shows_stability_only_if_it_fails():
    assert codes(evaluate_long_horizon_stability, drift([0, 30], [1, 1], horizon=60)) == [
        "horizon_not_covered"
    ]
    failed = evaluate_long_horizon_stability(drift([0, 30], [1, 9], horizon=60))
    assert failed.failure_horizon_seconds == 30


@pytest.mark.parametrize("last", [1, 9])
def test_a_rollout_must_be_sampled_from_its_start(last):
    # Nothing was observed from 0 to 59 s, so neither a horizon nor a breach time can be stated.
    late = drift([59, 60], [1, last])
    assert codes(evaluate_long_horizon_stability, late) == ["horizon_start_not_covered"]


def test_unusable_drift_inputs_are_refused():
    def refused(payload):
        return codes(evaluate_long_horizon_stability, payload)

    assert refused(drift([0, 10, 10], [1, 1, 1])) == ["time_not_increasing"]
    assert refused(drift([0, 10], [1, 1], horizon=5)) == ["sample_after_horizon"]
    assert refused(drift([0, 10, 20], [1, None, 1])) == ["drift_curve_incomplete"]
    assert refused(drift([0, 10], [1, 1], min_object_permanence=0.5)) == ["drift_curve_incomplete"]
    assert refused(drift([0, 10], [1, 1]) | {"thresholds": {}}) == ["threshold_missing"]


def test_drift_samples_come_from_multiview_results():
    result = evaluate_multiview_consistency(
        {"correspondences": pixels(1, 3), "revisits": [revisit("a", None)], "permanence_min_iou": 1}
    )
    sample = drift_sample(5, result)
    assert (sample.elapsed_seconds, sample.reprojection_error_px) == (5, 2)
    assert sample.depth_abs_rel_error is None and sample.object_permanence == 0


# -- action response -----------------------------------------------------------------------


def yaw(angle):
    return [math.cos(angle / 2), 0, 0, math.sin(angle / 2)]


def action(name, commanded, observed, turn=0.0, turned=0.0):
    return {
        "action_id": name,
        "kind": "camera_motion",
        "commanded": {"translation_m": commanded, "rotation": yaw(turn)},
        "observed": {"translation_m": observed, "rotation": yaw(turned)},
    }


def actions(*items):
    return {"position_tolerance_m": 0.1, "angular_tolerance_rad": 0.1, "actions": list(items)}


def test_action_response():
    result = evaluate_action_response(
        actions(
            action("good", [1, 0, 0], [1, 0, 0]),
            action("reversed", [1, 0, 0], [-1, 0, 0]),
            action("ignored", [0, 2, 0], [0, 0, 0]),
            action("half turn", [0, 0, 0], [0, 0, 0], turn=1.0, turned=0.5),
        )
    )
    good, reversed_, ignored, turned = result.actions
    assert [item.compliant for item in result.actions] == [True, False, False, False]
    assert result.compliance_rate == 0.25
    assert (good.direction_cosine, reversed_.direction_cosine) == (1, -1)
    assert ignored.direction_cosine == 0 and ignored.relative_error == 1
    assert turned.direction_cosine is None
    assert turned.angular_error_rad == pytest.approx(0.5)
    assert turned.relative_error == pytest.approx(0.5)
    assert result.directional_samples == 3 and result.directional_correlation == 0
    assert result.max_position_error_m == 2 and result.mean_position_error_m == 1
    assert result.mean_relative_error == pytest.approx((0 + 2 + 1 + 0.5) / 4)


def test_a_rotation_and_its_negated_quaternion_are_equal():
    item = action("turn", [0, 0, 0], [0, 0, 0], turn=1.0, turned=1.0)
    item["observed"]["rotation"] = [-value for value in yaw(1.0)]
    score = evaluate_action_response(actions(item)).actions[0]
    assert score.angular_error_rad == pytest.approx(0, abs=1e-12) and score.compliant


def test_unrequested_rotation_is_not_compliant():
    result = evaluate_action_response(actions(action("a", [1, 0, 0], [1, 0, 0], turned=0.5)))
    assert result.compliance_rate == 0


def test_unusable_action_inputs_are_refused():
    def refused(payload):
        return codes(evaluate_action_response, payload)

    # A frozen world would pass this one.
    assert refused(actions(action("tiny", [0.05, 0, 0], [0, 0, 0]))) == ["action_below_tolerance"]
    move = action("a", [1, 0, 0], [1, 0, 0])
    assert refused(actions(move, move)) == ["duplicate_entry"]
    assert refused(actions()) == ["too_short"]
    bad = move | {"observed": {"translation_m": [1, 0, 0], "rotation": [2, 0, 0, 0]}}
    assert "rotation_not_unit" in refused(actions(bad))


# -- physical accuracy ---------------------------------------------------------------------


def point(time, predicted, recorded=0):
    return {
        "elapsed_seconds": time,
        "predicted_m": [predicted, 0, 0],
        "recorded_m": [recorded, 0, 0],
    }


def contact(time, *bodies):
    return {"elapsed_seconds": time, "bodies": list(bodies)}


def contacts(predicted, recorded, tolerance=0.1):
    return {
        "time_tolerance_seconds": tolerance,
        "predicted": predicted,
        "recorded": recorded,
    }


def physical(**changes):
    return {
        "reference_origin": "real_recording",
        "reference_data_digest": B,
        "source_capture_id": "capture-1",
        "predicted_data_digest": C,
        "trajectories": [{"body_id": "cube", "samples": [point(0, 0), point(1, 3), point(2, 1)]}],
    } | changes


def test_trajectory_accuracy():
    other = {"body_id": "ball", "samples": [point(0, 2)]}
    score = evaluate_physical_accuracy(
        physical(trajectories=[*physical()["trajectories"], other])
    ).trajectory
    assert score.body_ids == ("ball", "cube")
    assert (score.bodies, score.samples, score.mean_error_m, score.max_error_m) == (2, 4, 1.5, 3)
    assert score.rmse_m == pytest.approx(math.sqrt(14 / 4))
    assert score.mean_final_error_m == 1.5


def test_contact_events_match_one_to_one_within_the_tolerance():
    score = evaluate_physical_accuracy(
        physical(
            contacts=contacts(
                [
                    contact(1.0, "cube", "floor"),
                    contact(1.05, "cube", "floor"),  # a second event cannot reuse the match
                    contact(5.0, "cube", "wall"),  # too late
                    contact(3.0, "ball", "floor"),
                ],
                [
                    contact(1.05, "floor", "cube"),
                    contact(4.0, "cube", "wall"),
                    contact(3.0, "ball", "floor"),
                ],
            )
        )
    ).contact
    assert score.time_tolerance_seconds == 0.1
    assert (score.matched, score.unmatched_predicted, score.unmatched_recorded) == (2, 2, 1)
    assert score.precision == 0.5
    assert score.recall == pytest.approx(2 / 3)
    assert score.f1 == pytest.approx(4 / 7)
    assert score.mean_timing_error_seconds == pytest.approx(0.025)


def test_contact_matching_is_the_largest_possible():
    # Nearest-first would pair 1.0 with 1.0 and strand the other two.
    score = evaluate_physical_accuracy(
        physical(
            contacts=contacts(
                [contact(1.0, "a", "b"), contact(1.5, "a", "b")],
                [contact(0.5, "a", "b"), contact(1.0, "a", "b")],
                tolerance=0.5,
            )
        )
    ).contact
    assert score.matched == 2


def test_contact_scores_without_events_are_undefined_or_zero():
    def score(predicted, recorded):
        return evaluate_physical_accuracy(physical(contacts=contacts(predicted, recorded))).contact

    none = score([], [])
    assert (none.precision, none.recall, none.f1) == (None, None, None)
    invented = score([contact(1, "a", "b")], [])
    assert (invented.precision, invented.recall, invented.f1) == (0, None, 0)
    missed = score([], [contact(1, "a", "b")])
    assert (missed.precision, missed.recall, missed.f1) == (None, 0, 0)


def test_rest_state():
    def rest(name, position, speed):
        return {
            "body_id": name,
            "predicted_m": [position, 0, 0],
            "recorded_m": [0, 0, 0],
            "predicted_velocity_mps": [0, speed, 0],
            "recorded_velocity_mps": [0, 0, 0],
        }

    score = evaluate_physical_accuracy(
        physical(trajectories=[], rest_states=[rest("cube", 1, 0), rest("ball", 3, 0.5)])
    ).rest_state
    assert score.body_ids == ("ball", "cube")
    assert (score.mean_position_error_m, score.max_position_error_m) == (2, 3)
    assert (score.mean_velocity_error_mps, score.max_predicted_speed_mps) == (0.25, 0.5)


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"reference_data_digest": None}, "real_reference_required"),
        ({"source_capture_id": None}, "real_reference_required"),
        ({"reference_origin": None}, "real_reference_required"),
        ({"reference_origin": "synthetic"}, "synthetic_reference_refused"),
        ({"predicted_data_digest": B}, "self_reference_refused"),
        ({"trajectories": []}, "samples_missing"),
        ({"contacts": contacts([contact(1, "a", "a")], [])}, "contact_with_itself"),
        ({"trajectories": physical()["trajectories"] * 2}, "duplicate_entry"),
    ],
)
def test_physical_accuracy_needs_a_real_independent_reference(changes, code):
    assert codes(evaluate_physical_accuracy, physical(**changes)) == [code]


def test_an_edited_copy_is_checked_again():
    from tessera_worldsim_eval import PhysicalAccuracyInputs

    inputs = PhysicalAccuracyInputs.model_validate(physical())
    evaluate_physical_accuracy(inputs)
    edited = inputs.model_copy(update={"source_capture_id": None})
    assert codes(evaluate_physical_accuracy, edited) == ["real_reference_required"]


# -- downstream value ----------------------------------------------------------------------


def arm(digest, prefix, successes, seconds=10.0, **changes):
    return {
        "policy_digest": digest,
        "trials": [
            {
                "trial_id": f"{prefix}-{index}",
                "task_id": f"task-{index % 2}",
                "environment": "real",
                "success": success,
                "task_metrics": {"seconds": seconds},
            }
            | changes
            for index, success in enumerate(successes)
        ],
    }


def scene(name, disposition="accepted", outcome="not_counted"):
    return {
        "use_id": name,
        "scene_digest": A,
        "disposition": disposition,
        "policy_outcome": outcome,
    }


def downstream(**changes):
    return {
        "sealed_protocol_digest": D,
        "sealed_claim_id": CLAIM_ID,
        "task_data_digest": B,
        "scene_use": "augmentation",
        "without_scenes": arm(A, "base", [True, False, False, False]),
        "with_scenes": arm(C, "aug", [True, True, True, False], seconds=8.0),
    } | changes


def test_downstream_effect():
    result = evaluate_downstream_value(
        downstream(
            generated_scenes=[
                scene("s1", outcome="failure"),
                scene("s2", outcome="success"),
                scene("s3", "invalid_scene_discarded"),
            ]
        )
    )
    assert (result.success_rate_without_scenes, result.success_rate_with_scenes) == (0.25, 0.75)
    assert result.success_delta == 0.5
    assert (result.tasks, result.trials_without_scenes, result.trials_with_scenes) == (2, 4, 4)
    (seconds,) = result.task_metrics
    assert (seconds.metric, seconds.delta) == ("seconds", -2)
    assert (result.scenes_accepted, result.scenes_discarded) == (2, 1)
    assert result.generated_scene_failures == 1


def test_equal_changes_give_equal_deltas():
    def changed(before, after, trials):
        def scored(digest, prefix, wins):
            made = arm(digest, prefix, [index < wins for index in range(trials)])
            for trial in made["trials"]:
                trial["task_metrics"] = {"solved": float(trial["success"])}
            return made

        result = evaluate_downstream_value(
            downstream(
                without_scenes=scored(A, "base", before), with_scenes=scored(C, "aug", after)
            )
        )
        (solved,) = result.task_metrics
        assert solved.delta == result.success_delta
        return result.success_delta

    assert changed(1, 2, 10) == changed(8, 9, 10) == 0.1
    for trials in (3, 7, 10):
        for change in range(-trials, trials + 1):
            starts = range(max(0, -change), min(trials, trials - change) + 1)
            deltas = {changed(start, start + change, trials) for start in starts}
            assert deltas == {change / trials}


def test_a_harmful_effect_is_reported_as_negative():
    result = evaluate_downstream_value(downstream(with_scenes=arm(C, "aug", [False] * 4)))
    assert result.success_delta == -0.25


INVALID = "invalid_scene_discarded"


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"sealed_protocol_digest": None}, "sealed_evaluation_required"),
        ({"sealed_claim_id": None}, "sealed_evaluation_required"),
        ({"sealed_claim_id": "not-a-claim"}, "string_pattern_mismatch"),
        (
            {"generated_scenes": [scene("s", INVALID, "failure")]},
            "invalid_scene_counted_as_policy_failure",
        ),
        (
            {"generated_scenes": [scene("s", INVALID, "success")]},
            "invalid_scene_counted_as_policy_success",
        ),
        ({"with_scenes": arm(C, "aug", [True] * 4, environment="generated")}, "real_task_required"),
        ({"with_scenes": arm(C, "aug", [True] * 3)}, "task_arms_unmatched"),
        ({"with_scenes": arm(C, "aug", [True] * 4, task_id="easy")}, "task_arms_unmatched"),
        ({"with_scenes": arm(C, "aug", [True] * 4, task_metrics={})}, "task_metrics_incomplete"),
        ({"with_scenes": arm(C, "base", [True] * 4)}, "duplicate_entry"),
    ],
)
def test_unsealed_or_unfair_comparisons_are_refused(changes, code):
    assert codes(evaluate_downstream_value, downstream(**changes)) == [code]
