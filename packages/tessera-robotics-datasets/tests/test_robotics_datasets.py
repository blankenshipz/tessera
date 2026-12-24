from __future__ import annotations

import ast
import copy
import json
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from tessera_robotics import GroupDisjointSplitPolicy, check_group_disjointness
from tessera_robotics_datasets import (
    EpisodeEvent,
    EpisodeManifest,
    HumanVideoManifest,
    build_dataset_group_index,
    check_episode_sync,
    extract_group_keys,
)

SHA = "a" * 64
MS = 1_000_000
START = 1_000_000_000
PERIOD = 20 * MS  # 50 Hz
FRAMES = 101
END = START + (FRAMES - 1) * PERIOD


def stream(stream_id="cam0", modality="video", **changes):
    return {
        "stream_id": stream_id,
        "modality": modality,
        "clock_domain": "host",
        "nominal_hz": 50.0,
        "start_timestamp_ns": START,
        "end_timestamp_ns": END,
        "frame_count": FRAMES,
        "dropped_frame_count": 0,
        "sha256": SHA,
        **changes,
    }


def event(event_type, timestamp_ns=START + PERIOD, **changes):
    return {"event_type": event_type, "timestamp_ns": timestamp_ns, "actor": "op-1", **changes}


def episode_data(**changes):
    return {
        "episode_id": "ep-1",
        "embodiment": {
            "robot_model": "Example arm",
            "robot_unit_id": "unit-1",
            "end_effector": "parallel gripper",
            "dof": 7,
            "camera_ids": ["cam0"],
            "calibration_digest": SHA,
        },
        "site_id": "site-1",
        "cell_id": "cell-1",
        "task_id": "task-1",
        "scene_id": "scene-1",
        "object_ids": ["block-1", "tray-1"],
        "capture_session_id": "session-1",
        "operator_or_policy_digest": SHA,
        "task_instruction": "Put the block in the tray.",
        "streams": [stream(), stream("joints", "proprioception")],
        "action_spec": {
            "action_space": "joint_position",
            "units": "rad",
            "control_mode": "position",
            "normalization_digest": SHA,
            "chunk_length": 16,
            "execution_offset_steps": 0,
            "action_dim": 7,
        },
        "events": [event("success", END)],
        "duration_ns": END - START,
        **changes,
    }


def episode(**changes):
    return EpisodeManifest.model_validate(episode_data(**changes))


def video_data(**changes):
    return {
        "video_id": "vid-1",
        "task_id": "task-1",
        "scene_id": "scene-9",
        "object_ids": ["block-9"],
        "capture_session_id": "session-9",
        "camera_streams": [stream()],
        "language_instructions": ["Put the block in the tray."],
        "consent_record_id": "consent-1",
        "license_id": "CC-BY-4.0",
        **changes,
    }


def track(**changes):
    return {
        "track_id": "hand-1",
        "camera_stream_id": "cam0",
        "hand": "left",
        "inferred": True,
        "estimator": "example estimator",
        "sha256": SHA,
        **changes,
    }


def codes(manifest, **limits):
    report = check_episode_sync(manifest, **limits)
    assert report.passed is (not report.issues)
    return {issue.code for issue in report.issues}


# -- manifests ---------------------------------------------------------------------------


def test_episode_round_trips_through_json():
    manifest = episode()
    assert manifest.schema_version == "1"
    assert EpisodeManifest.model_validate_json(manifest.model_dump_json()) == manifest
    assert EpisodeManifest.model_validate(manifest.model_dump(mode="json")) == manifest


