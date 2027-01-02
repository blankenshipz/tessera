"""Which machine may compute on licensed data: the provider's custody tier decides.

``operator_host`` is admitted without reading a policy. A rented ``operator_dedicated`` machine and
``third_party_shared`` compute are admitted only when every licensed label has an approved policy
naming that tier; ``test_licensed_shared_compute_admission.py`` covers the shared tier when it is
named. Fakes only; label names are generic.
"""

# ruff: noqa: F811 - the imported fixture is autouse
from __future__ import annotations

import dataclasses
import json
import uuid

import pytest
from campaign_runner_harness import World, dump, stage_spec
from fastapi.testclient import TestClient
from provider_trust_fixture import DERIVED, install_trust
from pydantic import ValidationError
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_campaign_models_v2 import _spec2
from test_campaign_placement import _stage
from test_input_delivery import _delivery
from test_license_labels import add
from test_licensed_admission import POLICY, _agent, _post, _world
from test_provider_inputs import _issue, _operation
from test_provider_inputs_trust import _bind_route, _ticket_events

from tessera_control import campaign_provider_worker as worker
from tessera_control import license_labels, licensed_admission, provider_trust
from tessera_control.api import create_app
from tessera_control.campaign_providers import get_provider
from tessera_control.licensed_admission import LicencePolicy, policy_allows_tier, policy_digest
from tessera_control.licensed_inputs import (
    LICENSED_INPUT_REFUSED,
    LICENSED_TIER_REFUSED,
    LicensedInputRefused,
    LicensedSnapshotRefused,
)
from tessera_control.store import Conflict, _connect, utc_now

RENTED = "rented-box"
ONE, TWO = "vendor-x", "vendor-y"
BOTH_TIERS = ["operator_host", "operator_dedicated"]
STAGE_REFUSED = "campaign.stage_license_refused"


def _policy(env, label, tiers=None, *, status="approved", org_id=None):
    """The next version of the label's policy, stored as the policy API stores it: approving
    one supersedes the approved version before it."""
    policy = POLICY | {"licence_label": label}
    if tiers is not None:
        policy["compute_tiers"] = tiers
    org_id = org_id or env.owner["org_id"]
    version = env.query(
        "SELECT count(*) FROM storage_licence_policies WHERE org_id=? AND licence_label=?",
        org_id,
        label,
    )[0][0]
    if status == "approved":
        env.execute(
            "UPDATE storage_licence_policies SET status='superseded' "
            "WHERE org_id=? AND licence_label=? AND status='approved'",
            org_id,
            label,
        )
    env.execute(
        "INSERT INTO storage_licence_policies (policy_id, licence_label, version, policy_json, "
        "policy_digest, status, org_id, created_at, created_by) VALUES (?,?,?,?,?,?,?,?,?)",
        "lpol_" + uuid.uuid4().hex,
        label,
        version + 1,
        json.dumps(policy),
        policy_digest(policy),
        status,
        org_id,
        utc_now(),
        env.owner["id"],
    )


def _rented_entry(env, **over):
    return {
        "id": RENTED,
        "worker_principal_id": env.worker["id"],
        "custody_tier": "operator_dedicated",
        **over,
    }


@pytest.fixture
def rented(tmp_path):
    """A campaign world whose worker runs on a rented, operator-administered machine."""
    world = World(tmp_path)
    worker.register_from_config({"self_hosted": [_rented_entry(world.env)]})
    world.env.trust(provider=RENTED)
    return world


def _rented_spec(world):
    return _spec2(_stage(world.env, "a", provider=RENTED, alternates=()))


# -- the operator's own host --------------------------------------------------------------------


def test_a_licensed_run_on_the_operators_own_host_reads_no_policy(tmp_path, monkeypatch):
    def read(*_args, **_kwargs):
        raise AssertionError("a licence policy was read for operator_host")

    monkeypatch.setattr(licensed_admission, "approved_policy", read)
    monkeypatch.setattr(licensed_admission, "policy_allows_tier", read)
    world = World(tmp_path)
    env = world.env
    add(env, env.snapshot_id, [ONE])
    assert env.query("SELECT count(*) FROM storage_licence_policies")[0][0] == 0
    assert get_provider("local-docker").descriptor.custody_tier == "operator_host"
    metrics = [{"name": "score", "path": "data.json", "json_pointer": "/score"}]
    campaign = world.campaign(env.spec(stages=[stage_spec(env, "s1", metrics=metrics)]))
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])


# -- Salad without a policy naming it: refused at every step -------------------------------------


