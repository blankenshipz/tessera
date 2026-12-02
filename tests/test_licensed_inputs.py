# ruff: noqa: F811
"""Licensed data stays off third-party and shared compute such as Salad (platform storage, F3).

Unit checks of the gate (connector-declared cut labels, policy-backed labels, lineage), the
two entry points it is hooked into (``provider_admits`` and ``check_stage_inputs``), data
tickets and workload-route admission through ``admit_provider_input``, and one placement run
on the SaladWorld double: the Salad candidate is skipped with a permanent ``license_label``
reason before any Salad lease, grant or route. Fakes only; generic labels.
"""

from __future__ import annotations

import dataclasses
import json

import pytest
from campaign_fixture import Env
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_heavy_placement_data_class import NON_COMMERCIAL, _label, _never_salad, _placed, _trust
from test_heavy_stage_remote_candidate import GIB, _configure, _reset  # noqa: F401
from test_license_labels import add, extra_snapshot, snap, spec_of, stage, up
from test_salad_stage_adapter import NEAR, cpu_world, near  # noqa: F401
from test_salad_stage_adapter import spec_of as salad_spec_of

from tessera_control import licensed_inputs, provider_trust
from tessera_control.campaign_store import CampaignStore, LicenseRefused
from tessera_control.data_class import DataClassRefused, admit_provider_input
from tessera_control.licensed_inputs import (
    LICENSED_INPUT_REFUSED,
    LicensedInputRefused,
    LicensedSnapshotRefused,
)
from tessera_control.licensed_labels import is_licensed_label
from tessera_control.store import _connect

LICENCE = "vendor-x"


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def _db(env):
    return _connect(env.state / "tessera.sqlite3")


def _declare_cut(env, snapshot_id, labels):
    """A dated-rows cut manifest whose sources declare ``labels`` (inline snapshot file)."""
    sources = [
        {"connector_id": f"vendor.feed{i}", "licence_label": label, "known_at_basis": "x"}
        for i, label in enumerate(labels)
    ]
    connection = _db(env)
    try:
        connection.execute(
            "INSERT INTO snapshot_files (snapshot_id, relative_path, content) VALUES (?,?,?)",
            (snapshot_id, "dated-rows.json", json.dumps({"sources": sources}).encode()),
        )
    finally:
        connection.close()


def _policy_on_record(env, label=LICENCE, status="proposed"):
    connection = _db(env)
    try:
        connection.execute(
            "INSERT INTO storage_licence_policies (policy_id, licence_label, version, "
            "policy_json, policy_digest, status, org_id, created_at, created_by) VALUES "
            "(?,?,1,'{}',?,?,?,'2026-11-27T00:00:00Z',?)",
            (
                "lpol_" + "9" * 32,
                label,
                "0" * 64,
                status,
                env.owner["org_id"],
                env.owner["id"],
            ),
        )
    finally:
        connection.close()


def _on(spec, key, provider):
    stages = tuple(
        dataclasses.replace(s, provider=provider) if s.key == key else s for s in spec.stages
    )
    return dataclasses.replace(spec, stages=stages)


def _scope(env):
    return (env.owner["org_id"], env.project["id"])


# -- what counts as licensed --------------------------------------------------------------------


def test_a_connector_declared_licence_in_a_cut_makes_the_snapshot_licensed(env):
    _declare_cut(env, env.snapshot_id, ["us-gov-public", LICENCE])
    with _db(env) as db:
        assert licensed_inputs.snapshot_licensed_labels(db, env.snapshot_id) == [LICENCE]


def test_public_and_unlabelled_cut_sources_are_not_licensed(env):
    _declare_cut(env, env.snapshot_id, ["us-gov-public", "unlabelled", "synthetic"])
    with _db(env) as db:
        assert licensed_inputs.snapshot_licensed_labels(db, env.snapshot_id) == []