@pytest.mark.parametrize(
    "changes",
    [
        {"unknown": 1},
        {"schema_version": "2"},
        {"episode_id": " "},
        {"duration_ns": 0},
        {"duration_ns": "5"},
        {"streams": []},
        {"streams": [stream(), stream()]},
        {"object_ids": ["a", "a"]},
        {"streams": [stream(nominal_hz=0.0)]},
        {"streams": [stream(nominal_hz=float("inf"))]},
        {"streams": [stream(nominal_hz=None)]},
        {"streams": [stream(end_timestamp_ns=START - 1)]},
        {"streams": [stream(modality="audio")]},
        {"streams": [stream(sha256="ABC")]},
        {"events": [event("progress_step")]},
        {"events": [event("progress_step", progress_fraction=1.5)]},
        {"events": [event("reset", metadata={"x": float("nan")})]},
        {"events": [event("reset", metadata={"k": "\ud800"})]},
        {"events": [event("reset", metadata={"\ud800": 1})]},
        {"capture_session_id": "g", "source_capture_session_id": "g"},
    ],
)
def test_invalid_episodes_are_refused(changes):
    with pytest.raises(ValidationError):
        episode(**changes)


def test_manifest_is_frozen():
    with pytest.raises(ValidationError):
        episode().task_id = "other"


def test_canonical_digest_ignores_key_order_and_tracks_content():
    data = episode_data()
    reordered = json.loads(json.dumps(dict(reversed(data.items()))))
    digest = EpisodeManifest.model_validate(data).canonical_digest()
    assert EpisodeManifest.model_validate(reordered).canonical_digest() == digest
    assert len(digest) == 64
    assert episode(task_id="task-2").canonical_digest() != digest
    # The manifest format's identity: an accidental format change must fail here.
    assert digest == "be4e2be052453986fc420927f96a51ea7a2836039699422af9a507023d5c0a74"


def test_event_metadata_keeps_types():
    item = EpisodeEvent.model_validate(event("reset", metadata={"a": True, "b": 1, "c": "x"}))
    assert item.metadata == {"a": True, "b": 1, "c": "x"}
    assert item.metadata["a"] is True


def test_event_metadata_cannot_change_after_validation():
    manifest = episode(events=[event("reset", metadata={"a": 1})])
    digest = manifest.canonical_digest()
    for metadata in (manifest.events[0].metadata, episode().events[0].metadata):
        with pytest.raises(TypeError, match="frozen"):
            metadata["x"] = float("nan")
    assert manifest.canonical_digest() == digest
    assert EpisodeManifest.model_validate_json(manifest.model_dump_json()) == manifest
    # An integer too long to print would break the digest.
    with pytest.raises(ValidationError):
        episode(events=[event("reset", metadata={"x": 10**5000})])


# -- human video -------------------------------------------------------------------------


def test_human_video_accepts_labelled_inferred_hand_motion():
    manifest = HumanVideoManifest.model_validate(video_data(hand_motion_tracks=[track()]))
    assert manifest.contains_robot_actions is False
    assert manifest.hand_motion_tracks[0].inferred is True
    assert manifest.canonical_digest() == manifest.canonical_digest()


@pytest.mark.parametrize("modality", ["action", "proprioception", "tactile", "language"])
def test_human_video_refuses_non_camera_streams(modality):
    with pytest.raises(ValidationError, match="camera streams only"):
        HumanVideoManifest.model_validate(video_data(camera_streams=[stream(modality=modality)]))


@pytest.mark.parametrize(
    "changes",
    [
        {"contains_robot_actions": True},
        {"action_spec": episode_data()["action_spec"]},
        {"inferred_hand_motion_labeled": False},
        {"hand_motion_tracks": [track(inferred=False)]},
        {"hand_motion_tracks": [{k: v for k, v in track().items() if k != "inferred"}]},
        {"hand_motion_tracks": [track(camera_stream_id="cam7")]},
        {"hand_motion_tracks": [track(), track()]},
        {"consent_record_id": ""},
        {"consent_record_id": "  "},
        {"license_id": ""},
        {"license_id": None},
    ],
)
def test_human_video_refusals(changes):
    with pytest.raises(ValidationError):
        HumanVideoManifest.model_validate(video_data(**changes))


