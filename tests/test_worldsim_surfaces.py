"""Read-only views, the enablement gate, and the REST, MCP and CLI surfaces."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tomllib
from importlib.metadata import EntryPoint
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parents[1]
for _src in sorted(REPO.glob("packages/tessera-worldsim*/src")):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

import tessera_worldsim_surfaces as surfaces  # noqa: E402
from tessera_worldsim import canonical_digest  # noqa: E402
from tessera_worldsim_eval import evaluate_worldsim_suite  # noqa: E402
from tessera_worldsim_scenes import SceneSpec, scene_digest, validate_scene  # noqa: E402
from tessera_worldsim_surfaces.cli import main  # noqa: E402

from tessera_control import research_modules  # noqa: E402
from tessera_control.research_module_state import validate_module_config  # noqa: E402
from tessera_control.store import initialize_state  # noqa: E402

A, B, C, D, E = ("a" * 64, "b" * 64, "c" * 64, "d" * 64, "e" * 64)
UPRIGHT = [1.0, 0.0, 0.0, 0.0]
CODE = "worldsim_module_disabled"
LEARNED = {
    "model_class": "learned_renderer",
    "seed": 7,
    "input_frames": [A],
    "actions_digest": B,
    "model_digest": C,
}


def enabled():
    return True


def disabled():
    return False


def broken():
    raise OSError("private detail")


def parameter(value, unit="1", provenance="assumed", **extra):
    return {"value": value, "unit": unit, "provenance": provenance, **extra}


def body(name, kind, position, half, physics=None):
    return {
        "asset_id": name,
        "body_type": kind,
        "asset_format": "usdz",
        "asset_digest": A,
        "geometry_ref": f"meshes/{name}",
        "transform": {"position": position, "rotation": UPRIGHT},
        "bounds": {"minimum": [-h for h in half], "maximum": half},
        "collision": [{"shape": "box", "center": [0, 0, 0], "half_extents": half}],
        "physics": physics,
    }


def scene():
    cube = {
        "mass": parameter(0.5, "kg", "measured", source="scale reading"),
        "static_friction": parameter(0.6),
        "dynamic_friction": parameter(0.5, provenance="randomized", low=0.4, high=0.6),
    }
    return {
        "format": "tessera-worldsim-scene-v1",
        "scene_id": "scene-1",
        "lineage": {
            "source_capture_id": "kitchen",
            "source_capture_digest": B,
            "group_key": "site-1",
        },
        "units": {"length": "m", "mass": "kg", "time": "s"},
        "gravity": [0, 0, -9.81],
        "scene_bounds": {"minimum": [-3, -3, -1], "maximum": [3, 3, 3]},
        "workspace": {"minimum": [-1, -1, 0], "maximum": [1, 1, 1]},
        "assets": [
            body("floor", "static", [0, 0, -0.05], [2, 2, 0.05]),
            body("cube", "dynamic", [0.3, 0, 0.05], [0.05, 0.05, 0.05], cube),
        ],
        "spawn_poses": [{"spawn_id": "start", "position": [-0.5, 0, 0.3], "clearance_radius": 0.2}],
        "target_asset_ids": ["cube"],
    }


def explicit(payload):
    digest = scene_digest(SceneSpec.model_validate(payload))
    return {"model_class": "explicit_world", "scene_digest": digest, "scene_format": "usdz"}


def report(world, *, psnr=30.0, error=0.1, real=D, success=True, permanence=0.9, limit=0.5):
    def arm(policy, prefix, won):
        trial = {"trial_id": prefix, "task_id": "pick", "environment": "real", "success": won}
        return {"policy_digest": policy, "trials": [trial]}

    return evaluate_worldsim_suite(
        {
            "world": world,
            "visual_quality": [{"metric": "worldsim.psnr", "value": psnr, "samples": 10}],
            "long_horizon": {
                "horizon_seconds": 60,
                "thresholds": {"min_object_permanence": limit},
                "samples": [
                    {"elapsed_seconds": 0, "object_permanence": 1},
                    {"elapsed_seconds": 60, "object_permanence": permanence},
                ],
            },
            "physical_accuracy": {
                "reference_origin": "real_recording",
                "reference_data_digest": real,
                "source_capture_id": "capture-1",
                "predicted_data_digest": E,
                "trajectories": [
                    {
                        "body_id": "cube",
                        "samples": [
                            {
                                "elapsed_seconds": 0,
                                "predicted_m": [error, 0, 0],
                                "recorded_m": [0, 0, 0],
                            }
                        ],
                    }
                ],
            },
            "downstream_value": {
                "sealed_protocol_digest": D,
                "sealed_claim_id": "holdout_claim_" + "0" * 32,
                "task_data_digest": "f" * 64,
                "scene_use": "stress_testing",
                "without_scenes": arm(A, "base", False),
                "with_scenes": arm(B, "aug", success),
            },
            "thresholds": {"worldsim.psnr": 20, "worldsim.trajectory_error": 0.2},
        }
    )


@pytest.fixture
def pair():
    """A physically accurate explicit world, and a better-looking, less accurate renderer."""
    return [
        report(explicit(scene())),
        report(LEARNED, psnr=48.0, error=0.5, success=False, permanence=0.2),
    ]


@pytest.fixture
def source(pair):
    bundle = {"world": explicit(scene()), "scene": scene(), "report": pair[0]}
    return surfaces.MappingSource({item.report_digest: item for item in pair}, {"run-1": bundle})


def refused(build, *args):
    with pytest.raises(surfaces.ViewRefused) as caught:
        build(*args)
    return caught.value


# -- comparison ----------------------------------------------------------------------------


def test_comparison_separates_model_classes_and_outcomes(pair):
    view = surfaces.build_comparison_view(pair)
    json.dumps(view, allow_nan=False)
    (world,), (renderer,) = view["model_classes"].values()
    assert list(view["model_classes"]) == ["explicit_world", "learned_renderer"]
    assert (world["report"], renderer["report"]) == ("report-1", "report-2")
    assert view["mixes_model_classes"] is True
    # The better-looking renderer meets its visual threshold and still misses the physical one.
    visual, physical = (renderer["outcomes"][n] for n in ("visual_only", "physical_accuracy"))
    assert (visual["status"], visual["is_physical_evidence"]) == ("thresholds_met", False)
    assert (physical["status"], physical["is_physical_evidence"]) == ("thresholds_missed", True)
    assert [item["metric"] for item in visual["image_quality"]] == ["worldsim.psnr"]
    assert "worldsim.psnr" not in {item["metric"] for item in visual["metrics"]}
    assert renderer["robotics_use_by_default"] == "visual_variation_only"
    assert not {"overall", "score", "winner", "passed"} & set(view)


def test_comparison_surfaces_drift_and_failure_horizons(pair):
    drift = surfaces.build_comparison_view(pair)["drift"]
    stable, failed = drift["reports"]["report-1"], drift["reports"]["report-2"]
    assert stable["no_failure_observed"] and stable["failure_horizon_seconds"] is None
    assert failed["failure_horizon_seconds"] == 60
    assert failed["failed_metrics"] == ["object_permanence"]
    assert [point["object_permanence"] for point in failed["curve"]] == [1, 0.2]
    assert drift["same_thresholds"] is True
    other = [pair[0], report(LEARNED, limit=0.7)]
    assert surfaces.build_comparison_view(other)["drift"]["same_thresholds"] is False


def test_deltas_cover_physical_accuracy_and_downstream_value_only(pair):
    deltas = surfaces.build_comparison_view(pair)["deltas"]
    assert set(deltas) == {"physical_accuracy", "downstream_value"}
    (physical,), (downstream,) = deltas["physical_accuracy"], deltas["downstream_value"]
    # A larger error favours the baseline although the delta is positive.
    assert physical["delta"] == pytest.approx(0.4)
    assert physical["favours"] == "report-1" and physical["same_model_class"] is False
    assert (downstream["delta"], downstream["favours"]) == (-1, "report-1")


def test_no_delta_across_different_references(pair):
    view = surfaces.build_comparison_view([pair[0], report(LEARNED, real="9" * 64)])
    (row,) = view["deltas"]["physical_accuracy"]
    assert row["comparable"] is False and row["delta"] is None and row["favours"] is None
    assert row["not_comparable_because"] == ["reference_data_digest_differs"]


def physical_only(limits=None, **parts):
    """A report on physical accuracy alone, always of the same prediction and reference."""
    reference = {
        "reference_origin": "real_recording",
        "reference_data_digest": D,
        "source_capture_id": "capture-1",
        "predicted_data_digest": E,
    }
    return evaluate_worldsim_suite(
        {
            "world": LEARNED,
            "physical_accuracy": reference | parts,
            "thresholds": limits or {},
        }
    )


def contacts(tolerance):
    return {
        "time_tolerance_seconds": tolerance,
        "predicted": [{"elapsed_seconds": 1, "bodies": ["cube", "floor"]}],
        "recorded": [{"elapsed_seconds": 1.5, "bodies": ["cube", "floor"]}],
    }


def trajectories(*bodies):
    sample = {"elapsed_seconds": 0, "predicted_m": [1, 0, 0], "recorded_m": [0, 0, 0]}
    return [{"body_id": name, "samples": [sample]} for name in bodies]


def rest_states(*bodies):
    still = {
        f"{side}_{name}": [0, 0, 0]
        for side in ("predicted", "recorded")
        for name in ("m", "velocity_mps")
    }
    return [{"body_id": name, **still} for name in bodies]


def physical_rows(left, right):
    view = surfaces.build_comparison_view([left, right])
    return {row["metric"]: row for row in view["deltas"]["physical_accuracy"]}


def test_no_delta_across_contact_tolerances():
    strict, loose = (
        physical_only(contacts=contacts(limit), trajectories=trajectories(name))
        for limit, name in ((0.01, "cube"), (1, "cube"))
    )
    rows = physical_rows(strict, loose)
    contact = rows["worldsim.contact_agreement"]
    assert (contact["baseline_value"], contact["report_value"]) == (0, 1)
    assert contact["comparable"] is False and contact["delta"] is None
    assert contact["favours"] is None
    assert contact["not_comparable_because"] == ["time_tolerance_seconds_differs"]
    # The tolerance has no part in the other metrics.
    assert rows["worldsim.trajectory_error"]["comparable"] is True


@pytest.mark.parametrize(
    ("part", "build", "metric"),
    [
        ("trajectories", trajectories, "worldsim.trajectory_error"),
        ("rest_states", rest_states, "worldsim.rest_state_error"),
    ],
)
def test_no_delta_across_body_sets(part, build, metric):
    def row(*bodies):
        # The contacts differ, so that reports with the same bodies are still two reports.
        left = physical_only(contacts=contacts(1), **{part: build("cube", "ball")})
        right = physical_only(contacts=contacts(2), **{part: build(*bodies)})
        return physical_rows(left, right)[metric]

    # As many bodies, but not the same ones.
    for bodies in (("cube", "cup"), ("cube",)):
        assert row(*bodies)["not_comparable_because"] == ["body_ids_differs"]
        assert row(*bodies)["comparable"] is False and row(*bodies)["delta"] is None
    assert row("ball", "cube")["comparable"] is True


def drifting(*times, body="cube", speed=0.1):
    """One body whose error grows with time."""
    samples = [
        {"elapsed_seconds": time, "predicted_m": [speed * time, 0, 0], "recorded_m": [0, 0, 0]}
        for time in times
    ]
    return {"body_id": body, "samples": samples}


def test_no_delta_across_sample_times():
    def row(left, right):
        # The contacts differ, so that reports with the same trajectories are still two reports.
        reports = (
            physical_only(contacts=contacts(limit), trajectories=items)
            for limit, items in ((1, left), (2, right))
        )
        return physical_rows(*reports)["worldsim.trajectory_error"]

    # One rollout: scored over a shorter span, it only looks better.
    short = row([drifting(*range(11))], [drifting(0, 1)])
    assert (short["baseline_value"], short["report_value"]) == pytest.approx((0.5, 0.05))
    assert short["comparable"] is False and short["delta"] is None and short["favours"] is None
    assert short["not_comparable_because"] == ["sample_times_differs"]
    # As many samples, at other times.
    moved = row([drifting(0, 1)], [drifting(0, 2)])
    assert moved["not_comparable_because"] == ["sample_times_differs"]
    # The same times overall, but swapped between the bodies.
    swapped = row(
        [drifting(0, 1), drifting(0, 2, body="ball")],
        [drifting(0, 2), drifting(0, 1, body="ball")],
    )
    assert swapped["not_comparable_because"] == ["sample_times_differs"]
    # The same times, whatever the order of the bodies, and other predictions.
    same = row(
        [drifting(0, 1), drifting(0, 2, body="ball")],
        [drifting(-0.0, 2, body="ball", speed=0.2), drifting(0, 1, speed=0.2)],
    )
    assert same["comparable"] is True and same["not_comparable_because"] == []
    assert same["delta"] == pytest.approx(0.075) and same["favours"] == "report-1"


def test_no_delta_across_recorded_contacts():
    def event(time, *bodies):
        return {"elapsed_seconds": time, "bodies": list(bodies or ("cube", "floor"))}

    def scored(recorded, predicted, tolerance=0.1):
        return physical_only(
            contacts={
                "time_tolerance_seconds": tolerance,
                "predicted": predicted,
                "recorded": recorded,
            }
        )

    def row(left, right):
        return physical_rows(left, right)["worldsim.contact_agreement"]

    events = [event(1), event(2), event(3, "ball", "floor")]
    base = scored(events, [event(1)])
    # The same prediction, scored against fewer of the recorded events, only looks better.
    fewer = row(base, scored(events[:1], [event(1)]))
    assert (fewer["baseline_value"], fewer["report_value"]) == (0.5, 1)
    assert fewer["comparable"] is False and fewer["delta"] is None and fewer["favours"] is None
    assert fewer["not_comparable_because"] == ["recorded_events_differs"]
    # As many events: one at another time, or between other bodies.
    for other in (event(4, "ball", "floor"), event(3, "cup", "floor")):
        moved = row(base, scored([*events[:2], other], [event(1)]))
        assert moved["not_comparable_because"] == ["recorded_events_differs"]
    both = row(base, scored(events[:1], [event(1)], tolerance=0.2))
    assert both["not_comparable_because"] == [
        "time_tolerance_seconds_differs",
        "recorded_events_differs",
    ]
    # The same events, in another order and with the bodies swapped, and another prediction.
    listed = [event(3, "floor", "ball"), event(2), event(1, "floor", "cube")]
    same = row(base, scored(listed, [event(1), event(2)]))
    assert same["comparable"] is True and same["not_comparable_because"] == []
    assert same["delta"] == pytest.approx(0.3) and same["favours"] == "report-2"


def tracked(body, recorded, predicted=(0.1, 0, 0)):
    """One body's trajectory with one sample for each recorded position."""
    samples = [
        {"elapsed_seconds": time, "predicted_m": predicted, "recorded_m": position}
        for time, position in enumerate(recorded)
    ]
    return {"body_id": body, "samples": samples}


