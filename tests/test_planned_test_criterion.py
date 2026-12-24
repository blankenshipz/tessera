"""``planned_test`` and ``diebold_mariano`` criteria: each spends one error-budget slice, and
kills unless its test rejects at that slice's alpha. Synthetic values only."""

from __future__ import annotations

import random

import pytest
from test_cost_convention import GateBound, enforce_gate_terms
from test_score_binding import (  # noqa: F401 - _clean_modules is an autouse fixture
    CRITERION,
    WINNING,
    _clean_modules,
    _example_scoring,
    _post,
    _terms_of,
)
from test_score_golden_digests import HARNESS_GOLDEN, _harness

from tessera_control.attempt_ledger import score_result_as_dict
from tessera_control.score_terms import ScoreTermsRefused, _canonical, _criterion_dict
from tessera_control.scoring_harness import (
    CostModel,
    DieboldMarianoCriterion,
    PlannedTestCriterion,
    ScoringRefused,
    StatisticCriterion,
    evaluate_slice_criterion,
    score_period_returns,
)
from tessera_stats.diebold_mariano import diebold_mariano
from tessera_stats.sequential import evaluate_planned_test

BUDGET = {
    "total_alpha": 0.10,
    "slices": [{"label": "primary", "alpha": 0.04}, {"label": "c_vs_a", "alpha": 0.01}],
}
PLANNED = {
    "name": "c_minus_a",
    "statistic": "planned_test",
    "alpha_slice": "c_vs_a",
    "look_sizes": [30, 60],
    "spending": "pocock",
    "margin": 0.0,
}
LOSSES = {
    "name": "loss_a",
    "statistic": "diebold_mariano",
    "loss_b": "loss_b",
    "horizon": 2,
    "alpha_slice": "primary",
}


def _noise(mean: float, seed: int = 3, n: int = 60) -> list[float]:
    draw = random.Random(seed)
    return [mean + draw.gauss(0.0, 0.05) for _ in range(n)]


STRONG, FLAT = _noise(0.05), _noise(0.0)
LOSS_A = _noise(1.0, 4)
WORSE_B = [a + gap for a, gap in zip(LOSS_A, _noise(0.03, 5), strict=True)]
EQUAL_B = [a + gap for a, gap in zip(LOSS_A, _noise(0.005, 5), strict=True)]


# -- agreement with tessera_stats ---------------------------------------------------------------


@pytest.mark.parametrize("values", [STRONG, FLAT], ids=["strong", "flat"])
@pytest.mark.parametrize("spending", ["pocock", "obrien_fleming"])
@pytest.mark.parametrize(("margin", "hac_lags"), [(0.0, None), (0.03, None), (0.0, 0), (0.01, 3)])
def test_a_planned_test_is_evaluate_planned_test(values, spending, margin, hac_lags):
    criterion = PlannedTestCriterion("x", "c_vs_a", (30, 60), spending, margin, hac_lags)
    found = evaluate_slice_criterion(values, criterion, alpha=0.01)
    direct = evaluate_planned_test(
        [x + margin for x in values],
        look_sizes=(30, 60),
        alpha=0.01,
        spending=spending,
        alternative="greater",
        hac_lags=hac_lags,
    )
    assert found.alpha == 0.01
    assert found.report["decision"] == direct.decision
    assert found.fired is (direct.decision != "reject")
    assert [tuple(look.values()) for look in found.report["looks"]] == [
        (look.look, look.n, look.mean, look.standard_error, look.z, look.bound, look.crossed)
        for look in direct.looks
    ]


def test_the_margin_changes_the_decision():
    def fired(margin):
        criterion = PlannedTestCriterion("x", "c_vs_a", (30, 60), "pocock", margin)
        return evaluate_slice_criterion(_noise(0.01), criterion, alpha=0.01).fired

    assert fired(0.0) is True and fired(0.03) is False


@pytest.mark.parametrize(
    ("values", "looks", "decision", "fired"),
    [
        (STRONG, (30, 60), "reject", False),
        (FLAT, (30, 60), "accept_null", True),
        # The second look is not in yet: nothing has been shown, so the gate is killed.
        (FLAT, (30, 120), "continue", True),
        (STRONG, (30, 120), "reject", False),
        (STRONG, (90, 120), "continue", True),
    ],
)
def test_only_a_rejection_passes(values, looks, decision, fired):
    criterion = PlannedTestCriterion("x", "c_vs_a", looks, "pocock")
    found = evaluate_slice_criterion(values, criterion, alpha=0.01)
    assert (found.report["decision"], found.fired) == (decision, fired)


