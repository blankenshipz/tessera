from __future__ import annotations

import ast
import json
import math
import sys
from pathlib import Path

import pytest
import tessera_robotics_eval as robotics_eval
from pydantic import ValidationError
from tessera_robotics import SafetyEnvelopeDefinition
from tessera_robotics_eval import (
    EVALUATION_LEVEL_NAMES,
    EpisodeEvalRecord,
    HorizonPoint,
    HumanInterventionRecord,
    PairedABProtocol,
    PairedTrialResult,
    RealCellHarnessContract,
    SafetyStopRecord,
    SimulationHarnessContract,
    check_harness_envelope,
    cluster_key_for,
    compute_latency_metrics,
    compute_outcome_metrics,
    compute_recovery_metrics,
    evaluate_paired_ab,
    fit_physical_horizon,
    supported_claim_scope,
)
from tessera_robotics_eval._stats import percentile, student_t_critical

A, B, C = "a" * 64, "b" * 64, "c" * 64
ZERO = "0" * 64
REPLAY = {"level": 0, "completed_task": False, "fractional_progress": 0.0}


def intervention(episode_id="ep-1", **changes):
    return {
        "intervention_id": "int-1",
        "episode_id": episode_id,
        "operator_id": "op-1",
        "start_timestamp_ns": 10,
        "end_timestamp_ns": 20,
        "reason": "Object slipped",
        "recovery_outcome": "handed_back",
        **changes,
    }


def stop(episode_id="ep-1", **changes):
    return {
        "stop_id": "stop-1",
        "episode_id": episode_id,
        "timestamp_ns": 10,
        "trigger_source": "force_limit",
        "severity": "major",
        **changes,
    }


# One failure that the operator recovered, as the record and its intervention must both say.
def helped_recovery(episode_id="ep-1"):
    return {
        "failures_detected": 1,
        "recovered_with_help": 1,
        "interventions": [intervention(episode_id, recovery_outcome="recovered_with_help")],
    }


def record_data(episode_id="ep-1", completed=True, **changes):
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
        "deadline_misses": 0,
        "total_control_steps": 100,
        "chunk_join_discontinuity": 0.1,
        **changes,
    }


def record(*args, **changes):
    return EpisodeEvalRecord.model_validate(record_data(*args, **changes))


# Ladder


def test_ladder_names_and_claim_boundaries():
    assert list(EVALUATION_LEVEL_NAMES) == [0, 1, 2, 3, 4]
    scopes = [supported_claim_scope(level) for level in range(5)]
    assert [scope.name for scope in scopes] == list(EVALUATION_LEVEL_NAMES.values())
    assert [scope.supports_task_success for scope in scopes] == [False, True, True, True, True]
    assert [scope.supports_physical_success for scope in scopes] == [False] * 3 + [True] * 2
    assert scopes[0].supported_claims == ("logged_action_error",)
    generalizes = [scope.supports("declared_population_generalization") for scope in scopes]
    assert generalizes == [False] * 4 + [True]
    physical = [scope.supports("site_robot_protocol_success") for scope in scopes]
    assert physical == [False] * 3 + [True] * 2


@pytest.mark.parametrize("level", [-1, 5, True, "3", 3.0])
def test_unknown_level_has_no_scope(level):
    with pytest.raises(ValueError, match="unknown evaluation level"):
        supported_claim_scope(level)


# Harness contracts


def simulation(**changes):
    return SimulationHarnessContract.model_validate(
        {
            "harness_id": "sim-1",
            "level": 2,
            "simulator_name": "Example simulator",
            "simulator_version": "1.0",
            "physics_dt_s": 0.002,
            "seed_list": [0, 1, 2],
            "domain_randomization_digest": A,
            "scene_digests": [B],
            **changes,
        }
    )


def real_cell(**changes):
    return RealCellHarnessContract.model_validate(
        {
            "harness_id": "cell-harness-1",
            "level": 3,
            "site_id": "site-1",
            "cell_id": "cell-1",
            "robot_model": "Example arm",
            "robot_unit_id": "unit-1",
            "safety_envelope_id": "env-1",
            "owner_release_id": "release-1",
            "protocol_artifact_sha256": A,
            "local_interlock_required": True,
            "local_estop_authority": "Cell operator",
            "local_estop_verified": True,
            **changes,
        }
    )