def settled(body, recorded, predicted=(0.1, 0, 0), velocity=(0, 0, 0)):
    return {
        "body_id": body,
        "predicted_m": predicted,
        "recorded_m": recorded,
        "predicted_velocity_mps": (0, 0, 0),
        "recorded_velocity_mps": velocity,
    }


def physical_row(part, left, right, **changes):
    """The one physical metric that ``part`` gives."""
    # The thresholds differ, so that reports with the same values are still two reports.
    metric = {"trajectories": "trajectory_error", "rest_states": "rest_state_error"}.get(
        part, "contact_agreement"
    )
    reports = [physical_only(limits={f"worldsim.{metric}": 0.5}, **{part: left})]
    reports.append(physical_only(**{part: right}, **changes))
    (row,) = physical_rows(*reports).values()
    assert row["metric"] == f"worldsim.{metric}"
    return row


def refused_row(row, *reasons):
    assert row["comparable"] is False and row["delta"] is None and row["favours"] is None
    return row["not_comparable_because"] == list(reasons)


def test_no_delta_across_recorded_positions():
    def row(left, right):
        return physical_row("trajectories", left, right)

    # The same prediction at the same times, scored against another point.
    other = row([tracked("cube", [(0, 0, 0)])], [tracked("cube", [(1, 0, 0)])])
    assert (other["baseline_value"], other["report_value"]) == pytest.approx((0.1, 0.9))
    assert refused_row(other, "recorded_values_differs")
    # The same positions overall, but swapped between two times or between the bodies.
    zero, one = (0, 0, 0), (1, 0, 0)
    swapped = row([tracked("cube", [zero, one])], [tracked("cube", [one, zero])])
    assert refused_row(swapped, "recorded_values_differs")
    pair = [tracked("cube", [zero]), tracked("ball", [one])]
    swapped = row(pair, [tracked("cube", [one]), tracked("ball", [zero])])
    assert refused_row(swapped, "recorded_values_differs")
    # Other sample times are the one reason given, although the recorded rows differ too.
    longer = row([tracked("cube", [zero])], [tracked("cube", [zero, one])])
    assert refused_row(longer, "sample_times_differs")
    # The same values, with the bodies in another order, and another prediction.
    same = row(pair, [tracked("ball", [one], one), tracked("cube", [(-0.0, 0, -0.0)], zero)])
    assert same["comparable"] is True and same["not_comparable_because"] == []
    assert same["delta"] == pytest.approx(-0.5) and same["favours"] == "report-2"


