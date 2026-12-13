"""Admission-time scored-stage check (review M3): a strict campaign, one pinning a module that
requires ``purged_walk_forward``, is refused at submit and approval with
``score_stage_not_planned`` (409) when it lacks the locked plan's ``scoring.gate_stage``, or
when that stage does not measure the full set of fold locks. A plan that names no stage is
admitted as before. Synthetic fixtures only."""

from __future__ import annotations

import json

import pytest
from synthetic_module_fixture import synthetic
from test_campaign_code_receipts import _spec, _stage
from test_research_split_checks import (
    PLAN,
    _enable_synthetic,
    _fold,
    _lock,
    _locked,
    _ns,
    _passes,
    _world,
)

from tessera_control import availability, research_split_checks
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.research_api_errors import refusal_code, refusal_status
from tessera_control.research_checks import RequiredCheckRefused, check_required_checks
from tessera_control.research_modules import reset_modules
from tessera_control.score_terms import SCORE_STAGE_NOT_PLANNED
from tessera_control.store import _connect


@pytest.fixture(autouse=True)
def _clean():
    reset_modules()
    reset_metric_categories()
    yield
    reset_modules()
    reset_metric_categories()


def _scoring(gate_stage=None) -> dict:
    scoring = dict(synthetic().example_experiment()["scoring"])
    if gate_stage is not None:
        scoring["gate_stage"] = gate_stage
    return scoring


def _not_planned(env, spec) -> RequiredCheckRefused:
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        with pytest.raises(RequiredCheckRefused) as refused:
            check_required_checks(connection, spec, ("purged_walk_forward",))
    finally:
        connection.close()
    assert refused.value.code == SCORE_STAGE_NOT_PLANNED
    assert refusal_status(refused.value) == 409
    assert refusal_code(refused.value, 409) == SCORE_STAGE_NOT_PLANNED
    return refused.value


def _two_years(env, gate_stage):
    walk = {**PLAN["walk_forward"], "test_years": [2005, 2006]}
    _enable_synthetic(env, walk_forward=walk, scoring=_scoring(gate_stage))
    return sorted([_lock(env, _fold(year=2005)), _lock(env, _fold(year=2006))])


def _strict_campaign(env, monkeypatch, gate_stage):
    """A synthetic campaign meeting every required check, with one gate stage ``score``."""
    recorded, config_digest, (plan, plan_digest) = _enable_synthetic(
        env, scoring=_scoring(gate_stage)
    )
    criteria = [{"metric": "lift_vs_baseline", "comparison": "gt", "threshold": 0}]
    gate, gate_digest = _locked(env, "gate", {"criteria": criteria})
    monkeypatch.setattr(
        availability, "snapshot_available_at", lambda connection, sid: "2004-06-01T00:00:00Z"
    )
    stage = _stage(
        env,
        key="score",
        metrics=[{"name": "lift_vs_baseline", "path": "data.json", "json_pointer": "/lift"}],
        gate_evidence={
            "split_lock_id": _lock(env, _fold()),
            "seed": 7,
            "metrics": [{"name": "lift_vs_baseline", "partition": "test", "unit": "ratio"}],
        },
    )
    return _spec(env, stage) | {
        "module_id": "tessera.synthetic",
        "module_digest": recorded.digest,
        "config_digest": config_digest,
        "as_of": "2004-12-31T00:00:00Z",
        "experiments": [
            {"experiment_id": plan, "content_digest": plan_digest, "role": "plan"},
            {
                "experiment_id": gate,
                "content_digest": gate_digest,
                "role": "gate",
                "stage_keys": ["score"],
            },
        ],
    }


def test_campaign_without_the_plans_scored_stage_is_refused_at_submit(tmp_path, monkeypatch):
    env = _world(tmp_path).env
    spec = _strict_campaign(env, monkeypatch, gate_stage="returns")
    with pytest.raises(RequiredCheckRefused) as refused:
        env.submit(spec=spec)
    assert refused.value.code == SCORE_STAGE_NOT_PLANNED
    assert refusal_status(refused.value) == 409
    assert "'returns'" in str(refused.value)
    assert env.query("SELECT id FROM campaigns") == []


def test_plan_without_gate_stage_admits_as_before(tmp_path, monkeypatch):
    env = _world(tmp_path).env
    spec = _strict_campaign(env, monkeypatch, gate_stage=None)
    assert env.submit(spec=spec)["status"] == "submitted"


def test_campaign_with_the_plans_scored_stage_is_admitted(tmp_path, monkeypatch):
    env = _world(tmp_path).env
    spec = _strict_campaign(env, monkeypatch, gate_stage="score")
    submitted = env.submit(spec=spec)
    assert submitted["status"] == "submitted"
    assert env.approve(submitted)["status"] != "submitted"


def test_campaign_without_the_plans_scored_stage_is_refused_at_approval(tmp_path, monkeypatch):
    env = _world(tmp_path).env
    spec = _strict_campaign(env, monkeypatch, gate_stage="score")
    submitted = env.submit(spec=spec)
    # The plan read at approval names another stage: approval re-runs the check.
    monkeypatch.setattr(research_split_checks, "planned_gate_stage", lambda *_: "returns")
    with pytest.raises(RequiredCheckRefused) as refused:
        env.approve(submitted)
    assert refused.value.code == SCORE_STAGE_NOT_PLANNED
    assert env.query("SELECT status FROM campaigns")[0]["status"] == "submitted"


def test_a_stage_that_is_not_a_gate_stage_is_not_the_scored_stage(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env, scoring=_scoring("s1"))
    spec = _ns([_lock(env, _fold())])
    spec.stages.append(type(spec.stages[0])(key="s1", gate_evidence=None))
    _not_planned(env, spec)


def test_a_scored_stage_without_the_full_lock_set_is_refused(tmp_path):
    env = _world(tmp_path).env
    first, second = folds = _two_years(env, gate_stage="s0")
    detail = str(_not_planned(env, _ns([first, second, folds])))
    assert "s0" in detail


def test_the_stage_naming_every_fold_lock_may_be_the_scored_stage(tmp_path):
    env = _world(tmp_path).env
    first, second = folds = _two_years(env, gate_stage="s2")
    _passes(env, _ns([first, second, folds]))


def test_a_one_year_plan_scores_its_single_fold_stage(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env, scoring=_scoring("s0"))
    _passes(env, _ns([_lock(env, _fold())]))


def test_a_plan_without_gate_stage_still_admits_a_partial_stage(tmp_path):
    env = _world(tmp_path).env
    first, second = folds = _two_years(env, gate_stage=None)
    _passes(env, _ns([first, second, folds]))
    _passes(env, _ns([folds]))


def test_the_refusal_names_the_planned_stage(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env, scoring=_scoring("returns"))
    detail = json.dumps(str(_not_planned(env, _ns([_lock(env, _fold())]))))
    assert "returns" in detail