def _nothing_leased(world):
    assert not world.env.query("SELECT * FROM campaign_salad_attempts")
    assert not world.env.query("SELECT * FROM execution_grants WHERE status='active'")


def test_salad_is_refused_at_submit_under_a_policy_for_the_operators_tiers(tmp_path):
    world = SaladWorld(tmp_path)
    assert get_provider("salad").descriptor.custody_tier == "third_party_shared"
    add(world.env, world.env.snapshot_id, [ONE])
    _policy(world.env, ONE, BOTH_TIERS)
    with pytest.raises(LicensedInputRefused, match=LICENSED_INPUT_REFUSED) as refused:
        world.env.submit(spec=world.spec)
    assert refused.value.code == LICENSED_INPUT_REFUSED
    assert not world.env.query("SELECT * FROM campaigns")


def test_salad_is_refused_at_approve(tmp_path):
    world = SaladWorld(tmp_path)
    submitted = world.env.submit(spec=world.spec)
    add(world.env, world.env.snapshot_id, [ONE])
    with pytest.raises(Conflict, match=LICENSED_INPUT_REFUSED):
        world.env.approve(submitted)
    assert not world.env.query("SELECT * FROM campaign_approvals")


def test_salad_is_refused_at_reserve(tmp_path):
    world = SaladWorld(tmp_path)
    world.start()
    sourced = "SELECT source_id FROM campaign_salad_stages WHERE source_id IS NOT NULL"
    world.tick_until(lambda: world.row(sourced) is not None)
    # Licensed after approval, before the stage is reserved.
    add(world.env, world.env.snapshot_id, [ONE])
    world.assess_source()
    world.tick_until(lambda: bool(world.events(STAGE_REFUSED)))
    (event,) = world.events(STAGE_REFUSED)
    assert event["provider"] == "salad" and event["labels"] == [ONE]
    assert event["reason"].startswith(LICENSED_INPUT_REFUSED)
    _nothing_leased(world)


def test_salad_is_refused_an_input_ticket(tmp_path):
    state, _execution, owner, principal, grant, lease = _delivery(tmp_path)
    client = TestClient(create_app(state))
    operation = _operation(state, principal, lease)
    _bind_route(state, operation, "salad_container")
    install_trust({"salad": (DERIVED, [principal["id"]])})
    assert _issue(client, operation, lease).status_code == 201  # admitted while unlabelled
    with _connect(state / "tessera.sqlite3") as db:
        license_labels.add_snapshot_labels(
            db,
            {"id": owner["id"], "org_id": owner["org_id"]},
            grant["snapshot_id"],
            [ONE],
            utc_now(),
        )
    refused = _issue(client, operation, lease)
    assert refused.status_code == 403 and LICENSED_INPUT_REFUSED in refused.json()["detail"]
    assert len(_ticket_events(state)) == 1


# -- what operator_dedicated requires of the provider -------------------------------------------


def test_operator_dedicated_requires_an_unbilled_provider_of_the_operators_own():
    dedicated = worker._descriptor(RENTED, "worker-1", custody_tier="operator_dedicated")
    assert dedicated.custody_tier == "operator_dedicated"
    assert dedicated.third_party is False and dedicated.billable is False
    with pytest.raises(ValueError, match="contradicts third_party=True"):
        dataclasses.replace(dedicated, third_party=True)
    with pytest.raises(ValueError, match="requires billable=False"):
        dataclasses.replace(dedicated, billable=True)
    with pytest.raises(ValueError, match="custody_tier must be one of"):
        dataclasses.replace(dedicated, custody_tier="operator_cloud")


def test_an_unset_tier_follows_third_party():
    own = worker._descriptor("lab-box", "worker-1")
    assert own.custody_tier == "operator_host"
    assert dataclasses.replace(own, third_party=True).custody_tier == "third_party_shared"
    # Set explicitly, it is checked instead of derived again.
    explicit = worker._descriptor("lab-box", "worker-1", custody_tier="operator_host")
    with pytest.raises(ValueError, match="contradicts"):
        dataclasses.replace(explicit, third_party=True)


def test_the_operator_file_names_only_operator_tiers():
    entry = {"id": RENTED, "worker_principal_id": "worker-1"}
    worker.register_from_config({"self_hosted": [entry | {"custody_tier": "operator_dedicated"}]})
    assert provider_trust.custody_tier_of(RENTED) == "operator_dedicated"
    assert provider_trust.custody_tier_of("not-registered") is None
    with pytest.raises(ValidationError):
        worker.register_from_config(
            {"self_hosted": [entry | {"custody_tier": "third_party_shared"}]}
        )
    # Unset, the stored entry keeps its earlier shape.
    assert "custody_tier" not in worker.SelfHostedInstance.model_validate(entry).model_dump()