def test_no_delta_across_recorded_rest_states():
    def row(left, right):
        return physical_row("rest_states", left, right)

    zero, one = (0, 0, 0), (1, 0, 0)
    # The same prediction, scored against another moment at which the body had settled.
    other = row([settled("cube", zero)], [settled("cube", one)])
    assert (other["baseline_value"], other["report_value"]) == pytest.approx((0.1, 0.9))
    assert refused_row(other, "recorded_values_differs")
    moving = row([settled("cube", zero)], [settled("cube", zero, velocity=(0, 0, 0.01))])
    assert refused_row(moving, "recorded_values_differs")
    pair = [settled("cube", zero), settled("ball", one)]
    swapped = row(pair, [settled("cube", one), settled("ball", zero)])
    assert refused_row(swapped, "recorded_values_differs")
    # The same values, with the bodies in another order, and another prediction.
    listed = [settled("ball", one, one), settled("cube", (-0.0, 0, 0), zero, (0, -0.0, 0))]
    same = row(pair, listed)
    assert same["comparable"] is True and same["not_comparable_because"] == []
    assert same["delta"] == pytest.approx(-0.5) and same["favours"] == "report-2"


@pytest.mark.parametrize(
    ("part", "value"),
    [
        ("trajectories", [tracked("cube", [(0, 0, 0)])]),
        ("rest_states", [settled("cube", (0, 0, 0))]),
        ("contacts", contacts(1)),
    ],
)
def test_no_delta_across_source_captures(part, value):
    row = physical_row(part, value, value, source_capture_id="capture-2")
    assert refused_row(row, "source_capture_id_differs")
    assert physical_row(part, value, value)["favours"] == "neither"


