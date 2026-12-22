"""The dual-bound price-only delisting policy (WS-E, spec section 5.2). Placeholder values."""

from __future__ import annotations

import dataclasses
import json

import pytest
from pydantic import ValidationError
from test_score_binding import (  # noqa: F401 - fixture
    LOSING,
    WINNING,
    _clean_modules,
    _example_scoring,
)
from test_score_prerequisites import PLANTED, PathBound, _diagnose
from trading_package import trading

from tessera_control import attempt_ledger_commands
from tessera_control.score_terms import periods_digest, plan_scoring_terms
from tessera_control.store import canonical_digest

trading()

from tessera_trading import TradingExperiment, delisting, policy_digest  # noqa: E402

CODE = "delisting_bounds_not_planned"
# Computed with the code of release v0.152.1, before dual bounds existed.
EXAMPLE_DIGEST = "171fe1453a7ec6cf333fd266276cc6b3db1f2deaf34e2884efb52bdb86ff7202"
EXAMPLE_PLAN_DIGEST = "edb9df42371dfc03937a9af0bf72abcfaa89ba092b2d586e3591d8a55332f0fc"
V1 = delisting.PriceOnlyDelistingPolicy(
    policy_id="synthetic-owner-policy",
    description="Synthetic test policy.",
    disappearance_return=-0.3,
    missing_sessions=5,
)
V1_BYTES = (
    b'{"description":"Synthetic test policy.","disappearance_return":-0.3,'
    b'"inputs":"price_data_only","missing_sessions":5,"policy_id":"synthetic-owner-policy",'
    b'"rule":"every_disappearance","version":"tessera-trading-price-only-delisting-v1"}'
)
DUAL_SCORING = {
    "gate_stage": "gate",
    "gate_output": "out/harsh.json",
    "diagnostics": [{"label": "delist_optimistic", "bps_per_turn": 5.0}],
    "prerequisites": [
        {
            "label": "delist_optimistic",
            "stage": "gate",
            "output": "out/optimistic.json",
            "detects_edge": True,
        }
    ],
}


def _dual(harsh=-1.0, optimistic=-0.3, **changes):
    fields = {
        "policy_id": "synthetic-dual",
        "missing_sessions": 5,
        "bounds": {
            "harsh": {"disappearance_return": harsh},
            "optimistic": {"disappearance_return": optimistic},
        },
        **changes,
    }
    return delisting.DualBoundDelistingPolicy.model_validate(fields)


def _plan(digest="c" * 64, *, bounds="dual", scoring=DUAL_SCORING) -> dict:
    card = trading().example_experiment()
    card["delisting_policy_ref"] = {"policy_digest": digest, "accept_assumed": False}
    if bounds is not None:
        card["delisting_policy_ref"]["bounds"] = bounds
    card["scoring"] = {**card["scoring"], **scoring}
    return TradingExperiment.model_validate(card).model_dump(mode="json")


# -- the file ------------------------------------------------------------------------------


def test_a_v1_file_keeps_its_bytes_and_digest():
    assert V1.canonical_bytes() == V1_BYTES
    assert V1.digest == delisting.policy_file_digest(V1_BYTES)
    assert delisting.load_price_only_policy(V1_BYTES) == V1
    assert delisting.load_delisting_policy(V1_BYTES) == V1
    assert delisting.EXAMPLE_POLICY_DIGEST == EXAMPLE_DIGEST


def test_a_v2_file_is_canonical_and_digest_stable():
    policy = _dual()
    content = policy.canonical_bytes()
    assert content == (
        b'{"bounds":{"harsh":{"disappearance_return":-1.0},'
        b'"optimistic":{"disappearance_return":-0.3}},"description":"",'
        b'"inputs":"price_data_only","missing_sessions":5,"policy_id":"synthetic-dual",'
        b'"rule":"every_disappearance","version":"tessera-trading-price-only-delisting-v2"}'
    )
    assert delisting.load_delisting_policy(content) == policy
    assert policy.digest == delisting.policy_file_digest(content)
    for other in (content + b"\n", json.dumps(json.loads(content), indent=1).encode()):
        with pytest.raises(ValueError, match="delisting_policy_not_canonical"):
            delisting.load_delisting_policy(other)
    with pytest.raises(ValueError, match="delisting_policy_invalid"):
        delisting.load_price_only_policy(content)


@pytest.mark.parametrize(
    ("harsh", "optimistic"),
    [(-0.3, -0.3), (-0.2, -0.3), (-1.1, -0.3), (-1.0, 0.1), (float("nan"), 0.0)],
)
def test_the_bounds_must_be_ordered_and_never_flatter(harsh, optimistic):
    with pytest.raises(ValidationError):
        _dual(harsh, optimistic)


def test_the_extreme_bounds_and_the_shared_rule():
    policy = _dual(-1.0, 0.0)
    assert policy.final_return(4, bound="harsh") is None
    assert policy.final_return(5, bound="harsh") == -1.0
    assert policy.final_return(5, bound="optimistic") == 0.0
    with pytest.raises(ValueError):
        policy.final_return(5, bound="middle")


def test_the_digest_helper_accepts_both_versions(tmp_path, capsys):
    for policy in (V1, _dual()):
        path = tmp_path / "policy.json"
        path.write_bytes(policy.canonical_bytes())
        assert policy_digest.main([str(path)]) == 0
        assert capsys.readouterr().out.strip() == policy.digest


# -- the plan ------------------------------------------------------------------------------