@pytest.mark.parametrize("build", [simulation, real_cell])
def test_harness_never_permits_motion_commands(build):
    contract = build()
    assert contract.motion_commands_forbidden is True
    assert type(contract).model_validate(json.loads(contract.model_dump_json())) == contract
    for value in (False, None, 0):
        with pytest.raises(ValidationError, match="motion_commands_forbidden"):
            build(motion_commands_forbidden=value)
    with pytest.raises(ValidationError, match="Extra inputs"):
        build(motion_command="go")
    with pytest.raises(ValidationError, match="frozen"):
        contract.level = 1


def test_harness_levels_do_not_cross_between_simulation_and_reality():
    for level in (3, 4, -1):
        with pytest.raises(ValidationError, match="level"):
            simulation(level=level)
    for level in (0, 1, 2):
        with pytest.raises(ValidationError, match="level"):
            real_cell(level=level)


@pytest.mark.parametrize(
    "changes",
    [
        {"seed_list": []},
        {"seed_list": [1, 1]},
        {"scene_digests": []},
        {"scene_digests": [B, B]},
        {"physics_dt_s": 0.0},
        {"domain_randomization_digest": None},
    ],
)
def test_simulation_harness_refuses(changes):
    with pytest.raises(ValidationError):
        simulation(**changes)


def test_randomization_is_optional_below_level_2():
    assert simulation(level=1, domain_randomization_digest=None).level == 1


def test_real_cell_needs_a_stated_estop_check_and_a_real_protocol():
    with pytest.raises(ValidationError, match="local_estop_verified"):
        real_cell(local_estop_verified=False)
    data = real_cell().model_dump()
    del data["local_estop_verified"]
    with pytest.raises(ValidationError, match="local_estop_verified"):
        RealCellHarnessContract.model_validate(data)
    with pytest.raises(ValidationError, match="placeholder"):
        real_cell(protocol_artifact_sha256=ZERO)


@pytest.mark.parametrize(
    ("field", "bad"),
    [("local_interlock_required", False), ("local_estop_authority", " ")],
)
def test_real_cell_must_state_its_interlock_and_stop_authority(field, bad):
    with pytest.raises(ValidationError, match=field):
        real_cell(**{field: bad})
    data = real_cell().model_dump()
    del data[field]
    with pytest.raises(ValidationError, match=field):
        RealCellHarnessContract.model_validate(data)


def test_harness_must_match_the_envelope_it_names():
    envelope = SafetyEnvelopeDefinition(
        envelope_id="env-1",
        robot_model="Example arm",
        workspace_bounds_m={"x": [0.0, 1.0], "y": [0.0, 1.0], "z": [0.0, 1.0]},
        max_end_effector_speed_mps=0.25,
        max_joint_velocity_rad_s=1.0,
        max_force_n=30.0,
        max_torque_nm=10.0,
        max_session_duration_s=3600.0,
        local_estop_authority="Cell operator",
    )
    assert check_harness_envelope(real_cell(), envelope).passed
    for changes, code in (
        ({"envelope_id": "env-2"}, "envelope_id_mismatch"),
        ({"robot_model": "Other arm"}, "robot_model_mismatch"),
        ({"local_estop_authority": "Nobody"}, "estop_authority_mismatch"),
        ({"local_interlock_required": False}, "interlock_not_required"),
    ):
        report = check_harness_envelope(real_cell(), envelope.model_copy(update=changes))
        assert not report.passed and [issue.code for issue in report.issues] == [code]


# Episode records


def test_autonomous_success_needs_no_help_and_no_stop():
    alone = record()
    assert alone.autonomous_success and not alone.assisted_completion
    for changes in (
        helped_recovery(),
        {"interventions": [intervention(recovery_outcome="handed_back")]},
        {"safety_stops": [stop()]},
        {"safety_stops": [stop(severity="minor", cleared_by="op-1", cleared_at_ns=11)]},
        {"interventions": [intervention()], "safety_stops": [stop()]},
    ):
        helped = record(**changes)
        assert helped.completed_task
        assert helped.autonomous_success is False
        assert helped.assisted_completion
    failed = record(completed=False)
    assert not failed.autonomous_success and not failed.assisted_completion