@pytest.mark.parametrize(
    ("part", "build"),
    [
        ("trajectories", lambda real, guess: [tracked("cube", [real], guess)]),
        ("rest_states", lambda real, guess: [settled("cube", real, guess)]),
    ],
)
def test_rounding_favours_no_physical_error(part, build):
    def row(recorded, left, right):
        real, first, second = ((x, 0, 0) for x in (recorded, left, right))
        return physical_row(part, build(real, first), build(real, second))

    # Both predictions are 0.1 m off, on either side; the last pair at map coordinates.
    for recorded, left, right in (
        (0.3, 0.4, 0.2),
        (0.3, 0.2, 0.4),
        (5e6 + 0.3, 5e6 + 0.4, 5e6 + 0.2),
    ):
        tied = row(recorded, left, right)
        assert tied["baseline_value"] != tied["report_value"]
        assert tied["comparable"] is True and tied["favours"] == "neither"
    # A real difference, however small for a recording, still counts.
    assert row(0, 0.1, 0.100001)["favours"] == "report-1"
    assert row(0, 0.1, 0.099999)["favours"] == "report-2"


def test_rounding_favours_no_contact_at_the_tolerance():
    def scored(time):
        def event(at):
            return [{"elapsed_seconds": at, "bodies": ["cube", "floor"]}]

        return {"time_tolerance_seconds": 0.1, "predicted": event(time), "recorded": event(1)}

    # Both predictions are 0.1 s off; as floats, one offset is above 0.1 and one is below.
    assert 1.1 - 1 > 0.1 > 1 - 0.9
    row = physical_row("contacts", scored(1.1), scored(0.9))
    assert (row["baseline_value"], row["report_value"]) == (1, 1)
    assert row["comparable"] is True and row["favours"] == "neither"
    assert physical_row("contacts", scored(1.1), scored(1.101))["favours"] == "report-1"


def downstream_only(tasks, *, wins=(), **changes):
    """A report on downstream value alone. The policy with scenes succeeds at ``wins``."""

    def arm(policy, won):
        return {
            "policy_digest": policy,
            "trials": [
                {
                    "trial_id": f"{policy[0]}-{number}",
                    "task_id": task,
                    "environment": "real",
                    "success": task in won,
                }
                for number, task in enumerate(tasks)
            ],
        }

    policy = changes.pop("policy", B)
    value = {
        "sealed_protocol_digest": D,
        "sealed_claim_id": "holdout_claim_" + "0" * 32,
        "task_data_digest": "f" * 64,
        "scene_use": "augmentation",
        "without_scenes": arm(A, ()),
        "with_scenes": arm(policy, wins),
    }
    return evaluate_worldsim_suite({"world": LEARNED, "downstream_value": value | changes})


def downstream_row(left, right):
    (row,) = surfaces.build_comparison_view([left, right])["deltas"]["downstream_value"]
    return row


@pytest.mark.parametrize(
    ("tasks", "others"),
    [
        pytest.param(["t1", "t2"], ["t1"], id="subset"),
        pytest.param(["t1", "t2"], ["t2", "t3"], id="as-many-other-tasks"),
        pytest.param(["t1", "t2", "t2"], ["t1", "t1", "t2"], id="other-repeats"),
    ],
)
def test_no_delta_across_task_trials(tasks, others):
    row = downstream_row(downstream_only(tasks, wins=["t1"]), downstream_only(others, wins=["t1"]))
    assert row["baseline_value"] != row["report_value"]
    assert row["comparable"] is False and row["delta"] is None and row["favours"] is None
    assert row["not_comparable_because"] == ["task_trials_digest_differs"]


def test_downstream_delta_ignores_trial_order_and_the_policy_with_scenes():
    base = downstream_only(["t1", "t2", "t2"], wins=["t1"])
    row = downstream_row(base, downstream_only(["t2", "t1", "t2"], wins=["t2"], policy=C))
    assert row["comparable"] is True and row["not_comparable_because"] == []
    assert row["delta"] == pytest.approx(1 / 3) and row["favours"] == "report-2"


def test_equal_downstream_gains_favour_neither():
    def gained(before, after):
        def arm(policy, wins):
            trial = {"task_id": "pick", "environment": "real"}
            return {
                "policy_digest": policy,
                "trials": [
                    trial | {"trial_id": f"{policy[0]}-{number}", "success": number < wins}
                    for number in range(10)
                ],
            }

        return downstream_only(["pick"], without_scenes=arm(A, before), with_scenes=arm(B, after))

    for left, right in (((1, 2), (8, 9)), ((8, 9), (1, 2))):
        row = downstream_row(gained(*left), gained(*right))
        assert row["baseline_value"] == row["report_value"] == 0.1
        assert row["comparable"] is True
        assert (row["delta"], row["favours"]) == (0, "neither")
    assert downstream_row(gained(1, 2), gained(1, 3))["favours"] == "report-2"


def test_no_delta_across_scene_uses():
    base = downstream_only(["t1", "t2"], wins=["t1"])
    row = downstream_row(
        base, downstream_only(["t1", "t2"], wins=["t1", "t2"], scene_use="stress_testing")
    )
    assert row["comparable"] is False and row["delta"] is None and row["favours"] is None
    assert row["not_comparable_because"] == ["scene_use_differs"]


