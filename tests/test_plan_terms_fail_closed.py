"""A locked plan may set terms no code applies yet; core refuses it instead of ignoring them.

Scoring, admission, the holdout claim and the fold-cut builder all ask ``plan_enforcement``.
The change that enforces a term removes that term's cases here. Synthetic data only."""

from __future__ import annotations

import pytest
import test_fold_cut_builder as folds
import test_trading_admission_e2e as e2e
from test_campaign_holdout import _check
from test_holdout_statistic import _bypass_admission, _planned, _problem, _stat_world
from test_research_split_checks import PLAN, _fold, _lock, _world
from test_score_binding import (  # noqa: F401 - _clean_modules is an autouse fixture
    WINNING,
    Bound,
    _clean_modules,
    _example_scoring,
    _terms_of,
)
from test_trading_plan_format_v103 import (
    BUDGET,
    CARD,
    CONTRACT,
    COST,
    DM,
    DUAL,
    EXAMPLE,
    HOLDOUT,
    PINS,
    PLANNED,
    STRESS,
    _gated,
    _plan,
    _refused,
    _scoring,
)
from trading_package import trading_plan_content

from tessera_control import availability, plan_enforcement, research_split_checks
from tessera_control.availability import AvailabilityRefused, check_spec_availability
from tessera_control.campaign_models import parse_spec
from tessera_control.research_checks import RequiredCheckRefused
from tessera_control.score_terms import ScoreTermsRefused, periods_digest, plan_scoring_terms
from tessera_control.store import Conflict, _connect

_clean = e2e._clean  # registers and resets the Trading module around each test

SCORING_CODE = "scoring_terms_not_enforced"
PLAN_CODE = "plan_terms_not_enforced"
CAPACITY = {
    "min_capital_usd": 1e6,
    "max_participation_rate": 0.05,
    "adv_sessions": 20,
    "breach_fraction_max": 0.01,
}
CONCENTRATION = {"group": "calendar_year", "max_share": 0.5, "min_positive_groups": 1}
SCORING = {
    "cost": {"bps_per_turn": 20.0, "cost": COST},
    "stress": {"bps_per_turn": 20.0, "cost": COST, "stress": STRESS},
    "capacity": {"capacity": CAPACITY},
    "min_dsr_probability": {"min_dsr_probability": 0.95},
    "effective_trials": {"effective_trials": {"basis": "ledger"}},
    "concentration": {"concentration": CONCENTRATION},
}
CARD_HOLDOUT = {**HOLDOUT, **PLAN["sealed_holdout"], "gate_card": CARD}
# Plan field named in the refusal -> the plan changes that set it.
TERMS = {
    "sealed_holdout.gate_card": {
        "sealed_holdout": CARD_HOLDOUT,
        "error_budget_allocation": BUDGET,
        "pinned_inputs": PINS,
    },
    "data_contract": {"data_contract": CONTRACT},
    "error_budget_allocation": {"error_budget_allocation": BUDGET},
}


def _trading_world(tmp_path, monkeypatch, changes):
    """The admissible Trading campaign of the end-to-end test, under a plan with ``changes``."""
    base = e2e._plan_extension()
    changes = {
        key: {**base[key], **value} if key in ("scoring", "sealed_holdout") else value
        for key, value in changes.items()
    }
    monkeypatch.setattr(e2e, "_plan_extension", lambda: trading_plan_content(**(base | changes)))
    monkeypatch.setattr(
        availability, "snapshot_available_at", lambda connection, sid: "2004-06-01T00:00:00Z"
    )
    env = _world(tmp_path).env
    recorded, config_digest, plan = e2e._enable_trading(env)
    return env, e2e._campaign(env, recorded, config_digest, plan, [_lock(env, _fold())])


def _with_db(env, call):
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        return call(connection)
    finally:
        connection.close()


def _score_refusal(env):
    with pytest.raises(ScoreTermsRefused) as refused:
        _with_db(env, lambda db: plan_scoring_terms(db, "tessera.trading"))
    return refused.value


# -- scoring and admission of a real locked Trading plan ----------------------------------------