def test_autonomous_success_cannot_be_supplied():
    with pytest.raises(ValidationError, match="Extra inputs"):
        record(autonomous_success=True)


def test_record_round_trips_through_json():
    original = record(interventions=[intervention()], safety_stops=[stop()])
    assert EpisodeEvalRecord.model_validate(json.loads(original.model_dump_json())) == original


@pytest.mark.parametrize(
    ("changes", "match"),
    [
        ({"interventions": [intervention("ep-2")]}, "episode_id"),
        ({"safety_stops": [stop("ep-2")]}, "episode_id"),
        ({"interventions": [intervention(), intervention()]}, "unique"),
        ({"safety_stops": [stop(), stop()]}, "unique"),
        ({"level": 0}, "offline replay"),
        ({"level": 0, "completed_task": False, "fractional_progress": 0.1}, "offline replay"),
        ({"fractional_progress": 0.9}, "completed task"),
        ({"fractional_progress": 1.1}, "fractional_progress"),
        ({"failures_detected": 1}, "recovery outcome"),
        ({"failures_detected": 1, "recovered_with_help": 1}, "logged intervention"),
        (
            {**helped_recovery(), "recovered_without_help": 1, "recovered_with_help": 0},
            "recovered with help",
        ),
        ({**REPLAY, "failures_detected": 5, "recovered_without_help": 5}, "no failures"),
        ({**REPLAY, "failures_detected": 1, "unrecovered_failures": 1}, "no failures"),
        ({**REPLAY, "interventions": [intervention()]}, "no failures"),
        ({**REPLAY, "safety_stops": [stop()]}, "no failures"),
        ({"duration_s": 5e-324}, "duration_s"),
        ({"duration_s": 1.7e308}, "duration_s"),
        ({"observation_age_ms": 1.7e308}, "observation_age_ms"),
        ({"inference_time_ms": 1.7e308}, "inference_time_ms"),
        ({"chunk_join_discontinuity": 1.7e308}, "chunk_join_discontinuity"),
        ({"chunk_overlap_steps": 10**400}, "chunk_overlap_steps"),
        ({"total_control_steps": 10**400}, "total_control_steps"),
        ({"deadline_misses": 101}, "deadline_misses"),
        ({"total_control_steps": 0}, "total_control_steps"),
        ({"duration_s": 0.0}, "duration_s"),
        ({"completed_task": 1}, "completed_task"),
    ],
)
def test_inconsistent_record_is_refused(changes, match):
    with pytest.raises(ValidationError, match=match):
        record(**changes)


def test_every_helped_recovery_is_counted_as_helped():
    helped = [
        intervention(intervention_id=f"int-{n}", recovery_outcome="recovered_with_help")
        for n in range(2)
    ]
    # One helped and one unaided would report half of these recoveries as autonomous.
    with pytest.raises(ValidationError, match="at least 2"):
        record(
            interventions=helped,
            failures_detected=2,
            recovered_with_help=1,
            recovered_without_help=1,
        )
    item = record(interventions=helped, failures_detected=2, recovered_with_help=2)
    assert compute_recovery_metrics([item]).autonomous_recovery_rate == 0
    # One intervention may help with several failures, and only recoveries with help are counted.
    others = [intervention(intervention_id="int-9"), helped[0]]
    assert record(interventions=others, failures_detected=3, recovered_with_help=3)


def test_intervention_and_stop_logs_are_validated():
    with pytest.raises(ValidationError, match="end_timestamp_ns"):
        HumanInterventionRecord.model_validate(intervention(end_timestamp_ns=9))
    with pytest.raises(ValidationError, match="recovery_outcome"):
        HumanInterventionRecord.model_validate(intervention(recovery_outcome="autonomous"))
    with pytest.raises(ValidationError, match="trigger_source"):
        SafetyStopRecord.model_validate(stop(trigger_source="unknown"))
    for changes in ({"cleared_by": "op-1"}, {"cleared_at_ns": 11}):
        with pytest.raises(ValidationError, match="set together"):
            SafetyStopRecord.model_validate(stop(**changes))
    with pytest.raises(ValidationError, match="cleared_at_ns"):
        SafetyStopRecord.model_validate(stop(cleared_by="op-1", cleared_at_ns=9))


