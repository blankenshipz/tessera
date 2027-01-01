from __future__ import annotations

import argparse
import ast
import asyncio
import json
import re
import socket
import sys
import threading
import time
import tomllib
from importlib import import_module
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import tessera_robotics
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from tessera_robotics import (
    MODULE_ID,
    PACKAGE_CHECKS,
    ROBOTICS_METRIC_CATEGORIES,
    example_experiment,
)
from tessera_robotics_surfaces import (
    DISABLED_DETAIL,
    DISABLED_ERROR_CODE,
    PREFIX,
    READ_SCOPE,
    SURFACES,
    RoboticsSurfaceRefused,
    cli,
    mcp_tools,
    robotics_enabled,
    views,
)
from tessera_robotics_surfaces.api import build_router
from tessera_robotics_surfaces.views import RoboticsEvidenceStore, build_view

from tessera_control import research_modules

PACKAGE = Path(__file__).resolve().parents[1]
A, B, C = "a" * 64, "b" * 64, "c" * 64
START = 1_000_000_000
END = START + 100 * 20_000_000
STAGES = ["collect", "label", "admit", "retrain", "evaluate"]
NAMES = [surface.name for surface in SURFACES]


def on():
    return True


def off():
    return False


# Evidence


def stream(stream_id, modality, **changes):
    return {
        "stream_id": stream_id,
        "modality": modality,
        "clock_domain": "host",
        "nominal_hz": 50.0,
        "start_timestamp_ns": START,
        "end_timestamp_ns": END,
        "frame_count": 101,
        "sha256": A,
        **changes,
    }


def event(event_type, offset, **changes):
    return {"event_type": event_type, "timestamp_ns": START + offset, "actor": "op-1", **changes}


def episode(number, events=(), **changes):
    return {
        "episode_id": f"ep-{number}",
        "embodiment": {
            "robot_model": "Example arm",
            "robot_unit_id": "unit-1",
            "end_effector": "gripper",
            "dof": 7,
            "camera_ids": ["cam0"],
            "calibration_digest": A,
        },
        "site_id": f"site-{number}",
        "cell_id": f"cell-{number}",
        "task_id": f"task-{number}",
        "scene_id": f"scene-{number}",
        "object_ids": ["block-1"],
        "capture_session_id": f"capture-{number}",
        "operator_or_policy_digest": A,
        "task_instruction": "Put the block in the tray.",
        "streams": [
            stream("cam0", "video", timestamps_ns=[START, END]),
            stream("joints", "proprioception"),
        ],
        "action_spec": {
            "action_space": "joint_position",
            "units": "rad",
            "control_mode": "position",
            "normalization_digest": A,
            "chunk_length": 16,
            "execution_offset_steps": 0,
            "action_dim": 7,
        },
        "events": list(events),
        "duration_ns": END - START,
        **changes,
    }


def record(episode_id, completed=True, **changes):
    return {
        "episode_id": episode_id,
        "policy_digest": A,
        "level": 3,
        "task_id": "task-1",
        "site_id": "site-1",
        "object_id": "object-1",
        "session_id": "session-1",
        "completed_task": completed,
        "fractional_progress": 1.0 if completed else 0.5,
        "duration_s": 60.0,
        "failures_detected": 0,
        "recovered_without_help": 0,
        "recovered_with_help": 0,
        "unrecovered_failures": 0,
        "observation_age_ms": 10.0,
        "inference_time_ms": 20.0,
        "chunk_overlap_steps": 4,
        "deadline_misses": 1,
        "total_control_steps": 100,
        "chunk_join_discontinuity": 0.1,
        **changes,
    }


def intervention(episode_id, at=START + 5):
    return {
        "intervention_id": f"int-{episode_id}",
        "episode_id": episode_id,
        "operator_id": "op-1",
        "start_timestamp_ns": at,
        "end_timestamp_ns": at + 10,
        "reason": "Object slipped",
        "recovery_outcome": "recovered_with_help",
    }


def stop(episode_id, at=START + 1):
    return {
        "stop_id": f"stop-{episode_id}",
        "episode_id": episode_id,
        "timestamp_ns": at,
        "trigger_source": "force_limit",
        "severity": "major",
    }


def pair(number, a, b, **shared):
    return {
        "pair_id": f"p{number}",
        "record_a": record(f"a{number}", a, **shared),
        "record_b": record(f"b{number}", b, **{**shared, "policy_digest": B}),
    }


def protocol(**changes):
    return {
        "protocol_id": "ab-1",
        "policy_a_digest": A,
        "policy_b_digest": B,
        "interleaved_schedule": [["p1", A], ["p1", B], ["p2", B], ["p2", A]],
        "cluster_axes": ["session"],
        "blind_operator": True,
        "sealed_protocol_sha256": C,
        **changes,
    }


def campaign(version=1, weight=0.4, campaign_id="campaign-1"):
    return {
        "campaign_id": campaign_id,
        "experiment_version": version,
        "reward": {
            "reward_id": "reward-1",
            "version": "1",
            "specification_sha256": A,
            "description": "Weighted milestones",
            "progress_weights": {"grasped": weight},
        },
        "rounds": [
            {
                "round_index": index,
                "base_policy_digest": A,
                "target_episode_count": 100,
                "stages": STAGES,
            }
            for index in range(2)
        ],
        "holdout_protocol_sha256": B,
    }


def label(artifact_id="adv-1", **changes):
    return {
        "artifact_id": artifact_id,
        "round_index": 0,
        "episode_ids": ["ep-1"],
        "value_function_artifact_id": "vf-1",
        "value_function_sha256": C,
        "label_method": "n-step advantage",
        "positive_fraction": 0.3,
        "label_count": 20,
        "sha256": A,
        "provenance_digest": B,
        **changes,
    }


def session(session_id="practice-1", **changes):
    return {
        "session_id": session_id,
        "envelope": {
            "envelope_id": "env-1",
            "owner_release_id": "release-1",
            "policy_digest": A,
            "robot_model": "Example arm",
            "robot_unit_id": "unit-1",
            "site_id": "site-1",
            "cell_id": "cell-1",
            "workspace_bounds_m": {"x": [-0.5, 0.5], "y": [-0.5, 0.5], "z": [0.0, 1.0]},
            "max_force_n": 20.0,
            "max_speed_mps": 0.25,
            "max_duration_s": 3600.0,
            "stop_authority": "Local cell operator",
            "owner_signature_sha256": B,
            "issued_at_utc": "2026-01-01T00:00:00Z",
            "expires_at_utc": "2026-01-02T00:00:00Z",
            "cell_enforced_locally": True,
        },
        "imported_at_utc": "2026-01-03T00:00:00Z",
        "started_at_utc": "2026-01-01T10:00:00Z",
        "ended_at_utc": "2026-01-01T11:00:00Z",
        "actual_duration_s": 3600.0,
        "episode_manifests_sha256": [A],
        "episode_count": 1,
        "intervention_count": 2,
        "safety_stop_count": 1,
        "max_observed_force_n": 20.0,
        "max_observed_speed_mps": 0.25,
        "cell_receipt_sha256": C,
        "control_plane_online_update": False,
        **changes,
    }


