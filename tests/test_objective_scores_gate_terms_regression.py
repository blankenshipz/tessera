"""The gate terms and plan terms keep their exact canonical bytes beside objective scores.

The expected bytes and digests were captured from the code as it was before
``tessera_control.objective_scores`` existed. A stored digest depends on them, so a failure here
means existing scores would no longer match, not that the expectation needs updating.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys

import pytest
from synthetic_module_fixture import synthetic, synthetic_plan_content
from test_research_experiments import (  # noqa: F401 - _clean_modules is an autouse fixture
    _clean_modules,
    content,
)
from test_trading_admission_e2e import _plan_extension
from trading_package import trading

import tessera_control.objective_scores as objective_scores
from tessera_control.research_experiments import validate_experiment_content
from tessera_control.research_modules import register_module
from tessera_control.score_terms import (
    TRIAL_COUNT,
    EffectiveTrials,
    PlanDeclaration,
    PlanDiagnostic,
    PlanPrerequisite,
    PlanScoringTerms,
    _canonical,
    periods_digest,
    series_digest,
)
from tessera_control.scoring_harness import (
    NO_GATE_TERMS,
    CapacityTerm,
    ConcentrationTerm,
    CostBucket,
    CostContract,
    DieboldMarianoCriterion,
    GateTerms,
    PlannedTestCriterion,
    StatisticCriterion,
    StressTerm,
)

COST = CostContract(
    quoted_bps=5.0,
    basis="per_side",
    convention="sum_abs",
    turnover_basis="previous_target",
    buys="buys",
    sells="sells",
)
FULL_COST = CostContract(
    quoted_bps=5.0,
    basis="per_side",
    convention="sum_abs",
    turnover_basis="drifted_pre_trade",
    buys="buys",
    sells="sells",
    buckets=(CostBucket("wide", 12.5), CostBucket("tight", 2.0)),
    period_multipliers=(("2021", 1.5), ("2020", 2.0)),
)
ALL = GateTerms(
    cost=FULL_COST,
    stress=(
        StressTerm("double", "not_killed", all_multiplier=2.0),
        StressTerm("wide_only", "report", bucket_multiplier=(("wide", 3.0),)),
    ),
    capacity=CapacityTerm(1e6, 0.05, 20, 0.01),
    min_dsr_probability=0.95,
    concentration=ConcentrationTerm(0.5, 3),
)


def _plan(**k):
    return PlanScoringTerms(
        bps_per_turn=10.0,
        kill_threshold=0.0,
        evidence_class="replay",
        periods_per_year=252,
        n_resamples=200,
        seed=7,
        experiment_id="exp",
        plan_digest="a" * 64,
        **k,
    )


FULL = _plan(
    series="reference_adjusted",
    criteria=(
        StatisticCriterion("skill", "mean", 0.9, 5, "interval_low_le", 0.0),
        PlannedTestCriterion("lift", "slice_a", (250, 500), "pocock"),
        DieboldMarianoCriterion("loss_a", "loss_b", 1, "slice_b"),
    ),
    declarations=(PlanDeclaration("tried", TRIAL_COUNT, "rule", max_configurations=8),),
    diagnostics=(PlanDiagnostic("free", 0.0),),
    prerequisites=(PlanPrerequisite("free", "score", "out.json", True),),
    gate_stage="score",
    gate_output="out.json",
    gate_terms=ALL,
    effective_trials=EffectiveTrials("ledger", 12),
)

# name: (terms, canonical bytes, SHA-256)
CASES = {
    "empty": (
        GateTerms(),
        b"{}",
        "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
    ),
    "cost_only": (
        GateTerms(cost=COST),
        (
            b'{"cost":{"basis":"per_side","convention":"sum_abs","legs":{"buys":"buys","sells"'
            b':"sells"},"quoted_bps":5.0,"turnover_basis":"previous_target"}}'
        ),
        "3ebfb83b6bf5a2ac028e6350fff82592d9362b0d5a8fa49de57d151d25361b88",
    ),
    "all_terms": (
        ALL,
        (
            b'{"capacity":{"adv_sessions":20,"breach_fraction_max":0.01,"max_participation_rat'
            b'e":0.05,"min_capital_usd":1000000.0},"concentration":{"group":"calendar_year","m'
            b'ax_share":0.5,"min_positive_groups":3},"cost":{"basis":"per_side","buckets":[{"b'
            b'ps_per_side":12.5,"id":"wide"},{"bps_per_side":2.0,"id":"tight"}],"convention":"'
            b'sum_abs","legs":{"buys":"buys","sells":"sells"},"period_multipliers":{"2020":2.0'
            b',"2021":1.5},"quoted_bps":5.0,"turnover_basis":"drifted_pre_trade"},"min_dsr_pro'
            b'bability":0.95,"stress":[{"all_multiplier":2.0,"label":"double","required":"not_'
            b'killed"},{"bucket_multiplier":{"wide":3.0},"label":"wide_only","required":"repor'
            b't"}]}'
        ),
        "bbf4f23b58f642e402463d89ccfec8d2295ed906ffcc4cf11f4071d5aa3f7ce5",
    ),
    "plan_defaults": (
        _plan(),
        (
            b'{"bps_per_turn":10.0,"evidence_class":"replay","experiment_id":"exp","kill_thres'
            b'hold":0.0,"n_resamples":200,"periods_per_year":252,"plan_digest":"aaaaaaaaaaaaaa'
            b'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","seed":7}'
        ),
        "e90a6958bad372c118b40ddad362352f22b7135d89e290d294121110ed506ac7",
    ),
    "plan_unscored": (
        _plan(unscored=True),
        (
            b'{"bps_per_turn":10.0,"evidence_class":"replay","experiment_id":"exp","kill_thres'
            b'hold":0.0,"n_resamples":200,"periods_per_year":252,"plan_digest":"aaaaaaaaaaaaaa'
            b'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","seed":7,"unscored":true}'
        ),
        "fbc87b0363ef5bf04073cb6b0b71fab45cacab0be1e4c24da93396bae27a48b2",
    ),
    "plan_all_terms": (
        FULL,
        (
            b'{"bps_per_turn":10.0,"capacity":{"adv_sessions":20,"breach_fraction_max":0.01,"m'
            b'ax_participation_rate":0.05,"min_capital_usd":1000000.0},"concentration":{"group'
            b'":"calendar_year","max_share":0.5,"min_positive_groups":3},"cost":{"basis":"per_'
            b'side","buckets":[{"bps_per_side":12.5,"id":"wide"},{"bps_per_side":2.0,"id":"tig'
            b'ht"}],"convention":"sum_abs","legs":{"buys":"buys","sells":"sells"},"period_mult'
            b'ipliers":{"2020":2.0,"2021":1.5},"quoted_bps":5.0,"turnover_basis":"drifted_pre_'
            b'trade"},"criteria":[{"block_size":5,"kill_when":"interval_low_le","level":0.9,"n'
            b'ame":"skill","statistic":"mean","threshold":0.0},{"alpha_slice":"slice_a","look_'
            b'sizes":[250,500],"margin":0.0,"name":"lift","spending":"pocock","statistic":"pla'
            b'nned_test"},{"alpha_slice":"slice_b","horizon":1,"loss_b":"loss_b","name":"loss_'
            b'a","statistic":"diebold_mariano"}],"declarations":[{"kind":"trial_count","max_co'
            b'nfigurations":8,"name":"tried","rule_id":"rule"}],"diagnostics":[{"bps_per_turn"'
            b':0.0,"label":"free"}],"effective_trials":{"basis":"ledger","declared_min":12},"e'
            b'vidence_class":"replay","experiment_id":"exp","gate_output":"out.json","gate_sta'
            b'ge":"score","kill_threshold":0.0,"min_dsr_probability":0.95,"n_resamples":200,"p'
            b'eriods_per_year":252,"plan_digest":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
            b'aaaaaaaaaaaaaaaaaaaa","prerequisites":[{"detects_edge":true,"label":"free","outp'
            b'ut":"out.json","stage":"score"}],"seed":7,"series":"reference_adjusted","stress"'
            b':[{"all_multiplier":2.0,"label":"double","required":"not_killed"},{"bucket_multi'
            b'plier":{"wide":3.0},"label":"wide_only","required":"report"}]}'
        ),
        "593da0ba0ba404177eb022364924694ae9a9f11409ffc1c42087385ba86a734f",
    ),
}


@pytest.mark.parametrize("name", CASES)
def test_canonical_bytes_are_unchanged(name):
    terms, expected, digest = CASES[name]
    encoded = _canonical(terms.as_dict())
    assert encoded == expected
    assert hashlib.sha256(encoded).hexdigest() == digest


def test_evidence_digests_are_unchanged():
    rows = [{"period": "2024-01-02", "gross_return": 0, "turnover": 1}]
    assert periods_digest(rows) == (
        "15d1f3e91aa9fa6341c628d1cb5777c03211dd1ca3f4f5149e84d9fae622bf3d"
    )
    assert series_digest("skill", [{"period": "2024-01-02", "value": 1}]) == (
        "8c5aa6ae856e85bc03fe7439a993113469b9d55609e9114be94bcd2abab2daa2"
    )


# name: (namespace, extension, content digest)
PLANS = {
    "no_extension": (
        None,
        dict,
        "dc39750bce749f32d7a8613da02ab2c6286290671446efa7a2c2c2549c7ff3c5",
    ),
    "synthetic": (
        "synthetic",
        synthetic_plan_content,
        "e316a26b9e3c3bcef698e333bb00dcb5cdfe8c8c9ac66dff47fbbd1c97a3df73",
    ),
    "trading": (
        "trading",
        _plan_extension,
        "1a6de5c262b4f43d4c7a4b97f465173550d1752fb9b1a11936afeca3c0b1939c",
    ),
    "trading_unscored": (
        "trading",
        lambda: _plan_extension(unscored=True),
        "135d1a432d985b31707113b6d376e95ec875bd4ac34ea2cdccfdae5e13c82fcb",
    ),
}


@pytest.mark.parametrize("name", PLANS)
def test_plan_content_digests_are_unchanged(name):
    """The digest a plan is proposed and locked under, for plans without an objective set."""
    namespace, extension, digest = PLANS[name]
    if namespace is not None:
        register_module({"synthetic": synthetic, "trading": trading}[namespace]())
    extensions = {} if namespace is None else {namespace: extension()}
    stored, found = validate_experiment_content(content(extensions=extensions))
    assert found == digest
    assert all("objective_set" not in value for value in stored["extensions"].values())


def test_both_modules_share_one_canonical_form():
    value = {"b": [1, 2.5, None, True], "a": {"\u00e9": "\u2264", "x": 1e-9}}
    assert objective_scores._canonical(value) == _canonical(value)


def test_importing_objective_scores_changes_nothing_in_the_gate_modules():
    """In a fresh interpreter: same module contents and same bytes before and after."""
    script = """
import json, sys
from tessera_control import score_terms, scoring_harness
def state():
    terms = scoring_harness.GateTerms(min_dsr_probability=0.95)
    return (
        {k: id(v) for m in (score_terms, scoring_harness) for k, v in vars(m).items()},
        {k: id(v) for k, v in vars(scoring_harness.GateTerms).items()},
        {k: id(v) for k, v in vars(score_terms.PlanScoringTerms).items()},
        score_terms._canonical(terms.as_dict()),
    )
before = state()
assert "tessera_control.objective_scores" not in sys.modules
import tessera_control.objective_scores
assert state() == before
print(json.dumps(before[3].decode()))
"""
    done = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)},
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == '{"min_dsr_probability":0.95}'


def test_gate_terms_still_apply_nothing_by_default():
    assert GateTerms() == NO_GATE_TERMS
    assert not NO_GATE_TERMS.can_kill
    assert NO_GATE_TERMS.series_names() == ()
