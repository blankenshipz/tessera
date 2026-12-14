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


def test_a_locked_plan_pinning_the_example_policy_is_refused():
    delisting = _delisting()
    assert delisting.EXAMPLE_POLICY_DIGEST == _example_policy().digest
    with pytest.raises(ValueError, match="delisting_policy_is_example"):
        _load(_locked(delisting.EXAMPLE_POLICY_DIGEST))
    with pytest.raises(ValueError, match="delisting_policy_is_example"):
        trading().validate_instance_config(
            CONFIG, resolve=lambda *_args: _locked(delisting.EXAMPLE_POLICY_DIGEST)
        )


def test_the_example_policy_refusal_leaves_other_pins_unchanged():
    delisting = _delisting()
    example = trading().example_experiment()
    assert delisting.delisting_pin_problem(example) == "delisting_policy_placeholder"
    other = _owner_policy().digest
    assert other != delisting.EXAMPLE_POLICY_DIGEST
    assert delisting.delisting_pin_problem(_locked(other)) is None
    assert _load(_locked(other))["delisting_policy_ref"]["policy_digest"] == other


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


# --- next-steps M3: a policy file that uses no security-master output ---------------------


def _example_policy():
    _delisting()
    from tessera_trading.policy_digest import EXAMPLE_POLICY

    return EXAMPLE_POLICY


def _owner_policy():
    """A synthetic non-EXAMPLE policy: what an owner would pin (values are test-only)."""
    return _delisting().PriceOnlyDelistingPolicy(
        policy_id="synthetic-owner-policy",
        description="Synthetic test policy.",
        disappearance_return=-0.3,
        missing_sessions=5,
    )


def test_a_price_only_policy_is_canonical_json_with_a_deterministic_digest():
    delisting = _delisting()
    policy = _example_policy()
    content = policy.canonical_bytes()
    assert (
        content == json.dumps(json.loads(content), sort_keys=True, separators=(",", ":")).encode()
    )
    assert policy.digest == delisting.policy_file_digest(content)
    assert policy.digest == hashlib.sha256(content).hexdigest()
    rebuilt = delisting.PriceOnlyDelistingPolicy(**json.loads(content))
    assert rebuilt.digest == policy.digest
    assert delisting.load_price_only_policy(content) == policy
    assert json.loads(content)["inputs"] == "price_data_only"


def test_a_price_only_policy_applies_one_strict_rule_from_prices_alone():
    policy = _example_policy()
    assert policy.final_return(policy.missing_sessions - 1) is None
    assert policy.final_return(policy.missing_sessions) == policy.disappearance_return
    assert policy.final_return(policy.missing_sessions + 100) == policy.disappearance_return


def test_a_price_only_policy_refuses_flattering_or_security_master_fields():
    delisting = _delisting()
    base = json.loads(_example_policy().canonical_bytes())
    for bad in (
        base | {"disappearance_return": 0.5},
        base | {"missing_sessions": 0},
        base | {"inputs": "security_master"},
        base | {"acquired_terms_unknown_return": 0.0},
    ):
        content = json.dumps(bad, sort_keys=True, separators=(",", ":")).encode()
        with pytest.raises(ValueError, match="delisting_policy_invalid"):
            delisting.load_price_only_policy(content)


def test_a_reformatted_policy_file_is_refused_not_redigested():
    delisting = _delisting()
    content = _example_policy().canonical_bytes()
    with pytest.raises(ValueError, match="delisting_policy_not_canonical"):
        delisting.load_price_only_policy(json.dumps(json.loads(content), indent=2).encode())
    with pytest.raises(ValueError, match="delisting_policy_not_canonical"):
        delisting.load_price_only_policy(content + b"\n")


def test_the_digest_helper_prints_the_pin_for_a_canonical_file(tmp_path, capsys):
    _delisting()
    from tessera_trading.policy_digest import main

    assert main(["--example"]) == 0
    content = capsys.readouterr().out.encode()
    assert content == _example_policy().canonical_bytes()
    path = tmp_path / "policy.json"
    path.write_bytes(content)
    assert main([str(path)]) == 2
    assert "delisting_policy_is_example" in capsys.readouterr().err

    owner = _owner_policy()
    path.write_bytes(owner.canonical_bytes())
    assert main([str(path)]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == owner.digest
    assert captured.err == ""

    same_id = owner.model_copy(update={"policy_id": _example_policy().policy_id})
    path.write_bytes(same_id.canonical_bytes())
    assert main([str(path)]) == 0
    assert "EXAMPLE" in capsys.readouterr().err

    path.write_bytes(json.dumps(json.loads(content), indent=2).encode())
    assert main([str(path)]) == 2
    assert "delisting_policy_not_canonical" in capsys.readouterr().err


def test_a_locked_plan_pinning_a_price_only_policy_loads_and_binds_the_gate_input():
    delisting = _delisting()
    policy = _owner_policy()
    plan = _locked(policy.digest)
    assert _load(plan)["delisting_policy_ref"]["policy_digest"] == policy.digest
    assert delisting.require_pinned_policy(plan, policy.canonical_bytes()) == policy.digest
    assert trading().gate_pinned_inputs(CONFIG, resolve=lambda *_args: dict(plan)) == {
        "delisting_policy": policy.digest
    }