@pytest.mark.parametrize("field", ["consent_record_id", "license_id"])
def test_human_video_requires_consent_and_license(field):
    data = video_data()
    del data[field]
    with pytest.raises(ValidationError, match=field):
        HumanVideoManifest.model_validate(data)


# -- sync --------------------------------------------------------------------------------


def full_stamps():
    return [START + i * PERIOD for i in range(FRAMES)]


def test_synchronized_episode_passes_with_stats():
    manifest = episode(streams=[stream(timestamps_ns=full_stamps()), stream("j", "action")])
    report = check_episode_sync(manifest)
    assert report.passed and report.issues == ()
    assert report.stats["start_skew_ms"] == 0
    assert report.stats["clock_domains"] == ["host"]
    assert report.stats["streams"]["cam0"]["expected_frame_count"] == FRAMES
    assert report.stats["streams"]["cam0"]["max_jitter_ms"] == 0


@pytest.mark.parametrize("side", ["start_timestamp_ns", "end_timestamp_ns"])
def test_clock_skew_boundary(side):
    base = {"start_timestamp_ns": START, "end_timestamp_ns": END}[side]
    sign = 1 if side.startswith("start") else -1

    def skewed(ns):
        return episode(streams=[stream(), stream("j", "action", **{side: base + sign * ns})])

    assert codes(skewed(20 * MS)) == set()
    assert "clock_skew" in codes(skewed(20 * MS + 1))
    assert codes(skewed(20 * MS + 1), max_clock_skew_ms=30.0) == set()


@pytest.mark.parametrize("second", [START, START + PERIOD])
def test_non_monotonic_timestamps_fail(second):
    stamps = [START + PERIOD, second, START + 3 * PERIOD]
    assert codes(episode(streams=[stream(timestamps_ns=stamps)])) == {"non_monotonic_timestamps"}


def test_timestamps_outside_the_stream_fail():
    stamps = [START - 1, START + PERIOD]
    assert "timestamp_out_of_bounds" in codes(episode(streams=[stream(timestamps_ns=stamps)]))


def test_more_timestamps_than_frames_fail():
    manifest = episode(streams=[stream(frame_count=FRAMES - 1, timestamps_ns=full_stamps())])
    assert codes(manifest) == {"timestamp_count_mismatch"}


def test_jitter_and_undeclared_gaps():
    stamps = full_stamps()
    stamps[50] += 16 * MS
    assert codes(episode(streams=[stream(timestamps_ns=stamps)])) == {"excess_jitter"}
    assert codes(episode(streams=[stream(timestamps_ns=stamps)]), max_jitter_ms=17.0) == set()

    gap = full_stamps()
    del gap[50]
    missing = {"timestamps_ns": gap, "frame_count": FRAMES - 1}
    assert codes(episode(streams=[stream(dropped_frame_count=1, **missing)])) == set()
    assert codes(episode(streams=[stream(**missing)])) == {"excess_jitter"}


def test_strided_timestamp_sample_is_not_jitter():
    assert codes(episode(streams=[stream(timestamps_ns=full_stamps()[::10])])) == set()


def test_dropped_frame_ratio():
    def dropped(count):
        return episode(streams=[stream(frame_count=FRAMES - count, dropped_frame_count=count)])

    assert codes(dropped(2)) == set()
    assert codes(dropped(3)) == {"excess_dropped_frames"}
    assert codes(dropped(3), max_dropped_frame_ratio=0.05) == set()


def test_frame_count_must_match_duration_and_rate():
    assert codes(episode(streams=[stream(frame_count=FRAMES + 10)])) == {"frame_count_mismatch"}
    # Undeclared losses count against the drop budget as well.
    assert codes(episode(streams=[stream(frame_count=50)])) == {
        "frame_count_mismatch",
        "excess_dropped_frames",
    }


def test_duration_must_match_streams():
    assert codes(episode(duration_ns=END - START + 21 * MS)) == {"duration_mismatch"}