# Metric reports


def test_outcomes_keep_autonomous_and_assisted_completion_apart():
    report = compute_outcome_metrics(
        [
            record("ep-1", duration_s=30.0),
            record(
                "ep-2",
                duration_s=90.0,
                interventions=[
                    intervention("ep-2"),
                    intervention("ep-2", intervention_id="int-2"),
                ],
            ),
            record("ep-3", duration_s=60.0, safety_stops=[stop("ep-3")]),
            record("ep-4", completed=False, duration_s=180.0),
        ]
    )
    assert report.autonomous_success_rate == 0.25
    assert report.assisted_completion_rate == 0.5
    assert report.mean_fractional_progress == 0.875
    assert report.mean_time_to_completion_s == 60.0
    assert report.throughput_per_hour == pytest.approx(30.0)  # 3 in 360 s
    assert report.intervention_rate == 0.5
    assert report.safety_stop_rate == 0.25
    assert (report.episode_count, report.level, report.policy_digest) == (4, 3, A)


def test_outcomes_without_completion_have_no_completion_time():
    report = compute_outcome_metrics([record(completed=False)])
    assert report.mean_time_to_completion_s is None
    assert report.throughput_per_hour == 0


def test_latency_report():
    report = compute_latency_metrics(
        record(
            f"ep-{index}",
            observation_age_ms=float(index),
            inference_time_ms=2.0 * index,
            chunk_overlap_steps=index,
            chunk_join_discontinuity=index / 10,
            deadline_misses=1 if index == 0 else 0,
            total_control_steps=1000 if index == 0 else 100,
        )
        for index in range(21)
    )
    assert report.mean_observation_age_ms == 10
    assert report.p95_observation_age_ms == pytest.approx(19)
    assert report.mean_inference_time_ms == 20
    assert report.p95_inference_time_ms == pytest.approx(38)
    assert report.mean_chunk_overlap_steps == 10
    assert report.mean_chunk_join_discontinuity == pytest.approx(1)
    assert report.deadline_miss_rate == pytest.approx(1 / 3000)  # pooled over steps


def test_recovery_report_separates_help():
    report = compute_recovery_metrics(
        [
            record("ep-1", failures_detected=2, recovered_without_help=2),
            record("ep-2", **helped_recovery("ep-2")),
            record("ep-3", completed=False, failures_detected=1, unrecovered_failures=1),
        ]
    )
    assert report.failures_detected == 4
    assert (report.recovered_without_help, report.recovered_with_help) == (2, 1)
    assert report.unrecovered_failures == 1
    assert report.autonomous_recovery_rate == 0.5
    assert report.assisted_recovery_rate == 0.25


def test_recovery_rates_are_undefined_without_failures():
    report = compute_recovery_metrics([record()])
    assert report.autonomous_recovery_rate is None and report.assisted_recovery_rate is None


@pytest.mark.parametrize(
    "compute", [compute_outcome_metrics, compute_latency_metrics, compute_recovery_metrics]
)
def test_reports_refuse_empty_duplicate_and_mixed_records(compute):
    for records, match in (
        ([], "at least one"),
        ([record(), record()], "unique"),
        ([record(), record("ep-2", level=1)], "level"),
        ([record(), record("ep-2", policy_digest=B)], "policy_digest"),
    ):
        with pytest.raises(ValueError, match=match):
            compute(records)


def test_offline_replay_has_latency_but_no_outcomes():
    replay = record(completed=False, level=0, fractional_progress=0.0)
    assert compute_latency_metrics([replay]).level == 0
    with pytest.raises(ValueError, match="never task outcomes"):
        compute_outcome_metrics([replay])
    with pytest.raises(ValueError, match="never failure recovery"):
        compute_recovery_metrics([replay])