def evidence():
    return {
        "plan": example_experiment(),
        "episodes": [
            episode(
                1,
                [
                    event("safety_stop", 30, reason="Force limit"),
                    event("intervention_start", 10),
                    event("intervention_end", 20),
                    event("success", 40),
                ],
            ),
            episode(
                2,
                [event("intervention_start", 15)],  # never ended
                source_capture_session_id="capture-9",
            ),
        ],
        "human_videos": [
            {
                "video_id": "vid-1",
                "task_id": "task-1",
                "scene_id": "scene-9",
                "object_ids": [],
                "capture_session_id": "capture-9",
                "camera_streams": [stream("cam0", "video")],
                "consent_record_id": "consent-1",
                "license_id": "CC-BY-4.0",
            }
        ],
        "eval_records": [
            record(
                "ep-1",
                failures_detected=1,
                recovered_with_help=1,
                interventions=[intervention("ep-1")],
                safety_stops=[stop("ep-1")],
            ),
            record("ep-3"),
            record("ep-4", False, failures_detected=1, unrecovered_failures=1),
            record("ep-3", False, level=0, fractional_progress=0.0),
            record("ep-5", policy_digest=B, safety_stops=[stop("ep-5")]),
        ],
        "paired_protocols": [protocol(), protocol(protocol_id="ab-2")],
        "paired_results": [
            {
                "protocol_id": "ab-1",
                "pairs": [
                    pair(1, False, True, session_id="s1"),
                    pair(2, True, True, session_id="s2"),
                ],
            }
        ],
        "rl_campaigns": [campaign(), campaign(weight=0.9), campaign(campaign_id="campaign-2")],
        "value_artifacts": [
            {
                "artifact_id": "vf-1",
                "round_index": 0,
                "model_digest": A,
                "training_dataset_digests": [B],
                "sha256": C,
                "trained_offline": True,
            }
        ],
        "advantage_artifacts": [
            label(),
            label("adv-2", round_index=1),
            label("adv-3", value_function_artifact_id="vf-missing"),
        ],
        "practice_sessions": [session(), session("practice-2", max_observed_force_n=21.0)],
    }


@pytest.fixture
def store():
    return RoboticsEvidenceStore.model_validate(evidence())


def client_for(router):
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


@pytest.fixture
def client(store):
    return client_for(build_router(store=store, enabled_fn=on))


def get(client, name, **query):
    response = client.get(f"{PREFIX}/{name}", params=query)
    assert response.status_code == 200, response.text
    return response.json()


# Level 2: installed, not enabled


def broken():
    raise RuntimeError("no answer")


def test_module_is_disabled_unless_someone_enables_it():
    assert robotics_enabled() is False
    assert robotics_enabled(broken) is False
    assert robotics_enabled(on) is True


def test_registering_the_module_with_core_enables_the_surfaces():
    research_modules.reset_modules()
    try:
        research_modules.register_module(tessera_robotics)
        assert robotics_enabled() is True
    finally:
        research_modules.reset_modules()
    assert robotics_enabled() is False


def test_core_answers_when_it_can(monkeypatch):
    # A core whose public registry has no ``module_enabled``: the registry alone answers.
    registry = SimpleNamespace(module_ids=lambda: ("tessera.robotics",))
    monkeypatch.setitem(sys.modules, "tessera_control.research_modules", registry)
    assert robotics_enabled() is True
    registry.module_ids = lambda: ("tessera.trading",)
    assert robotics_enabled() is False
    registry.module_ids = broken
    assert robotics_enabled() is False
    # The plugin loader's answer is preferred to the registry.
    registry.module_ids = lambda: ("tessera.robotics",)
    registry.module_enabled = lambda _module_id: False
    assert robotics_enabled() is False
    registry.module_enabled = broken
    assert robotics_enabled() is False


def test_the_public_answer_is_the_plugin_loaders(monkeypatch):
    # Asked on each call, so it is the control API's answer inside a separate MCP process.
    plugins = SimpleNamespace(module_enabled=lambda module_id: module_id == "tessera.robotics")
    monkeypatch.setitem(sys.modules, "tessera_control.module_plugins", plugins)
    assert research_modules.module_ids() == ()
    assert robotics_enabled() is True
    plugins.module_enabled = lambda _module_id: False
    assert robotics_enabled() is False
    monkeypatch.setitem(sys.modules, "tessera_control.module_plugins", None)
    assert robotics_enabled() is False  # no loader, no answer: not enabled


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("enabled_fn", [None, off, broken])
def test_disabled_routes_refuse(name, enabled_fn, store):
    client = client_for(build_router(store=store, enabled_fn=enabled_fn))
    for query in ({}, {"level": "not-a-level"}):  # the refusal comes before validation
        response = client.get(f"{PREFIX}/{name}", params=query)
        assert response.status_code == 409
        assert response.json() == {"code": "robotics_module_disabled", "detail": DISABLED_DETAIL}


@pytest.mark.parametrize("enabled_fn", [None, off])
def test_disabled_builders_refuse(enabled_fn, store):
    calls = [lambda: views.build_module_status_view(enabled_fn, store=store)]
    for builder in (
        views.build_episode_review_view,
        views.build_eval_summary_view,
        views.build_paired_comparisons_view,
        views.build_rl_campaigns_view,
        views.build_safety_incidents_view,
    ):
        calls.append(lambda builder=builder: builder(store, enabled_fn=enabled_fn))
    assert len(calls) == len(SURFACES)
    for call in calls:
        with pytest.raises(RoboticsSurfaceRefused) as refused:
            call()
        assert refused.value.code == DISABLED_ERROR_CODE
        assert str(refused.value) == f"robotics_module_disabled: {DISABLED_DETAIL}"


# Level 3: enabled


def test_every_route_answers_and_matches_its_builder(client, store):
    for name in NAMES:
        assert get(client, name) == json.loads(json.dumps(build_view(name, store, enabled_fn=on)))


def test_views_without_evidence_say_so():
    client = client_for(build_router(enabled_fn=on))
    for name in NAMES:
        assert not any(get(client, name)["evidence_supplied"].values())
    empty = RoboticsEvidenceStore(eval_records=())
    view = views.build_safety_incidents_view(empty, enabled_fn=on)
    assert view["incidents"] == []
    assert view["evidence_supplied"] == {
        "episodes": False,
        "eval_records": True,
        "paired_results": False,
        "practice_sessions": False,
    }


def test_module_status(client):
    view = get(client, "module-status")
    assert view["enabled"] is True and view["module_id"] == "tessera.robotics"
    # Core verifies none of the package's checks, and the view says so.
    assert view["required_checks"] == [] and "required_checks" not in view["manifest"]
    assert [(item["name"], item["verified_by_core"]) for item in view["package_checks"]] == [
        (name, False) for name in PACKAGE_CHECKS
    ]
    assert [item["name"] for item in view["metric_vocabulary"]] == list(ROBOTICS_METRIC_CATEGORIES)
    assert view["plan"]["status"] == "EXAMPLE"
    assert all(view["evidence_supplied"].values())


