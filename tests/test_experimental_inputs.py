# ruff: noqa: F811
"""Experimental data is never gate evidence (adversarial review F-B4)."""

from __future__ import annotations

import types

import pytest
from campaign_fixture import Env
from test_campaign_code_receipts import _spec, _stage
from test_license_labels import snap
from test_licensed_inputs import _db, _declare_cut, _scope

from tessera_control.campaign_models import normalize, parse_spec
from tessera_control.campaign_store import CampaignStore
from tessera_control.experimental_inputs import (
    EXPERIMENTAL_INPUT_REFUSED,
    ExperimentalInputRefused,
    is_gate_stage,
    require_stage_not_experimental,
)
from tessera_control.licensed_labels import is_experimental_label

GATE = {
    "gate_evidence": {
        "split_lock_id": "lock_fold1",
        "seed": 1,
        "metrics": [{"name": "score", "partition": "test", "unit": "ratio"}],
    },
    "metrics": [{"name": "score", "path": "data.json", "json_pointer": "/score"}],
}


def up(name, key):
    return {"kind": "stage", "name": name, "stage": key, "outputs": ["result"]}


def spec_of(env, stages):
    return normalize(parse_spec(_spec(env, *stages)))


def stage(key, inputs, **extra):
    return _stage(_ENV, key, **{**extra, "inputs": inputs})


_ENV = None


@pytest.fixture
def env(tmp_path):
    global _ENV
    _ENV = Env(tmp_path)
    return _ENV


def _check(env, spec, key):
    with _db(env) as db:
        CampaignStore.check_stage_inputs(db, spec.stage(key), None, spec=spec, scope=_scope(env))


def test_a_label_is_experimental_only_by_its_suffix():
    assert is_experimental_label("secmaster-experimental")
    assert not is_experimental_label("historicaldata-net-license")
    assert not is_experimental_label("experimental-thing")
    assert not is_experimental_label("us-gov-public")
    # Legacy naming rule (GB-m2): the security master's label before the rename, and any other
    # label ending in ``-derived``, is still experimental.
    assert is_experimental_label("secmaster-derived")
    assert is_experimental_label("vendor-derived")
    assert not is_experimental_label("derived-thing")


def test_a_gate_stage_reading_a_security_master_snapshot_is_refused(env):
    _declare_cut(env, env.snapshot_id, ["secmaster-experimental"])
    spec = spec_of(env, [stage("s1", [snap(env, "a", env.snapshot_id)], **GATE)])
    with pytest.raises(ExperimentalInputRefused) as caught:
        _check(env, spec, "s1")
    assert EXPERIMENTAL_INPUT_REFUSED in str(caught.value)
    assert caught.value.labels == ["secmaster-experimental"]


def test_a_gate_stage_reading_legacy_security_master_data_is_refused(env):
    """GB-m2: data labelled ``secmaster-derived`` before the rename is still experimental."""
    _declare_cut(env, env.snapshot_id, ["secmaster-derived"])
    spec = spec_of(env, [stage("s1", [snap(env, "a", env.snapshot_id)], **GATE)])
    with pytest.raises(ExperimentalInputRefused) as caught:
        _check(env, spec, "s1")
    assert caught.value.labels == ["secmaster-derived"]


def test_a_diagnostic_stage_on_the_same_data_is_not_refused_by_this_rule(env):
    _declare_cut(env, env.snapshot_id, ["secmaster-experimental"])
    spec = spec_of(env, [stage("s1", [snap(env, "a", env.snapshot_id)])])
    with _db(env) as db:  # not gate evidence: exploring on it stays possible
        require_stage_not_experimental(db, spec.stage("s1"), spec, _scope(env))


def test_a_gate_stage_downstream_of_a_security_master_stage_is_refused(env):
    _declare_cut(env, env.snapshot_id, ["secmaster-experimental"])
    spec = spec_of(
        env,
        [
            stage("s1", [snap(env, "a", env.snapshot_id)]),
            stage("s2", [up("one", "s1")], **GATE),
        ],
    )
    with pytest.raises(ExperimentalInputRefused):
        _check(env, spec, "s2")


def test_a_gate_stage_on_public_data_is_untouched(env):
    _declare_cut(env, env.snapshot_id, ["us-gov-public"])
    spec = spec_of(env, [stage("s1", [snap(env, "a", env.snapshot_id)], **GATE)])
    with _db(env) as db:
        require_stage_not_experimental(db, spec.stage("s1"), spec, _scope(env))


def test_unreadable_lineage_fails_closed_for_a_gate_stage(env, monkeypatch):
    spec = spec_of(env, [stage("s1", [snap(env, "a", env.snapshot_id)], **GATE)])

    def broken(*args, **kwargs):
        raise ValueError("corrupt lineage")

    monkeypatch.setattr("tessera_control.license_labels.effective_labels", broken)
    with pytest.raises(ExperimentalInputRefused) as caught:
        _check(env, spec, "s1")
    assert "unknown-lineage" in caught.value.labels


def test_a_stage_named_by_a_gate_binding_is_a_gate_stage():
    spec = types.SimpleNamespace(
        experiments=[types.SimpleNamespace(role="gate", stage_keys=["s1"])]
    )
    assert is_gate_stage(spec, types.SimpleNamespace(key="s1", gate_evidence=None))
    assert not is_gate_stage(spec, types.SimpleNamespace(key="s2", gate_evidence=None))
    diagnostic = types.SimpleNamespace(
        experiments=[types.SimpleNamespace(role="diagnostic", stage_keys=["s1"])]
    )
    assert not is_gate_stage(diagnostic, types.SimpleNamespace(key="s1", gate_evidence=None))
    assert require_stage_not_experimental(None, types.SimpleNamespace(key="s9"), None, None) is None
