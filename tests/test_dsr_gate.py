"""``scoring.min_dsr_probability`` and ``scoring.effective_trials``. The deflated Sharpe is a
probability, so "above zero" is no bar at all. Synthetic values only."""

from __future__ import annotations

import pytest
from test_cost_convention import GateBound, enforce_gate_terms
from test_score_binding import (  # noqa: F401 - _clean_modules is an autouse fixture
    _clean_modules,
    _example_scoring,
    _terms_of,
)

from tessera_control.score_terms import ScoreTermsRefused
from tessera_control.scoring_harness import CostModel, GateTerms, score_period_returns
from tessera_control.store import StoreError

PATTERN = (0.004, -0.004, 0.002, -0.002, 0.0)
BAR = {"min_dsr_probability": 0.95}


def _returns(mean: float) -> list[dict]:
    return [
        {"period": f"d{i:02d}", "gross_return": mean + PATTERN[i % 5], "turnover": 0.1}
        for i in range(60)
    ]


# At the example plan's 5 bps per turn and one trial.
BELOW = _returns(0.00063)  # probability 0.940
ABOVE = _returns(0.00070)  # probability 0.959
STRONG = _returns(0.00120)  # 0.999 at one trial, 0.78 at fifty


def _score(periods, *, n_trials=1, bar=0.95):
    return score_period_returns(
        periods,
        cost_model=CostModel(5.0),
        n_trials=n_trials,
        n_resamples=60,
        terms=GateTerms(min_dsr_probability=bar),
    )


def test_a_probability_below_the_bar_kills_and_one_above_it_passes():
    below, above = _score(BELOW), _score(ABOVE)
    assert below.deflated.dsr == pytest.approx(0.94, abs=0.005)
    assert above.deflated.dsr == pytest.approx(0.96, abs=0.005)
    assert below.kill.fired is False and below.killed is True
    [kill] = below.kills
    assert kill.as_dict() == {
        "rule": "dsr_below_min_probability",
        "observed": below.deflated.dsr,
        "threshold": 0.95,
    }
    assert above.killed is False and above.kills == ()


def test_the_bar_needs_a_trial_count():
    with pytest.raises(ValueError, match="n_trials"):
        _score(ABOVE, n_trials=None)


def test_a_stored_gate_score_is_killed_by_the_plans_bar(tmp_path, monkeypatch):
    bound = GateBound(tmp_path, monkeypatch, **BAR)
    results = {}
    for name, periods in (("below", BELOW), ("above", ABOVE)):
        bound.bind(periods)
        recorded = bound.score(periods, key=name)
        assert recorded.status_code == 201, recorded.text
        assert recorded.json()["n_trials"] == 1
        results[name] = recorded.json()["result"]
    below, above = results["below"], results["above"]
    assert below["min_dsr_probability"] == above["min_dsr_probability"] == 0.95
    assert below["killed"] is True and below["detects_edge"] is False
    assert [kill["rule"] for kill in below["kills"]] == ["dsr_below_min_probability"]
    assert above["killed"] is False and above["kills"] == []


def test_a_declared_minimum_raises_the_trial_count(tmp_path, monkeypatch):
    trials = {"basis": "ledger_or_declared_min", "declared_min": 50}
    bound = GateBound(tmp_path, monkeypatch, effective_trials=trials, **BAR)
    bound.bind(STRONG)
    computed = bound.score(STRONG, compute=True)
    assert computed.status_code == 200, computed.text
    body = computed.json()
    assert body["n_trials"] == body["result"]["deflated"]["n_trials"] == 50
    # Passes at the ledger's one trial, not at the fifty the plan declares.
    assert _score(STRONG).killed is False and body["result"]["killed"] is True