@pytest.mark.parametrize(
    ("changes", "code", "field"),
    [
        *(({"scoring": terms}, SCORING_CODE, f"scoring.{key}") for key, terms in SCORING.items()),
        *((changes, PLAN_CODE, field) for field, changes in TERMS.items()),
    ],
    ids=[*SCORING, *TERMS],
)
def test_a_locked_plan_with_an_unenforced_term_is_not_scored_or_admitted(
    tmp_path, monkeypatch, changes, code, field
):
    env, spec = _trading_world(tmp_path, monkeypatch, changes)
    error = _score_refusal(env)
    assert error.code == code and field in str(error)

    with pytest.raises(AvailabilityRefused) as refused:
        env.submit(spec=spec)
    assert refused.value.code == code and field in str(refused.value)
    assert env.query("SELECT id FROM campaigns") == []

    # The dry run and a module without the strict check go through the same function; neither
    # a missing as_of nor an empty required list skips the refusal.
    parsed = parse_spec(spec).model_copy(update={"as_of": None})
    with pytest.raises(AvailabilityRefused) as refused:
        _with_db(env, lambda db: check_spec_availability(db, parsed))
    assert refused.value.code == code
    # The required-check verifier refuses on its own too.
    with pytest.raises(RequiredCheckRefused) as failed:
        _with_db(env, lambda db: research_split_checks.verify_purged_walk_forward(db, parsed))
    assert failed.value.code == code


@pytest.mark.parametrize("field", list(TERMS))
def test_an_unreadable_split_policy_does_not_hide_a_plan_term(tmp_path, monkeypatch, field):
    env, _ = _trading_world(tmp_path, monkeypatch, TERMS[field])

    def unreadable(*_args):
        raise RequiredCheckRefused("split_policy_unavailable", "purged_walk_forward", "disabled")

    monkeypatch.setattr(research_split_checks, "declared_split_policy", unreadable)
    error = _score_refusal(env)
    assert error.code == PLAN_CODE and field in str(error)


def test_a_plan_without_the_new_terms_is_scored_and_admitted(tmp_path, monkeypatch):
    env, spec = _trading_world(tmp_path, monkeypatch, {})
    terms = _with_db(env, lambda db: plan_scoring_terms(db, "tessera.trading"))
    assert terms.bps_per_turn == EXAMPLE["scoring"]["bps_per_turn"]
    problem = plan_enforcement.plan_enforcement_problem
    assert _with_db(env, lambda db: problem(db, "tessera.trading")) is None
    assert env.submit(spec=spec)["status"] == "submitted"


def test_dual_delisting_bounds_are_not_an_unenforced_term(tmp_path, monkeypatch):
    """The plan format makes a dual-bound plan gate both bounds (test_delisting_dual_bound.py)."""
    changes = {"delisting_policy_ref": DUAL, "scoring": _gated("delist_optimistic")}
    env, _ = _trading_world(tmp_path, monkeypatch, changes)
    problem = plan_enforcement.plan_enforcement_problem
    assert _with_db(env, lambda db: problem(db, "tessera.trading")) is None


@pytest.mark.parametrize("criterion", [PLANNED, DM], ids=["planned_test", "diebold_mariano"])
def test_an_error_budget_criterion_is_refused_through_its_allocation(
    tmp_path, monkeypatch, criterion
):
    """Core reads these criteria, but the plan format makes each name a slice of an
    ``error_budget_allocation``, which is not enforced yet."""
    scoring = {"criteria": [criterion]}
    _refused(_plan(scoring=_scoring(**scoring)), "not a label of error_budget_allocation")

    changes = {"scoring": scoring, "error_budget_allocation": BUDGET}
    env, spec = _trading_world(tmp_path, monkeypatch, changes)
    error = _score_refusal(env)
    assert error.code == PLAN_CODE and "error_budget_allocation" in str(error)
    with pytest.raises(AvailabilityRefused) as refused:
        env.submit(spec=spec)
    assert refused.value.code == PLAN_CODE
    assert env.query("SELECT id FROM campaigns") == []


def test_a_trial_count_declaration_is_read_and_admitted(tmp_path, monkeypatch):
    """Core applies it (test_declared_trials.py), so it is not an unenforced term."""
    declaration = {
        "name": "configs",
        "kind": "trial_count",
        "rule_id": "example-rule",
        "max_configurations": 12,
    }
    changes = {"scoring": {"declarations": [declaration]}}
    env, spec = _trading_world(tmp_path, monkeypatch, changes)
    terms = _with_db(env, lambda db: plan_scoring_terms(db, "tessera.trading"))
    [read] = terms.declarations
    assert (read.name, read.kind, read.rule_id) == ("configs", "trial_count", "example-rule")
    assert read.max_configurations == 12
    assert env.submit(spec=spec)["status"] == "submitted"


# -- the raw reader -----------------------------------------------------------------------------


@pytest.mark.parametrize("key", list(SCORING))
def test_scoring_terms_are_refused_without_a_database_too(monkeypatch, key):
    with pytest.raises(ScoreTermsRefused, match=f"scoring.{key}") as refused:
        _terms_of(monkeypatch, _example_scoring() | SCORING[key])
    assert refused.value.code == SCORING_CODE