@pytest.mark.parametrize(
    ("holdout", "sealed"),
    [
        ({"protocol_sha256": "0" * 64}, False),
        ({"protocol_sha256": A}, True),
        ({"protocol_artifact_id": None, "protocol_sha256": None}, False),
    ],
)
def test_module_status_does_not_call_a_placeholder_sealed(holdout, sealed):
    plan = example_experiment()
    plan["sealed_holdout"] |= holdout
    store = RoboticsEvidenceStore.model_validate({"plan": plan})
    status = build_view("module-status", store, enabled_fn=on)
    assert status["plan"]["holdout_sealed"] is sealed


def test_episode_review(client):
    view = get(client, "episode-review")
    first, second = view["episodes"]
    assert first["sync_report"]["passed"] and view["sync_failed_count"] == 1
    assert [i["code"] for i in second["sync_report"]["issues"]] == ["unpaired_intervention"]
    assert first["group_keys"]["capture_session"] == "capture-1"
    assert second["group_keys"]["capture_session"] == "capture-2"
    assert second["group_keys"]["effective_capture_session"] == "capture-9"
    camera, joints = first["manifest"]["streams"]
    assert "timestamps_ns" not in camera
    # The joints list no timestamps, so their order and jitter were not checked.
    streams = first["sync_report"]["stats"]["streams"]
    assert (streams["cam0"]["timestamps_checked"], streams["joints"]["timestamps_checked"]) == (
        True,
        False,
    )
    assert first["sync_report"]["timestamps_checked"] is False
    assert view["sync_timestamps_unchecked_count"] == 2
    assert first["sync_report"]["timestamps_complete"] is False
    assert view["sync_timestamps_incomplete_count"] == 2
    assert (camera["listed_timestamp_count"], joints["listed_timestamp_count"]) == (2, None)
    assert [item["group_keys"]["cell"] for item in view["human_videos"]] == [None]


def test_episode_review_uses_the_plans_sync_limits(store):
    def review(plan):
        changed = store.model_copy(update={"plan": plan})
        view = views.build_episode_review_view(changed, episode_id="ep-1", enabled_fn=on)
        return view["sync_limits_source"], view["sync_failed_count"]

    assert review(None) == ("default", 0)
    assert review(store.plan) == ("plan", 0)
    skewed = store.episodes[0].streams[1].model_copy(update={"end_timestamp_ns": END + 5_000_000})
    first = store.episodes[0]
    first = first.model_copy(update={"streams": (first.streams[0], skewed)})
    store = store.model_copy(update={"episodes": (first,)})
    assert review(store.plan) == ("plan", 0)
    strict = store.plan.timestamp_sync.model_copy(update={"max_clock_skew_ms": 1.0})
    assert review(store.plan.model_copy(update={"timestamp_sync": strict})) == ("plan", 1)


@pytest.mark.parametrize(
    ("query", "episodes", "videos"),
    [
        ({"episode_id": "ep-2"}, ["ep-2"], 0),
        ({"task_id": "task-1"}, ["ep-1"], 1),
        ({"task_id": "task-2"}, ["ep-2"], 0),
        ({"episode_id": "ep-1", "task_id": "task-2"}, [], 0),
        ({"episode_id": "absent"}, [], 0),
    ],
)
def test_episode_filters(client, query, episodes, videos):
    view = get(client, "episode-review", **query)
    assert [item["manifest"]["episode_id"] for item in view["episodes"]] == episodes
    assert view["human_video_count"] == videos


def test_eval_summary_keeps_policies_levels_and_metrics_apart(client):
    view = get(client, "eval-summary")
    assert [(s["policy_digest"], s["level"]) for s in view["summaries"]] == [(A, 0), (A, 3), (B, 3)]
    assert (view["total_interventions"], view["total_safety_stops"]) == (1, 2)
    replay, cell, _ = view["summaries"]
    assert cell["counts"] == {
        "episodes": 3,
        "autonomous_successes": 1,
        "assisted_completions": 1,
        "not_completed": 1,
        "interventions": 1,
        "safety_stops": 1,
    }
    assert cell["outcome"]["autonomous_success_rate"] == pytest.approx(1 / 3)
    assert cell["outcome"]["assisted_completion_rate"] == pytest.approx(1 / 3)
    assert cell["latency"]["deadline_miss_rate"] == pytest.approx(0.01)
    assert cell["recovery"]["unrecovered_failures"] == 1
    assert replay["outcome"] is None and replay["counts"]["autonomous_successes"] is None
    # Offline replay never acts, so it reports no recovery and no incident counts either.
    assert replay["recovery"] is None and cell["recovery"]["assisted_recovery_rate"] == 0.5
    assert replay["counts"]["interventions"] is replay["counts"]["safety_stops"] is None
    assert replay["claim_scope"]["supports_task_success"] is False


def test_eval_filters(client, store):
    levels = [s["level"] for s in get(client, "eval-summary", policy_digest=A)["summaries"]]
    assert levels == [0, 3]
    assert get(client, "eval-summary", level=0)["episode_count"] == 1
    assert get(client, "eval-summary", policy_digest=B, level=0)["summaries"] == []
    assert client.get(f"{PREFIX}/eval-summary", params={"level": 5}).status_code == 422
    for level in (5, True, "3"):
        with pytest.raises(RoboticsSurfaceRefused, match="evaluation_level_unknown"):
            views.build_eval_summary_view(store, level=level, enabled_fn=on)


def test_paired_comparisons(client):
    view = get(client, "paired-comparisons")
    done, pending = view["comparisons"]
    assert done["schedule_complete"] and done["issues"] == []
    success = done["report"]["autonomous_success"]
    assert (success["mean_a"], success["mean_b"], success["difference"]) == (0.5, 1.0, 0.5)
    assert done["report"]["cluster_count"] == 2
    assert success["ci_low"] < 0.5 < success["ci_high"]
    assert pending["report"] is None and pending["missing_pair_ids"] == ["p1", "p2"]
    assert get(client, "paired-comparisons", protocol_id="ab-2")["comparison_count"] == 1


@pytest.mark.parametrize(
    ("pairs", "code"),
    [
        ([pair(9, True, True)], "pair_not_scheduled"),
        ([pair(1, True, True), pair(1, True, True)], "not_comparable"),
        ([pair(1, True, True), pair(2, True, True, level=4)], "not_comparable"),
        (
            [
                {
                    "pair_id": "p1",
                    "record_a": record("x", policy_digest=B),
                    "record_b": record("y"),
                }
            ],
            "policy_mismatch",
        ),
    ],
)
def test_trials_that_do_not_fit_the_protocol_get_no_statistics(pairs, code):
    store = RoboticsEvidenceStore.model_validate(
        {
            "paired_protocols": [protocol()],
            "paired_results": [{"protocol_id": "ab-1", "pairs": pairs}],
        }
    )
    (item,) = views.build_paired_comparisons_view(store, enabled_fn=on)["comparisons"]
    assert [issue["code"] for issue in item["issues"]] == [code]
    assert item["report"] is None