# Statistics


@pytest.mark.parametrize(
    ("confidence", "df", "expected"),
    [
        (0.95, 1, 12.7062),
        (0.95, 2, 4.30265),
        (0.95, 3, 3.18245),
        (0.95, 4, 2.77645),
        (0.99, 5, 4.03214),
        (0.95, 10, 2.22814),
        (0.95, 30, 2.04227),
        (0.95, 200, 1.97190),
        (0.95, 1000, 1.96234),
    ],
)
def test_student_t_matches_published_tables(confidence, df, expected):
    assert student_t_critical(confidence, df) == pytest.approx(expected, rel=1e-5)


def test_percentile_interpolates():
    assert percentile([3.0], 0.95) == 3.0
    assert percentile([2.0, 1.0], 0.5) == 1.5


# Physical horizon


def progress_at(seconds, horizon=100.0, slope=-1.0, noise=0.0):
    return 1 / (1 + math.exp(-(slope * math.log(seconds / horizon) + noise)))


def points(noise=(0.0,) * 6, times=(10, 30, 60, 150, 400, 900), **changes):
    return [
        HorizonPoint(
            expert_time_s=time, fractional_progress=progress_at(time, noise=error), **changes
        )
        for time, error in zip(times, noise, strict=True)
    ]


NOISE = (0.2, -0.2, 0.1, -0.1, 0.15, -0.15)


def fit(data, **options):
    return fit_physical_horizon(data, "Milestones reached", "Median of expert runs", **options)


def test_horizon_recovers_a_known_curve():
    result = fit(points())
    assert result.estimated_horizon_s == pytest.approx(100)
    assert result.ci_low_s == pytest.approx(100, rel=1e-4)
    assert result.ci_high_s == pytest.approx(100, rel=1e-4)
    assert result.progress_definition == "Milestones reached"
    assert result.expert_time_source == "Median of expert runs"
    assert (result.sample_count, result.clipped_count, result.extrapolated) == (6, 0, False)
    # Log-odds of 0.8 are log(4), so the horizon is 4 times shorter.
    assert fit(points(), progress_threshold=0.8).estimated_horizon_s == pytest.approx(25)


def test_horizon_interval_contains_the_estimate_and_grows_with_confidence():
    narrow, wide = fit(points(NOISE), confidence_level=0.8), fit(points(NOISE))
    assert wide.ci_low_s < narrow.ci_low_s < narrow.estimated_horizon_s
    assert narrow.estimated_horizon_s < narrow.ci_high_s < wide.ci_high_s


def test_horizon_bounds_satisfy_fiellers_equation():
    data = points(NOISE)
    result = fit(data)
    xs = [math.log(p.expert_time_s) for p in data]
    ys = [math.log(p.fractional_progress / (1 - p.fractional_progress)) for p in data]
    x_mean, y_mean = sum(xs) / 6, sum(ys) / 6
    sxx = sum((x - x_mean) ** 2 for x in xs)
    slope = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys, strict=True)) / sxx
    variance = (
        sum((y - y_mean - slope * (x - x_mean)) ** 2 for x, y in zip(xs, ys, strict=True)) / 4
    )
    for bound in (result.ci_low_s, result.ci_high_s):
        x = math.log(bound) - x_mean
        error = math.sqrt(variance * (1 / 6 + x**2 / sxx))
        assert abs(y_mean + slope * x) / error == pytest.approx(2.77645, rel=1e-5)


def test_horizon_weights_are_relative_and_matter():
    base = fit(points(NOISE))
    scaled = fit(points(NOISE, weight=1e6))
    assert scaled.estimated_horizon_s == pytest.approx(base.estimated_horizon_s)
    assert scaled.ci_high_s == pytest.approx(base.ci_high_s)
    data = points(NOISE)
    data[0] = data[0].model_copy(update={"weight": 50.0})
    assert fit(data).estimated_horizon_s != pytest.approx(base.estimated_horizon_s)