def test_a_report_in_the_first_format_is_refused(pair):
    old = pair[1].model_dump(mode="json") | {"format": "tessera-worldsim-evaluation-v1"}
    error = refused(surfaces.build_comparison_view, [pair[0], old])
    assert error.code == "evidence_invalid" and "at format" in error.detail


def test_comparison_refuses_bad_input(pair):
    build = surfaces.build_comparison_view
    assert refused(build, pair[:1]).code == "comparison_needs_two_reports"
    assert refused(build, [pair[0], pair[0]]).code == "comparison_duplicate_report"
    changed = pair[1].model_dump(mode="json") | {"inputs_digest": A}
    error = refused(build, [pair[0], changed])
    assert (error.code, error.reasons) == ("evidence_invalid", ("report_digest_mismatch",))


# -- rollout -------------------------------------------------------------------------------


def test_rollout_view_of_an_explicit_world(pair):
    payload = scene()
    view = surfaces.build_rollout_evidence_view(
        {"world": explicit(payload), "scene": payload, "report": pair[0].model_dump(mode="json")}
    )
    json.dumps(view, allow_nan=False)
    assert view["replay"]["scene_digest"] == explicit(payload)["scene_digest"]
    assert "seed" not in view["replay"]
    assert view["scene_validation"]["disposition"] == "accepted"
    assert view["scene_validation"]["basis"] == "recomputed"
    assert view["robotics_use"]["with_this_evidence"] == "physics_stress_scene"
    parameters = view["physical_parameters"]
    assert parameters["counts"] == {"measured": 1, "assumed": 1, "randomized": 1}
    assert parameters["fields"]["measured"][0]["field"] == "assets.cube.physics.mass"
    assert parameters["fields"]["randomized"][0]["low"] == 0.4
    assert "assets.cube.physics.restitution" in parameters["undeclared"]
    assert view["source_capture"]["group_key"] == "site-1"
    assert view["evaluation"]["report_digest"] == pair[0].report_digest


def test_rollout_view_of_a_learned_renderer(pair):
    lineage = scene()["lineage"]
    view = surfaces.build_rollout_evidence_view(
        {"world": LEARNED, "lineage": lineage, "report": pair[1]}
    )
    replay = view["replay"]
    assert (replay["seed"], replay["input_frames"]) == (7, [A])
    assert (replay["actions_digest"], replay["model_digest"]) == (B, C)
    assert "scene_digest" not in replay
    assert view["scene_validation"] == {
        "counts_as_policy_failure": False,
        "status": "not_applicable",
    }
    assert view["robotics_use"]["with_this_evidence"] == "visual_variation_only"
    assert view["source_capture"]["group_key"] == "site-1"


@pytest.mark.parametrize(
    ("key", "value", "issue", "bound"),
    [
        ("gravity", None, "gravity_missing", True),
        ("gravity", [0, 0, float("inf")], "gravity_invalid", False),
        ("assets", "none", "schema_invalid", False),
    ],
)
def test_a_rejected_scene_is_never_a_policy_failure(key, value, issue, bound):
    payload = scene() | {key: value}
    world = explicit(payload if bound else scene())
    view = surfaces.build_rollout_evidence_view({"world": world, "scene": payload})
    json.dumps(view, allow_nan=False)
    checked = view["scene_validation"]
    assert checked["disposition"] == "invalid_scene_discarded"
    assert checked["counts_as_policy_failure"] is False
    assert issue in {item["code"] for item in checked["issues"]}
    assert checked["bound_to_world"] is bound
    assert view["robotics_use"]["with_this_evidence"] == "none_scene_discarded"
    assert (view["physical_parameters"] is None) == (issue == "schema_invalid")


def test_non_finite_parameters_stay_serializable():
    payload = scene()
    payload["assets"][1]["physics"]["mass"]["value"] = float("nan")
    view = surfaces.build_rollout_evidence_view({"world": explicit(scene()), "scene": payload})
    json.dumps(view, allow_nan=False)
    assert view["physical_parameters"]["fields"]["measured"][0]["value"] == "nan"


def test_a_validation_without_its_scene_is_only_declared():
    result = validate_scene(scene()).model_dump(mode="json")
    view = surfaces.build_rollout_evidence_view(
        {"world": explicit(scene()), "scene_validation": result}
    )
    assert view["scene_validation"]["basis"] == "declared"
    assert view["physical_parameters"] is None


def test_rollout_parts_must_belong_together(pair):
    payload, moved = scene(), scene()
    moved["scene_id"] = "scene-2"
    bad = validate_scene(scene() | {"gravity": None})
    world = explicit(payload)
    counted = validate_scene(payload).model_dump(mode="json") | {"counts_as_policy_failure": True}
    cases = [
        ({"world": world, "scene": moved}, "rollout_scene_mismatch"),
        ({"world": world, "scene_validation": bad}, "rollout_scene_mismatch"),
        (
            {"world": world, "scene": payload, "scene_validation": bad},
            "rollout_validation_mismatch",
        ),
        ({"world": world, "scene_validation": counted}, "evidence_invalid"),
        ({"world": world, "report": pair[1]}, "rollout_report_mismatch"),
        ({"world": world, "lineage": payload["lineage"]}, "rollout_lineage_unexpected"),
        ({"world": LEARNED, "scene": payload}, "rollout_scene_unexpected"),
        ({"world": LEARNED, "extra": 1}, "evidence_invalid"),
    ]
    assert [refused(surfaces.build_rollout_evidence_view, item).code for item, _ in cases] == [
        code for _, code in cases
    ]


# -- gate ----------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def fresh_state(tmp_path_factory):
    """Creating the database runs every migration, so it is done once and copied."""
    state = tmp_path_factory.mktemp("fresh") / "state"
    initialize_state(state)
    return state


@pytest.fixture
def instance(tmp_path, monkeypatch, fresh_state):
    """A real control database, and the module installed but not enabled."""
    research_modules.reset_modules()
    entry = EntryPoint("worldsim", "tessera_worldsim", "tessera.research_modules")
    monkeypatch.setattr(
        research_modules, "_entry_points", lambda group: [entry] if group == entry.group else []
    )
    state = tmp_path / "state"
    shutil.copytree(fresh_state, state)
    yield state
    research_modules.reset_modules()