def test_rl_campaigns(client):
    view = get(client, "rl-campaigns")
    first, changed, other = view["campaigns"]
    assert [item["round_count"] for item in view["campaigns"]] == [2, 2, 2]
    assert first["reward_version_check"] is None and other["reward_version_check"] is None
    assert changed["reward_version_check"]["passed"] is False
    assert changed["reward_version_check"]["changed_fields"] == ["progress_weights"]
    good, wrong_round, orphan = [item["lineage"] for item in view["advantage_artifacts"]]
    assert good["passed"] is True
    assert good["admission_checked"] is False and good["holdout_checked"] is False
    assert [issue["code"] for issue in wrong_round["issues"]] == ["round_mismatch"]
    assert orphan["value_function_found"] is False and orphan["passed"] is None
    ok, over = view["practice_sessions"]
    assert ok["import_report"]["passed"] and ok["owner_signature_verified"] is False
    assert [issue["code"] for issue in over["import_report"]["issues"]] == ["force_exceeded"]
    assert view["practice_import_failed_count"] == 1

    filtered = get(client, "rl-campaigns", campaign_id="campaign-2")
    assert [item["spec"]["campaign_id"] for item in filtered["campaigns"]] == ["campaign-2"]
    assert filtered["filter_applies_to"] == ["campaigns"]
    assert len(filtered["practice_sessions"]) == 2


def test_safety_incidents_are_chronological_and_counted_per_source(client):
    view = get(client, "safety-incidents")
    times = [item["timestamp_ns"] for item in view["incidents"]]
    assert times == sorted(times) and len(times) == 6
    assert view["counts_by_source"] == {
        "episode_manifest": {"interventions": 2, "safety_stops": 1},
        "eval_record": {"interventions": 1, "safety_stops": 2},
    }
    manifest = [item for item in view["incidents"] if item["source"] == "episode_manifest"]
    assert [(i["episode_id"], i["kind"], i["paired"]) for i in manifest] == [
        ("ep-1", "intervention", True),
        ("ep-2", "intervention", False),
        ("ep-1", "safety_stop", None),
    ]
    assert [item["interventions"] for item in view["practice_session_counts"]] == [2, 2]


def test_safety_incident_filters(client):
    cell = get(client, "safety-incidents", cell_id="cell-1")
    # The evaluation record of ep-1 takes its cell from the manifest; ep-5 has none.
    assert {item["episode_id"] for item in cell["incidents"]} == {"ep-1"}
    assert len(cell["incidents"]) == 4 and cell["unknown_cell_excluded_count"] == 1
    site = get(client, "safety-incidents", site_id="site-2")
    assert {item["episode_id"] for item in site["incidents"]} == {"ep-2"}
    assert site["practice_session_counts"] == []


@pytest.mark.parametrize("error", [OverflowError, ZeroDivisionError, ValueError])
def test_evidence_that_cannot_be_computed_is_a_coded_refusal(error, snapshot, monkeypatch, capsys):
    def fail(_records):
        raise error("secret value")

    monkeypatch.setattr(views, "compute_latency_metrics", fail)
    store = RoboticsEvidenceStore.model_validate(evidence())
    response = client_for(build_router(store=store, enabled_fn=on)).get(f"{PREFIX}/eval-summary")
    assert response.status_code == 422
    assert response.json()["code"] == "evidence_not_computable"
    assert "secret value" not in response.text
    assert cli.run(parse("eval-summary", "--snapshot-file", str(snapshot)), enabled_fn=on) == 2
    assert capsys.readouterr().err.startswith("evidence_not_computable: ")


def test_a_small_timestamp_sample_counts_as_incomplete():
    streams = [stream("cam0", "video", timestamps_ns=[START, END])]
    store = RoboticsEvidenceStore.model_validate({"episodes": [episode(1, streams=streams)]})
    view = build_view("episode-review", store, enabled_fn=on)
    assert view["sync_failed_count"] == view["sync_timestamps_unchecked_count"] == 0
    assert view["sync_timestamps_incomplete_count"] == 1


@pytest.mark.parametrize("metadata", [{"k": "\ud800"}, {"\ud800": "v"}])
def test_metadata_that_is_not_utf8_is_refused(metadata, tmp_path, capsys):
    data = {"episodes": [episode(1, [event("reset", 1, metadata=metadata)])]}
    with pytest.raises(ValidationError):
        RoboticsEvidenceStore.model_validate(data)
    path = tmp_path / "surrogate.json"
    path.write_text(json.dumps(data))  # escaped, so the file itself is valid JSON
    assert cli.run(parse("episode-review", "--snapshot-file", str(path)), enabled_fn=on) == 2
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("snapshot_invalid: ")
    err.encode("utf-8")


@pytest.mark.parametrize("value", ["\ud800", float("nan")])
def test_a_view_that_cannot_be_sent_is_a_coded_refusal(value, store, monkeypatch, capsys):
    """Even if such a value got past validation, rendering must not fail outside the refusal."""
    first = store.episodes[0]
    bad = first.events[0].model_copy(update={"metadata": {"k": value}})
    first = first.model_copy(update={"events": (bad,)})
    store = store.model_copy(update={"episodes": (first,)})
    response = client_for(build_router(store=store, enabled_fn=on)).get(f"{PREFIX}/episode-review")
    assert response.status_code == 422
    assert response.json()["code"] == "evidence_not_computable"
    monkeypatch.setattr(cli, "read_snapshot", lambda _path: store)
    assert cli.run(parse("episode-review", "--snapshot-file", "x"), enabled_fn=on) == 2
    assert capsys.readouterr().err.startswith("evidence_not_computable: ")


def test_views_of_extreme_but_valid_evidence_are_served():
    largest = 2**63 - 1
    count = 10**12
    ends = {"start_timestamp_ns": 0, "end_timestamp_ns": largest}
    streams = [
        stream("cam0", "video", **ends, nominal_hz=1e6, frame_count=count, timestamps_ns=[0, 1]),
        stream("joints", "action", **ends, nominal_hz=1e-3, frame_count=0),
    ]
    metadata = {"i": -largest, "f": 1.7e308, "": "\x00\u2028\uffff\U0001f600"}
    extreme = {
        "duration_s": 1e7,
        "observation_age_ms": 1e9,
        "inference_time_ms": 1e9,
        "chunk_join_discontinuity": 1e12,
        "chunk_overlap_steps": count,
        "total_control_steps": count,
        "deadline_misses": count,
        "failures_detected": count,
        "unrecovered_failures": count,
    }
    data = evidence() | {
        "episodes": [
            episode(
                1,
                [event("reset", 0, metadata=metadata, reason="\x00\u2028")],
                streams=streams,
                duration_ns=largest,
            )
        ],
        "eval_records": [record(f"ep-{n}", **extreme) for n in range(3)]
        + [record(f"ep-{n}", policy_digest=B, duration_s=1e-3) for n in range(3)],
        "rl_campaigns": [campaign(version=count, weight=1.7e308)],
        "practice_sessions": [
            session(
                imported_at_utc="9999-12-31T23:59:59Z",
                started_at_utc="0001-01-01T00:00:00Z",
                ended_at_utc="9999-12-31T23:59:59Z",
                actual_duration_s=1.7e308,
                max_observed_force_n=1.7e308,
                max_observed_speed_mps=1.7e308,
                intervention_count=count,
            )
        ],
    }
    store = RoboticsEvidenceStore.model_validate(json.loads(json.dumps(data)))
    client = client_for(build_router(store=store, enabled_fn=on))
    for name in NAMES:
        get(client, name)