def test_horizon_counts_clipped_and_extrapolated_points():
    data = [
        HorizonPoint(expert_time_s=time, fractional_progress=progress)
        for time, progress in ((10, 1.0), (100, 0.6), (200, 0.4), (1000, 0.0))
    ]
    assert fit(data).clipped_count == 2
    assert fit(points(times=(1, 2, 3, 4, 5, 6))).extrapolated


def test_horizon_without_a_significant_slope_has_no_interval():
    data = [
        HorizonPoint(expert_time_s=time, fractional_progress=progress)
        for time, progress in ((10, 0.6), (20, 0.3), (40, 0.7), (80, 0.4))
    ]
    result = fit(data)
    assert result.ci_low_s is None and result.ci_high_s is None


@pytest.mark.parametrize(
    ("pairs", "match"),
    [
        (((10, 0.9), (100, 0.1)), "three points"),
        (((10, 0.9), (10, 0.5), (10, 0.1)), "distinct"),
        (((10, 0.1), (50, 0.5), (100, 0.9)), "does not fall"),
        (((10, 0.5), (50, 0.5), (100, 0.5)), "does not fall"),
        (((10, 1.0), (50, 1.0), (100, 0.995)), "does not fall"),
    ],
)
def test_horizon_refuses_unusable_points(pairs, match):
    data = [HorizonPoint(expert_time_s=t, fractional_progress=p) for t, p in pairs]
    with pytest.raises(ValueError, match=match):
        fit(data)


def test_horizon_refuses_bad_options_and_missing_provenance():
    for name in ("progress_threshold", "confidence_level"):
        for value in (0.0, 1.0, float("nan")):
            with pytest.raises(ValueError, match=name):
                fit(points(), **{name: value})
    with pytest.raises(ValidationError, match="progress_definition"):
        fit_physical_horizon(points(), " ", "Expert runs")
    with pytest.raises(ValidationError, match="expert_time_source"):
        fit_physical_horizon(points(), "Milestones", "")


def test_horizon_refuses_unrealistic_points():
    for changes in ({"expert_time_s": 5e-324}, {"weight": 1.7e308}, {"weight": 5e-324}):
        with pytest.raises(ValidationError):
            HorizonPoint(**{"expert_time_s": 10.0, "fractional_progress": 0.5, **changes})


# Paired A/B


def protocol(schedule, **changes):
    return PairedABProtocol.model_validate(
        {
            "protocol_id": "ab-1",
            "policy_a_digest": A,
            "policy_b_digest": B,
            "interleaved_schedule": schedule,
            "cluster_axes": ["site", "object", "session"],
            "blind_operator": True,
            "sealed_protocol_sha256": C,
            **changes,
        }
    )


INTERLEAVED = [["p1", A], ["p1", B], ["p2", B], ["p2", A]]


def test_interleaved_protocol_round_trips():
    accepted = protocol(INTERLEAVED)
    assert PairedABProtocol.model_validate(json.loads(accepted.model_dump_json())) == accepted
    assert protocol([["p1", A], ["p1", B], ["p2", A], ["p2", B]])


@pytest.mark.parametrize(
    ("schedule", "match"),
    [
        ([["p1", A], ["p2", A], ["p1", B], ["p2", B]], "back to back"),
        ([["p1", A], ["p1", B]], "at least 4"),
        ([["p1", A], ["p1", B], ["p2", A], ["p2", A]], "equally often"),
        ([["p1", A], ["p1", B], ["p2", A]] + [["p3", B], ["p3", A]], "equally often"),
        ([["p1", A], ["p1", B], ["p1", A], ["p1", B]], "unique"),
        ([["p1", A], ["p1", B], ["p2", A], ["p2", C]], "not under test"),
    ],
)
def test_blocked_or_unbalanced_schedule_is_refused(schedule, match):
    with pytest.raises(ValidationError, match=match):
        protocol(schedule)


def test_protocol_refuses_bad_axes_equal_policies_and_unsealed_protocol():
    for axes in ([], ["site", "site"], ["operator"]):
        with pytest.raises(ValidationError, match="cluster_axes"):
            protocol(INTERLEAVED, cluster_axes=axes)
    with pytest.raises(ValidationError, match="differ"):
        protocol(INTERLEAVED, policy_b_digest=A)
    with pytest.raises(ValidationError, match="placeholder"):
        protocol(INTERLEAVED, sealed_protocol_sha256=ZERO)


