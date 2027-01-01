"""Plan ``scoring.gate_output`` (an output path): a gate score's returns must be the receipt
output at that path on the scored stage, else ``score_output_unbound`` (review H6). Synthetic
plans and placeholder values only."""

from __future__ import annotations

import dataclasses

import pytest
from test_plan_pinned_inputs import PLACEHOLDER_PLAN_DIGEST
from test_score_binding import (  # noqa: F401 - fixture
    LOSING,
    WINNING,
    Bound,
    _clean_modules,
    _example_scoring,
    _terms_of,
)
from trading_package import trading, trading_plan_content

from tessera_control import attempt_ledger_commands, score_terms
from tessera_control.score_terms import ScoreTermsRefused, periods_digest, plan_scoring_terms
from tessera_control.store import canonical_digest

RETURNS_PATH = "out/returns.json"
OTHER_PATH = "out/alternative.json"


class Pathed(Bound):
    """``Bound`` whose receipt outputs carry the declared output path, as a real receipt's
    stage io does. ``output_paths`` maps an output digest to its path."""

    def __init__(self, tmp_path, monkeypatch, *, gate_output=None, **kwargs):
        super().__init__(tmp_path, monkeypatch, **kwargs)
        self.output_paths: dict[str, str] = {}
        if gate_output is not None:
            # The synthetic module's own plan model predates the field; the route reads the
            # parsed terms, so the plan's gate_output (with the gate_stage it needs) is added.
            def terms(connection, module_id):
                read = plan_scoring_terms(connection, module_id)
                return dataclasses.replace(read, gate_stage="gate", gate_output=gate_output)

            monkeypatch.setattr(attempt_ledger_commands, "plan_scoring_terms", terms)

    def _receipt(self, connection, campaign_id):
        verified = super()._receipt(connection, campaign_id)
        if verified is None:
            return None
        for stage in verified.receipt["stages"]:
            for attempt in stage["attempts"]:
                for item in attempt["io"]:
                    if item["direction"] == "output" and item["sha256"] in self.output_paths:
                        item["path"] = self.output_paths[item["sha256"]]
        return verified


def _two_outputs(bound: Pathed) -> None:
    """The scored stage writes LOSING at the plan's path and WINNING at another path."""
    bound.receipt_outputs = [periods_digest(LOSING), periods_digest(WINNING)]
    bound.output_paths = {
        periods_digest(LOSING): RETURNS_PATH,
        periods_digest(WINNING): OTHER_PATH,
    }


def test_second_output_of_the_gate_stage_is_refused_when_the_plan_names_the_output(
    tmp_path, monkeypatch
):
    bound = Pathed(tmp_path, monkeypatch, gate_output=RETURNS_PATH)
    _two_outputs(bound)
    for key, compute in (("c", True), ("r", False)):
        refused = bound.score(WINNING, key=key, compute=compute)
        assert (refused.status_code, refused.json()["code"]) == (409, "score_output_unbound")
        detail = refused.json()["detail"]
        assert RETURNS_PATH in detail and "'gate'" in detail
    listed = bound.client.get(f"/attempt-programs/{bound.program}/scores", headers=bound.proposer)
    assert listed.json()["scores"] == []


def test_the_named_output_is_scored(tmp_path, monkeypatch):
    bound = Pathed(tmp_path, monkeypatch, gate_output=RETURNS_PATH)
    bound.proposer = bound.owner  # only the instance owner is shown a private plan's reference
    _two_outputs(bound)
    experiment_id, digest = bound.env.synthetic_config["experiment_ref"].split("@", 1)
    recorded = bound.score(LOSING)
    assert recorded.status_code == 201, recorded.text
    # The output path is a check, not a new bound term: the binding names only the stage.
    assert recorded.json()["binding"] == {
        "plan_digest": digest,
        "experiment_id": experiment_id,
        "stage_key": "gate",
    }


def test_a_named_output_absent_from_the_scored_stage_is_refused(tmp_path, monkeypatch):
    bound = Pathed(tmp_path, monkeypatch, gate_output=RETURNS_PATH)
    bound.receipt_outputs = [periods_digest(WINNING)]
    bound.output_paths = {periods_digest(WINNING): OTHER_PATH}
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_output_unbound")
    detail = refused.json()["detail"]
    assert "no output at" in detail and RETURNS_PATH in detail
    # A receipt output with no recorded path is not the named output either.
    bound.output_paths = {}
    refused = bound.score(WINNING, key="n")
    assert (refused.status_code, refused.json()["code"]) == (409, "score_output_unbound")


def test_unset_gate_output_behaves_as_before(tmp_path, monkeypatch):
    bound = Pathed(tmp_path, monkeypatch)
    _two_outputs(bound)
    recorded = bound.score(WINNING)
    assert recorded.status_code == 201, recorded.text
    also = bound.score(LOSING, key="l")
    assert also.status_code == 201, also.text
    terms = _terms_of(monkeypatch, _example_scoring())
    assert terms.gate_output is None
    assert "gate_output" not in terms.as_dict()


