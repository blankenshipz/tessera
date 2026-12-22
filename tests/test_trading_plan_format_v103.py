"""The Trading plan fields of schema 103's release: omitted when unset, validated when set.

Placeholder values only."""

from __future__ import annotations

import copy
import json

import pytest
from pydantic import ValidationError
from trading_package import trading, trading_plan_content

from tessera_control import research_split_checks
from tessera_control.score_terms import UNSCORED_EXCLUDES
from tessera_control.store import canonical_digest

# Computed with the package at d9b9d2fa (v0.152.1), before any field here existed.
EXAMPLE_DIGEST = "edb9df42371dfc03937a9af0bf72abcfaa89ba092b2d586e3591d8a55332f0fc"
STORED_DIGEST = "1040531b9e24f84acd2e34fe42328002cad376a83ef3e2872f62eefe5e03af64"
STORED_POLICY_DIGEST = "57289a81d98b300f860a485d7bd0aeea3d70177c05e51e5aae6825bb48e26884"
CONFIG = {"experiment_ref": "rexp_" + "0" * 32 + "@" + "0" * 64}

EXAMPLE = trading().example_experiment()
HOLDOUT = {
    **EXAMPLE["sealed_holdout"],
    "snapshot": {"snapshot_id": "snapshot_synthetic", "digest": "a" * 64},
    "claim_scope": "final",
    "connectors": ["example.connector"],
    "statistic": {"metric": "net_sharpe", "report": ["n_periods"], "model_inputs": ["model"]},
}
COST = {
    "quoted_bps": 10.0,
    "basis": "per_side",
    "convention": "half_sum",
    "turnover_basis": "previous_target",
    "legs": {"buys": "legs_buys", "sells": "legs_sells"},
    "buckets": [{"id": "liq_q1", "bps_per_side": 5.0}, {"id": "liq_q2", "bps_per_side": 9.0}],
    "period_multipliers": {"2008": 2.0},
}
STRESS = [
    {
        "label": "wide",
        "all_multiplier": 1.5,
        "bucket_multiplier": {"liq_q1": 3.0},
        "required": "not_killed",
    }
]
BUDGET = {
    "total_alpha": 0.1,
    "slices": [
        {"label": "primary", "alpha": 0.04},
        {"label": "c_vs_a", "alpha": 0.01},
        {"label": "holdout", "alpha": 0.05},
    ],
}
PLANNED = {
    "name": "c_vs_a_ic",
    "statistic": "planned_test",
    "alpha_slice": "c_vs_a",
    "look_sizes": [250, 500],
    "spending": "pocock",
    "margin": 0.0,
}
DM = {
    "name": "loss_a",
    "statistic": "diebold_mariano",
    "loss_b": "loss_b",
    "horizon": 1,
    "alpha_slice": "primary",
}
MEAN = {
    "name": "rank_ic",
    "statistic": "mean",
    "level": 0.9,
    "kill_when": "interval_low_le",
    "threshold": 0.0,
}
CONTRACT = {
    "cut_mode": "vintages",
    "cut_format": "segmented",
    "test_lookback_sessions": 252,
    "excluded_fields": {"example.news": ["news.tags"]},
    "replay_policy": "strict_settled",
}
CARD = {
    "version": "tessera-holdout-gate-card-v1",
    "statistic": {
        "metric": "net_sharpe",
        "definition": "EXAMPLE definition",
        "comparison": "gt",
        "threshold": 0.0,
    },
    "periods_metric": "n_periods",
    "min_periods": 200,
    "alpha_slice": "holdout",
    "frozen_from": {"model": {"stage": "train", "output": "model/model.bin"}},
    "frozen_code": ["feature_code"],
    "on_fail": "programme_stop",
    "on_fail_text": "EXAMPLE",
    "on_pass_text": "EXAMPLE",
    "post_score_release": {"connectors": ["example.connector"], "after": "scored"},
}
PINS = {"feature_code": "c" * 64}


def _scoring(**changes):
    return {**EXAMPLE["scoring"], **changes}


def _plan(**changes):
    return trading_plan_content(**changes)


