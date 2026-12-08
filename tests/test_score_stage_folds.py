"""``check_scored_stage_folds``: a gate score's stage must test exactly the plan's declared
test years (R2 rule 2). Synthetic fixtures only; nothing calls the check yet."""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest
from synthetic_module_fixture import synthetic
from test_research_split_checks import (
    PLAN,
    _enable_synthetic,
    _fold,
    _lock,
    _ns,
    _two_years,
    _world,
)

from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.research_modules import reset_modules
from tessera_control.score_terms import (
    SCORE_STAGE_PARTIAL,
    ScoreTermsRefused,
    check_scored_stage_folds,
)
from tessera_control.store import _connect

MODULE = "tessera.synthetic"


@pytest.fixture(autouse=True)
def _clean():
    reset_modules()
    reset_metric_categories()
    yield
    reset_modules()
    reset_metric_categories()


def _check(env, spec, stage_key="s0", module_id=MODULE):
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        return check_scored_stage_folds(connection, module_id, spec, stage_key)
    finally:
        connection.close()


def _refused(env, spec, stage_key="s0", module_id=MODULE) -> str:
    with pytest.raises(ScoreTermsRefused) as refused:
        _check(env, spec, stage_key, module_id)
    assert refused.value.code == SCORE_STAGE_PARTIAL
    return str(refused.value)


def test_a_single_fold_stage_is_partial_in_a_two_year_plan(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env, walk_forward={**PLAN["walk_forward"], "test_years": [2005, 2006]})
    first = _lock(env, _fold(year=2005))
    detail = _refused(env, _ns([first]))
    assert "[2005]" in detail
    assert "[2005, 2006]" in detail


def test_the_lock_set_stage_returns_every_lock_with_its_digest(tmp_path):
    env = _world(tmp_path).env
    folds = _two_years(env)
    listed = [folds[1], folds[0]]
    locks = _check(env, _ns([listed]))
    assert [lock["lock_id"] for lock in locks] == listed
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        stored = dict(connection.execute("SELECT id, membership_digest FROM gate_split_locks"))
    finally:
        connection.close()
    assert [lock["membership_digest"] for lock in locks] == [stored[key] for key in listed]


def test_a_single_lock_stage_of_a_one_year_plan_returns_none(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env)
    assert _check(env, _ns([_lock(env, _fold(year=2005))])) is None


def test_a_stage_without_gate_evidence_is_partial(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env)
    spec = NS(module_id=MODULE, experiments=[], stages=[NS(key="s0", gate_evidence=None)])
    _refused(env, spec)


def test_an_unknown_stage_or_unparsed_spec_is_partial(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env)
    spec = _ns([_lock(env, _fold(year=2005))])
    _refused(env, None)
    _refused(env, spec, stage_key="s9")


def test_a_missing_lock_is_partial(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env)
    _refused(env, _ns(["split_lock_" + "0" * 32]))


def test_an_unreadable_policy_is_partial(tmp_path, monkeypatch):
    env = _world(tmp_path).env
    _enable_synthetic(env)
    spec = _ns([_lock(env, _fold(year=2005))])

    def broken(config, *, resolve):
        raise RuntimeError("unreadable plan")

    monkeypatch.setattr(synthetic(), "split_policy", broken)
    _refused(env, spec)


def test_an_unregistered_module_is_partial(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env)
    spec = _ns([_lock(env, _fold(year=2005))])
    _refused(env, spec, module_id="tessera.unregistered")


def test_a_module_without_a_split_policy_is_not_checked(tmp_path, monkeypatch):
    env = _world(tmp_path).env
    _enable_synthetic(env)
    monkeypatch.delattr(synthetic(), "split_policy")
    spec = NS(module_id=MODULE, experiments=[], stages=[NS(key="s0", gate_evidence=None)])
    assert _check(env, spec) is None
