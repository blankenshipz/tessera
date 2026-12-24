"""``scoring.cost``, ``scoring.stress`` and ``scoring.capacity``: what a basis point per turn
means, checked against the traded legs. Synthetic module and synthetic values only.

``GateBound`` (the ``Bound`` harness with a synthetic plan model that accepts the gate terms) is
shared with the other gate-term tests."""

from __future__ import annotations

import functools
import importlib
import math
from typing import Any

import pytest
import test_score_binding
from pydantic import SerializerFunctionWrapHandler, model_serializer, model_validator
from synthetic_module_fixture import insert_locked_synthetic_plan, synthetic
from synthetic_research_module import Scoring, SyntheticExperiment
from test_score_binding import (  # noqa: F401 - _clean_modules is an autouse fixture
    WINNING,
    Bound,
    _clean_modules,
    _example_scoring,
    _terms_of,
)
from trading_package import trading

from tessera_control import plan_enforcement
from tessera_control.score_terms import ScoreTermsRefused, periods_digest, series_digest
from tessera_control.scoring_harness import (
    CapacityTerm,
    CostBucket,
    CostContract,
    CostModel,
    GateTerms,
    ScoringRefused,
    StressTerm,
    check_cost_legs,
    score_period_returns,
)


class GateScoring(Scoring):
    """The synthetic scoring terms plus the gate terms, which core's own reader checks."""

    criteria: list[dict[str, Any]] | None = None
    declarations: list[dict[str, Any]] | None = None
    cost: dict[str, Any] | None = None
    stress: list[dict[str, Any]] | None = None
    capacity: dict[str, Any] | None = None
    min_dsr_probability: float | None = None
    effective_trials: dict[str, Any] | None = None
    concentration: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _distinct_names(self) -> GateScoring:
        return self