def test_bounds_are_omitted_when_unset_and_the_digest_is_kept():
    example = trading().example_experiment()
    assert set(example["delisting_policy_ref"]) == {"policy_digest", "accept_assumed"}
    explicit = json.loads(json.dumps(example))
    explicit["delisting_policy_ref"]["bounds"] = None
    dump = TradingExperiment.model_validate(explicit).model_dump(mode="json")
    assert canonical_digest(dump) == canonical_digest(example)
    assert canonical_digest(example) == EXAMPLE_PLAN_DIGEST
    assert _plan()["delisting_policy_ref"]["bounds"] == "dual"
    with pytest.raises(ValidationError):
        _plan(bounds="single")


def _without(key):
    return {k: v for k, v in DUAL_SCORING.items() if k != key}


def _with(key, **changes):
    return {**DUAL_SCORING, key: [{**DUAL_SCORING[key][0], **changes}]}


@pytest.mark.parametrize(
    "scoring",
    [
        {},
        _without("gate_output"),
        _without("prerequisites"),
        {k: DUAL_SCORING[k] for k in ("gate_stage", "gate_output")},
        _with("diagnostics", bps_per_turn=0.0),
        _with("diagnostics", series="reference_unit_scale"),
        _with("prerequisites", detects_edge=False),
        _with("prerequisites", detects_edge=None),
        _with("prerequisites", output="out/harsh.json"),
    ],
)
def test_a_dual_plan_must_plan_the_optimistic_score(scoring):
    with pytest.raises(ValidationError, match=CODE):
        _plan(scoring=scoring)
    _plan(bounds=None, scoring=scoring)  # the same scoring is fine without bounds


def test_the_optimistic_series_must_be_the_gates_and_unset_means_absolute():
    # Core scores a diagnostic without ``series`` as absolute, whatever the gate's series is.
    adjusted = {"series": {"kind": "reference_adjusted"}}
    for series in ({}, {"series": "absolute"}, {"series": "reference_unit_scale"}):
        scoring = _with("diagnostics", **series) | adjusted
        with pytest.raises(ValidationError, match=f"{CODE}.*series"):
            _plan(scoring=scoring)
        _plan(bounds=None, scoring=scoring)
    plan = _plan(scoring=_with("diagnostics", series="reference_adjusted") | adjusted)
    assert delisting.delisting_bounds_problem(plan) is None
    _plan()  # both unset: both absolute
    _plan(scoring=_with("diagnostics", series="absolute"))


# -- the file under the plan ---------------------------------------------------------------


def test_the_loader_refuses_a_file_whose_version_the_plan_does_not_declare():
    dual = _dual()
    load = delisting.load_pinned_delisting_policy
    assert load(_plan(dual.digest), dual.canonical_bytes()) == dual
    assert load(_plan(V1.digest, bounds=None), V1_BYTES) == V1
    with pytest.raises(ValueError, match=CODE):
        load(_plan(dual.digest, bounds=None), dual.canonical_bytes())
    with pytest.raises(ValueError, match=CODE):
        load(_plan(V1.digest), V1_BYTES)
    with pytest.raises(ValueError, match="delisting_policy_digest_mismatch"):
        load(_plan("d" * 64), dual.canonical_bytes())


# -- the score -----------------------------------------------------------------------------


def test_a_missing_optimistic_output_refuses_the_gate_score_and_both_present_pass(
    tmp_path, monkeypatch
):
    # The Trading plan accepts exactly the terms the score route is given below.
    base = _example_scoring()
    terms = {
        **DUAL_SCORING,
        "diagnostics": [{"label": "delist_optimistic", "bps_per_turn": base["bps_per_turn"]}],
    }
    _plan(scoring={**terms, "bps_per_turn": base["bps_per_turn"]})
    # The synthetic module's own plan model predates ``gate_output``; the route reads the parsed
    # terms, so the gate's stage and output are added there (as in test_score_gate_output.py).
    # The diagnostic and the prerequisite are read from the stored, locked plan.
    gate = {key: terms.pop(key) for key in ("gate_stage", "gate_output")}

    def planned(connection, module_id):
        return dataclasses.replace(plan_scoring_terms(connection, module_id), **gate)

    monkeypatch.setattr(attempt_ledger_commands, "plan_scoring_terms", planned)
    bound = PathBound(tmp_path, monkeypatch, scoring=base | terms)
    harsh, optimistic = periods_digest(WINNING), periods_digest(PLANTED)
    bound.receipt_outputs = [harsh]
    bound.paths = {
        ("gate", harsh): "out/harsh.json",
        ("gate", optimistic): "out/optimistic.json",
    }
    missing = bound.score(WINNING, compute=True)
    assert (missing.status_code, missing.json()["code"]) == (409, "score_prerequisite_missing")
    assert "delist_optimistic" in missing.json()["detail"]

    # A diagnostic whose returns the run never wrote does not count.
    unbound = _diagnose(bound, PLANTED, "delist_optimistic", "d1")
    assert unbound["result"]["diagnostic"]["source_bound"] is False
    still = bound.score(WINNING, compute=True)
    assert still.json()["code"] == "score_prerequisite_missing"

    bound.receipt_outputs = [harsh, optimistic]
    stored = _diagnose(bound, PLANTED, "delist_optimistic", "d2")
    assert stored["result"]["detects_edge"] is True
    assert stored["result"]["diagnostic"]["source_output"] == "out/optimistic.json"
    # The optimistic returns cannot stand in for the gate's: only the harsh output is scored.
    swapped = bound.score(PLANTED, compute=True)
    assert (swapped.status_code, swapped.json()["code"]) == (409, "score_output_unbound")
    assert "out/harsh.json" in swapped.json()["detail"]
    passed = bound.score(WINNING, compute=True)
    assert passed.status_code == 200, passed.text
    [required] = passed.json()["binding"]["prerequisites"]
    assert (required["label"], required["output"]) == ("delist_optimistic", "out/optimistic.json")
    assert (required["stage_key"], required["score_id"]) == ("gate", stored["id"])