def test_the_plans_gate_output_is_read(monkeypatch):
    named = {"gate_stage": "gate", "gate_output": RETURNS_PATH}
    terms = _terms_of(monkeypatch, _example_scoring() | named)
    assert (terms.gate_stage, terms.gate_output) == ("gate", RETURNS_PATH)
    assert terms.as_dict()["gate_output"] == RETURNS_PATH


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/abs/returns.json",
        "a/../b.json",
        "a//b.json",
        "./a.json",
        "a\\b",
        7,
        None,
        "a/b.json ",
        " a/b.json",
        "a/b\n",
        "a/b.json\t",
    ],
)
def test_a_malformed_gate_output_fails_closed(monkeypatch, path):
    with pytest.raises(ScoreTermsRefused) as refused:
        _terms_of(monkeypatch, _example_scoring() | {"gate_output": path})
    assert refused.value.code == "scoring_terms_missing"
    assert "the plan's scoring.gate_output is invalid" in str(refused.value)


def test_gate_output_is_omitted_from_the_trading_plan_when_unset():
    extension = trading().validate_experiment(trading_plan_content())
    assert "gate_output" not in extension["scoring"]
    content = {"title": "Synthetic plan", "extensions": {"trading": extension}}
    assert canonical_digest(content) == PLACEHOLDER_PLAN_DIGEST
    plan = trading_plan_content()
    plan["scoring"] = dict(plan["scoring"], gate_stage="gate", gate_output=RETURNS_PATH)
    assert trading().validate_experiment(plan)["scoring"]["gate_output"] == RETURNS_PATH


@pytest.mark.parametrize(
    "path", ["", "/abs.json", "a/../b.json", "a\\b", "a/b.json ", " a/b.json", "a/b\n"]
)
def test_the_trading_plan_refuses_a_malformed_gate_output(path):
    plan = trading_plan_content()
    plan["scoring"] = dict(plan["scoring"], gate_stage="gate", gate_output=path)
    with pytest.raises(ValueError):
        trading().validate_experiment(plan)


# ``gate_output`` without ``gate_stage`` would bind the path on whichever gate stage matched
# first, so the plan refuses it; core refuses the same pairing in a stored plan.


def test_the_trading_plan_refuses_gate_output_without_gate_stage():
    plan = trading_plan_content()
    plan["scoring"] = dict(plan["scoring"], gate_output=RETURNS_PATH)
    with pytest.raises(ValueError, match="plan_gate_output_without_stage") as refused:
        trading().validate_experiment(plan)
    assert "scoring.gate_output requires scoring.gate_stage" in str(refused.value)


def test_the_trading_plan_accepts_gate_output_with_gate_stage_and_neither():
    plan = trading_plan_content()
    plan["scoring"] = dict(plan["scoring"], gate_stage="gate", gate_output=RETURNS_PATH)
    scoring = trading().validate_experiment(plan)["scoring"]
    assert (scoring["gate_stage"], scoring["gate_output"]) == ("gate", RETURNS_PATH)
    plan["scoring"] = dict(plan["scoring"])
    del plan["scoring"]["gate_output"]
    assert trading().validate_experiment(plan)["scoring"]["gate_stage"] == "gate"
    unset = trading().validate_experiment(trading_plan_content())
    assert "gate_stage" not in unset["scoring"] and "gate_output" not in unset["scoring"]
    content = {"title": "Synthetic plan", "extensions": {"trading": unset}}
    assert canonical_digest(content) == PLACEHOLDER_PLAN_DIGEST


def test_a_stored_plan_with_gate_output_alone_is_refused_by_core(monkeypatch):
    with pytest.raises(ScoreTermsRefused) as refused:
        _terms_of(monkeypatch, _example_scoring() | {"gate_output": RETURNS_PATH})
    assert refused.value.code == "scoring_terms_missing"
    assert "scoring.gate_output requires scoring.gate_stage" in str(refused.value)


def test_a_stored_plan_with_gate_output_alone_refuses_a_proposed_score(tmp_path, monkeypatch):
    """The stored plan is read through the real parser (no parsed-terms stub), so the score
    route itself refuses, and records nothing."""
    bound = Bound(tmp_path, monkeypatch)
    read = score_terms.plan_scoring_object

    def stored(connection, module_id):
        experiment_id, digest, terms = read(connection, module_id)
        return experiment_id, digest, {**terms, "gate_output": RETURNS_PATH}

    monkeypatch.setattr(score_terms, "plan_scoring_object", stored)
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "scoring_terms_missing")
    assert "gate_output requires scoring.gate_stage" in refused.json()["detail"]
    listed = bound.client.get(f"/attempt-programs/{bound.program}/scores", headers=bound.proposer)
    assert listed.json()["scores"] == []