def test_every_non_public_human_label_is_licensed_with_or_without_a_policy(env):
    """Review F-B3: a policy governs placement, never whether a label is licensed."""
    add(env, env.snapshot_id, [LICENCE, "cc-by"])
    with _db(env) as db:
        assert licensed_inputs.snapshot_licensed_labels(db, env.snapshot_id) == sorted(
            [LICENCE, "cc-by"]
        )
    _policy_on_record(env, status="rejected")  # a policy on record changes nothing here
    with _db(env) as db:
        assert licensed_inputs.snapshot_licensed_labels(db, env.snapshot_id) == sorted(
            [LICENCE, "cc-by"]
        )


@pytest.mark.parametrize("label", ["historicaldata-net-license", "secmaster-experimental"])
def test_a_trading_label_without_a_policy_is_still_licensed(env, label):
    """Repro B2: core's own definition says licensed, and so does the gate."""
    assert is_licensed_label(label)
    add(env, env.snapshot_id, [label])
    with _db(env) as db:
        assert licensed_inputs.snapshot_licensed_labels(db, env.snapshot_id) == [label]


def test_public_human_labels_are_not_licensed(env):
    add(env, env.snapshot_id, ["synthetic", "us-gov-public"])
    with _db(env) as db:
        assert licensed_inputs.snapshot_licensed_labels(db, env.snapshot_id) == []


def test_licence_follows_lineage_through_stage_outputs(env):
    other = extra_snapshot(env)
    _declare_cut(env, other, [LICENCE])
    spec = spec_of(
        env,
        [
            stage("s1", [snap(env, "a", other)]),
            stage("s2", [up("one", "s1")]),
            stage("s3", [up("two", "s2"), snap(env, "b", env.snapshot_id)]),
        ],
    )
    with _db(env) as db:
        for key in ("s1", "s2", "s3"):
            labels = licensed_inputs.stage_licensed_labels(db, spec, key, *_scope(env))
            assert labels == [LICENCE], key


# -- the entry points ---------------------------------------------------------------------------


def test_provider_admits_refuses_licensed_input_to_salad_before_any_trust_setting(env):
    _declare_cut(env, env.snapshot_id, [LICENCE])
    with _db(env) as db:
        with pytest.raises(LicensedSnapshotRefused) as refused:
            provider_trust.provider_admits(db, "salad", env.worker["id"], env.snapshot_id)
    assert refused.value.code == LICENSED_INPUT_REFUSED
    assert isinstance(refused.value, DataClassRefused) and refused.value.admit_class is None
    assert str(refused.value).startswith(LICENSED_INPUT_REFUSED) and "Salad" in str(refused.value)


def test_unreadable_lineage_fails_closed(env, monkeypatch):
    """Review F-B3: a lineage that cannot be read is treated as licensed, not as nothing."""
    spec = spec_of(env, [stage("s1", [snap(env, "a", env.snapshot_id)])])
    spec = _on(spec, "s1", "salad")

    def unreadable(*_args, **_kwargs):
        raise ValueError("lineage cannot be read")

    monkeypatch.setattr(licensed_inputs, "stage_licensed_labels", unreadable)
    with _db(env) as db:
        with pytest.raises(LicensedInputRefused) as refused:
            CampaignStore.check_stage_inputs(
                db, spec.stage("s1"), None, spec=spec, scope=_scope(env)
            )
    assert refused.value.labels == ["unknown-lineage"]
    assert refused.value.code == LICENSED_INPUT_REFUSED


def test_an_unregistered_provider_is_refused_and_the_operators_own_is_not(env):
    _declare_cut(env, env.snapshot_id, [LICENCE])
    with _db(env) as db:
        with pytest.raises(LicensedSnapshotRefused):
            licensed_inputs.require_snapshot_allowed(db, "not-registered", env.snapshot_id)
        with pytest.raises(LicensedSnapshotRefused):
            licensed_inputs.require_snapshot_allowed(db, None, env.snapshot_id)
        # local-docker is the operator's own capacity (third_party false): not this gate's
        # concern (the trust setting still applies afterwards).
        licensed_inputs.require_snapshot_allowed(db, "local-docker", env.snapshot_id)