def set_module(state, *, on=True, digest=None):
    item = research_modules.installed_module("tessera.worldsim")
    _, config_digest = validate_module_config(item["config_model"], {})
    connection = sqlite3.connect(state / "tessera.sqlite3")
    with connection:
        connection.execute(
            """INSERT OR REPLACE INTO research_module_state (module_id, enabled, module_version,
               module_digest, config_json, config_digest, revision, updated_at, updated_by)
               VALUES ('tessera.worldsim', ?, '0.1.0', ?, '{}', ?, 1, '2026-01-01', 'owner')""",
            (int(on), digest or item["digest"], config_digest),
        )
    connection.close()


def files(root):
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_gate_follows_the_instance_state(instance):
    gate = surfaces.state_dir_gate(instance)
    assert gate() is False
    set_module(instance)
    assert gate() is True
    set_module(instance, on=False)
    assert gate() is False
    set_module(instance, digest=A)
    error = refused(surfaces.require_enabled, gate)
    assert error.code == CODE and "digest_mismatch" in error.detail
    # Asking never registers the module.
    assert research_modules.module_ids() == ()


def test_registry_gate_is_the_default(instance):
    assert refused(surfaces.require_enabled).code == CODE
    research_modules.load_plugin("worldsim")
    surfaces.require_enabled()


def test_connection_gate_only_reads(instance):
    set_module(instance)
    writes = []
    reads = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}

    def authorize(action, *_):
        if action in reads:
            return sqlite3.SQLITE_OK
        writes.append(action)
        return sqlite3.SQLITE_DENY

    connection = sqlite3.connect(instance / "tessera.sqlite3")
    connection.set_authorizer(authorize)
    surfaces.require_enabled(surfaces.connection_gate(connection))
    assert writes == [] and connection.total_changes == 0
    assert connection.row_factory is None
    connection.close()


def test_state_dir_gate_sees_a_commit_still_in_the_wal(instance):
    holder = sqlite3.connect(instance / "tessera.sqlite3")
    holder.execute("PRAGMA journal_mode = WAL")
    holder.execute("SELECT count(*) FROM research_module_state").fetchall()
    set_module(instance)
    assert (instance / "tessera.sqlite3-wal").stat().st_size > 0
    assert surfaces.state_dir_gate(instance)() is True
    holder.close()


# Runs statements in another process, which then dies without closing its connection. What it left
# in the -wal or -journal file stays there.
CRASHING_WRITER = """
import os, sqlite3, sys
connection = sqlite3.connect(sys.argv[1], isolation_level=None)
for statement in sys.argv[2:]:
    connection.execute(statement).fetchall()
os._exit(0)
"""
ENABLE = "UPDATE research_module_state SET enabled = 1"


def crash_after(state, *statements):
    database = str(state / "tessera.sqlite3")
    command = [sys.executable, "-c", CRASHING_WRITER, database, *statements]
    subprocess.run(command, check=True, timeout=60)


def test_state_dir_gate_never_reads_an_uncommitted_change(instance):
    set_module(instance, on=False)
    crash_after(
        instance,
        "PRAGMA journal_mode = DELETE",
        "CREATE TABLE filler (data BLOB)",
        "PRAGMA cache_size = 1",
        "BEGIN IMMEDIATE",
        ENABLE,
        # Larger than the page cache, so uncommitted pages are written to the main file.
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 200) "
        "INSERT INTO filler SELECT randomblob(4000) FROM n",
    )
    assert (instance / "tessera.sqlite3-journal").stat().st_size > 0
    uri = (instance / "tessera.sqlite3").as_uri() + "?immutable=1"
    connection = sqlite3.connect(uri, uri=True)
    # The hazard is real: a read that ignores the journal sees the module as enabled.
    assert connection.execute("SELECT enabled FROM research_module_state").fetchone() == (1,)
    connection.close()
    before = files(instance)
    assert refused(surfaces.require_enabled, surfaces.state_dir_gate(instance)).code == CODE
    assert files(instance) == before


def test_state_dir_gate_reads_a_crashed_log_only_with_its_index(instance):
    set_module(instance, on=False)
    crash_after(instance, "PRAGMA journal_mode = WAL", "PRAGMA wal_autocheckpoint = 0", ENABLE)
    before = files(instance)
    assert {"tessera.sqlite3-wal", "tessera.sqlite3-shm"} <= set(before)
    gate = surfaces.state_dir_gate(instance)
    assert gate() is True  # the commit is only in the log
    assert files(instance) == before

    (instance / "tessera.sqlite3-shm").unlink()
    before = files(instance)
    error = refused(surfaces.require_enabled, gate)
    assert error.code == CODE and "not closed cleanly" in error.detail
    assert files(instance) == before


@pytest.mark.parametrize("side_file", [None, "-wal", "-shm"])
def test_state_dir_gate_reads_an_idle_wal_database_without_side_files(instance, side_file):
    set_module(instance)
    connection = sqlite3.connect(instance / "tessera.sqlite3")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.close()
    if side_file:  # an empty leftover holds no commit
        (instance / f"tessera.sqlite3{side_file}").touch()
    before = files(instance)
    assert surfaces.state_dir_gate(instance)() is True
    assert files(instance) == before


def test_state_dir_gate_refuses_a_file_that_is_not_a_database(tmp_path):
    (tmp_path / "tessera.sqlite3").write_bytes(b"not a database")
    error = refused(surfaces.require_enabled, surfaces.state_dir_gate(tmp_path))
    assert error.code == CODE and "not a SQLite database" in error.detail


@pytest.mark.parametrize("gate", [disabled, broken, lambda: None, lambda: 1])
def test_anything_but_true_is_refused(gate):
    error = refused(surfaces.require_enabled, gate)
    assert error.code == CODE and "private detail" not in error.detail


def test_a_missing_instance_is_refused_and_not_created(tmp_path):
    assert refused(surfaces.require_enabled, surfaces.state_dir_gate(tmp_path / "no")).code == CODE
    assert list(tmp_path.iterdir()) == []


# -- caller-supplied ids -------------------------------------------------------------------


