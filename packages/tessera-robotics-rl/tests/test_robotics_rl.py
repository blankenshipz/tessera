from __future__ import annotations

import ast
import hashlib
import json
import sys
from pathlib import Path

import pytest
import tessera_robotics_rl as rl
from pydantic import ValidationError
from tessera_robotics_rl import (
    AdvantageLabelArtifact,
    ExperienceCampaignSpec,
    ExperienceRoundSpec,
    PracticeSessionImport,
    RewardDefinition,
    SignedPracticeEnvelope,
    ValueFunctionArtifact,
    check_reward_change_versioning,
    validate_artifact_lineage,
    validate_practice_session_import,
)

A, B, C = "a" * 64, "b" * 64, "c" * 64
ZERO = "0" * 64
STAGES = ["collect", "label", "admit", "retrain", "evaluate"]


def reward(**changes):
    return {
        "reward_id": "reward-1",
        "version": "1",
        "specification_sha256": A,
        "description": "Weighted milestones",
        "progress_weights": {"grasped": 0.4, "placed": 0.6},
        **changes,
    }


def round_spec(index=0, **changes):
    return {
        "round_index": index,
        "base_policy_digest": A,
        "target_episode_count": 100,
        "stages": STAGES,
        **changes,
    }


def campaign(version=1, reward_changes=None, **changes):
    return ExperienceCampaignSpec.model_validate(
        {
            "campaign_id": "campaign-1",
            "experiment_version": version,
            "reward": reward(**(reward_changes or {})),
            "rounds": [round_spec(0), round_spec(1)],
            "holdout_protocol_sha256": B,
            **changes,
        }
    )


# Campaigns


def test_campaign_is_batch_only_and_round_trips():
    spec = campaign()
    assert spec.rounds[0].stages == tuple(STAGES)
    assert spec.online_updates_allowed is False
    assert spec.rounds[0].online_control_plane_updates_forbidden is True
    assert ExperienceCampaignSpec.model_validate(json.loads(spec.model_dump_json())) == spec


@pytest.mark.parametrize(
    "stages",
    [
        [],
        STAGES[:-1],
        STAGES[::-1],
        ["collect", "admit", "label", "retrain", "evaluate"],
        ["collect", "label", "admit", "evaluate", "retrain"],
        [*STAGES, "collect"],
        ["collect", "label", "admit", "online_update", "evaluate"],
    ],
)
def test_round_stages_must_be_complete_and_ordered(stages):
    with pytest.raises(ValidationError, match="stages"):
        ExperienceRoundSpec.model_validate(round_spec(stages=stages))


@pytest.mark.parametrize("value", [True, 1, None, "false"])
def test_online_updates_cannot_be_allowed(value):
    with pytest.raises(ValidationError, match="online_updates_allowed"):
        campaign(online_updates_allowed=value)


@pytest.mark.parametrize("value", [False, 0, None])
def test_round_online_updates_stay_forbidden(value):
    with pytest.raises(ValidationError, match="online_control_plane_updates_forbidden"):
        ExperienceRoundSpec.model_validate(round_spec(online_control_plane_updates_forbidden=value))


@pytest.mark.parametrize("indexes", [[], [1], [0, 2], [1, 0], [0, 0]])
def test_rounds_are_numbered_without_gaps(indexes):
    with pytest.raises(ValidationError, match="rounds"):
        campaign(rounds=[round_spec(index) for index in indexes])


def test_campaign_refuses_unknown_keys_placeholder_holdout_and_mutation():
    with pytest.raises(ValidationError, match="Extra inputs"):
        campaign(live_updates=True)
    with pytest.raises(ValidationError, match="placeholder"):
        campaign(holdout_protocol_sha256=ZERO)
    with pytest.raises(ValidationError, match="frozen"):
        campaign().experiment_version = 2