def _card_plan(card=None, *, holdout=None, **changes):
    fields = {"error_budget_allocation": BUDGET, "pinned_inputs": PINS, **changes}
    return _plan(sealed_holdout={**HOLDOUT, **(holdout or {}), "gate_card": card or CARD}, **fields)


def _dump(plan):
    dumped = trading().validate_experiment(plan)
    assert trading().validate_experiment(json.loads(json.dumps(dumped))) == dumped  # round trip
    return dumped


def _refused(plan, match):
    with pytest.raises(ValidationError, match=match):
        trading().validate_experiment(plan)


def _with(value, path, new):
    """A copy of ``value`` with the item at ``path`` replaced (``...`` deletes it)."""
    out = copy.deepcopy(value)
    node = out
    for key in path[:-1]:
        node = node[key]
    if new is ...:
        del node[path[-1]]
    else:
        node[path[-1]] = new
    return out


# -- digests ------------------------------------------------------------------------------------


def _stored_plan():
    """A plan using every optional field that existed before this release."""
    return EXAMPLE | {
        "status": "LOCKED",
        "status_note": "Synthetic.",
        "delisting_policy_ref": {"policy_digest": "b" * 64, "accept_assumed": False},
        "sealed_holdout": HOLDOUT,
        "pinned_inputs": PINS,
        "test_input_tail": {"days": 5, "horizon_sessions": 1},
        "scoring": _scoring(
            gate_stage="score",
            gate_output="returns.json",
            series={"kind": "reference_adjusted"},
            criteria=[MEAN],
            declarations=[
                {"name": "exclusions", "kind": "row_exclusion", "rule_id": "example-rule"}
            ],
            diagnostics=[{"label": "cost_x2", "bps_per_turn": 10.0}],
            prerequisites=[
                {
                    "label": "cost_x2",
                    "stage": "score",
                    "output": "returns.json",
                    "detects_edge": True,
                }
            ],
        ),
    }


def test_existing_plans_keep_their_digests():
    assert canonical_digest(trading().example_experiment()) == EXAMPLE_DIGEST
    stored = _stored_plan()
    assert canonical_digest(_dump(stored)) == STORED_DIGEST
    policy = trading().split_policy(CONFIG, resolve=lambda *_args: stored)
    assert canonical_digest(policy) == STORED_POLICY_DIGEST


def test_an_explicit_null_is_the_unset_default():
    nulls = {key: None for key in ("data_contract", "error_budget_allocation")}
    stored = _stored_plan()
    plan = stored | nulls
    plan["sealed_holdout"] = {**HOLDOUT, "gate_card": None}
    plan["delisting_policy_ref"] = {**stored["delisting_policy_ref"], "bounds": None}
    new_terms = ("cost", "stress", "capacity", "min_dsr_probability", "effective_trials")
    plan["scoring"] = stored["scoring"] | dict.fromkeys((*new_terms, "concentration"))
    assert canonical_digest(_dump(plan)) == STORED_DIGEST


# -- each new field round-trips -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("terms", "extra"),
    [
        ({"bps_per_turn": 20.0, "cost": COST}, {}),
        ({"bps_per_turn": 20.0, "cost": COST, "stress": STRESS}, {}),
        (
            {
                "capacity": {
                    "min_capital_usd": 1e6,
                    "max_participation_rate": 0.05,
                    "adv_sessions": 20,
                    "breach_fraction_max": 0.01,
                }
            },
            {},
        ),
        ({"min_dsr_probability": 0.95}, {}),
        ({"effective_trials": {"basis": "ledger"}}, {}),
        ({"effective_trials": {"basis": "ledger_or_declared_min", "declared_min": 50}}, {}),
        (
            {
                "concentration": {
                    "group": "calendar_year",
                    "max_share": 0.5,
                    "min_positive_groups": 8,
                }
            },
            {},
        ),
        ({"criteria": [MEAN, PLANNED, DM]}, {"error_budget_allocation": BUDGET}),
        (
            {
                "declarations": [
                    {
                        "name": "configs",
                        "kind": "trial_count",
                        "rule_id": "example-rule",
                        "max_configurations": 12,
                    }
                ]
            },
            {},
        ),
    ],
)
def test_each_scoring_term_round_trips(terms, extra):
    dumped = _dump(_plan(scoring=_scoring(**terms), **extra))
    assert {key: dumped["scoring"][key] for key in terms} == terms