# -- a rented machine and its policies ----------------------------------------------------------


def test_a_dedicated_machine_is_refused_until_every_label_has_an_approved_policy(rented):
    env = rented.env
    add(env, env.snapshot_id, [ONE, TWO])

    def refused():
        with pytest.raises(LicensedInputRefused, match=LICENSED_TIER_REFUSED) as error:
            env.submit(spec=_rented_spec(rented))
        assert error.value.code == LICENSED_TIER_REFUSED
        with _connect(env.state / "tessera.sqlite3") as db:
            with pytest.raises(LicensedSnapshotRefused) as ticket:
                provider_trust.provider_admits(db, RENTED, env.worker["id"], env.snapshot_id)
        assert ticket.value.code == LICENSED_TIER_REFUSED

    refused()  # no policy at all
    _policy(env, ONE)
    _policy(env, TWO)
    refused()  # approved, but naming no tier: the operator's own host only
    _policy(env, ONE, BOTH_TIERS)
    refused()  # one of the two labels
    _policy(env, TWO, BOTH_TIERS, status="proposed")
    refused()  # proposed is not approved
    _policy(env, TWO, BOTH_TIERS, org_id="org_other")
    refused()  # another organization's approval

    _policy(env, TWO, BOTH_TIERS)
    with _connect(env.state / "tessera.sqlite3") as db:
        provider_trust.provider_admits(db, RENTED, env.worker["id"], env.snapshot_id)
    campaign = rented.campaign(_rented_spec(rented))
    rented.tick_all(campaign["id"])
    assert rented.status(campaign["id"]) == "succeeded", dump(rented, campaign["id"])


def test_a_policy_revoked_after_approval_stops_the_reservation(rented):
    env = rented.env
    add(env, env.snapshot_id, [ONE])
    _policy(env, ONE, BOTH_TIERS)
    rented.campaign(_rented_spec(rented))
    # The policy API revokes the approved row itself; it adds no version.
    env.execute(
        "UPDATE storage_licence_policies SET status='revoked', revoked_at=?, revoked_by=? "
        "WHERE org_id=? AND licence_label=? AND status='approved'",
        utc_now(),
        env.owner["id"],
        env.owner["org_id"],
        ONE,
    )
    rented.tick_until(lambda: bool(rented.events_of(STAGE_REFUSED)), worker=False)
    (event,) = rented.events_of(STAGE_REFUSED)
    assert event["payload"]["labels"] == [ONE]
    assert event["payload"]["reason"].startswith(LICENSED_TIER_REFUSED)
    assert not env.query("SELECT * FROM execution_grants WHERE status='active'")


# -- the policy itself --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tiers",
    [
        ["operator_dedicated"],  # it may add a tier, never take operator_host away
        [],
        ["operator_host", "operator_host"],
        ["third_party_shared"],
        ["operator_dedicated", "third_party_shared"],
        ["operator_host", "operator_cloud"],
    ],
)
def test_a_policy_must_keep_operator_host(tmp_path, tiers):
    with pytest.raises(ValidationError):
        LicencePolicy.model_validate(POLICY | {"compute_tiers": tiers})
    env, client, _owner = _world(tmp_path)
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    body = POLICY | {"compute_tiers": tiers}
    assert _post(client, "/data/licence-policies", body, proposer, "p1").status_code == 422
    assert not env.query("SELECT * FROM storage_licence_policies")


def test_a_stored_policy_without_operator_host_allows_no_tier(rented):
    env = rented.env
    _policy(env, ONE, ["operator_dedicated"])
    with _connect(env.state / "tessera.sqlite3") as db:
        for tier in BOTH_TIERS:
            assert policy_allows_tier(db, ONE, tier, env.owner["org_id"]) is False


def test_an_unset_compute_tiers_keeps_the_stored_policy_shape(tmp_path):
    env, client, _owner = _world(tmp_path)
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    plain = _post(client, "/data/licence-policies", POLICY, proposer, "p1")
    assert plain.status_code == 201 and plain.json()["policy"] == POLICY
    tiered = POLICY | {"compute_tiers": BOTH_TIERS}
    stored = _post(client, "/data/licence-policies", tiered, proposer, "p2")
    assert stored.status_code == 201 and stored.json()["policy"] == tiered