@pytest.mark.parametrize(("loss_b", "fired"), [(WORSE_B, False), (EQUAL_B, True)])
def test_a_loss_test_is_diebold_mariano(loss_b, fired):
    criterion = DieboldMarianoCriterion("loss_a", "loss_b", 2, "primary")
    found = evaluate_slice_criterion(LOSS_A, criterion, alpha=0.04, loss_b=loss_b)
    direct = diebold_mariano(LOSS_A, loss_b, horizon=2, alternative="less")
    assert found.report["p_value"] == direct.p_value
    assert found.report["statistic_value"] == direct.statistic
    assert found.fired is (direct.p_value > 0.04) is fired
    # The bar is inclusive: exactly the slice's alpha passes, a hair less does not.
    for alpha, killed in ((direct.p_value, False), (direct.p_value * 0.999, True)):
        at = evaluate_slice_criterion(LOSS_A, criterion, alpha=alpha, loss_b=loss_b)
        assert at.fired is killed


@pytest.mark.parametrize("margin", [0.0, 0.1])
def test_a_constant_planned_series_is_invalid_input(margin):
    criterion = PlannedTestCriterion("x", "c_vs_a", (30, 60), "pocock", margin)
    with pytest.raises(ScoringRefused) as refused:
        evaluate_slice_criterion([0.05] * 60, criterion, alpha=0.01)
    assert refused.value.code == "score_input_invalid"


@pytest.mark.parametrize("gap", [0.0, 0.1])
def test_a_constant_loss_difference_is_invalid_input(gap):
    criterion = DieboldMarianoCriterion("loss_a", "loss_b", 1, "primary")
    with pytest.raises(ScoringRefused) as refused:
        evaluate_slice_criterion(LOSS_A, criterion, alpha=0.04, loss_b=[x + gap for x in LOSS_A])
    assert refused.value.code == "score_input_invalid"


# -- the plan -----------------------------------------------------------------------------------


def test_the_plans_criteria_are_read(monkeypatch):
    enforce_gate_terms(monkeypatch)
    planned = PLANNED | {"margin": 0.02, "hac_lags": 4}
    read = _terms_of(monkeypatch, _example_scoring() | {"criteria": [CRITERION, planned, LOSSES]})
    assert read.alpha_slices() == ("c_vs_a", "primary")
    assert read.series_names() == ("example_statistic", "c_minus_a", "loss_a", "loss_b")
    assert read.as_dict()["criteria"] == [CRITERION, planned, LOSSES]


@pytest.mark.parametrize(
    "criteria",
    [
        *([PLANNED | {"look_sizes": sizes}] for sizes in ([60, 30], [30, 30], [], [0, 30], [30.0])),
        [PLANNED | {"spending": "none"}],
        [PLANNED | {"hac_lags": -1}],
        [{key: value for key, value in PLANNED.items() if key != "alpha_slice"}],
        # A slice is spent once, so two tests may not share its alpha.
        [PLANNED, LOSSES | {"alpha_slice": "c_vs_a"}],
        [PLANNED, PLANNED | {"name": "d_minus_a"}],
        [LOSSES | {"loss_b": "loss_a"}],
        [LOSSES | {"horizon": 0}],
        [LOSSES | {"margin": 0.0}],
        [PLANNED | {"statistic": "other"}],
    ],
)
def test_a_malformed_criterion_fails_closed(monkeypatch, criteria):
    enforce_gate_terms(monkeypatch)
    with pytest.raises(ScoreTermsRefused) as refused:
        _terms_of(monkeypatch, _example_scoring() | {"criteria": criteria})
    assert refused.value.code == "scoring_terms_missing"


# -- a gate score -------------------------------------------------------------------------------


def _sliced(tmp_path, monkeypatch, *, criteria=(PLANNED, LOSSES), budget=BUDGET, plan=BUDGET):
    """A run counted on a program with ``budget``, under a plan that allocates ``plan``."""
    bound = GateBound(tmp_path, monkeypatch, budget=plan, criteria=list(criteria))
    created = _post(
        bound.client,
        "/attempt-programs",
        {"name": "labelled", "module_id": "tessera.synthetic", **budget},
        bound.owner,
        "labelled",
    )
    assert created.status_code == 201, created.text
    bound.program = created.json()["id"]
    bound.count_run()
    return bound


def _spend(bound, label, campaign, key):
    body = {"slice_label": label, "campaign_id": campaign}
    path = f"/attempt-programs/{bound.program}/spend"
    return _post(bound.client, path, body, bound.owner, key)