def pair(index, a, b, a_changes=None, b_changes=None, **shared):
    return PairedTrialResult(
        pair_id=f"p{index}",
        record_a=record(f"a{index}", a, **shared, **(a_changes or {})),
        record_b=record(f"b{index}", b, policy_digest=B, **shared, **(b_changes or {})),
    )


def test_paired_difference_uses_cluster_robust_error():
    # B wins both pairs in session 1 and ties both in session 2.
    data = [
        pair(1, False, True, session_id="s1"),
        pair(2, False, True, session_id="s1"),
        pair(3, True, True, session_id="s2"),
        pair(4, True, True, session_id="s2"),
    ]
    report = evaluate_paired_ab(data)
    success = report.autonomous_success
    assert (success.mean_a, success.mean_b, success.difference) == (0.5, 1.0, 0.5)
    # Cluster residual sums are +1 and -1: sqrt(2 / 1 * 2) / 4 pairs.
    assert success.standard_error == pytest.approx(0.5)
    assert success.ci_low == pytest.approx(0.5 - 12.7062 * 0.5, rel=1e-5)
    assert success.ci_high == pytest.approx(0.5 + 12.7062 * 0.5, rel=1e-5)
    assert report.fractional_progress.difference == 0.25
    assert report.fractional_progress.standard_error == pytest.approx(0.25)
    assert (report.pair_count, report.cluster_count) == (4, 2)
    assert (report.policy_a_digest, report.policy_b_digest, report.level) == (A, B, 3)

    independent = evaluate_paired_ab(data, cluster_key_fn=lambda item: item.pair_id)
    assert independent.cluster_count == 4
    assert independent.autonomous_success.standard_error == pytest.approx(math.sqrt(1 / 12))


def test_help_never_counts_as_a_win():
    helped = [
        pair(i, False, True, b_changes={"interventions": [intervention(f"b{i}")]}, session_id=s)
        for i, s in ((1, "s1"), (2, "s2"))
    ]
    report = evaluate_paired_ab(helped)
    assert report.autonomous_success.difference == 0
    assert report.fractional_progress.difference == 0.5


def test_clusters_split_on_site_object_and_session():
    data = [
        pair(1, True, True),
        pair(2, True, True),
        pair(3, True, True, site_id="site-2"),
        pair(4, True, True, object_id="object-2"),
        pair(5, True, True, session_id="session-2"),
    ]
    # Each axis is its own clustering: pairs that share only a site are still dependent.
    report = evaluate_paired_ab(data)
    assert report.cluster_counts == {"site": 2, "object": 2, "session": 2}
    assert report.cluster_count == 2 and report.single_cluster_axes == ()
    assert evaluate_paired_ab(data, cluster_key_fn=cluster_key_for(("site",))).cluster_count == 2
    for axes in ((), ("operator",), ("site", "session")):
        with pytest.raises(ValueError, match="cluster axes"):
            cluster_key_for(axes)
    for axes in ((), ("operator",), ("site", "site")):
        with pytest.raises(ValueError, match="cluster axes"):
            evaluate_paired_ab(data, cluster_axes=axes)
    with pytest.raises(ValueError, match="not both"):
        evaluate_paired_ab(data, cluster_key_for(("site",)), cluster_axes=("site",))


def test_default_interval_is_not_narrower_than_the_coarsest_axis():
    # B wins at three of four sites, ten pairs each, and every pair has its own session.
    data = [
        pair(i, i % 4 == 0, True, site_id=f"site-{i % 4}", session_id=f"session-{i}")
        for i in range(40)
    ]
    default = evaluate_paired_ab(data)
    by_site = evaluate_paired_ab(data, cluster_axes=("site",))
    assert default.autonomous_success == by_site.autonomous_success
    success = default.autonomous_success
    assert success.difference == 0.75 and success.standard_error == pytest.approx(0.25)
    assert success.ci_low < 0  # not significant with four independent sites
    assert default.cluster_counts == {"site": 4, "object": 1, "session": 40}
    assert default.cluster_count == 4 and default.single_cluster_axes == ("object",)