def test_the_ledger_basis_uses_the_ledgers_count(tmp_path, monkeypatch):
    bound = GateBound(tmp_path, monkeypatch, effective_trials={"basis": "ledger"}, **BAR)
    bound.bind(STRONG)
    computed = bound.score(STRONG, compute=True)
    assert computed.status_code == 200, computed.text
    budget = bound.client.get(f"/attempt-programs/{bound.program}/budget", headers=bound.owner)
    assert computed.json()["n_trials"] == budget.json()["n_trials"] == 1
    assert computed.json()["result"]["killed"] is False


def test_the_declared_minimum_is_a_floor_only(monkeypatch):
    enforce_gate_terms(monkeypatch)
    trials = {"basis": "ledger_or_declared_min", "declared_min": 50}
    read = _terms_of(monkeypatch, _example_scoring() | {"effective_trials": trials})
    assert [read.trial_floor(n) for n in (1, 50, 60)] == [50, 50, 60]


@pytest.mark.parametrize(
    "terms",
    [
        {"min_dsr_probability": 0.0},
        {"min_dsr_probability": 0.49},
        {"min_dsr_probability": 1.01},
        {"effective_trials": {"basis": "ledger", "declared_min": 50}},
        {"effective_trials": {"basis": "ledger_or_declared_min"}},
        {"effective_trials": {"basis": "ledger_or_declared_min", "declared_min": 0}},
        {"effective_trials": {"basis": "request"}},
    ],
)
def test_a_malformed_term_fails_closed(monkeypatch, terms):
    enforce_gate_terms(monkeypatch)
    with pytest.raises(ScoreTermsRefused) as refused:
        _terms_of(monkeypatch, _example_scoring() | terms)
    assert refused.value.code == "scoring_terms_missing"


@pytest.mark.parametrize("role", ["gate", "diagnostic"])
@pytest.mark.parametrize(
    "change",
    [
        {"min_dsr_probability": 0.5},
        {"effective_trials": {"basis": "ledger"}},
        {"effective_trials": {"basis": "ledger_or_declared_min", "declared_min": 1}},
    ],
)
def test_a_request_can_never_set_the_bar_or_the_trials(tmp_path, monkeypatch, role, change):
    trials = {"basis": "ledger_or_declared_min", "declared_min": 50}
    bound = GateBound(tmp_path, monkeypatch, effective_trials=trials, **BAR)
    bound.bind(STRONG)
    request = change | {"role": role} | ({} if role == "gate" else {"bps_per_turn": 0.0})
    for compute in (True, False):
        refused = bound.score(STRONG, key=f"k{compute}", compute=compute, **request)
        assert (refused.status_code, refused.json()["code"]) == (422, "invalid_request")
    # Below the request model the command refuses it too, rather than ignoring it.
    store = bound.client.app.state.attempt_ledger
    actor = bound.env.agent(name="scorer")
    body = {"periods": STRONG, "campaign_id": bound.campaign, **request}
    with pytest.raises(StoreError) as computed:
        store.compute_score(actor, bound.program, body)
    with pytest.raises(StoreError) as recorded:
        store.propose_score(actor, "direct", bound.program, body)
    assert computed.value.code == recorded.value.code == "score_input_invalid"
    listed = bound.client.get(f"/attempt-programs/{bound.program}/scores", headers=bound.proposer)
    assert listed.json()["scores"] == []


@pytest.mark.parametrize("n_trials", [1, 50])
@pytest.mark.parametrize("mean", [0.00005, -0.0005])
def test_deflated_sharpe_above_zero_is_a_vacuous_gate(mean, n_trials):
    """The old reading, "the deflated Sharpe is positive", holds for a series with no edge
    (net zero after 0.5 bps of cost) and for a losing one: it is a probability."""
    scored = _score(_returns(mean), n_trials=n_trials)
    assert scored.mean_net < 1e-12
    assert 0.0 < scored.deflated.dsr < 1.0
    # The probability bar does reject both.
    assert scored.deflated.dsr <= 0.5 + 1e-9
    assert "dsr_below_min_probability" in [kill.rule for kill in scored.kills]