def test_a_gate_score_tests_each_criterion_at_its_spent_slice(tmp_path, monkeypatch):
    bound = _sliced(tmp_path, monkeypatch)
    entries = {}
    for label in ("primary", "c_vs_a"):
        spent = _spend(bound, label, bound.campaign, label)
        assert spent.status_code == 201, spent.text
        entries[label] = spent.json()["id"]
    series = {"c_minus_a": STRONG, "loss_a": LOSS_A, "loss_b": WORSE_B}
    passed = bound.score(WINNING, key="ok", evidence_series=bound.bind(WINNING, series))
    assert passed.status_code == 201, passed.text
    body = passed.json()
    planned, losses = body["result"]["criteria"]
    assert (planned["alpha"], planned["decision"], planned["fired"]) == (0.01, "reject", False)
    direct = diebold_mariano(LOSS_A, WORSE_B, horizon=2, alternative="less")
    assert (losses["alpha"], losses["p_value"]) == (0.04, direct.p_value)
    assert body["result"]["killed"] is False
    assert body["binding"]["slices"] == {
        "primary": {"alpha": 0.04, "entry_id": entries["primary"]},
        "c_vs_a": {"alpha": 0.01, "entry_id": entries["c_vs_a"]},
    }
    series["c_minus_a"] = FLAT
    killed = bound.score(WINNING, key="no", evidence_series=bound.bind(WINNING, series))
    assert killed.status_code == 201, killed.text
    result = killed.json()["result"]
    assert result["kill"]["fired"] is False and result["killed"] is True
    assert [item["fired"] for item in result["criteria"]] == [True, False]


def test_an_unspent_slice_refuses_the_score(tmp_path, monkeypatch):
    bound = _sliced(tmp_path, monkeypatch, criteria=[PLANNED])
    evidence = bound.bind(WINNING, {"c_minus_a": STRONG})

    def code(key):
        refused = bound.score(WINNING, key=key, evidence_series=evidence)
        assert refused.status_code == 409, refused.text
        return refused.json()["code"]

    assert code("unspent") == "score_slice_not_spent"
    # Another slice of this run, or this slice for another campaign, is not this test's alpha.
    assert _spend(bound, "primary", bound.campaign, "s1").status_code == 201
    assert code("other-slice") == "score_slice_not_spent"
    spent = _spend(bound, "c_vs_a", bound._campaign(), "s2")
    assert spent.status_code == 201, spent.text
    assert code("other-campaign") == "score_slice_not_spent"


def test_a_program_unlike_the_plan_cannot_supply_the_alpha(tmp_path, monkeypatch):
    looser = {"slices": [BUDGET["slices"][0], {"label": "c_vs_a", "alpha": 0.05}]}
    bound = _sliced(tmp_path, monkeypatch, criteria=[PLANNED], budget=looser)
    # The plan's experiment is not enrolled, so the spend itself has no plan to compare with.
    assert _spend(bound, "c_vs_a", bound.campaign, "s").status_code == 201
    evidence = bound.bind(WINNING, {"c_minus_a": STRONG})
    refused = bound.score(WINNING, evidence_series=evidence)
    assert (refused.status_code, refused.json()["code"]) == (409, "budget_differs_from_plan")


# -- the mean criterion is untouched ------------------------------------------------------------


def test_a_mean_criterions_bytes_are_unchanged():
    plain = StatisticCriterion("example_statistic", "mean", 0.9, None, "interval_low_le", 0.0)
    assert _canonical(_criterion_dict(plain)) == (
        b'{"kill_when":"interval_low_le","level":0.9,"name":"example_statistic",'
        b'"statistic":"mean","threshold":0.0}'
    )
    blocked = StatisticCriterion("other", "mean", 0.8, 4, "estimate_le", -1.0)
    assert _canonical(_criterion_dict(blocked)) == (
        b'{"block_size":4,"kill_when":"estimate_le","level":0.8,"name":"other",'
        b'"statistic":"mean","threshold":-1.0}'
    )
    # The stored result has the digest it had before the other statistics existed.
    assert _harness("criteria") == HARNESS_GOLDEN["criteria"]


def test_a_mean_criterions_result_does_not_depend_on_a_slice_criterion_beside_it():
    mean = StatisticCriterion("example_statistic", "mean", 0.9, None, "interval_low_le", 0.0)
    planned = PlannedTestCriterion("c_minus_a", "c_vs_a", (30, 60), "pocock")

    def criteria(*pairs):
        scored = score_period_returns(
            WINNING,
            cost_model=CostModel(5.0),
            n_resamples=60,
            criteria=pairs,
            slice_alphas={"c_vs_a": 0.01},
        )
        return score_result_as_dict(scored)["criteria"]

    [alone] = criteria((mean, FLAT))
    beside, other = criteria((mean, FLAT), (planned, STRONG))
    assert _canonical(alone) == _canonical(beside)
    assert other["statistic"] == "planned_test"