def test_the_plan_level_fields_round_trip_and_reach_core(monkeypatch):
    plan = _card_plan(data_contract=CONTRACT)
    dumped = _dump(plan)
    assert dumped["sealed_holdout"]["gate_card"] == CARD
    assert dumped["data_contract"] == CONTRACT
    assert dumped["error_budget_allocation"] == BUDGET

    policy = trading().split_policy(CONFIG, resolve=lambda *_args: plan)
    assert policy["holdout"]["gate_card"] == CARD
    monkeypatch.setattr(research_split_checks, "_policy_hook_output", lambda *_args: policy)
    declared = research_split_checks.declared_split_policy(None, "tessera.trading")
    assert declared["holdout_gate_card"] == CARD
    assert declared["data_contract"] == CONTRACT
    assert declared["error_budget_allocation"] == BUDGET

    plain = trading().split_policy(CONFIG, resolve=lambda *_args: _plan())
    monkeypatch.setattr(research_split_checks, "_policy_hook_output", lambda *_args: plain)
    declared = research_split_checks.declared_split_policy(None, "tessera.trading")
    for key in ("holdout_gate_card", "data_contract", "error_budget_allocation"):
        assert declared[key] is None


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("holdout", "gate_card"), {}),
        (("holdout", "gate_card", "frozen_from", "model", "sha256"), "a" * 64),
        (("holdout", "gate_card", "alpha_slice"), "other"),
        (("holdout", "gate_card", "min_periods"), 1),
        (("holdout", "gate_card", "statistic", "metric"), "other"),
        (("holdout", "gate_card", "statistic", "threshold"), float("nan")),
        (("data_contract", "cut_mode"), "newest"),
        (("data_contract", "extra"), 1),
        (("error_budget_allocation", "total_alpha"), 0.05),
        (("error_budget_allocation", "slices"), []),
        (("error_budget_allocation",), []),
    ],
)
def test_core_fails_closed_on_a_malformed_policy(monkeypatch, path, value):
    plan = _card_plan(data_contract=CONTRACT)
    policy = _with(trading().split_policy(CONFIG, resolve=lambda *_args: plan), path, value)
    monkeypatch.setattr(research_split_checks, "_policy_hook_output", lambda *_args: policy)
    with pytest.raises(research_split_checks.RequiredCheckRefused, match="split_policy_unavail"):
        research_split_checks.declared_split_policy(None, "tessera.trading")


# -- cost, stress, criteria, trials -------------------------------------------------------------


def test_a_cost_the_locked_rate_does_not_charge_is_refused():
    _refused(_plan(scoring=_scoring(bps_per_turn=10.0, cost=COST)), "turnover_cost_mismatch")
    two_way = {**COST, "convention": "sum_abs"}
    _dump(_plan(scoring=_scoring(bps_per_turn=10.0, cost=two_way)))
    _dump(_plan(scoring=_scoring(bps_per_turn=10.0, cost={**COST, "basis": "round_trip"})))


@pytest.mark.parametrize(
    ("terms", "match"),
    [
        ({"stress": STRESS}, "requires scoring.cost.buckets"),
        ({"cost": _with(COST, ("buckets",), ...), "stress": STRESS}, "scoring.cost.buckets"),
        ({"cost": COST, "stress": STRESS * 2}, "repeats"),
        (
            {"cost": COST, "stress": _with(STRESS, (0, "bucket_multiplier"), {"other": 2.0})},
            "names a bucket",
        ),
        ({"cost": COST, "stress": [{"label": "a", "required": "report"}]}, "all_multiplier"),
        ({"cost": _with(COST, ("legs", "sells"), "legs_buys")}, "two different"),
        ({"effective_trials": {"basis": "ledger", "declared_min": 5}}, "declared_min"),
        ({"effective_trials": {"basis": "ledger_or_declared_min"}}, "declared_min"),
        ({"min_dsr_probability": 0.4}, "min_dsr_probability"),
    ],
)
def test_inconsistent_scoring_terms_are_refused(terms, match):
    _refused(_plan(scoring=_scoring(bps_per_turn=20.0, **terms)), match)