def test_event_bounds_are_inclusive():
    assert codes(episode(events=[event("reset", START), event("success", END)])) == set()
    for stamp in (START - 1, END + 1):
        assert codes(episode(events=[event("reset", stamp)])) == {"event_out_of_bounds"}


@pytest.mark.parametrize(
    ("kinds", "bad_index"),
    [
        (["intervention_start"], 0),
        (["intervention_end"], 0),
        (["intervention_start", "intervention_start", "intervention_end"], 0),
        (["intervention_start", "intervention_end", "intervention_end"], 2),
    ],
)
def test_unpaired_interventions_fail(kinds, bad_index):
    events = [event(kind, START + i * PERIOD) for i, kind in enumerate(kinds)]
    report = check_episode_sync(episode(events=events))
    assert [(i.code, i.event_index) for i in report.issues] == [
        ("unpaired_intervention", bad_index)
    ]


def test_paired_interventions_pass_in_any_listed_order():
    events = [event("intervention_end", START + 9 * PERIOD), event("intervention_start", START)]
    assert codes(episode(events=events)) == set()


def test_language_stream_is_bounded_but_not_aligned():
    def language(at):
        return stream(
            "text",
            "language",
            nominal_hz=None,
            start_timestamp_ns=at,
            end_timestamp_ns=at,
            frame_count=1,
        )

    assert codes(episode(streams=[stream(), language(START + 50 * PERIOD)])) == set()
    assert codes(episode(streams=[stream(), language(END + 1)])) == {"stream_out_of_bounds"}
    assert "no_timed_stream" in codes(episode(streams=[language(START)]))


@pytest.mark.parametrize("limit", [-1.0, float("nan"), float("inf")])
@pytest.mark.parametrize("name", ["max_clock_skew_ms", "max_dropped_frame_ratio", "max_jitter_ms"])
def test_invalid_limits_are_refused(name, limit):
    with pytest.raises(ValueError, match=name):
        check_episode_sync(episode(), **{name: limit})


def test_skipped_timestamp_checks_are_reported():
    bare = check_episode_sync(episode(streams=[stream(), stream("j", "action")]))
    assert bare.passed and bare.timestamps_checked is False
    assert [s["timestamps_checked"] for s in bare.stats["streams"].values()] == [False, False]
    assert "max_jitter_ms" not in bare.stats["streams"]["cam0"]

    mixed = check_episode_sync(
        episode(streams=[stream(timestamps_ns=full_stamps()), stream("j", "action")])
    )
    assert mixed.timestamps_checked is False
    assert mixed.stats["streams"]["cam0"]["timestamps_checked"] is True
    assert mixed.stats["streams"]["j"]["timestamps_checked"] is False

    # One listed timestamp of many has no interval to check.
    single = check_episode_sync(episode(streams=[stream(timestamps_ns=[START])]))
    assert single.timestamps_checked is False
    sample = check_episode_sync(episode(streams=[stream(timestamps_ns=[START, END])]))
    assert sample.timestamps_checked is True
    assert sample.stats["streams"]["cam0"]["timestamps_complete"] is False


def test_a_sample_of_timestamps_is_not_reported_as_complete():
    full = stream(timestamps_ns=full_stamps())
    assert check_episode_sync(episode(streams=[full])).timestamps_complete is True
    # Two timestamps are enough to check an interval, but leave every other frame unchecked.
    sample = check_episode_sync(episode(streams=[full, stream("j", timestamps_ns=[START, END])]))
    assert sample.passed and sample.timestamps_checked is True
    assert sample.timestamps_complete is False
    bare = check_episode_sync(episode(streams=[full, stream("j")]))
    assert bare.timestamps_checked is bare.timestamps_complete is False