def test_null_terms_are_unset_and_an_unscored_plan_is_refused_as_unscored_first(monkeypatch):
    plain = _terms_of(monkeypatch, _example_scoring())
    nulls = dict.fromkeys(plan_enforcement.UNENFORCED_SCORING_TERMS)
    assert _terms_of(monkeypatch, _example_scoring() | nulls) == plain
    for key in SCORING:
        with pytest.raises(ScoreTermsRefused, match="scoring.unscored is invalid") as refused:
            _terms_of(monkeypatch, _example_scoring() | {"unscored": True, key: 1})
        assert refused.value.code == "scoring_terms_missing"


# -- the score routes, the holdout claim and the fold-cut builder -------------------------------


def _declare(monkeypatch, **terms):
    """The synthetic module's policy hook also declares ``terms`` (its plan model has none)."""
    import synthetic_research_module

    real = synthetic_research_module.split_policy

    def declaring(config=None, *, resolve=None):
        return real(config, resolve=resolve) | terms

    monkeypatch.setattr(synthetic_research_module, "split_policy", declaring)


def test_neither_compute_nor_record_scores_under_an_unenforced_term(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    assert bound.score(WINNING, compute=True).status_code == 200
    _declare(monkeypatch, data_contract=CONTRACT)
    for compute in (True, False):
        refused = bound.score(WINNING, compute=compute)
        assert (refused.status_code, refused.json()["code"]) == (409, PLAN_CODE)
    assert bound.env.query("SELECT id FROM research_attempt_program_scores") == []


def _synthetic_card():
    return {
        **CARD,
        "statistic": {**CARD["statistic"], "metric": "test_score"},
        "frozen_from": {"chosen": {"stage": "select", "output": "data.json"}},
    }


@pytest.mark.parametrize("term", ["gate_card", "data_contract", "error_budget_allocation"])
def test_the_holdout_claim_is_refused(tmp_path, monkeypatch, term):
    statistic = {"metric": "test_score", "report": ["n_periods"], "model_inputs": ["chosen"]}
    if term != "gate_card":
        statistic = {"metric": "test_score", "model_inputs": ["chosen"]}
    world, labels, recorded, _ = _stat_world(tmp_path, statistic=statistic)
    spec = _planned(world, labels, recorded)
    if term == "gate_card":
        _declare_card(monkeypatch)
    else:
        assert _check(world, spec) is None
        _declare(monkeypatch, **{term: CONTRACT if term == "data_contract" else BUDGET})
    code, reason = _problem(world, spec)
    assert code == PLAN_CODE and term in reason
    assert _check(world, spec) == PLAN_CODE
    # Past the admission checks, the claim check alone still refuses the submit with its code.
    _bypass_admission(monkeypatch)
    with pytest.raises(Conflict) as raised:
        world.env.submit(spec=spec)
    assert getattr(raised.value, "code", None) == PLAN_CODE
    assert world.env.query("SELECT id FROM campaign_holdout_claims") == []


def _declare_card(monkeypatch):
    import synthetic_research_module

    real = synthetic_research_module.split_policy

    def declaring(config=None, *, resolve=None):
        policy = real(config, resolve=resolve)
        policy["holdout"]["gate_card"] = _synthetic_card()
        return policy | {"error_budget_allocation": BUDGET}

    monkeypatch.setattr(synthetic_research_module, "split_policy", declaring)


@pytest.mark.parametrize(
    ("extension", "code"),
    [
        ({"scoring": {"min_dsr_probability": 0.95}}, SCORING_CODE),
        ({"data_contract": CONTRACT}, PLAN_CODE),
    ],
)
def test_the_holdout_claim_reads_the_plan_extension_too(tmp_path, monkeypatch, extension, code):
    world, labels, recorded, _ = _stat_world(tmp_path)
    spec = _planned(world, labels, recorded)
    assert _check(world, spec) is None
    monkeypatch.setattr(plan_enforcement, "_plan_extension", lambda *_args: extension)
    assert _check(world, spec) == code


def test_the_fold_cut_builder_refuses_an_unapplied_data_contract(tmp_path, monkeypatch):
    world = folds.make_world(tmp_path, monkeypatch)
    lock = folds.make_lock(world, folds.WINTER)
    assert folds.dry_run(world, folds.body([lock])).status_code == 200
    real = research_split_checks.declared_split_policy
    monkeypatch.setattr(
        research_split_checks,
        "declared_split_policy",
        lambda *args: real(*args) | {"data_contract": CONTRACT},
    )
    assert folds.refusal(folds.dry_run(world, folds.body([lock]))) == PLAN_CODE
    assert folds.refusal(folds.propose(world, folds.body([lock]))) == PLAN_CODE
    assert folds.cut_count(world) == 0