@pytest.mark.parametrize(
    "data",
    [
        {"episodes": [episode(1, streams=[stream("cam0", "video", nominal_hz=1e308)])]},
        {"episodes": [episode(1, streams=[stream("cam0", "video", nominal_hz=1e-320)])]},
        {"episodes": [episode(1, streams=[stream("cam0", "video", end_timestamp_ns=10**320)])]},
        {"eval_records": [record("ep-1", duration_s=5e-324)]},
        {"eval_records": [record(f"ep-{n}", observation_age_ms=1.7e308) for n in range(2)]},
    ],
)
def test_cli_refuses_unrealistic_numbers_in_a_snapshot(data, tmp_path, capsys):
    path = tmp_path / "extreme.json"
    path.write_text(json.dumps(data))
    assert cli.run(parse("module-status", "--snapshot-file", str(path)), enabled_fn=on) == 2
    assert capsys.readouterr().err.startswith("snapshot_invalid: ")


def test_incidents_held_only_by_a_paired_trial_are_logged_once():
    held = pair(1, True, True, safety_stops=())
    held["record_a"]["safety_stops"] = [stop("a1")]
    data = {
        "paired_protocols": [protocol()],
        "paired_results": [{"protocol_id": "ab-1", "pairs": [held]}],
    }
    for extra in ({}, {"eval_records": [held["record_a"]]}):
        store = RoboticsEvidenceStore.model_validate({**data, **extra})
        view = views.build_safety_incidents_view(store, enabled_fn=on)
        assert [item["incident_id"] for item in view["incidents"]] == ["stop-a1"]


def test_unmatched_intervention_events_stay_visible():
    data = episode(
        1,
        [
            event("intervention_end", 5),
            event("intervention_start", 10),
            event("intervention_start", 20),
            event("intervention_end", 30),
        ],
    )
    store = RoboticsEvidenceStore.model_validate({"episodes": [data]})
    view = views.build_safety_incidents_view(store, enabled_fn=on)
    assert [
        (item["timestamp_ns"] - START, item["paired"], item["end_timestamp_ns"] is None)
        for item in view["incidents"]
    ] == [(5, False, False), (10, False, True), (20, True, False)]


# The store


def test_store_is_immutable_and_builders_leave_it_unchanged(store):
    before = store.model_dump_json()
    for name in NAMES:
        build_view(name, store, enabled_fn=on)
    assert store.model_dump_json() == before
    with pytest.raises(ValidationError, match="frozen"):
        store.episodes = ()
    assert RoboticsEvidenceStore.model_validate(json.loads(before)) == store


@pytest.mark.parametrize(
    "data",
    [
        {"episodes": [episode(1), episode(1)]},
        {"eval_records": [record("ep-1"), record("ep-1")]},
        {"paired_protocols": [protocol(), protocol()]},
        {"paired_results": [{"protocol_id": "ab-1", "pairs": []}]},
        {"practice_sessions": [session(), session()]},
        {"motion_commands": []},
    ],
)
def test_store_refuses_ambiguous_or_unknown_evidence(data):
    with pytest.raises(ValidationError):
        RoboticsEvidenceStore.model_validate(data)


# Read-only


def test_router_serves_exactly_the_surfaces_with_get_only(client):
    router = build_router(enabled_fn=on)
    assert [route.path for route in router.routes] == [surface.path for surface in SURFACES]
    assert all(route.methods <= {"GET", "HEAD"} for route in router.routes)
    for surface in SURFACES:
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert client.request(method, surface.path, json={}).status_code == 405


def test_declared_queries_match_the_routes():
    for route, surface in zip(build_router(enabled_fn=on).routes, SURFACES, strict=True):
        served = tuple((p.name, p.field_info.is_required()) for p in route.dependant.query_params)
        assert served == surface.query


def test_core_mode_authenticates_after_the_enabled_check():
    """Without ``enabled_fn`` core decides, so core's authentication must apply too."""
    core = pytest.importorskip("tessera_control.external_agent_api")

    def calls(dependant):
        yield dependant.call
        for child in dependant.dependencies:
            yield from calls(child)

    for route in build_router().routes:
        found = list(calls(route.dependant))
        assert core.external_actor in found
        gate = next(i for i, c in enumerate(found) if getattr(c, "__name__", "") == "gate")
        assert gate < found.index(core.external_actor)


def test_core_mode_needs_a_principal_that_may_read(monkeypatch):
    core = pytest.importorskip("tessera_control.external_agent_api")
    plugins = SimpleNamespace(module_enabled=lambda _module_id: True)
    monkeypatch.setitem(sys.modules, "tessera_control.module_plugins", plugins)
    app = FastAPI()
    app.include_router(build_router())
    app.dependency_overrides[core.external_actor] = lambda: {"id": "actor-1"}
    client = TestClient(app)
    path = f"{PREFIX}/module-status"
    # No data store to ask, so the read is refused.
    response = client.get(path)
    assert response.status_code == 403
    assert response.json()["code"] == "robotics_read_authorization_unavailable"

    asked = []

    def authorize(actor, action):
        asked.append((actor["id"], action))
        if len(asked) > 1:
            raise HTTPException(403, "no data:read")

    app.state.research_data = SimpleNamespace(authorize=authorize)
    assert client.get(path).status_code == 200
    assert client.get(path).status_code == 403
    assert asked == [("actor-1", "read")] * 2


@pytest.mark.parametrize("failure", ["module missing", "name missing", "import missing"])
def test_core_mode_without_core_authentication_refuses_everyone(failure, store, monkeypatch):
    name = "tessera_control.external_agent_api"
    if failure == "module missing":
        monkeypatch.setitem(sys.modules, name, None)
    elif failure == "name missing":
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    else:
        monkeypatch.delitem(sys.modules, name, raising=False)
        monkeypatch.setitem(sys.modules, "tessera_control.external_agent_models", None)
    plugins = SimpleNamespace(module_enabled=lambda _module_id: True)
    monkeypatch.setitem(sys.modules, "tessera_control.module_plugins", plugins)
    client = client_for(build_router(store=store))
    for surface in NAMES:
        for headers in ({}, {"Authorization": "Bearer example"}):
            response = client.get(f"{PREFIX}/{surface}", headers=headers)
            assert response.status_code == 503
            assert response.json()["code"] == "robotics_authentication_unavailable"


def test_descriptions_say_core_verifies_no_check():
    server = Server()
    mcp_tools.register(server, Client(), enabled_fn=on)
    tool, _hints = server.tools["tessera_robotics_module_status"]
    route = next(r for r in build_router(enabled_fn=on).routes if r.path.endswith("module-status"))
    for text in (tool.__doc__, route.description):
        assert "package_checks" in text and "verified_by_core" in text
        assert "required checks" not in text


class Server:
    """The part of an MCP server that a tool set uses."""

    def __init__(self):
        self.tools = {}

    def tool(self, *, annotations):
        def add(function):
            self.tools[function.__name__] = (function, annotations)
            return function

        return add


class Client:
    def __init__(self):
        self.calls = []

    async def research_get(self, path, cursor=None, query=None):
        self.calls.append((path, cursor, query))
        return {"path": path}


