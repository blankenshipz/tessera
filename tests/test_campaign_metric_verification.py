"""A stage succeeds only if it produced its declared metrics (ADR 0239). Fakes only."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest
from campaign_runner_harness import World, dump, stage_spec
from pydantic import ValidationError

from tessera_control.campaign_metric_verification import metric_problems
from tessera_control.campaign_models import (
    FAILURE_CLASSES,
    CampaignSpec,
    CompletionCheck,
    MetricSpec,
    RetryPolicy,
    required_metric_names,
    spec_digest,
)

IMAGE = "python@sha256:" + "a" * 64


def _metric(name, **extra):
    return {"name": name, "path": "data.json", "json_pointer": f"/{name}", **extra}


def _stage(metrics, **extra):
    """A normalised-stage stand-in with only what the predicate reads."""
    fields = {
        "metrics": [MetricSpec(**m) for m in metrics],
        "completion": [CompletionCheck(**c) for c in extra.pop("completion", [])],
        "stop_when": [],
        "retry": RetryPolicy(),
        "gate_evidence": None,
        "evaluation": None,
    }
    fields.update(extra)
    return SimpleNamespace(**fields)


def _measured(**values):
    return json.dumps([{"name": k, "value": v} for k, v in values.items()])


def _rule(metric):
    return SimpleNamespace(metric=metric)


# -- metric_problems -----------------------------------------------------------------------


def test_all_metrics_recorded_and_in_range_is_ok():
    stage = _stage([_metric("a", required=True, minimum=0, maximum=1)])
    assert metric_problems(stage, _measured(a=0.5)) == []


def test_a_required_metric_that_is_missing_fails():
    stage = _stage([_metric("a", required=True)])
    (problem,) = metric_problems(stage, _measured())
    assert "a" in problem and "not recorded" in problem


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), float("-inf"), "0.5"])
def test_a_non_finite_or_non_numeric_value_fails(bad):
    stage = _stage([_metric("a", required=True)])
    assert metric_problems(stage, _measured(a=bad))


@pytest.mark.parametrize("flag", [True, False])
def test_a_bool_is_not_a_number(flag):
    stage = _stage([_metric("a", required=True)])
    assert metric_problems(stage, _measured(a=flag))


def test_values_outside_the_declared_range_fail():
    stage = _stage([_metric("a", required=True, minimum=0.1, maximum=0.9)])
    (low,) = metric_problems(stage, _measured(a=0.05))
    (high,) = metric_problems(stage, _measured(a=0.95))
    assert "below minimum" in low and "above maximum" in high
    assert metric_problems(stage, _measured(a=0.1)) == []
    assert metric_problems(stage, _measured(a=0.9)) == []


def test_an_optional_absent_metric_is_fine_but_a_present_one_is_still_ranged():
    stage = _stage([_metric("a", required=False, minimum=0)])
    assert metric_problems(stage, _measured()) == []
    assert metric_problems(stage, _measured(a=float("nan"))) == []
    assert metric_problems(stage, _measured(a=-1))


def test_an_unread_metric_with_no_required_flag_is_optional():
    assert metric_problems(_stage([_metric("a")]), _measured()) == []


def test_required_defaults_to_what_the_spec_reads():
    metrics = [_metric(n) for n in ("stopper", "limited", "gated", "checked", "other_m", "idle")]
    stage = _stage(
        metrics,
        stop_when=[_rule("stopper")],
        retry=RetryPolicy(max_attempts=2, resource_limit_metrics=["limited"]),
        gate_evidence=SimpleNamespace(metrics=[SimpleNamespace(name="gated")]),
        completion=[{"metric": "checked", "op": "ge", "other": "other_m"}],
    )
    # ADR 0239/0067: a metric read only by a resource limit is not defaulted to required.
    assert required_metric_names(stage) == {"stopper", "gated", "checked", "other_m"}
    problems = metric_problems(stage, _measured(idle=1))
    assert len([p for p in problems if p.startswith("required metric")]) == 4


def test_a_resource_limit_metric_is_required_when_something_else_reads_it_or_it_says_so():
    both = _stage(
        [_metric("m")],
        stop_when=[_rule("m")],
        retry=RetryPolicy(resource_limit_metrics=["m"]),
    )
    assert required_metric_names(both) == {"m"}
    explicit = _stage(
        [_metric("m", required=True)], retry=RetryPolicy(resource_limit_metrics=["m"])
    )
    assert required_metric_names(explicit) == {"m"}
    only = _stage([_metric("m")], retry=RetryPolicy(resource_limit_metrics=["m"]))
    assert metric_problems(only, _measured()) == []


@pytest.mark.parametrize("huge", [10**400, -(10**400)])
def test_an_integer_too_large_for_a_float_fails_closed_without_a_traceback(huge):
    stage = _stage(
        [_metric("a", required=True), _metric("b", maximum=5, required=False)],
        completion=[{"metric": "a", "op": "ge", "value": 1}],
    )
    problems = metric_problems(stage, _measured(a=huge, b=huge))
    assert any("required metric a not a finite number" in p for p in problems)
    assert any("completion check a ge 1" in p for p in problems)


def test_every_metric_of_an_evaluation_stage_is_required_unless_declared_otherwise():
    stage = _stage([_metric("a"), _metric("b", required=False)], evaluation=object())
    assert required_metric_names(stage) == {"a"}
    assert metric_problems(stage, _measured())


@pytest.mark.parametrize(
    ("check", "values", "ok"),
    [
        ({"metric": "done", "op": "ge", "value": 10}, {"done": 10}, True),
        ({"metric": "done", "op": "ge", "value": 10}, {"done": 9}, False),
        ({"metric": "done", "op": "lt", "value": 10}, {"done": 9}, True),
        ({"metric": "done", "op": "gt", "value": 10}, {"done": 10}, False),
        ({"metric": "done", "op": "le", "value": 10}, {"done": 10}, True),
        ({"metric": "done", "op": "eq", "value": 10}, {"done": 10}, True),
        ({"metric": "done", "op": "eq", "value": 10}, {"done": 11}, False),
        ({"metric": "done", "op": "ge", "other": "want"}, {"done": 36, "want": 36}, True),
        ({"metric": "done", "op": "ge", "other": "want"}, {"done": 3, "want": 36}, False),
        ({"metric": "done", "op": "ge", "other": "want"}, {"done": 3}, False),
        ({"metric": "done", "op": "ge", "other": "want"}, {"done": 3, "want": float("nan")}, False),
    ],
)
def test_completion_checks_with_a_value_or_another_metric(check, values, ok):
    stage = _stage([_metric("done"), _metric("want")], completion=[check])
    problems = [p for p in metric_problems(stage, _measured(**values)) if "completion" in p]
    assert (problems == []) is ok


def test_a_completion_check_over_an_unrecorded_metric_fails():
    stage = _stage([_metric("done")], completion=[{"metric": "done", "op": "ge", "value": 1}])
    problems = metric_problems(stage, _measured())
    assert any("completion check" in p and "no recorded value" in p for p in problems)


@pytest.mark.parametrize("garbage", [None, "", "not json", "{}", '"x"', "[1, 2]", '[{"value": 1}]'])
def test_garbage_measurements_fail_closed(garbage):
    stage = _stage([_metric("a", required=True)])
    assert metric_problems(stage, garbage)


# -- the spec model ------------------------------------------------------------------------


def _spec(*, metrics=None, **stage_extra):
    stage = {
        "key": "a",
        "backend": "docker-local-cpu-v1",
        "image": IMAGE,
        "argv": ["python", "-c", "print(1)"],
        "output_paths": ["data.json"],
        "max_output_bytes": 1024,
        "max_duration_seconds": 60,
        "inputs": [
            {
                "kind": "snapshot",
                "name": "code",
                "snapshot_id": "snapshot_1",
                "digest": "b" * 64,
                "data_class": "public",
            }
        ],
        "metrics": metrics if metrics is not None else [_metric("score"), _metric("total")],
        **stage_extra,
    }
    return {
        "version": 1,
        "name": "c",
        "budget_cap_cents": 10,
        "deadline_seconds": 3600,
        "worker_principal_id": "worker-1",
        "stages": [stage],
    }


def test_the_new_failure_class_is_declared():
    assert "metrics_incomplete" in FAILURE_CLASSES


def test_a_valid_spec_with_the_new_fields_parses():
    spec = CampaignSpec.model_validate(
        _spec(
            metrics=[_metric("score", required=True, minimum=0, maximum=1), _metric("total")],
            completion=[{"metric": "score", "op": "le", "other": "total"}],
        )
    )
    assert spec.stages[0].completion[0].other == "total"


def test_a_stop_rule_metric_cannot_be_declared_not_required():
    body = _spec(
        metrics=[_metric("score", required=False)],
        stop_when=[{"metric": "score", "op": "gt", "value": 1}],
    )
    with pytest.raises(ValidationError, match="cannot be required: false"):
        CampaignSpec.model_validate(body)


def test_a_completion_metric_cannot_be_declared_not_required():
    body = _spec(
        metrics=[_metric("score", required=False), _metric("total")],
        completion=[{"metric": "score", "op": "ge", "other": "total"}],
    )
    with pytest.raises(ValidationError, match="cannot be required: false"):
        CampaignSpec.model_validate(body)


@pytest.mark.parametrize(
    "check",
    [
        {"metric": "ghost", "op": "ge", "value": 1},
        {"metric": "score", "op": "ge", "other": "ghost"},
    ],
)
def test_a_completion_check_naming_an_unknown_metric_is_refused(check):
    with pytest.raises(ValidationError, match="unknown metric"):
        CampaignSpec.model_validate(_spec(completion=[check]))


def test_a_minimum_above_the_maximum_is_refused():
    with pytest.raises(ValidationError, match="minimum must not exceed maximum"):
        MetricSpec(**_metric("a", minimum=2, maximum=1))
    assert MetricSpec(**_metric("a", minimum=1, maximum=1)).minimum == 1


@pytest.mark.parametrize(
    "check",
    [
        {"metric": "a", "op": "ge"},
        {"metric": "a", "op": "ge", "value": 1, "other": "b"},
        {"metric": "a", "op": "ge", "other": "a"},
        {"metric": "a", "op": "ne", "value": 1},
        {"metric": "a", "op": "ge", "value": float("nan")},
    ],
)
def test_a_completion_check_needs_exactly_one_sound_operand(check):
    with pytest.raises(ValidationError):
        CompletionCheck(**check)


def test_a_spec_that_uses_none_of_the_new_fields_keeps_its_digest():
    spec = CampaignSpec.model_validate(_spec())
    dumped = spec.model_dump(mode="json")
    stage = dumped["stages"][0]
    assert "completion" not in stage
    for metric in stage["metrics"]:
        assert set(metric) == {"name", "path", "json_pointer"}
    assert spec_digest(spec) == spec_digest(CampaignSpec.model_validate(copy.deepcopy(dumped)))
    # Explicit nulls normalise away; set values enter the digest.
    nulls = _spec(metrics=[_metric("score", required=None, minimum=None), _metric("total")])
    assert spec_digest(CampaignSpec.model_validate(nulls)) == spec_digest(spec)
    ranged = _spec(metrics=[_metric("score", minimum=0), _metric("total")])
    assert spec_digest(CampaignSpec.model_validate(ranged)) != spec_digest(spec)


# -- the runner ----------------------------------------------------------------------------

TRUNCATION = [
    {"name": "epochs_completed", "path": "metrics.json", "json_pointer": "/epochs_completed"},
    {"name": "epochs_expected", "path": "metrics.json", "json_pointer": "/epochs_expected"},
]
CHECK = [{"metric": "epochs_completed", "op": "ge", "other": "epochs_expected"}]


def _run(tmp_path, metrics, scenarios, **extra):
    world = World(tmp_path)
    spec = world.env.spec()
    extra.setdefault("retry", {"max_attempts": 1, "infra_retries": 2})
    spec["stages"] = [
        stage_spec(world.env, "s1", metrics=metrics, output_paths=["metrics.json"], **extra)
    ]
    cid = world.campaign(spec)["id"]
    world.scenarios = scenarios
    world.tick_all(cid)
    return world, cid


def _only_attempt(world, cid):
    (attempt,) = world.attempts(cid)
    return attempt


def _failed_metrics_incomplete(world, cid):
    assert world.status(cid) == "failed", dump(world, cid)
    attempt = _only_attempt(world, cid)
    assert attempt["status"] == "failed_permanent", dump(world, cid)
    assert attempt["failure_class"] == "metrics_incomplete", dump(world, cid)
    assert not attempt["failure_class"].startswith("infra_")
    assert not world.events_of("campaign.stage_infra_retry")
    assert len(world.worker_runs) == 1  # never a second run
    return attempt


def test_a_truncated_run_that_exits_zero_fails_as_metrics_incomplete(tmp_path):
    out = {"metrics.json": json.dumps({"epochs_completed": 3, "epochs_expected": 36})}
    world, cid = _run(tmp_path, TRUNCATION, [(0, out)], completion=CHECK)
    attempt = _failed_metrics_incomplete(world, cid)
    assert "epochs_completed ge epochs_expected" in attempt["failure_detail"]
    assert attempt["failure_detail"].startswith("metrics_incomplete:")


def test_a_complete_run_succeeds(tmp_path):
    out = {"metrics.json": json.dumps({"epochs_completed": 36, "epochs_expected": 36})}
    world, cid = _run(tmp_path, TRUNCATION, [(0, out)], completion=CHECK)
    assert world.status(cid) == "succeeded", dump(world, cid)
    assert _only_attempt(world, cid)["failure_class"] is None


def test_a_nan_in_a_required_metric_fails(tmp_path):
    out = {"metrics.json": '{"epochs_completed": NaN, "epochs_expected": 36}'}
    world, cid = _run(tmp_path, TRUNCATION, [(0, out)], completion=CHECK)
    _failed_metrics_incomplete(world, cid)


def test_a_missing_eval_split_fails(tmp_path):
    metrics = [
        {"name": "test_accuracy", "path": "metrics.json", "json_pointer": "/eval/test/accuracy"},
        {"name": "val_accuracy", "path": "metrics.json", "json_pointer": "/eval/val/accuracy"},
    ]
    out = {"metrics.json": json.dumps({"eval": {"val": {"accuracy": 0.9}}})}
    world, cid = _run(tmp_path, [dict(m, required=True) for m in metrics], [(0, out)])
    attempt = _only_attempt(world, cid)
    assert world.status(cid) == "failed", dump(world, cid)
    assert attempt["failure_class"] == "metrics_incomplete"
    assert "test_accuracy" in attempt["failure_detail"]


def test_a_value_out_of_its_declared_range_fails(tmp_path):
    metrics = [{"name": "accuracy", "path": "metrics.json", "json_pointer": "/acc", "maximum": 1.0}]
    out = {"metrics.json": json.dumps({"acc": 1.7})}
    world, cid = _run(tmp_path, metrics, [(0, out)])
    attempt = _failed_metrics_incomplete(world, cid)
    assert "above maximum" in attempt["failure_detail"]


def test_an_in_range_run_succeeds(tmp_path):
    metrics = [
        {
            "name": "accuracy",
            "path": "metrics.json",
            "json_pointer": "/acc",
            "required": True,
            "minimum": 0,
            "maximum": 1,
        }
    ]
    out = {"metrics.json": json.dumps({"acc": 0.8})}
    world, cid = _run(tmp_path, metrics, [(0, out)])
    assert world.status(cid) == "succeeded", dump(world, cid)


def test_an_unread_optional_metric_with_a_missing_pointer_still_succeeds(tmp_path):
    metrics = [{"name": "extra", "path": "metrics.json", "json_pointer": "/never/written"}]
    out = {"metrics.json": json.dumps({"other": 1})}
    world, cid = _run(tmp_path, metrics, [(0, out)])
    assert world.status(cid) == "succeeded", dump(world, cid)
    assert _only_attempt(world, cid)["failure_class"] is None


def test_a_huge_integer_metric_fails_the_stage_as_metrics_incomplete(tmp_path):
    metrics = [
        {"name": "score", "path": "metrics.json", "json_pointer": "/score", "required": True}
    ]
    out = {"metrics.json": '{"score": 1' + "0" * 400 + "}"}
    world, cid = _run(tmp_path, metrics, [(0, out)])
    _failed_metrics_incomplete(world, cid)


def test_metrics_incomplete_is_a_permanent_failure_that_max_attempts_never_retries(tmp_path):
    out = {"metrics.json": json.dumps({"epochs_completed": 3, "epochs_expected": 36})}
    world, cid = _run(
        tmp_path,
        TRUNCATION,
        [(0, out), (0, out)],
        completion=CHECK,
        retry={"max_attempts": 2, "infra_retries": 2},
    )
    attempt = _failed_metrics_incomplete(world, cid)  # one attempt, one run, no retry
    assert attempt["attempt"] == 1


def _limit_stage(tmp_path, scenarios, **retry):
    metrics = [
        {"name": "score", "path": "metrics.json", "json_pointer": "/score"},
        {"name": "stopped", "path": "metrics.json", "json_pointer": "/stopped"},
    ]
    return _run(
        tmp_path,
        metrics,
        scenarios,
        retry={"max_attempts": 1, "resource_limit_metrics": ["stopped"], **retry},
    )


def test_an_absent_resource_limit_metric_does_not_fail_a_succeeded_stage(tmp_path):
    out = {"metrics.json": json.dumps({"score": 1})}  # the limit signal was never written
    world, cid = _limit_stage(tmp_path, [(0, out)], infra_retries=2)
    assert world.status(cid) == "succeeded", dump(world, cid)
    assert _only_attempt(world, cid)["failure_class"] is None


def test_a_spent_infra_bound_with_a_limit_stop_still_keeps_the_recorded_result(tmp_path):
    from tessera_control.campaign_provider_worker import register_from_config
    from tessera_control.campaign_providers import unregister_provider

    world = World(tmp_path)
    register_from_config(
        {"self_hosted": [{"id": "lab-box", "worker_principal_id": world.env.worker["id"]}]}
    )
    try:
        spec = world.env.spec()
        metrics = [
            {"name": "score", "path": "metrics.json", "json_pointer": "/score"},
            {"name": "stopped", "path": "metrics.json", "json_pointer": "/stopped"},
        ]
        retry = {
            "max_attempts": 1,
            "infra_retries": 1,
            "resource_limit_metrics": ["stopped"],
            "reroute_providers": ["lab-box"],
        }
        spec["stages"] = [
            stage_spec(world.env, "s1", metrics=metrics, output_paths=["metrics.json"], retry=retry)
        ]
        cid = world.campaign(spec)["id"]
        out = {"metrics.json": json.dumps({"score": 1, "stopped": 1})}
        world.scenarios = [(0, out), (0, out), (0, out)]
        world.tick_all(cid)
        classes = [(a["status"], a["failure_class"]) for a in world.attempts(cid)]
        assert classes == [
            ("failed_transient", "infra_resource_limit"),
            ("succeeded", None),  # ADR 0067: the spent bound keeps the recorded result
        ], dump(world, cid)
        (event,) = world.events_of("campaign.stage_infra_retries_exhausted")
        assert event["payload"]["resource_limit_metric"] == "stopped"
    finally:
        unregister_provider("lab-box")


def test_every_failure_class_has_a_plain_words_report_entry():
    from tessera_control.campaign_report import _FAILURES

    assert not [c for c in FAILURE_CLASSES if c not in _FAILURES]