@pytest.mark.parametrize("target", ["salad_container", "salad_inference"])
def test_data_tickets_and_workload_routes_refuse_licensed_input(env, target):
    _declare_cut(env, env.snapshot_id, [LICENCE])
    with _db(env) as db:
        with pytest.raises(LicensedSnapshotRefused, match=LICENSED_INPUT_REFUSED):
            admit_provider_input(db, target, env.snapshot_id, env.worker["id"])


def test_stage_inputs_are_refused_for_salad_at_submit_approve_and_reserve(env):
    other = extra_snapshot(env)
    _declare_cut(env, other, [LICENCE])
    spec = spec_of(env, [stage("s1", [snap(env, "a", other)]), stage("s2", [up("one", "s1")])])
    spec = _on(spec, "s2", "salad")  # a derived (rerun-reusable) input of licensed data
    with _db(env) as db:
        with pytest.raises(LicensedInputRefused) as refused:
            CampaignStore.check_stage_inputs(
                db, spec.stage("s2"), None, spec=spec, scope=_scope(env)
            )
    assert isinstance(refused.value, LicenseRefused) and refused.value.labels == [LICENCE]
    assert refused.value.code == LICENSED_INPUT_REFUSED


def test_without_the_spec_the_snapshot_inputs_are_still_checked(env):
    _declare_cut(env, env.snapshot_id, [LICENCE])
    spec = _on(spec_of(env, [stage("s1", [snap(env, "a", env.snapshot_id)])]), "s1", "salad")
    with _db(env) as db:
        with pytest.raises(LicensedInputRefused):
            licensed_inputs.require_stage_allowed(db, spec.stage("s1"), None, None)


# -- placement on the SaladWorld double: never leased on Salad ------------------------------------


def test_placement_skips_salad_for_licensed_input_and_runs_on_the_operators_capacity(
    tmp_path, near
):
    _configure()
    world = cpu_world(tmp_path, near, slots=1)
    _trust(world, near)
    world.spec = salad_spec_of(world, memory_bytes=2 * GIB)  # heavy: Salad would go first
    world.start()
    _label(world, [NON_COMMERCIAL])
    _policy_on_record(world.env, label=NON_COMMERCIAL, status="approved")
    # The licence-label allowlist would admit the label on Salad; the licensed gate does not.
    _trust(world, near, salad_labels=[NON_COMMERCIAL, "unlabelled", "open"])
    world.tick_until(lambda: world.attempt() is not None)
    assert world.attempt()["provider_id"] == NEAR  # the operator's own capacity runs it
    (placed,) = _placed(world)
    (skip,) = [s for s in placed["skipped"] if s["provider_id"] == "salad"]
    assert skip["reason"] == "license_label" and LICENSED_INPUT_REFUSED in skip["detail"]
    assert skip["cause"] == "license_label" and skip["labels"] == [NON_COMMERCIAL]
    _never_salad(world)


def test_without_a_licence_on_record_the_label_is_still_kept_off_salad(tmp_path, near):
    """Review F-B3: no policy is needed; any non-public label is licensed."""
    _configure()
    world = cpu_world(tmp_path, near, slots=1)
    _trust(world, near)
    world.spec = salad_spec_of(world, memory_bytes=2 * GIB)
    world.start()
    _label(world, [NON_COMMERCIAL])
    _trust(world, near, salad_labels=[NON_COMMERCIAL, "unlabelled", "open"])
    world.tick_until(lambda: world.attempt() is not None)
    assert world.attempt()["provider_id"] == NEAR
    _never_salad(world)


def test_a_public_label_is_not_licensed_and_still_goes_to_salad(tmp_path, near):
    """Control: the refusal is the licensed gate's, and it spares public labels."""
    _configure()
    world = cpu_world(tmp_path, near, slots=1)
    _trust(world, near)
    world.spec = salad_spec_of(world, memory_bytes=2 * GIB)
    world.start()
    _label(world, ["synthetic"])
    _trust(world, near, salad_labels=["synthetic", "unlabelled", "open"])
    world.tick_until(lambda: bool(_placed(world)))
    (placed,) = _placed(world)
    assert placed["provider_id"] == "salad"