@pytest.mark.parametrize(
    "changes",
    [
        {"nominal_hz": 1e308},
        {"nominal_hz": 1e-320},
        {"end_timestamp_ns": 10**320},
        {"timestamps_ns": [START, 10**320]},
        {"frame_count": 10**320},
        {"dropped_frame_count": 10**320},
    ],
)
def test_unrealistic_stream_numbers_are_refused(changes):
    with pytest.raises(ValidationError):
        episode(streams=[stream(**changes)])


def test_sync_numbers_stay_finite_at_the_bounds():
    for rate in (1e-3, 1e6):
        extreme = stream(
            nominal_hz=rate,
            start_timestamp_ns=0,
            end_timestamp_ns=2**63 - 1,
            frame_count=10**12,
            timestamps_ns=[0, 1, 2**63 - 1],
        )
        report = check_episode_sync(episode(streams=[extreme], duration_ns=2**63 - 1))
        json.dumps(report.stats, allow_nan=False)


# -- grouping ----------------------------------------------------------------------------


def variant(n, **changes):
    return episode(
        **{
            "episode_id": f"ep-{n}",
            "cell_id": f"cell-{n}",
            "task_id": f"task-{n}",
            "scene_id": f"scene-{n}",
            "object_ids": [f"object-{n}"],
            "capture_session_id": f"session-{n}",
            **changes,
        }
    )


POLICY = GroupDisjointSplitPolicy(
    disjoint_axes=("task", "scene", "object", "cell", "capture_session"), min_holdout_groups=1
)


def check(train, evaluation, holdout):
    return check_group_disjointness(
        *(build_dataset_group_index(split) for split in (train, evaluation, holdout)), POLICY
    )


def test_episode_group_keys():
    keys = extract_group_keys(episode())
    assert (keys.item_id, keys.task, keys.scene, keys.cell) == (
        "ep-1",
        "task-1",
        "scene-1",
        "cell-1",
    )
    assert keys.object_keys == ("block-1", "tray-1")
    assert keys.capture_session == keys.effective_capture_session == "session-1"


def test_generated_scene_inherits_source_capture_session():
    keys = extract_group_keys(variant(2, source_capture_session_id="session-1"))
    assert keys.capture_session == "session-2"
    assert keys.effective_capture_session == "session-1"


def test_human_video_group_keys_have_no_cell():
    keys = extract_group_keys(HumanVideoManifest.model_validate(video_data()))
    assert (keys.item_id, keys.cell, keys.effective_capture_session) == ("vid-1", None, "session-9")


def test_index_feeds_the_split_check():
    assert check([variant(1)], [variant(2)], [variant(3)]).passed


def test_generated_scene_leaks_into_source_holdout():
    generated = variant(1, source_capture_session_id="session-3")
    report = check([generated], [variant(2)], [variant(3)])
    assert not report.passed
    assert [(o.axis, o.group, o.left_items, o.right_items) for o in report.overlaps] == [
        ("capture_session", "session-3", ("ep-1",), ("ep-3",))
    ]


def test_human_video_shares_groups_with_episodes():
    video = HumanVideoManifest.model_validate(
        video_data(task_id="task-8", capture_session_id="session-3")
    )
    report = check([video], [variant(2)], [variant(3)])
    assert [overlap.axis for overlap in report.overlaps] == ["capture_session"]
    assert report.items_without_key == {"cell": ("vid-1",)}


def test_index_refuses_duplicate_ids():
    with pytest.raises(ValueError, match="duplicate"):
        build_dataset_group_index([episode(), copy.deepcopy(episode())])


def test_only_allowed_imports():
    allowed = set(sys.stdlib_module_names) | {
        "pydantic",
        "tessera_robotics",
        "tessera_robotics_datasets",
    }
    root = Path(__file__).resolve().parents[1] / "src"
    sources = list(root.rglob("*.py"))
    assert sources
    for path in sources:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0
                names = [node.module]
            else:
                continue
            assert {name.split(".")[0] for name in names} <= allowed, path