@pytest.mark.parametrize("sizes", [[500, 500], [500, 250], [], [0, 10]])
def test_look_sizes_must_be_strictly_increasing(sizes):
    criteria = [{**PLANNED, "look_sizes": sizes}]
    _refused(
        _plan(scoring=_scoring(criteria=criteria), error_budget_allocation=BUDGET), "look_sizes"
    )


def test_a_slice_must_exist_and_belongs_to_one_test():
    def plan(*criteria, **extra):
        return _plan(scoring=_scoring(criteria=list(criteria)), **extra)

    _refused(plan(PLANNED), "not a label of error_budget_allocation")
    unknown = {**PLANNED, "alpha_slice": "other"}
    _refused(plan(unknown, error_budget_allocation=BUDGET), "'other' is not a label")
    shared = {**DM, "alpha_slice": "c_vs_a"}
    _refused(plan(PLANNED, shared, error_budget_allocation=BUDGET), "repeats a name")
    # The holdout spends its slice too, for another campaign: no criterion may share it.
    taken = _card_plan(scoring=_scoring(criteria=[{**DM, "alpha_slice": "holdout"}]))
    _refused(taken, "a slice is spent once")


@pytest.mark.parametrize(
    ("budget", "ok"),
    [
        ({"total_alpha": 0.3, "slices": [{"label": x, "alpha": 0.1} for x in "abc"]}, True),
        ({"total_alpha": 0.05, "slices": [{"label": "a", "alpha": 0.051}]}, False),
        ({"total_alpha": 0.1, "slices": [{"label": "a", "alpha": 0.01}] * 2}, False),
        ({"total_alpha": 0.1, "slices": [{"label": "A", "alpha": 0.01}]}, False),
        ({"total_alpha": 0.1, "slices": [{"label": "a", "alpha": 0.0}]}, False),
        ({"total_alpha": 1.0, "slices": [{"label": "a", "alpha": 0.1}]}, False),
        ({"total_alpha": 0.1, "slices": []}, False),
        (
            {"total_alpha": 0.5, "slices": [{"label": f"s{i}", "alpha": 0.001} for i in range(32)]},
            True,
        ),
        (
            {"total_alpha": 0.5, "slices": [{"label": f"s{i}", "alpha": 0.001} for i in range(33)]},
            False,
        ),
    ],
)
def test_error_budget_allocation_rules(budget, ok):
    plan = _plan(error_budget_allocation=budget)
    if ok:
        _dump(plan)
    else:
        _refused(plan, "error_budget_allocation")


# -- the gate card ------------------------------------------------------------------------------


def test_a_gate_card_locks_before_any_model_exists():
    """The locked plan names where each model must come from and can hold no model digest, so
    training under the lock has nothing in the plan to change."""
    plan = _card_plan()
    module = trading()
    module.validate_instance_config(CONFIG, resolve=lambda *_args: plan)  # LOCKED, and enabled
    assert set(_dump(plan)["sealed_holdout"]["gate_card"]["frozen_from"]["model"]) == {
        "stage",
        "output",
    }
    for key in ("sha256", "digest", "campaign_id"):
        pinned = _with(CARD, ("frozen_from", "model", key), "a" * 64)
        _refused(_card_plan(pinned), "Extra inputs are not permitted")