class RecordingSource:
    """Knows nothing, and records every id it is asked for."""

    def __init__(self):
        self.asked = []

    def report(self, report_digest):
        self.asked.append(report_digest)

    rollout = report


BAD_DIGESTS = ["../../etc/passwd", "", "a" * 63, "a" * 65, "A" * 64, "g" * 64, A + "\n", None]
BAD_ROLLOUT_IDS = [
    "../../etc/passwd",
    "a/b",
    "a\\b",
    "a..b",
    "a..",
    "..",
    ".hidden",
    "-flag",
    "",
    "run 1",
    "run-1\n",
    "r\u00fcn",
    "a" * 129,
    None,
]


@pytest.mark.parametrize("bad", BAD_DIGESTS)
def test_a_bad_report_digest_never_reaches_the_source(bad):
    source = RecordingSource()
    for digests in ([bad, A], [A, bad]):  # a good digest before it is not looked up either
        answer = surfaces.get_comparison(source, digests, gate=enabled)
        assert (answer.status, answer.body["code"]) == (422, "arguments_invalid")
        result = surfaces.call_tool(
            "tessera_worldsim_compare", {"report_digests": digests}, source=source, gate=enabled
        )
        assert result["isError"] and result["structuredContent"]["code"] == "arguments_invalid"
        if bad is not None:
            answer = client(source, enabled).get(
                "/worldsim/views/comparison", params={"report": digests}
            )
            assert (answer.status_code, answer.json()["code"]) == (422, "arguments_invalid")
    assert source.asked == []


@pytest.mark.parametrize("bad", BAD_ROLLOUT_IDS)
def test_a_bad_rollout_id_never_reaches_the_source(bad):
    source = RecordingSource()
    answer = surfaces.get_rollout(source, bad, gate=enabled)
    assert (answer.status, answer.body["code"]) == (422, "arguments_invalid")
    result = surfaces.call_tool(
        "tessera_worldsim_rollout", {"rollout_id": bad}, source=source, gate=enabled
    )
    assert result["isError"] and result["structuredContent"]["code"] == "arguments_invalid"
    if bad:
        path = f"/worldsim/views/rollouts/{quote(bad, safe='')}"
        # An id with a slash or only dots may not match the route at all.
        assert client(source, enabled).get(path).status_code in (404, 422)
    assert source.asked == []


def test_a_well_formed_id_reaches_the_source():
    source = RecordingSource()
    good = ["a", "run-1", "Run_1.v2", "a.-_", "a.", "9" * 128]
    for rollout_id in good:
        assert surfaces.get_rollout(source, rollout_id, gate=enabled).status == 404
        assert client(source, enabled).get(f"/worldsim/views/rollouts/{rollout_id}").json() == {
            "code": "evidence_not_found",
            "detail": "the rollout was not found",
        }
    assert source.asked == [item for item in good for _ in range(2)]


def test_the_mcp_schemas_state_the_enforced_formats():
    compare, rollout = (tool["inputSchema"]["properties"] for tool in surfaces.MCP_TOOLS)
    assert compare["report_digests"]["items"]["pattern"] == "^[0-9a-f]{64}$"
    schema = rollout["rollout_id"]
    assert (schema["minLength"], schema["maxLength"]) == (1, 128)
    pattern = re.compile(schema["pattern"])
    assert pattern.search("Run_1.v2") and not pattern.search("a..b")


# -- REST ----------------------------------------------------------------------------------


def client(source, gate):
    app = FastAPI()
    app.include_router(surfaces.build_fastapi_router(lambda: source, gate=gate))
    return TestClient(app)


def test_rest_serves_both_views(source, pair):
    web = client(source, enabled)
    digests = [item.report_digest for item in pair]
    answer = web.get("/worldsim/views/comparison", params={"report": digests})
    assert answer.status_code == 200
    assert answer.json() == surfaces.build_comparison_view(pair)
    answer = web.get("/worldsim/views/rollouts/run-1")
    assert answer.status_code == 200 and answer.json()["rollout_id"] == "run-1"


def test_rest_refuses_while_disabled(source):
    class Unread:
        def __getattr__(self, name):
            raise AssertionError("evidence was read while the module is disabled")

    web = client(Unread(), disabled)
    for path in ("comparison", f"comparison?report={A}&report={B}", "rollouts/run-1"):
        answer = web.get(f"/worldsim/views/{path}")
        assert answer.status_code == 409
        assert answer.json()["code"] == CODE and answer.json()["detail"]


def test_rest_has_get_routes_only(source):
    router = surfaces.build_fastapi_router(lambda: source, gate=enabled)
    assert [route.methods for route in router.routes] == [{"GET"}, {"GET"}]
    web = client(source, enabled)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        for path in ("comparison", "rollouts/run-1"):
            assert web.request(method, f"/worldsim/views/{path}").status_code == 405


def test_rest_refusals_are_coded(source, pair):
    get = surfaces.get_comparison
    assert get(source, [A], gate=enabled).status == 422
    assert get(source, [A, B], gate=enabled) == (
        404,
        {"code": "evidence_not_found", "detail": "a report was not found"},
    )
    assert surfaces.get_rollout(source, "nope", gate=enabled).status == 404
    swapped = surfaces.MappingSource({A: pair[0], B: pair[1]})
    assert get(swapped, [A, B], gate=enabled).body["code"] == "evidence_digest_mismatch"


def test_the_host_authenticates_in_the_source_dependency():
    def no_credential():
        raise HTTPException(401, "Unauthorized")

    app = FastAPI()
    app.include_router(surfaces.build_fastapi_router(no_credential, gate=enabled))
    assert TestClient(app).get("/worldsim/views/rollouts/run-1").status_code == 401


# -- MCP -----------------------------------------------------------------------------------


