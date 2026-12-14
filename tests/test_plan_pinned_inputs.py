"""Plan ``pinned_inputs`` (name -> sha256): every gate stage, and every stage feeding one,
must receive each pinned input, alongside the delisting-policy pin, through the module's
``gate_pinned_inputs`` hook (D-7). Synthetic plans and placeholder digests only."""

from __future__ import annotations

import hashlib

import pytest
from test_score_binding import (  # noqa: F401 - fixture
    WINNING,
    Bound,
    _clean_modules,
    _pin,
    _with_upstream_fit,
)
from trading_package import SYNTHETIC_POLICY_DIGEST, trading, trading_plan_content

from tessera_control.score_terms import periods_digest
from tessera_control.store import canonical_digest

CONFIG = {"experiment_ref": "rexp_" + "a" * 32 + "@" + "b" * 64}
CODE_DIGEST = hashlib.sha256(b"synthetic-feature-code").hexdigest()
PARAMS_DIGEST = hashlib.sha256(b"synthetic-parameters").hexdigest()
OTHER_DIGEST = hashlib.sha256(b"synthetic-other-file").hexdigest()

# The content digest of the stored placeholder plan below, computed on the code before plan
# ``pinned_inputs`` existed. A plan that does not set the field must keep it.
PLACEHOLDER_PLAN_DIGEST = "d1859ff17a8dfc09f94d019355863dc2d95f22b8e38d28860df3721c280036e9"


def _plan(**changes) -> dict:
    return trading_plan_content(**changes)


def _hook_over(plan: dict):
    """The trading hook over ``plan``, installed on the synthetic module the scoring route
    reads, so the route applies the trading plan's pins."""

    def hook(_config, *, resolve):
        return trading().gate_pinned_inputs(CONFIG, resolve=lambda *_args: dict(plan))

    return hook


def test_gate_score_refused_when_a_pinned_input_was_not_delivered(tmp_path, monkeypatch):
    plan = _plan(pinned_inputs={"feature_code": CODE_DIGEST})
    bound = Bound(tmp_path, monkeypatch)
    _pin(monkeypatch, _hook_over(plan))
    bound.receipt_outputs = [periods_digest(WINNING)]
    bound.receipt_inputs = [SYNTHETIC_POLICY_DIGEST]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_pinned_input_missing")
    assert "feature_code" in refused.json()["detail"]
    bound.receipt_inputs = [SYNTHETIC_POLICY_DIGEST, CODE_DIGEST]
    recorded = bound.score(WINNING, key="ok")
    assert recorded.status_code == 201, recorded.text


def test_a_mismatching_pinned_sha_is_refused(tmp_path, monkeypatch):
    plan = _plan(pinned_inputs={"feature_code": CODE_DIGEST})
    bound = Bound(tmp_path, monkeypatch)
    _pin(monkeypatch, _hook_over(plan))
    bound.receipt_outputs = [periods_digest(WINNING)]
    bound.receipt_inputs = [SYNTHETIC_POLICY_DIGEST, OTHER_DIGEST]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_pinned_input_missing")
    detail = refused.json()["detail"]
    assert "did not receive" in detail and detail.endswith("feature_code")


def test_every_gate_stage_must_receive_each_plan_pin(tmp_path, monkeypatch):
    plan = _plan(pinned_inputs={"feature_code": CODE_DIGEST, "parameters": PARAMS_DIGEST})
    bound = Bound(tmp_path, monkeypatch)
    _pin(monkeypatch, _hook_over(plan))
    every = [SYNTHETIC_POLICY_DIGEST, CODE_DIGEST, PARAMS_DIGEST]
    bound.gate_stage_keys = frozenset({"gate", "fold1"})
    bound.receipt_outputs = [periods_digest(WINNING)]
    bound.receipt_inputs = every
    bound.other_stages = [
        {"stage_key": "fold1", "outputs": [], "inputs": [SYNTHETIC_POLICY_DIGEST, CODE_DIGEST]}
    ]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_pinned_input_missing")
    detail = refused.json()["detail"]
    assert "'fold1'" in detail and "parameters" in detail
    bound.other_stages = [{"stage_key": "fold1", "outputs": [], "inputs": every}]
    recorded = bound.score(WINNING, key="ok")
    assert recorded.status_code == 201, recorded.text


def test_an_upstream_non_gate_stage_must_receive_each_plan_pin(tmp_path, monkeypatch):
    # A plan pin binds every stage feeding a gate stage, not only the gate stages: ``fit``
    # carries no gate evidence but feeds ``gate`` through a stage input.
    plan = _plan(pinned_inputs={"parameters": PARAMS_DIGEST})
    bound = Bound(tmp_path, monkeypatch)
    _with_upstream_fit(bound, monkeypatch)
    _pin(monkeypatch, _hook_over(plan))
    every = [SYNTHETIC_POLICY_DIGEST, PARAMS_DIGEST]
    bound.receipt_outputs = [periods_digest(WINNING)]
    bound.receipt_inputs = every
    bound.other_stages = [{"stage_key": "fit", "outputs": [], "inputs": [SYNTHETIC_POLICY_DIGEST]}]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_pinned_input_missing")
    detail = refused.json()["detail"]
    assert "'fit'" in detail and "parameters" in detail
    bound.other_stages = [{"stage_key": "fit", "outputs": [], "inputs": every}]
    recorded = bound.score(WINNING, key="ok")
    assert recorded.status_code == 201, recorded.text


def test_the_hook_returns_the_plan_pins_beside_the_delisting_pin():
    plan = _plan(pinned_inputs={"feature_code": CODE_DIGEST, "parameters": PARAMS_DIGEST})
    assert trading().gate_pinned_inputs(CONFIG, resolve=lambda *_args: dict(plan)) == {
        "delisting_policy": SYNTHETIC_POLICY_DIGEST,
        "feature_code": CODE_DIGEST,
        "parameters": PARAMS_DIGEST,
    }


def test_plan_without_pinned_inputs_keeps_its_digest():
    for plan in (_plan(), _plan(pinned_inputs={})):
        extension = trading().validate_experiment(plan)
        assert "pinned_inputs" not in extension
        content = {"title": "Synthetic plan", "extensions": {"trading": extension}}
        assert canonical_digest(content) == PLACEHOLDER_PLAN_DIGEST
    pinned = trading().validate_experiment(_plan(pinned_inputs={"feature_code": CODE_DIGEST}))
    assert pinned["pinned_inputs"] == {"feature_code": CODE_DIGEST}


def test_delisting_pin_still_required():
    placeholder = "0" * 64
    plan = _plan(
        pinned_inputs={"feature_code": CODE_DIGEST},
        delisting_policy_ref={"policy_digest": placeholder, "accept_assumed": False},
    )
    with pytest.raises(ValueError, match="delisting_policy_placeholder"):
        trading().gate_pinned_inputs(CONFIG, resolve=lambda *_args: dict(plan))
    plan = _plan(pinned_inputs={"feature_code": CODE_DIGEST})
    assert (
        trading().gate_pinned_inputs(CONFIG, resolve=lambda *_args: dict(plan))["delisting_policy"]
        == SYNTHETIC_POLICY_DIGEST
    )


@pytest.mark.parametrize(
    "pins",
    [
        {"delisting_policy": CODE_DIGEST},  # may not replace the delisting pin
        {"feature_code": "0" * 64},  # the placeholder pins nothing
        {"feature_code": "x" * 64},
        {"Bad Name": CODE_DIGEST},
    ],
)
def test_malformed_plan_pins_are_refused(pins):
    with pytest.raises(ValueError):
        trading().validate_experiment(_plan(pinned_inputs=pins))