@pytest.mark.parametrize(
    ("path", "value", "match"),
    [
        (("statistic", "metric"), "rank_ic", "statistic.metric must be"),
        (("periods_metric",), "n_days", "periods_metric must be in"),
        (("min_periods",), 1, "min_periods"),
        (("alpha_slice",), "other", "not a label"),
        (("frozen_from", "second"), {"stage": "train", "output": "b.bin"}, "name exactly"),
        (("frozen_from",), {"other": {"stage": "train", "output": "b.bin"}}, "name exactly"),
        (("frozen_from", "model", "output"), "../model.bin", "frozen_from output"),
        (("frozen_code",), ["other_code"], "frozen_code names no pinned_inputs"),
        (("frozen_code",), ["feature_code"] * 2, "repeats a name"),
        (("post_score_release", "connectors"), ["other.feed"], "must be among"),
    ],
)
def test_gate_card_rules(path, value, match):
    _refused(_card_plan(_with(CARD, path, value)), match)


@pytest.mark.parametrize(
    "holdout", [{"statistic": None}, {"claim_scope": None, "statistic": None}, {"connectors": None}]
)
def test_a_gate_card_needs_the_claim_the_statistic_and_the_connectors(holdout):
    _refused(_card_plan(holdout=holdout), "gate_card")


def test_a_gate_card_without_the_optional_parts_validates():
    card = _with(_with(CARD, ("frozen_code",), ...), ("post_score_release",), ...)
    assert _dump(_card_plan(card, pinned_inputs=None))["sealed_holdout"]["gate_card"] == card
    _refused(_card_plan(error_budget_allocation=None), "not a label")


# -- dual delisting bounds and the replay policy ------------------------------------------------


def _gated(label, *, bps=5.0, output="optimistic.json", **prerequisite):
    return _scoring(
        gate_stage="score",
        gate_output="harsh.json",
        diagnostics=[{"label": label, "bps_per_turn": bps}],
        prerequisites=[
            {
                "label": label,
                "stage": "score",
                "output": output,
                "detects_edge": True,
                **prerequisite,
            }
        ],
    )


DUAL = {"policy_digest": "b" * 64, "accept_assumed": False, "bounds": "dual"}


def test_dual_bounds_need_the_optimistic_diagnostic_gated():
    good = _gated("delist_optimistic")
    assert _dump(_plan(delisting_policy_ref=DUAL, scoring=good))["delisting_policy_ref"] == DUAL
    for scoring in (
        _scoring(),
        _with(_with(good, ("prerequisites",), ...), ("diagnostics",), ...),
        _with(good, ("prerequisites",), ...),
        _with(good, ("gate_output",), ...),
        _with(good, ("prerequisites", 0, "detects_edge"), ...),
        _with(good, ("prerequisites", 0, "detects_edge"), False),
        _gated("delist_optimistic", bps=4.0),
        _gated("delist_optimistic", output="harsh.json"),
        _gated("cost_x2"),
    ):
        _refused(_plan(delisting_policy_ref=DUAL, scoring=scoring), "delisting_bounds_not_planned")


def test_a_provisional_replay_policy_needs_the_strict_settled_diagnostic():
    contract = {**CONTRACT, "replay_policy": "provisional_events"}
    _refused(_plan(data_contract=contract), "strict_settled diagnostic")
    _dump(_plan(data_contract=contract, scoring=_gated("strict_settled")))
    elsewhere = _gated("strict_settled", stage="other")
    _refused(_plan(data_contract=contract, scoring=elsewhere), "strict_settled diagnostic")


# -- unscored plans -----------------------------------------------------------------------------

NEW_TERMS = {
    "cost": COST,
    "stress": STRESS,
    "capacity": {
        "min_capital_usd": 1.0,
        "max_participation_rate": 0.1,
        "adv_sessions": 20,
        "breach_fraction_max": 0.0,
    },
    "min_dsr_probability": 0.95,
    "effective_trials": {"basis": "ledger"},
    "concentration": {"group": "calendar_year", "max_share": 0.5, "min_positive_groups": 1},
}


@pytest.mark.parametrize("key", sorted(NEW_TERMS))
def test_an_unscored_plan_carries_no_new_scoring_term(key):
    assert key in UNSCORED_EXCLUDES
    assert trading().UNSCORED_EXCLUDES == UNSCORED_EXCLUDES
    plan = _plan(scoring=_scoring(unscored=True, **{key: NEW_TERMS[key]}))
    _refused(plan, f"excludes scoring.{key}")