@pytest.mark.parametrize(
    ("actions", "enabled_fn"),
    [(None, None), ({READ_SCOPE}, None), ({READ_SCOPE}, off), (set(), on), ({"data:write"}, on)],
)
def test_mcp_registers_nothing_when_disabled_or_out_of_scope(actions, enabled_fn):
    server = Server()
    assert mcp_tools.register(server, Client(), actions, enabled_fn=enabled_fn) == []
    assert server.tools == {}


def test_mcp_tools_are_read_only_and_call_their_routes():
    server, client = Server(), Client()
    names = mcp_tools.register(server, client, frozenset({READ_SCOPE}), enabled_fn=on)
    assert names == list(server.tools) == [surface.tool for surface in SURFACES]
    for surface in SURFACES:
        function, hints = server.tools[surface.tool]
        assert hints.readOnlyHint is True
        assert hints.destructiveHint is False and hints.openWorldHint is False
        assert function.__doc__
        query = {name: 1 if name == "level" else "x" for name, _required in surface.query}
        assert asyncio.run(function(**query)) == {"path": surface.path}
        asyncio.run(function())
        assert client.calls[-2:] == [(surface.path, None, query), (surface.path, None, {})]


def test_mcp_declarations_cover_every_surface():
    specs = mcp_tools.tool_declarations()
    assert [(spec.name, spec.path) for spec in specs] == [(s.tool, s.path) for s in SURFACES]
    for spec in specs:
        assert (spec.method, spec.scope, spec.permission) == ("GET", READ_SCOPE, "read")
        assert vars(spec.annotations) == {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        }


# CLI


def parse(*argv):
    parser = argparse.ArgumentParser()
    cli.add_parser(parser.add_subparsers(required=True))
    return parser.parse_args(["surfaces", *argv])


@pytest.fixture
def snapshot(tmp_path):
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps(evidence()))
    return path


@pytest.mark.parametrize("name", NAMES)
def test_cli_refuses_while_disabled(name, snapshot, capsys):
    for argv in ([name], [name, "--snapshot-file", str(snapshot)]):
        arguments = parse(*argv)
        assert arguments.handler(arguments) == 2
        out, err = capsys.readouterr()
        assert out == "" and err == f"robotics_module_disabled: {DISABLED_DETAIL}\n"


@pytest.mark.parametrize("name", NAMES)
def test_cli_reads_a_snapshot_without_changing_it(name, snapshot, store, capsys):
    before = snapshot.read_bytes()
    assert cli.run(parse(name, "--snapshot-file", str(snapshot)), enabled_fn=on) == 0
    view = json.loads(capsys.readouterr().out)
    assert view == json.loads(json.dumps(build_view(name, store, enabled_fn=on)))
    assert snapshot.read_bytes() == before
    assert list(snapshot.parent.iterdir()) == [snapshot]


@pytest.mark.parametrize("source", ["--snapshot-file", "--owner-header"])
def test_cli_refuses_a_filter_that_is_not_text(source, snapshot, header, capsys):
    path = snapshot if source == "--snapshot-file" else header
    # How Python passes on an argument byte that is not UTF-8.
    arguments = parse("episode-review", "--task-id", "\udcff", source, str(path))
    assert cli.run(arguments, enabled_fn=on) == 2
    assert capsys.readouterr().err == "filter_invalid: task_id is not valid UTF-8 text\n"


def test_cli_passes_filters_to_the_view(snapshot, capsys):
    arguments = parse("eval-summary", "--level", "0", "--snapshot-file", str(snapshot))
    assert cli.run(arguments, enabled_fn=on) == 0
    assert json.loads(capsys.readouterr().out)["episode_count"] == 1


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (None, "snapshot_unreadable"),
        ("not json", "snapshot_invalid"),
        ("[]", "snapshot_invalid"),
        ('{"episodes": [{"episode_id": "secret value"}]}', "snapshot_invalid"),
    ],
)
def test_cli_refuses_a_bad_snapshot(content, code, tmp_path, capsys):
    path = tmp_path / "bad.json"
    if content is not None:
        path.write_text(content)
    assert cli.run(parse("module-status", "--snapshot-file", str(path)), enabled_fn=on) == 2
    err = capsys.readouterr().err
    assert err.startswith(f"{code}: ") and "secret value" not in err


def test_cli_needs_one_source(snapshot, capsys):
    assert cli.run(parse("module-status"), enabled_fn=on) == 2
    assert capsys.readouterr().err.startswith("source_required: ")
    with pytest.raises(SystemExit):
        parse("module-status", "--owner-header", "h", "--snapshot-file", str(snapshot))


@pytest.fixture
def header(tmp_path):
    path = tmp_path / "header"
    path.write_text("Authorization: Bearer example\n")
    path.chmod(0o600)
    return path


def test_cli_sends_one_get_to_the_route(header, monkeypatch, capsys):
    seen = []

    class Opener:
        def open(self, request, timeout):
            seen.append(request)
            return SimpleResponse()

    class SimpleResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_error):
            return None

        def read(self, limit):
            return b'{"ok": true}'[:limit]

    monkeypatch.setattr(cli.urllib.request, "build_opener", lambda *_handlers: Opener())
    arguments = parse("episode-review", "--task-id", "a b", "--owner-header", str(header))
    assert cli.run(arguments, enabled_fn=on) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    (request,) = seen
    assert request.get_method() == "GET" and request.data is None
    assert request.full_url == f"http://127.0.0.1:8765{PREFIX}/episode-review?task_id=a+b"
    assert request.get_header("Authorization") == "Bearer example"


def test_cli_relays_a_coded_refusal():
    body = json.dumps({"code": DISABLED_ERROR_CODE, "detail": DISABLED_DETAIL}).encode()
    assert str(cli._refusal(409, body)) == f"{DISABLED_ERROR_CODE}: {DISABLED_DETAIL}"
    assert str(cli._refusal(500, b"<html>")) == "control_refused: HTTP 500"


@pytest.fixture
def raw_server():
    """Serves one fixed byte string, valid HTTP or not, to one loopback connection."""
    listeners, threads = [], []

    def serve(answer):
        listener = socket.create_server(("127.0.0.1", 0))
        listener.settimeout(20)
        listeners.append(listener)

        def reply():
            connection, _address = listener.accept()
            with connection:
                connection.settimeout(20)
                connection.recv(65_536)
                connection.sendall(answer)

        threads.append(threading.Thread(target=reply, daemon=True))
        threads[-1].start()
        return f"http://127.0.0.1:{listener.getsockname()[1]}"

    yield serve
    for thread in threads:
        thread.join(20)
    for listener in listeners:
        listener.close()


def http(body, status="200 OK", length=None):
    size = len(body) if length is None else length
    return f"HTTP/1.1 {status}\r\nContent-Length: {size}\r\n\r\n".encode() + body