@pytest.mark.parametrize("weights", [{}, {"a": 0.0}, {"a": -1.0}, {"a": float("nan")}])
def test_reward_weights_must_be_usable(weights):
    with pytest.raises(ValidationError, match="progress_weights"):
        RewardDefinition.model_validate(reward(progress_weights=weights))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("specification_sha256", C),
        ("reward_id", "reward-2"),
        ("version", "2"),
        ("progress_weights", {"grasped": 0.5, "placed": 0.5}),
    ],
)
def test_reward_change_needs_a_higher_experiment_version(field, value):
    before = campaign(1)
    refused = check_reward_change_versioning(before, campaign(1, {field: value}))
    assert not refused.passed
    assert refused.reward_changed and refused.changed_fields == (field,)
    assert field in refused.message

    accepted = check_reward_change_versioning(before, campaign(2, {field: value}))
    assert accepted.passed and accepted.reward_changed


def test_unchanged_reward_may_keep_or_raise_but_not_lower_the_version():
    same = campaign(2, {"description": "Reworded"})
    assert check_reward_change_versioning(campaign(2), same).passed
    assert not check_reward_change_versioning(campaign(2), same).reward_changed
    assert check_reward_change_versioning(campaign(1), same).passed
    assert not check_reward_change_versioning(campaign(3), same).passed
    lowered = check_reward_change_versioning(campaign(3), campaign(2, {"reward_id": "r2"}))
    assert not lowered.passed


def test_reward_versioning_refuses_two_campaigns():
    with pytest.raises(ValueError, match="same campaign_id"):
        check_reward_change_versioning(campaign(), campaign(campaign_id="campaign-2"))


# Artifacts


def value_fn(**changes):
    return ValueFunctionArtifact.model_validate(
        {
            "artifact_id": "vf-1",
            "round_index": 0,
            "model_digest": A,
            "training_dataset_digests": [B],
            "calibration_brier_score": 0.1,
            "eval_spearman_rho": -0.2,
            "sha256": C,
            "trained_offline": True,
            **changes,
        }
    )


def advantage(**changes):
    return AdvantageLabelArtifact.model_validate(
        {
            "artifact_id": "adv-1",
            "round_index": 0,
            "episode_ids": ["ep-1", "ep-2"],
            "value_function_artifact_id": "vf-1",
            "value_function_sha256": C,
            "label_method": "n-step advantage",
            "positive_fraction": 0.3,
            "label_count": 200,
            "sha256": A,
            "provenance_digest": B,
            **changes,
        }
    )


ADMITTED = {"ep-1", "ep-2", "ep-3"}


def codes(report):
    return [issue.code for issue in report.issues]


def test_valid_lineage_passes_and_states_whether_holdout_was_checked():
    report = validate_artifact_lineage(value_fn(), advantage(), ADMITTED)
    assert report.passed and not report.holdout_checked
    report = validate_artifact_lineage(
        value_fn(), advantage(), ADMITTED, holdout_episode_ids={"ep-9"}
    )
    assert report.passed and report.holdout_checked


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"value_function_artifact_id": "vf-2"}, "value_function_id_mismatch"),
        ({"value_function_sha256": A}, "value_function_sha256_mismatch"),
        ({"round_index": 1}, "round_mismatch"),
        ({"episode_ids": ["ep-1", "ep-8"]}, "episode_not_admitted"),
    ],
)
def test_broken_lineage_is_reported(changes, code):
    report = validate_artifact_lineage(value_fn(), advantage(**changes), ADMITTED)
    assert not report.passed
    assert codes(report) == [code]
    if code == "episode_not_admitted":
        assert report.issues[0].episode_ids == ("ep-8",)


def test_holdout_episodes_may_be_neither_labeled_nor_admitted():
    labeled = validate_artifact_lineage(
        value_fn(), advantage(), ADMITTED, holdout_episode_ids={"ep-2"}
    )
    assert codes(labeled) == ["holdout_episode_labeled", "holdout_episode_admitted"]
    admitted = validate_artifact_lineage(
        value_fn(), advantage(), ADMITTED, holdout_episode_ids={"ep-3"}
    )
    assert codes(admitted) == ["holdout_episode_admitted"]


@pytest.mark.parametrize(
    "changes",
    [
        {"trained_offline": False},
        {"training_dataset_digests": []},
        {"training_dataset_digests": [B, B]},
        {"calibration_brier_score": 1.1},
        {"eval_spearman_rho": -1.1},
        {"sha256": ZERO},
        {"schema_version": "2"},
    ],
)
def test_value_function_refuses(changes):
    with pytest.raises(ValidationError):
        value_fn(**changes)


