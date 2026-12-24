"""A plan may not ask for two kinds of score, and one that sets ``objective_set`` is not acted on.

Both sections are refused at proposal and at lock (``score_kind_ambiguous``). A locked plan with
an ``objective_set`` is refused by every path that acts on it (``plan_terms_not_enforced``) until
core scores by objectives. Synthetic data only."""

from __future__ import annotations

import json
from typing import Any

import pytest
import test_fold_cut_builder as folds
import test_plan_terms_fail_closed as terms
import test_trading_admission_e2e as e2e
from synthetic_module_fixture import synthetic, synthetic_plan_content
from test_campaign_holdout import _check
from test_holdout_statistic import _planned, _problem, _stat_world
from test_research_experiments import (  # noqa: F401 - _clean_modules is an autouse fixture
    _clean_modules,
    _connection,
    _created,
    _lock,
    _post,
    _world,
    content,
)
from trading_package import trading

from tessera_control import plan_enforcement, research_experiments, research_split_checks
from tessera_control.availability import AvailabilityRefused, check_spec_availability
from tessera_control.campaign_models import parse_spec
from tessera_control.objective_scores import SCORE_KIND_AMBIGUOUS, ObjectiveScoreRefused
from tessera_control.plan_enforcement import (
    PLAN_TERMS_NOT_ENFORCED,
    SCORING_TERMS_NOT_ENFORCED,
    plan_enforcement_problem,
)
from tessera_control.research_checks import RequiredCheckRefused
from tessera_control.research_experiments import validate_experiment_content

OBJECTIVES = {"schema": "tessera.objective_set.v1", "specs": []}


def _both() -> dict:
    return content(extensions={"synthetic": synthetic_plan_content(objective_set=OBJECTIVES)})


def _accept_objectives(monkeypatch, module, name):
    """The module's plan model also takes an ``objective_set``, left out of the dump when unset."""
    base = getattr(module, name)

    class WithObjectives(base):
        objective_set: dict[str, Any] | None = None

        def model_dump(self, **kwargs):
            value = super().model_dump(**kwargs)
            if value["objective_set"] is None:
                value.pop("objective_set")
            return value

    monkeypatch.setattr(module, name, WithObjectives)


def _skip_ambiguity_check(patch):
    """As in a release without the check, which could store and lock a plan with both sections."""
    patch.setattr(research_experiments, "select_score_kind", lambda _data: "gate")


# -- proposal and lock --------------------------------------------------------------------------


def _versions(env):
    return env.query("SELECT status FROM experiment_definition_versions")


def test_both_sections_are_not_proposed(tmp_path):
    """The module's model does not know ``objective_set``; the reason is still the real one."""
    env, client, owner, _ = _world(tmp_path)
    created = _post(client, "/experiments", {"content": _both()}, owner, "both")
    assert (created.status_code, created.json()["code"]) == (400, SCORE_KIND_AMBIGUOUS)
    assert _versions(env) == []

    plain = _created(client, owner, "plain", extensions={"synthetic": synthetic_plan_content()})
    version = plain["version"]
    assert _lock(client, version, owner, "lock").status_code == 200
    body = {"content": _both(), "reason": "Add objectives beside the gate."}
    amended = _post(client, f"/experiments/{plain['id']}/versions", body, owner, "amend")
    assert (amended.status_code, amended.json()["code"]) == (400, SCORE_KIND_AMBIGUOUS)
    assert len(_versions(env)) == 1


def test_the_dry_run_names_the_ambiguous_extension(tmp_path):
    _, client, owner, _ = _world(tmp_path)
    checked = client.post("/experiments/validate", json={"content": _both()}, headers=owner)
    [error] = checked.json()["errors"]
    assert error["path"] == "extensions.synthetic"
    assert error["message"].startswith(f"{SCORE_KIND_AMBIGUOUS}: ")


@pytest.mark.parametrize("accepted", [False, True], ids=["unknown_key", "accepted_key"])
def test_a_stored_version_with_both_sections_is_not_locked(tmp_path, monkeypatch, accepted):
    env, client, owner, _ = _world(tmp_path)
    with monkeypatch.context() as patch:
        _accept_objectives(patch, synthetic(), "SyntheticExperiment")
        _skip_ambiguity_check(patch)
        version = _created(client, owner, "old", extensions=_both()["extensions"])["version"]
    if accepted:
        _accept_objectives(monkeypatch, synthetic(), "SyntheticExperiment")

    preview = client.get(f"/experiments/versions/{version['id']}/lock-preview", headers=owner)
    assert preview.json()["blockers"] == [SCORE_KIND_AMBIGUOUS]
    locked = _lock(client, version, owner, "lock")
    assert (locked.status_code, locked.json()["code"]) == (409, SCORE_KIND_AMBIGUOUS)
    committed = _post(
        client,
        f"/experiments/versions/{version['id']}/lock-commit",
        {
            "expected_content_digest": version["content_digest"],
            "preview_digest": preview.json()["preview_digest"],
        },
        owner,
        "commit",
    )
    assert (committed.status_code, committed.json()["code"]) == (409, SCORE_KIND_AMBIGUOUS)
    assert [row["status"] for row in _versions(env)] == ["proposed"]