CHUNKED = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (b"this is not http\r\n\r\n", "control_bad_response"),  # BadStatusLine
        (CHUNKED + b"zz\r\n", "control_bad_response"),  # IncompleteRead
        (http(b'{"ok"', length=100), "control_bad_response"),
        (http(b"[" * 200_000), "control_bad_response"),  # RecursionError
        (http(b"[" * 5_000 + b"]" * 5_000), "control_bad_response"),  # may parse, by Python version
        (http(b'{"x": NaN}'), "control_bad_response"),
        (http(b"\xff"), "control_bad_response"),
        (http(b"[" * 60_000, "500 Oops"), "control_refused"),
        (http(b'{"code": ["x"], "detail": 1}', "409 Conflict"), "control_refused"),
        (http(b"[]", "502 Bad Gateway", length=100), "control_refused"),
    ],
)
def test_cli_refuses_a_malformed_answer(answer, code, raw_server, header, capsys):
    url = raw_server(answer)
    arguments = parse("module-status", "--owner-header", str(header), "--control-url", url)
    assert cli.run(arguments, enabled_fn=on) == 2
    out, err = capsys.readouterr()
    assert out == "" and err.startswith(f"{code}: ")


def test_cli_bounds_the_nesting(raw_server, header, capsys):
    limit = cli.MAX_RESPONSE_DEPTH
    for depth, expected in ((limit, 0), (limit + 1, 2)):
        for left, right in ((b"[", b"]"), (b'{"a":', b"}")):
            inner = b"1" if left != b"[" else b""
            url = raw_server(http(left * depth + inner + right * depth))
            arguments = parse("module-status", "--owner-header", str(header), "--control-url", url)
            assert cli.run(arguments, enabled_fn=on) == expected
    assert set(capsys.readouterr().err.splitlines()) == {
        "control_bad_response: the answer is nested too deeply"
    }