def test_trained_offline_must_be_stated():
    data = value_fn().model_dump()
    del data["trained_offline"]
    with pytest.raises(ValidationError, match="trained_offline"):
        ValueFunctionArtifact.model_validate(data)


@pytest.mark.parametrize(
    "changes",
    [
        {"episode_ids": []},
        {"episode_ids": ["ep-1", "ep-1"]},
        {"label_count": 1},
        {"positive_fraction": 1.5},
        {"value_function_sha256": "not-a-digest"},
    ],
)
def test_advantage_labels_refuse(changes):
    with pytest.raises(ValidationError):
        advantage(**changes)


# Practice sessions


def envelope(**changes):
    return {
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
        **changes,
    }


def session(envelope_changes=None, **changes):
    return PracticeSessionImport.model_validate(
        {
            "session_id": "practice-1",
            "envelope": envelope(**(envelope_changes or {})),
            "imported_at_utc": "2026-01-03T00:00:00Z",
            "started_at_utc": "2026-01-01T10:00:00Z",
            "ended_at_utc": "2026-01-01T11:00:00Z",
            "actual_duration_s": 3600.0,
            "episode_manifests_sha256": [A, B],
            "episode_count": 2,
            "intervention_count": 1,
            "safety_stop_count": 0,
            "max_observed_force_n": 20.0,
            "max_observed_speed_mps": 0.25,
            "cell_receipt_sha256": C,
            "control_plane_online_update": False,
            **changes,
        }
    )


def test_session_at_its_limits_passes_and_round_trips():
    imported = session()
    report = validate_practice_session_import(imported)
    assert report.passed and report.issues == ()
    assert not report.owner_release_checked and not report.holdout_checked
    dumped = imported.model_dump_json()
    assert PracticeSessionImport.model_validate_json(dumped) == imported
    assert PracticeSessionImport.model_validate(json.loads(dumped)) == imported


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        (
            {"actual_duration_s": 3700.0, "ended_at_utc": "2026-01-01T11:01:40Z"},
            ["duration_exceeded"],
        ),
        # An understated duration does not hide a long session.
        (
            {"ended_at_utc": "2026-01-01T15:00:00Z"},
            ["duration_exceeded", "duration_mismatch"],
        ),
        ({"max_observed_force_n": 20.1}, ["force_exceeded"]),
        ({"max_observed_speed_mps": 0.26}, ["speed_exceeded"]),
        ({"episode_count": 3}, ["episode_count_mismatch"]),
        ({"cell_receipt_sha256": ZERO}, ["receipt_missing"]),
        ({"cell_receipt_sha256": hashlib.sha256(b"").hexdigest()}, ["receipt_missing"]),
        ({"imported_at_utc": "2026-01-01T10:30:00Z"}, ["session_times_out_of_order"]),
        (
            {"started_at_utc": "2026-01-01T12:00:00Z"},
            ["session_times_out_of_order", "duration_mismatch"],
        ),
    ],
)
def test_session_outside_its_limits_is_reported(changes, expected):
    report = validate_practice_session_import(session(**changes))
    assert not report.passed
    assert codes(report) == expected


@pytest.mark.parametrize(
    "period",
    [
        {"issued_at_utc": "2026-01-01T10:00:01Z"},
        {"expires_at_utc": "2026-01-01T10:59:59Z"},
    ],
)
def test_session_must_lie_inside_the_envelope_period(period):
    report = validate_practice_session_import(session(period))
    assert codes(report) == ["outside_envelope_validity"]


def test_owner_release_must_match_when_expected():
    good = validate_practice_session_import(session(), expected_owner_release_id="release-1")
    assert good.passed and good.owner_release_checked
    bad = validate_practice_session_import(session(), expected_owner_release_id="release-2")
    assert codes(bad) == ["owner_release_mismatch"]