class GateExperiment(SyntheticExperiment):
    scoring: GateScoring
    error_budget_allocation: dict[str, Any] | None = None

    @model_serializer(mode="wrap")
    def _omit_unset(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return {key: value for key, value in handler(self).items() if value is not None}


def enforce_gate_terms(monkeypatch) -> None:
    """What the ``plan_enforcement`` change of a later wave does: these terms are enforced."""
    monkeypatch.setattr(plan_enforcement, "UNENFORCED_SCORING_TERMS", ())
    left = dict(plan_enforcement._UNENFORCED_POLICY_TERMS)
    left.pop("error_budget_allocation", None)
    monkeypatch.setattr(plan_enforcement, "_UNENFORCED_POLICY_TERMS", left)


class GateBound(Bound):
    """``Bound`` under a plan with the given ``scoring`` terms and error-budget ``budget``."""

    def __init__(self, tmp_path, monkeypatch, *, budget=None, **scoring):
        enforce_gate_terms(monkeypatch)
        monkeypatch.setattr(synthetic(), "SyntheticExperiment", GateExperiment)
        if budget is not None:
            monkeypatch.setattr(
                test_score_binding,
                "insert_locked_synthetic_plan",
                functools.partial(insert_locked_synthetic_plan, error_budget_allocation=budget),
            )
        super().__init__(tmp_path, monkeypatch, scoring=_example_scoring() | scoring)

    def bind(self, periods, evidence=None) -> dict[str, list[dict]]:
        """Make the returns and each named series outputs of the gate stage; returns the
        request's ``evidence_series``."""
        rows = {
            name: [
                {"period": row["period"], "value": value}
                for row, value in zip(periods, values, strict=True)
            ]
            for name, values in (evidence or {}).items()
        }
        self.receipt_outputs = [
            periods_digest(periods),
            *(series_digest(name, series) for name, series in rows.items()),
        ]
        return rows


COST = {
    "quoted_bps": 10.0,
    "basis": "per_side",
    "convention": "half_sum",
    "turnover_basis": "previous_target",
    "legs": {"buys": "legs_buys", "sells": "legs_sells"},
}
CONTRACT = CostContract(10.0, "per_side", "half_sum", "previous_target", "legs_buys", "legs_sells")
BUCKETED = CostContract(
    10.0,
    "per_side",
    "half_sum",
    "previous_target",
    "legs_buys",
    "legs_sells",
    buckets=(CostBucket("liq_q1", 5.0), CostBucket("liq_q2", 20.0)),
)
CAPACITY = {
    "min_capital_usd": 1e6,
    "max_participation_rate": 0.05,
    "adv_sessions": 20,
    "breach_fraction_max": 0.1,
}
# Three stocks, starting from cash; the third day trades nothing (a Sharpe needs three periods).
BOOKS = [
    {"A": 0.5, "B": 0.3, "C": 0.2},
    {"A": 0.5, "C": 0.5},
    {"A": 0.5, "C": 0.5},
]
CANONICAL = [
    {"period": "2020-01-02", "gross_return": 0.0020, "turnover": 0.50},
    {"period": "2020-01-03", "gross_return": -0.0005, "turnover": 0.30},
    {"period": "2020-01-06", "gross_return": 0.0, "turnover": 0.0},
]
CANONICAL_LEGS = {"legs_buys": [1.00, 0.30, 0.0], "legs_sells": [0.00, 0.30, 0.0]}
# WINNING turns 0.1 a day: 0.1 bought and 0.1 sold.
N = len(WINNING)
WINNING_LEGS = {"legs_buys": [0.1] * N, "legs_sells": [0.1] * N}


def _score(periods, evidence, *, bps=20.0, **terms):
    return score_period_returns(
        periods,
        cost_model=CostModel(bps),
        n_resamples=100,
        terms=GateTerms(**terms),
        evidence=evidence,
    )


# -- the cost convention ------------------------------------------------------------------------


def test_the_canonical_fixture_nets_to_the_basis_point():
    scored = _score(CANONICAL, CANONICAL_LEGS, cost=CONTRACT)
    assert scored.net_returns[:2] == pytest.approx((0.0010, -0.0011), abs=1e-12)
    assert scored.net_returns[2] == 0.0
    assert scored.kills == ()


def test_the_trading_legs_of_the_canonical_books_are_the_fixtures():
    trading()  # skips when the optional distribution is absent
    legs = importlib.import_module("tessera_trading.scoring").traded_legs
    turnover = importlib.import_module("tessera_trading.turnover").turnover_between
    previous = [None, *BOOKS[:-1]]
    pairs = [legs(before, after) for before, after in zip(previous, BOOKS, strict=True)]
    assert [buys for buys, _ in pairs] == pytest.approx(CANONICAL_LEGS["legs_buys"])
    assert [sells for _, sells in pairs] == pytest.approx(CANONICAL_LEGS["legs_sells"])
    half_sums = [
        turnover(before, after, "half_sum") for before, after in zip(previous, BOOKS, strict=True)
    ]
    assert half_sums == pytest.approx([row["turnover"] for row in CANONICAL])


def test_a_full_one_name_replacement_costs_twenty_bps():
    # (1, 0, 0) -> (0, 1, 0): one unit sold and one bought, at 10 bps a side.
    check_cost_legs(["2020-01-02"], [1.0], CONTRACT, {"legs_buys": [1.0], "legs_sells": [1.0]})
    assert CostModel(20.0).cost(1.0) == pytest.approx(0.0020)
    assert CostModel(20.0).net_return(0.0, 1.0) == pytest.approx(-0.0020)


def test_a_quote_that_does_not_imply_the_locked_cost_is_refused(monkeypatch):
    enforce_gate_terms(monkeypatch)
    with pytest.raises(ScoreTermsRefused) as refused:
        _terms_of(monkeypatch, _example_scoring() | {"bps_per_turn": 10.0, "cost": COST})
    assert refused.value.code == "turnover_cost_mismatch"
    assert "requires scoring.bps_per_turn 20" in str(refused.value)


@pytest.mark.parametrize(
    ("change", "bps"),
    [
        ({}, 20.0),
        ({"convention": "sum_abs"}, 10.0),
        ({"basis": "round_trip"}, 10.0),
        ({"basis": "round_trip", "convention": "sum_abs"}, 5.0),
    ],
)
def test_each_basis_and_convention_implies_one_cost(monkeypatch, change, bps):
    enforce_gate_terms(monkeypatch)
    scoring = _example_scoring() | {"cost": COST | change}
    read = _terms_of(monkeypatch, scoring | {"bps_per_turn": bps})
    assert read.bps_per_turn == bps and read.series_names() == ("legs_buys", "legs_sells")
    with pytest.raises(ScoreTermsRefused) as refused:
        _terms_of(monkeypatch, scoring | {"bps_per_turn": bps * 2})
    assert refused.value.code == "turnover_cost_mismatch"


def test_legs_that_do_not_make_the_turnover_are_refused():
    # Turnover reported as the sum of the legs, while the plan prices the half-sum.
    doubled = [row | {"turnover": 2 * row["turnover"]} for row in CANONICAL]
    with pytest.raises(ScoringRefused) as refused:
        _score(doubled, CANONICAL_LEGS, cost=CONTRACT)
    assert refused.value.code == "score_turnover_convention_mismatch"


@pytest.mark.parametrize("name", ["legs_buys", "legs_sells"])
@pytest.mark.parametrize("bad", [-0.1, math.nan, math.inf])
def test_a_negative_or_non_finite_leg_is_refused(name, bad):
    legs = CANONICAL_LEGS | {name: [bad, *CANONICAL_LEGS[name][1:]]}
    with pytest.raises(ScoringRefused) as refused:
        _score(CANONICAL, legs, cost=CONTRACT)
    assert refused.value.code == "score_input_invalid"


def test_a_turnover_gap_inside_the_tolerance_scores_at_the_reported_turnover():
    gap = 0.9e-9
    rows = [CANONICAL[0] | {"turnover": 0.50 + gap}, *CANONICAL[1:]]
    scored = _score(rows, CANONICAL_LEGS, cost=CONTRACT)
    for row, net in zip(rows, scored.net_returns, strict=True):
        expected = row["gross_return"] - row["turnover"] * 20.0 / 10_000
        assert net == pytest.approx(expected, rel=0, abs=1e-15)
    # The cost is charged on the turnover, not on the legs, which would be 1.8e-12 cheaper.
    assert 0.0010 - scored.net_returns[0] == pytest.approx(gap * 0.0020, rel=0.01)
    with pytest.raises(ScoringRefused) as refused:
        _score(
            [CANONICAL[0] | {"turnover": 0.50 + 2e-9}, *CANONICAL[1:]],
            CANONICAL_LEGS,
            cost=CONTRACT,
        )
    assert refused.value.code == "score_turnover_convention_mismatch"


def test_a_gate_score_binds_and_checks_the_plans_legs(tmp_path, monkeypatch):
    bound = GateBound(tmp_path, monkeypatch, bps_per_turn=20.0, cost=COST)
    evidence = bound.bind(WINNING, WINNING_LEGS)
    missing = bound.score(WINNING, compute=True)
    assert (missing.status_code, missing.json()["code"]) == (409, "score_evidence_missing")
    recorded = bound.score(WINNING, evidence_series=evidence)
    assert recorded.status_code == 201, recorded.text
    result = recorded.json()["result"]
    assert result["cost"] == COST
    assert result["net_returns"] == pytest.approx([r["gross_return"] - 0.0002 for r in WINNING])
    assert set(recorded.json()["binding"]["evidence"]) == set(WINNING_LEGS)
    # The cost contract alone never kills, so it adds no verdict keys.
    assert "kills" not in result and "killed" not in result
    evidence = bound.bind(WINNING, WINNING_LEGS | {"legs_sells": [0.2] * N})
    wrong = bound.score(WINNING, key="w", evidence_series=evidence)
    assert (wrong.status_code, wrong.json()["code"]) == (400, "score_turnover_convention_mismatch")


# -- buckets and stress -------------------------------------------------------------------------


def _bucket_legs(q1: float, q2: float) -> dict[str, list[float]]:
    """Half of each day's trades in each bucket when both are 0.05."""
    split = {"liq_q1": [q1] * N, "liq_q2": [q2] * N}
    return WINNING_LEGS | {
        f"{side}__{bucket}": values
        for side in ("legs_buys", "legs_sells")
        for bucket, values in split.items()
    }


def test_bucket_legs_that_add_up_are_priced_per_bucket():
    term = StressTerm("wide", "report", 2.0, (("liq_q1", 3.0),))
    scored = _score(WINNING, _bucket_legs(0.05, 0.05), cost=BUCKETED, stress=(term,))
    # 0.1 traded in each bucket: 5 bps x 6 and 20 bps x 2.
    cost = 0.1 * 30 / 10_000 + 0.1 * 40 / 10_000
    mean_gross = sum(row["gross_return"] for row in WINNING) / N
    assert scored.stress[0].mean_net == pytest.approx(mean_gross - cost)
    # The headline number never uses the buckets.
    assert scored.mean_net == pytest.approx(mean_gross - 0.0002)


def test_bucket_legs_that_do_not_add_up_are_refused():
    term = StressTerm("wide", "report", 2.0)
    with pytest.raises(ScoringRefused) as refused:
        _score(WINNING, _bucket_legs(0.05, 0.06), cost=BUCKETED, stress=(term,))
    assert refused.value.code == "score_cost_buckets_inconsistent"


def test_a_period_multiplier_prices_its_own_year():
    contract = CostContract(
        *(10.0, "per_side", "half_sum", "previous_target", "legs_buys", "legs_sells"),
        period_multipliers=(("2008", 3.0),),
    )
    rows = [
        {"period": f"{year}-01-{day:02d}", "gross_return": 0.01 + day * 1e-4, "turnover": 0.5}
        for year in (2007, 2008)
        for day in range(1, 6)
    ]
    legs = {"legs_buys": [0.5] * 10, "legs_sells": [0.5] * 10}
    term = StressTerm("base", "report", 1.0)
    scored = _score(rows, legs, cost=contract, stress=(term,))
    # 10 bps in 2007 and 30 bps in 2008 on one unit traded, against a flat 10 bps headline.
    assert scored.mean_net - scored.stress[0].mean_net == pytest.approx(0.0010)


# Deterministic noise around a mean of 22 bps: a clear edge at the plan's cost of 2 bps a day.
def _noisy() -> list[dict]:
    import random

    draw = random.Random(3)
    return [
        {"period": f"d{i:02d}", "gross_return": 0.0022 + draw.gauss(0, 0.002), "turnover": 0.1}
        for i in range(N)
    ]


@pytest.mark.parametrize(
    ("required", "multiplier", "killed", "rule"),
    [
        ("not_killed", 2.0, False, None),
        ("not_killed", 20.0, True, "stress_killed"),
        # At eight times the cost the net is still positive but its interval holds zero.
        ("not_killed", 8.0, False, None),
        ("detects_edge", 1.0, False, None),
        ("detects_edge", 8.0, True, "stress_edge_not_detected"),
        ("report", 20.0, False, None),
    ],
)
def test_a_stress_kills_only_what_the_plan_requires(required, multiplier, killed, rule):
    term = StressTerm("scenario", required, multiplier)
    scored = _score(_noisy(), WINNING_LEGS, cost=CONTRACT, stress=(term,))
    [stress] = scored.stress
    assert scored.kill.fired is False
    assert stress.killed is (multiplier == 20.0)
    assert stress.detects_edge is (multiplier < 8.0)
    assert scored.killed is killed and scored.detects_edge is not killed
    assert [(kill.rule, kill.label) for kill in scored.kills] == (
        [] if rule is None else [(rule, "scenario")]
    )


def _stress(count: int) -> list[dict]:
    return [
        {"label": f"x{i}", "required": "report", "all_multiplier": 1.0 + i} for i in range(count)
    ]


def test_a_plan_declares_at_most_four_stresses_priced_from_its_cost(monkeypatch):
    enforce_gate_terms(monkeypatch)
    scoring = _example_scoring() | {"bps_per_turn": 20.0, "cost": COST}
    assert len(_terms_of(monkeypatch, scoring | {"stress": _stress(4)}).gate_terms.stress) == 4
    unknown = [{"label": "x", "required": "report", "bucket_multiplier": {"no_bucket": 2.0}}]
    without_cost = _example_scoring() | {"stress": _stress(1)}
    for bad in (
        scoring | {"stress": _stress(5)},
        scoring | {"stress": _stress(1) * 2},
        scoring | {"stress": unknown},
        without_cost,
    ):
        with pytest.raises(ScoreTermsRefused) as refused:
            _terms_of(monkeypatch, bad)
        assert refused.value.code == "scoring_terms_missing"


def test_a_required_stress_kills_a_stored_gate_score(tmp_path, monkeypatch):
    stress = [
        {"label": "wide", "required": "not_killed", "all_multiplier": 100.0},
        {"label": "shown", "required": "report", "all_multiplier": 2.0},
    ]
    bound = GateBound(tmp_path, monkeypatch, bps_per_turn=20.0, cost=COST, stress=stress)
    recorded = bound.score(WINNING, evidence_series=bound.bind(WINNING, WINNING_LEGS))
    assert recorded.status_code == 201, recorded.text
    result = recorded.json()["result"]
    assert result["kill"]["fired"] is False and result["killed"] is True
    assert result["detects_edge"] is False
    assert [(item["label"], item["killed"], item["fired"]) for item in result["stress"]] == [
        ("wide", True, True),
        ("shown", False, False),
    ]
    assert [(kill["rule"], kill["label"]) for kill in result["kills"]] == [
        ("stress_killed", "wide")
    ]


# -- capacity -----------------------------------------------------------------------------------


@pytest.mark.parametrize(("breaches", "killed"), [(6, False), (7, True)])
def test_capacity_kills_above_the_breach_fraction(breaches, killed):
    # 0.1 of 60 periods may be above the rate; a period exactly at it is not a breach.
    participation = [0.06] * breaches + [0.05] * (N - breaches)
    scored = _score(
        WINNING, {"max_participation": participation}, capacity=CapacityTerm(**CAPACITY)
    )
    assert scored.capacity.breached_periods == breaches
    assert scored.killed is killed
    assert [kill.rule for kill in scored.kills] == (
        ["capacity_breach_fraction_above_max"] if killed else []
    )


def test_a_gate_score_binds_and_stores_the_capacity_series(tmp_path, monkeypatch):
    bound = GateBound(tmp_path, monkeypatch, capacity=CAPACITY)
    evidence = bound.bind(WINNING, {"max_participation": [0.08] * 30 + [0.01] * (N - 30)})
    missing = bound.score(WINNING, compute=True)
    assert (missing.status_code, missing.json()["code"]) == (409, "score_evidence_missing")
    recorded = bound.score(WINNING, evidence_series=evidence)
    assert recorded.status_code == 201, recorded.text
    result = recorded.json()["result"]
    assert result["capacity"] == CAPACITY | {
        "breached_periods": 30,
        "breach_fraction": 0.5,
        "highest_participation": 0.08,
        "fired": True,
    }
    assert result["killed"] is True and result["kill"]["fired"] is False