def test_views_are_far_shallower_than_the_nesting_limit(client):
    for name in NAMES:
        assert not cli._deeper_than(get(client, name), cli.MAX_RESPONSE_DEPTH // 2)


def test_cli_bounds_the_answer(raw_server, header, monkeypatch, capsys):
    monkeypatch.setattr(cli, "MAX_RESPONSE_BYTES", 10)
    for body, expected in ((b'{"a": 123}', 0), (b'{"a": 1234}', 2)):
        url = raw_server(http(body))
        arguments = parse("module-status", "--owner-header", str(header), "--control-url", url)
        assert cli.run(arguments, enabled_fn=on) == expected
    assert capsys.readouterr().err == "control_bad_response: the answer is over 10 bytes\n"


@pytest.mark.parametrize(
    "url", ["https://127.0.0.1:1", "http://example.com:80", "http://127.0.0.1", "http://[::1"]
)
def test_cli_sends_the_header_only_to_loopback(url, header, capsys):
    arguments = parse("module-status", "--owner-header", str(header), "--control-url", url)
    assert cli.run(arguments, enabled_fn=on) == 2
    assert capsys.readouterr().err.startswith("control_url_invalid: ")


def test_cli_refuses_a_header_file_others_can_read(header, capsys):
    header.chmod(0o644)
    arguments = parse("module-status", "--owner-header", str(header))
    assert cli.run(arguments, enabled_fn=on) == 2
    assert capsys.readouterr().err.startswith("owner_header_invalid: ")


# Package


def test_entry_points_resolve():
    project = tomllib.loads((PACKAGE / "pyproject.toml").read_text())["project"]
    groups = project["entry-points"]
    hooks = {
        "routers": "tessera_robotics_surfaces.api:build_router",
        "mcp_tools": "tessera_robotics_surfaces.mcp_tools:register",
        "cli": "tessera_robotics_surfaces.cli:add_parser",
    }
    assert groups == {
        f"tessera.module.{kind}": {"robotics.surfaces": hook} for kind, hook in hooks.items()
    }
    # The name rule of the neutral plugin loader: a namespace, then an optional plugin name.
    rule = re.compile(r"([a-z][a-z0-9]{0,31})(?:\.[a-z][a-z0-9_]{0,63})?")
    for kind in hooks:
        (name,) = groups[f"tessera.module.{kind}"]
        match = rule.fullmatch(name)
        assert match and f"tessera.{match[1]}" == MODULE_ID
        assert PREFIX.startswith(f"/{match[1]}/")
    for hook in hooks.values():
        module, name = hook.split(":")
        assert callable(getattr(import_module(module), name))


def test_package_imports_no_robot_sdk():
    allowed = set(sys.stdlib_module_names) | {
        "fastapi",
        "mcp",
        "pydantic",
        "tessera_control",
        "tessera_robotics",
        "tessera_robotics_datasets",
        "tessera_robotics_eval",
        "tessera_robotics_rl",
        "tessera_robotics_surfaces",
    }
    paths = sorted((PACKAGE / "src").rglob("*.py"))
    assert paths
    for path in paths:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0
                names = [node.module]
            else:
                continue
            assert {name.split(".")[0] for name in names} <= allowed, path


# -- a separate command process decides enablement the way the instance does ----------------


def serve_once(status, body):
    """A loopback service answering one request with ``status`` and ``body``; records requests."""
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(20)
    seen = []

    def reply():
        try:
            connection, _address = listener.accept()
        except OSError:
            return
        with connection:
            connection.settimeout(20)
            seen.append(connection.recv(65_536))
            reason = "OK" if status == 200 else "Conflict"
            connection.sendall(
                f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )

    threading.Thread(target=reply, daemon=True).start()
    return listener, seen


def test_cli_with_owner_header_lets_the_enabled_service_decide(header, capsys):
    listener, seen = serve_once(200, b'{"enabled": true}')
    try:
        port = listener.getsockname()[1]
        arguments = parse(
            "module-status",
            "--owner-header",
            str(header),
            "--control-url",
            f"http://127.0.0.1:{port}",
        )
        # No enabled_fn and an empty process registry, as in a separate command process.
        assert cli.run(arguments) == 0
    finally:
        listener.close()
    out, err = capsys.readouterr()
    assert json.loads(out) == {"enabled": True} and err == ""
    assert len(seen) == 1


def test_cli_with_owner_header_relays_the_services_disabled_refusal(header, capsys):
    body = json.dumps({"code": DISABLED_ERROR_CODE, "detail": DISABLED_DETAIL}).encode()
    listener, seen = serve_once(409, body)
    try:
        port = listener.getsockname()[1]
        arguments = parse(
            "module-status",
            "--owner-header",
            str(header),
            "--control-url",
            f"http://127.0.0.1:{port}",
        )
        assert cli.run(arguments) == 2
    finally:
        listener.close()
    out, err = capsys.readouterr()
    assert out == "" and err == f"{DISABLED_ERROR_CODE}: {DISABLED_DETAIL}\n"
    assert len(seen) == 1


def write_module_row(state_dir, *, enabled=True, digest=None):
    from importlib.metadata import EntryPoint

    from tessera_control import research_modules
    from tessera_control.research_module_state import validate_module_config
    from tessera_control.store import _connect, initialize_state, utc_now

    initialize_state(state_dir)
    entries = [EntryPoint("robotics", "tessera_robotics", "tessera.research_modules")]
    original = research_modules._entry_points
    research_modules._entry_points = lambda group: (
        entries if group == "tessera.research_modules" else []
    )
    try:
        item = research_modules.installed_module(MODULE_ID)
    finally:
        research_modules._entry_points = original
    config = {"mode": "data_only"}
    _, config_digest = validate_module_config(tessera_robotics.config_model(), config)
    connection = _connect(state_dir / "tessera.sqlite3")
    try:
        connection.execute(
            """INSERT OR REPLACE INTO research_module_state
            (module_id, enabled, module_version, module_digest, config_json,
             config_digest, revision, updated_at, updated_by)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, 'test')""",
            (
                MODULE_ID,
                int(enabled),
                item["manifest"].module_version,
                digest or item["digest"],
                json.dumps(config),
                config_digest,
                utc_now(),
            ),
        )
        connection.commit()
    finally:
        connection.close()


@pytest.fixture
def installed_robotics(monkeypatch):
    from importlib.metadata import EntryPoint

    from tessera_control import research_modules

    entries = [EntryPoint("robotics", "tessera_robotics", "tessera.research_modules")]
    monkeypatch.setattr(
        research_modules,
        "_entry_points",
        lambda group: entries if group == "tessera.research_modules" else [],
    )


def snapshot_listing(state_dir):
    return sorted((p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in state_dir.iterdir())


@pytest.mark.parametrize("journal", ["delete", "wal"])
def test_cli_snapshot_reads_the_instances_enabled_state(
    journal, snapshot, tmp_path, installed_robotics, capsys
):
    import sqlite3

    state_dir = tmp_path / "state"
    write_module_row(state_dir)
    connection = sqlite3.connect(state_dir / "tessera.sqlite3")
    connection.execute(f"PRAGMA journal_mode={journal}")
    connection.close()
    if journal == "wal":  # keep the writer's WAL open, as a running service would
        writer = sqlite3.connect(state_dir / "tessera.sqlite3")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("UPDATE research_module_state SET revision = revision")
        writer.commit()
        assert (state_dir / "tessera.sqlite3-wal").is_file()
    before = snapshot_listing(state_dir)
    arguments = parse(
        "module-status", "--snapshot-file", str(snapshot), "--state-dir", str(state_dir)
    )
    assert cli.run(arguments) == 0
    assert json.loads(capsys.readouterr().out)["module_id"] == MODULE_ID
    assert snapshot_listing(state_dir) == before  # read-only, no side files created
    if journal == "wal":
        writer.close()


@pytest.mark.parametrize("case", ["disabled", "digest_mismatch", "no_row", "no_database"])
def test_cli_snapshot_refuses_when_the_instance_has_not_enabled_it(
    case, snapshot, tmp_path, installed_robotics, capsys
):
    state_dir = tmp_path / "state"
    if case == "disabled":
        write_module_row(state_dir, enabled=False)
    elif case == "digest_mismatch":
        write_module_row(state_dir, digest="0" * 64)
    elif case == "no_row":
        from tessera_control.store import initialize_state

        initialize_state(state_dir)
    else:
        state_dir.mkdir()
    arguments = parse(
        "module-status", "--snapshot-file", str(snapshot), "--state-dir", str(state_dir)
    )
    assert cli.run(arguments) == 2
    out, err = capsys.readouterr()
    assert out == "" and err == f"{DISABLED_ERROR_CODE}: {DISABLED_DETAIL}\n"
    if case == "no_database":
        assert list(state_dir.iterdir()) == []  # never creates a database


def test_cli_state_dir_without_a_snapshot_or_owner_header_is_refused(tmp_path, capsys):
    arguments = parse("module-status", "--state-dir", str(tmp_path))
    assert cli.run(arguments, enabled_fn=on) == 2
    assert capsys.readouterr().err.startswith("state_dir_invalid: ")


def test_cli_owner_header_ignores_the_state_dir_the_module_hook_supplies(
    header, tmp_path, monkeypatch, capsys
):
    # Core's module command hook sets state_dir on every module command it runs.
    seen = []

    class Opener:
        def open(self, request, timeout):
            seen.append(request)

            class Response:
                def __enter__(self):
                    return self

                def __exit__(self, *_error):
                    return None

                def read(self, limit):
                    return b'{"ok": true}'[:limit]

            return Response()

    monkeypatch.setattr(cli.urllib.request, "build_opener", lambda *_handlers: Opener())
    arguments = parse("module-status", "--owner-header", str(header))
    arguments.state_dir = tmp_path
    assert cli.run(arguments) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    assert len(seen) == 1


def test_cli_snapshot_reads_a_live_wal_instance_while_it_is_written(
    snapshot, tmp_path, installed_robotics, capsys
):
    import sqlite3

    state_dir = tmp_path / "state"
    write_module_row(state_dir)
    database = state_dir / "tessera.sqlite3"
    keeper = sqlite3.connect(database)  # an open connection keeps the WAL side files
    keeper.execute("PRAGMA journal_mode=wal")
    keeper.execute("PRAGMA wal_autocheckpoint=0")
    keeper.execute("CREATE TABLE pad (b BLOB)")
    keeper.execute("INSERT INTO pad VALUES (zeroblob(8000000))")
    keeper.commit()
    stop = threading.Event()

    def write():
        writer = sqlite3.connect(database)
        while not stop.is_set():
            writer.execute("UPDATE pad SET b = b")
            writer.commit()
            time.sleep(0.005)
        writer.close()

    thread = threading.Thread(target=write, daemon=True)
    thread.start()
    try:
        time.sleep(0.1)
        assert (state_dir / "tessera.sqlite3-shm").is_file()
        before = sorted(p.name for p in state_dir.iterdir())
        for _ in range(4):
            arguments = parse(
                "module-status",
                "--snapshot-file",
                str(snapshot),
                "--state-dir",
                str(state_dir),
            )
            assert cli.run(arguments) == 0
            assert json.loads(capsys.readouterr().out)["module_id"] == MODULE_ID
        assert sorted(p.name for p in state_dir.iterdir()) == before
    finally:
        stop.set()
        thread.join(10)
        keeper.close()


def contents(state_dir):
    import hashlib

    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in state_dir.iterdir()
        if not p.name.endswith("-shm")
    }


def test_cli_snapshot_live_wal_read_needs_no_temporary_directory(
    snapshot, tmp_path, installed_robotics, capsys, monkeypatch
):
    import sqlite3
    import tempfile

    state_dir = tmp_path / "state"
    write_module_row(state_dir)
    keeper = sqlite3.connect(state_dir / "tessera.sqlite3")  # keeps the WAL side files
    try:
        keeper.execute("PRAGMA journal_mode=wal")
        keeper.execute("UPDATE research_module_state SET revision = revision")
        keeper.commit()
        assert (state_dir / "tessera.sqlite3-shm").is_file()

        def no_temporary_directory(*args, **kwargs):
            raise OSError("the temporary directory is unavailable")

        monkeypatch.setattr(tempfile, "TemporaryDirectory", no_temporary_directory)
        before = contents(state_dir)
        arguments = parse(
            "module-status", "--snapshot-file", str(snapshot), "--state-dir", str(state_dir)
        )
        assert cli.run(arguments) == 0
        assert json.loads(capsys.readouterr().out)["module_id"] == MODULE_ID
        assert contents(state_dir) == before  # the database and its WAL are unchanged
    finally:
        keeper.close()