def test_a_section_the_model_fills_in_is_checked_too(monkeypatch):
    class Fills:
        @classmethod
        def model_validate(cls, data):
            return cls()

        def model_dump(self, **_kwargs):
            return {"objective_set": OBJECTIVES, "scoring": {}}

    monkeypatch.setattr(synthetic(), "experiment_extension_model", lambda: Fills)
    with pytest.raises(ObjectiveScoreRefused) as refused:
        validate_experiment_content(content(extensions={"synthetic": {"scoring": {}}}))
    assert refused.value.code == SCORE_KIND_AMBIGUOUS


def test_a_null_section_is_absent_and_keeps_the_plan_digest(monkeypatch):
    plain = validate_experiment_content(content(extensions={"synthetic": synthetic_plan_content()}))
    _accept_objectives(monkeypatch, synthetic(), "SyntheticExperiment")
    null = synthetic_plan_content(objective_set=None)
    assert validate_experiment_content(content(extensions={"synthetic": null})) == plain


# -- the callers of plan_enforcement_problem ----------------------------------------------------


def test_a_locked_plan_with_an_objective_set_is_not_scored_or_admitted(tmp_path, monkeypatch):
    e2e.install_trading(monkeypatch)
    _accept_objectives(monkeypatch, trading(), "TradingExperiment")
    _skip_ambiguity_check(monkeypatch)
    env, spec = terms._trading_world(tmp_path, monkeypatch, {"objective_set": OBJECTIVES})
    [stored] = [
        extension
        for row in env.query("SELECT content_json FROM experiment_definition_versions")
        if (extension := json.loads(row["content_json"]).get("extensions", {}).get("trading"))
    ]
    assert stored["objective_set"] == OBJECTIVES

    error = terms._score_refusal(env)
    assert error.code == PLAN_TERMS_NOT_ENFORCED and "objective_set" in str(error)
    with pytest.raises(AvailabilityRefused) as refused:
        env.submit(spec=spec)
    assert refused.value.code == PLAN_TERMS_NOT_ENFORCED and "objective_set" in str(refused.value)
    assert env.query("SELECT id FROM campaigns") == []
    parsed = parse_spec(spec)
    for check, kind in (
        (check_spec_availability, AvailabilityRefused),
        (research_split_checks.verify_purged_walk_forward, RequiredCheckRefused),
    ):
        with pytest.raises(kind) as failed:
            terms._with_db(env, lambda db, check=check: check(db, parsed))
        assert failed.value.code == PLAN_TERMS_NOT_ENFORCED


def _extend(monkeypatch, **changes):
    """The locked plan's extension as core reads it also carries ``changes``."""
    real = plan_enforcement._plan_extension
    monkeypatch.setattr(plan_enforcement, "_plan_extension", lambda *a: {**real(*a), **changes})


def test_the_holdout_stays_sealed(tmp_path, monkeypatch):
    world, labels, recorded, _ = _stat_world(tmp_path)
    spec = _planned(world, labels, recorded)
    assert _check(world, spec) is None
    _extend(monkeypatch, objective_set=OBJECTIVES)
    code, reason = _problem(world, spec)
    assert code == PLAN_TERMS_NOT_ENFORCED and "objective_set" in reason
    assert _check(world, spec) == PLAN_TERMS_NOT_ENFORCED


def test_the_fold_cut_builder_refuses_it(tmp_path, monkeypatch):
    world = folds.make_world(tmp_path, monkeypatch)
    lock = folds.make_lock(world, folds.WINTER)
    assert folds.dry_run(world, folds.body([lock])).status_code == 200
    _extend(monkeypatch, objective_set=OBJECTIVES)
    assert folds.refusal(folds.dry_run(world, folds.body([lock]))) == PLAN_TERMS_NOT_ENFORCED
    assert folds.refusal(folds.propose(world, folds.body([lock]))) == PLAN_TERMS_NOT_ENFORCED
    assert folds.cut_count(world) == 0


@pytest.mark.parametrize(
    ("extension", "code"),
    [
        ({}, None),
        ({"scoring": {"bps_per_turn": 1.0}}, None),
        ({"objective_set": None, "scoring": {"bps_per_turn": 1.0}}, None),
        ({"objective_set": OBJECTIVES}, PLAN_TERMS_NOT_ENFORCED),
        ({"objective_set": {}}, PLAN_TERMS_NOT_ENFORCED),  # malformed is still set
        ({"objective_set": OBJECTIVES, "scoring": {"unscored": True}}, PLAN_TERMS_NOT_ENFORCED),
        # The scoring terms keep their precedence.
        (
            {"objective_set": OBJECTIVES, "scoring": {"min_dsr_probability": 0.95}},
            SCORING_TERMS_NOT_ENFORCED,
        ),
    ],
)
def test_the_refusal_and_its_precedence(monkeypatch, extension, code):
    monkeypatch.setattr(plan_enforcement, "_plan_extension", lambda *_args: extension)
    problem = plan_enforcement_problem(None, "example.module")
    assert (problem and problem[0]) == code
    if code == PLAN_TERMS_NOT_ENFORCED:
        assert "sets objective_set," in problem[1]