def test_mcp_tools_declare_read_only():
    assert [tool["name"] for tool in surfaces.MCP_TOOLS] == [
        "tessera_worldsim_compare",
        "tessera_worldsim_rollout",
    ]
    for tool in surfaces.MCP_TOOLS:
        assert tool["annotations"] == {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
        assert tool["inputSchema"]["additionalProperties"] is False


def test_mcp_serves_both_views(source, pair):
    digests = [item.report_digest for item in pair]
    arguments = {"report_digests": digests}
    result = surfaces.call_tool("tessera_worldsim_compare", arguments, source=source, gate=enabled)
    assert result["isError"] is False
    assert result["structuredContent"] == surfaces.build_comparison_view(pair)
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    arguments = {"rollout_id": "run-1"}
    result = surfaces.call_tool("tessera_worldsim_rollout", arguments, source=source, gate=enabled)
    assert result["structuredContent"]["rollout_id"] == "run-1"


def test_mcp_refuses_while_disabled(source):
    for name in ("tessera_worldsim_compare", "tessera_worldsim_rollout", "other"):
        result = surfaces.call_tool(name, {}, source=source, gate=disabled)
        assert result["isError"] is True
        assert result["structuredContent"]["code"] == CODE
        assert result["structuredContent"]["read_only"] is True


@pytest.mark.parametrize(
    ("name", "arguments", "code"),
    [
        ("other", {}, "tool_unknown"),
        ("tessera_worldsim_rollout", {}, "arguments_invalid"),
        ("tessera_worldsim_rollout", {"rollout_id": 1}, "arguments_invalid"),
        ("tessera_worldsim_rollout", {"rollout_id": "x", "write": True}, "arguments_invalid"),
        ("tessera_worldsim_compare", {"report_digests": "ab"}, "arguments_invalid"),
        ("tessera_worldsim_rollout", {"rollout_id": "x"}, "evidence_not_found"),
    ],
)
def test_mcp_refusals_are_coded(source, name, arguments, code):
    result = surfaces.call_tool(name, arguments, source=source, gate=enabled)
    assert result["isError"] and result["structuredContent"]["code"] == code


# -- CLI -----------------------------------------------------------------------------------


@pytest.fixture
def evidence(tmp_path, pair):
    folder = tmp_path / "evidence"
    folder.mkdir()
    for number, item in enumerate(pair, 1):
        (folder / f"{number}.json").write_text(item.model_dump_json())
    bundle = {
        "world": explicit(scene()),
        "scene": scene(),
        "report": pair[0].model_dump(mode="json"),
    }
    (folder / "rollout.json").write_text(json.dumps(bundle))
    return folder


def commands(evidence, *extra):
    return [
        ["compare", str(evidence / "1.json"), str(evidence / "2.json"), *extra],
        ["rollout", str(evidence / "rollout.json"), *extra],
    ]


def test_cli_prints_text_and_json(evidence, pair, capsys):
    compare, rollout = commands(evidence)
    assert main(compare, gate=enabled) == 0
    text = capsys.readouterr().out
    for expected in (
        "Visual quality is not physical truth",
        "[image quality, supports no claim]",
        "failure horizon: none seen up to 60 s",
        "failure horizon: 60 s (object_permanence)",
        "favours report-1",
    ):
        assert expected in text
    assert main([*compare, "--json"], gate=enabled) == 0
    assert json.loads(capsys.readouterr().out) == surfaces.build_comparison_view(pair)
    assert main(rollout, gate=enabled) == 0
    text = capsys.readouterr().out
    assert "counts as policy failure: no" in text
    assert "1 measured, 1 assumed, 1 randomized" in text
    assert "(group site-1)" in text


def test_cli_refuses_with_exit_2_while_disabled(instance, evidence, capsys, monkeypatch):
    monkeypatch.setenv("TESSERA_STATE_DIR", str(instance))
    missing = [["rollout", "missing.json"]]  # the module is checked before any file is read
    for argv in [*commands(evidence), *commands(evidence, "--json"), *missing]:
        assert main(argv) == 2
        out, err = capsys.readouterr()
        assert out == "" and err.startswith(f"{CODE}: ")


@pytest.mark.parametrize("journal", ["delete", "wal"])
@pytest.mark.parametrize("on", [True, False])
def test_every_surface_leaves_the_instance_and_evidence_unchanged(
    instance, evidence, source, pair, capsys, on, journal
):
    set_module(instance, on=on)
    connection = sqlite3.connect(instance / "tessera.sqlite3")
    connection.execute(f"PRAGMA journal_mode = {journal}")
    connection.close()
    root = instance.parent
    before, given = files(root), copy.deepcopy(source)

    gate = surfaces.state_dir_gate(instance)
    digests = [item.report_digest for item in pair]
    web = client(source, gate)
    status = 200 if on else 409
    assert web.get("/worldsim/views/comparison", params={"report": digests}).status_code == status
    assert web.get("/worldsim/views/rollouts/run-1").status_code == status
    arguments = {"report_digests": digests}
    result = surfaces.call_tool("tessera_worldsim_compare", arguments, source=source, gate=gate)
    assert result["isError"] is not on
    for argv in commands(evidence, "--state-dir", str(instance)):
        assert main(argv) == (0 if on else 2)
    capsys.readouterr()

    assert files(root) == before
    assert source == given
    assert research_modules.module_ids() == ()


def test_cli_refuses_bad_files(tmp_path, capsys):
    path = tmp_path / "bad.json"
    path.write_text('{"world": NaN}')
    assert main(["rollout", str(path)], gate=enabled) == 2
    assert capsys.readouterr().err.startswith("evidence_invalid: ")
    assert main(["rollout", str(tmp_path / "none.json")], gate=enabled) == 2
    assert capsys.readouterr().err.startswith("evidence_unreadable: ")


def test_cli_text_has_no_control_characters(tmp_path, capsys):
    payload = scene()
    payload["lineage"]["group_key"] = "a\x1b[31mb"
    path = tmp_path / "rollout.json"
    path.write_text(json.dumps({"world": explicit(payload), "scene": payload}))
    assert main(["rollout", str(path)], gate=enabled) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "a?[31mb" in out


# -- package -------------------------------------------------------------------------------


def test_the_package_registers_no_module():
    project = tomllib.loads(
        (REPO / "packages" / "tessera-worldsim-surfaces" / "pyproject.toml").read_text(
            encoding="utf-8"
        )
    )["project"]
    assert "entry-points" not in project
    assert project["scripts"] == {"tessera-worldsim-view": "tessera_worldsim_surfaces.cli:main"}
    assert canonical_digest(list(surfaces.MCP_TOOLS))  # plain JSON values
