"""Change 4, D-5: a LOCKED plan must pin an owner-chosen delisting policy by digest."""

from __future__ import annotations

import hashlib
import json

import pytest
from trading_package import SYNTHETIC_POLICY_DIGEST, trading

CONFIG = {"experiment_ref": "rexp_" + "a" * 32 + "@" + "b" * 64}


def _delisting():
    trading()
    from tessera_trading import delisting

    return delisting


def _locked(policy_digest: str) -> dict:
    return trading().example_experiment() | {
        "status": "LOCKED",
        "status_note": "Synthetic test experiment.",
        "delisting_policy_ref": {"policy_digest": policy_digest, "accept_assumed": False},
    }


def _load(plan: dict) -> dict:
    return trading().load_experiment(CONFIG, resolve=lambda *_args: dict(plan))


def test_a_locked_plan_pinning_the_placeholder_is_refused():
    with pytest.raises(ValueError, match="delisting_policy_placeholder"):
        _load(_locked(_delisting().PLACEHOLDER_DIGEST))


def test_a_locked_plan_pinning_the_resolver_default_is_refused():
    with pytest.raises(ValueError, match="delisting_policy_is_resolver_default"):
        _load(_locked(_delisting().RESOLVER_DEFAULT_DIGEST))


def test_the_instance_config_hook_refuses_the_placeholder_pin():
    with pytest.raises(ValueError, match="delisting_policy_placeholder"):
        trading().validate_instance_config(
            CONFIG, resolve=lambda *_args: _locked(_delisting().PLACEHOLDER_DIGEST)
        )


def test_a_locked_plan_pinning_a_synthetic_policy_loads():
    plan = _load(_locked(SYNTHETIC_POLICY_DIGEST))
    assert plan["delisting_policy_ref"]["policy_digest"] == SYNTHETIC_POLICY_DIGEST
    assert _delisting().delisting_pin_problem(plan) is None


def test_the_example_keeps_its_placeholder_and_stays_valid_but_unusable():
    module = trading()
    example = module.example_experiment()
    assert example["delisting_policy_ref"]["policy_digest"] == _delisting().PLACEHOLDER_DIGEST
    module.validate_experiment(example)
    with pytest.raises(ValueError, match="EXAMPLE"):
        _load(example)


def test_the_resolver_default_constant_matches_the_security_master():
    policy = pytest.importorskip("tessera_trading_securitymaster.policy")
    assert _delisting().RESOLVER_DEFAULT_DIGEST == policy.DEFAULT_POLICY.digest


def test_policy_file_digest_matches_canonical_json_and_not_reformatted_bytes():
    delisting = _delisting()
    content = {"policy_id": "example-policy", "unknown_return": -0.5, "version": "v1"}
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
    assert delisting.policy_file_digest(canonical) == hashlib.sha256(canonical).hexdigest()
    reformatted = json.dumps(content, indent=2).encode()
    assert delisting.policy_file_digest(reformatted) != delisting.policy_file_digest(canonical)
    scope = pytest.importorskip("tessera_trading_securitymaster._scope")
    assert delisting.policy_file_digest(canonical) == scope.digest(content)


def test_require_pinned_policy_accepts_only_the_pinned_file():
    delisting = _delisting()
    content = b'{"policy_id":"example-policy"}'
    plan = _locked(delisting.policy_file_digest(content))
    assert (
        delisting.require_pinned_policy(plan, content)
        == plan["delisting_policy_ref"]["policy_digest"]
    )
    with pytest.raises(ValueError, match="delisting_policy_digest_mismatch"):
        delisting.require_pinned_policy(plan, b'{"policy_id":"other-policy"}')
    with pytest.raises(ValueError, match="delisting_policy_placeholder"):
        delisting.require_pinned_policy(_locked(delisting.PLACEHOLDER_DIGEST), content)


def test_the_gate_pinned_inputs_hook_names_the_plans_policy_digest():
    """D-7: core binds a gate score to the producing attempt's inputs through this hook."""
    hook = trading().gate_pinned_inputs
    plan = _locked(SYNTHETIC_POLICY_DIGEST)
    assert hook(CONFIG, resolve=lambda *_args: dict(plan)) == {
        "delisting_policy": SYNTHETIC_POLICY_DIGEST
    }
    with pytest.raises(ValueError, match="delisting_policy_placeholder"):
        hook(CONFIG, resolve=lambda *_args: _locked(_delisting().PLACEHOLDER_DIGEST))


def test_a_trading_gate_score_needs_the_pinned_policy_as_a_producing_input():
    score_terms = pytest.importorskip("tessera_control.score_terms")
    pinned = trading().gate_pinned_inputs(
        CONFIG, resolve=lambda *_args: _locked(SYNTHETIC_POLICY_DIGEST)
    )
    other = hashlib.sha256(b"synthetic-other-policy").hexdigest()
    with pytest.raises(score_terms.ScoreTermsRefused, match="score_pinned_input_missing"):
        score_terms.check_pinned_inputs({"io": [{"direction": "input", "sha256": other}]}, pinned)
    score_terms.check_pinned_inputs(
        {"io": [{"direction": "input", "sha256": SYNTHETIC_POLICY_DIGEST}]}, pinned
    )