def test_holdout_leakage_is_reported_and_a_half_check_fails():
    def run(**sets):
        return validate_practice_session_import(session(), **sets)

    clean = run(holdout_capture_sessions={"cap-9"}, session_capture_ids={"cap-1"})
    assert clean.passed and clean.holdout_checked
    leaked = run(holdout_capture_sessions={"cap-1"}, session_capture_ids={"cap-1", "cap-2"})
    assert codes(leaked) == ["holdout_leakage"]
    for ids in (None, set()):
        half = run(holdout_capture_sessions={"cap-1"}, session_capture_ids=ids)
        assert codes(half) == ["holdout_check_incomplete"] and not half.holdout_checked


@pytest.mark.parametrize(
    ("limit", "reported", "ended"),
    [(60.0, 60.0, "10:01:01"), (0.1, 0.1, "10:00:01")],
)
def test_elapsed_time_is_compared_with_the_limit(limit, reported, ended):
    # Within the reporting tolerance, but the session still ran longer than was signed.
    report = validate_practice_session_import(
        session(
            {"max_duration_s": limit},
            actual_duration_s=reported,
            ended_at_utc=f"2026-01-01T{ended}Z",
        )
    )
    assert codes(report) == ["duration_exceeded"]


def test_an_empty_holdout_checks_nothing():
    imported = validate_practice_session_import(
        session(), holdout_capture_sessions=set(), session_capture_ids={"cap-1"}
    )
    lineage = validate_artifact_lineage(
        value_fn(), advantage(), ADMITTED, holdout_episode_ids=set()
    )
    for report in (imported, lineage):
        assert not report.holdout_checked and not report.passed
        assert codes(report) == ["holdout_check_incomplete"]


def test_progress_weights_cannot_change_after_validation():
    spec = campaign()
    with pytest.raises(TypeError, match="frozen"):
        spec.reward.progress_weights["grasped"] = 9.0
    assert spec.reward.progress_weights == {"grasped": 0.4, "placed": 0.6}


def test_all_problems_are_reported_together():
    report = validate_practice_session_import(
        session(max_observed_force_n=99.0, max_observed_speed_mps=9.0, episode_count=0)
    )
    assert codes(report) == ["force_exceeded", "speed_exceeded", "episode_count_mismatch"]


def test_online_update_and_remote_enforcement_are_refused():
    with pytest.raises(ValidationError, match="control_plane_online_update"):
        session(control_plane_online_update=True)
    with pytest.raises(ValidationError, match="cell_enforced_locally"):
        session({"cell_enforced_locally": False})
    # model_copy skips validation, so the check looks again.
    imported = session()
    forged = imported.model_copy(
        update={
            "control_plane_online_update": True,
            "envelope": imported.envelope.model_copy(update={"cell_enforced_locally": False}),
        }
    )
    report = validate_practice_session_import(forged)
    assert codes(report) == ["not_enforced_locally", "online_update_forbidden"]


@pytest.mark.parametrize(
    "changes",
    [
        {"owner_signature_sha256": ZERO},
        {"owner_signature_sha256": ""},
        {"expires_at_utc": "2026-01-01T00:00:00Z"},
        {"issued_at_utc": "2026-01-01T00:00:00"},
        {"issued_at_utc": "2026-01-01T00:00:00+02:00"},
        {"issued_at_utc": 1_700_000_000},
        {"issued_at_utc": "1700000000"},
        {"max_force_n": 0.0},
        {"max_duration_s": float("inf")},
        {"unknown": 1},
    ],
)
def test_envelope_refuses(changes):
    with pytest.raises(ValidationError):
        SignedPracticeEnvelope.model_validate(envelope(**changes))


def test_empty_receipt_and_repeated_manifests_do_not_parse():
    with pytest.raises(ValidationError, match="cell_receipt_sha256"):
        session(cell_receipt_sha256="")
    with pytest.raises(ValidationError, match="unique"):
        session(episode_manifests_sha256=[A, A])


# Package


def test_exports_resolve():
    assert all(hasattr(rl, name) for name in rl.__all__)


def test_package_imports_only_stdlib_pydantic_and_robotics_packages():
    source = Path(__file__).resolve().parents[1] / "src"
    allowed = set(sys.stdlib_module_names) | {
        "pydantic",
        "tessera_robotics",
        "tessera_robotics_datasets",
        "tessera_robotics_rl",
    }
    paths = sorted(source.rglob("*.py"))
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