def test_crossed_axes_use_the_multiway_variance():
    # Sites and objects are crossed. Differences: B wins except at site 0 with object 0.
    cells = [(site, item) for site in range(3) for item in range(3)]
    data = [
        pair(i, cell == (0, 0), True, site_id=f"s{cell[0]}", object_id=f"o{cell[1]}")
        for i, cell in enumerate(cells)
    ]
    # Residuals are 1/9, but -8/9 in one cell. Per axis the sums are -2/3, 1/3 and 1/3.
    one_way = 3 / 2 * (4 / 9 + 1 / 9 + 1 / 9) / 81
    by_cell = 9 / 8 * (8 * (1 / 9) ** 2 + (8 / 9) ** 2) / 81
    error = evaluate_paired_ab(data, cluster_axes=("site", "object")).autonomous_success
    assert error.standard_error == pytest.approx(math.sqrt(max(2 * one_way - by_cell, one_way)))
    assert error.standard_error == pytest.approx(math.sqrt(one_way))  # the floor applies

    # Site and object effects that add up need more than either one-way error.
    data = [
        pair(i, not (site or item), bool(site and item), site_id=f"s{site}", object_id=f"o{item}")
        for i, (site, item) in enumerate(cells)
    ]
    both = evaluate_paired_ab(data, cluster_axes=("site", "object")).autonomous_success
    for axis in ("site", "object"):
        single = evaluate_paired_ab(data, cluster_axes=(axis,)).autonomous_success
        assert both.standard_error > single.standard_error


def test_one_cluster_has_a_difference_but_no_interval():
    result = evaluate_paired_ab([pair(1, False, True), pair(2, True, True)]).autonomous_success
    assert result.difference == 0.5
    assert result.standard_error is result.ci_low is result.ci_high is None


@pytest.mark.parametrize(
    ("changes", "match"),
    [
        ({"task_id": "task-2"}, "task_id"),
        ({"site_id": "site-2"}, "site_id"),
        ({"object_id": "object-2"}, "object_id"),
        ({"session_id": "session-2"}, "session_id"),
        ({"level": 4}, "level"),
    ],
)
def test_pair_must_be_matched(changes, match):
    with pytest.raises(ValidationError, match=match):
        pair(1, True, True, b_changes=changes)


def test_pair_needs_two_episodes_and_two_policies():
    first = record("ep-1")
    with pytest.raises(ValidationError, match="different episodes"):
        PairedTrialResult(pair_id="p", record_a=first, record_b=record("ep-1", policy_digest=B))
    with pytest.raises(ValidationError, match="different policies"):
        PairedTrialResult(pair_id="p", record_a=first, record_b=record("ep-2"))
    replay = {"completed": False, "level": 0, "fractional_progress": 0.0}
    with pytest.raises(ValidationError, match="offline replay"):
        PairedTrialResult(
            pair_id="p",
            record_a=record("ep-1", **replay),
            record_b=record("ep-2", policy_digest=B, **replay),
        )


def test_comparison_refuses_empty_repeated_and_swapped_pairs():
    good = pair(1, True, True)
    swapped = PairedTrialResult(
        pair_id="p2", record_a=record("x", policy_digest=B), record_b=record("y")
    )
    reused = good.model_copy(update={"pair_id": "p2"})
    for data, match in (
        ([], "at least one pair"),
        ([good, good], "pair ids"),
        ([good, reused], "episode ids"),
        ([good, swapped], "same policy A and B"),
        ([good, pair(2, True, True, level=4)], "one level"),
    ):
        with pytest.raises(ValueError, match=match):
            evaluate_paired_ab(data)


# Package


def test_exports_resolve():
    assert all(hasattr(robotics_eval, name) for name in robotics_eval.__all__)


def test_package_imports_only_stdlib_pydantic_and_robotics_packages():
    source = Path(__file__).resolve().parents[1] / "src"
    allowed = set(sys.stdlib_module_names) | {
        "pydantic",
        "tessera_robotics",
        "tessera_robotics_datasets",
        "tessera_robotics_eval",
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
