"""Licensed inputs on shared third-party compute, by the owner's policy only (ADR 0358).

``third_party_shared`` (Salad) is refused unless every licensed label has an owner-approved licence
policy naming that tier. Then it is admitted at submit, approve, placement, reserve, lease, retry,
ticket issue, every pull and route admission, and refused again once a policy is gone. Fakes only;
no Salad call; generic labels.
"""

# ruff: noqa: F811 - the imported fixtures are autouse or used by name
from __future__ import annotations

import json

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_custody_tiers import BOTH_TIERS, ONE, STAGE_REFUSED, TWO, _nothing_leased, _policy
from test_data_class import _selection_for
from test_heavy_stage_remote_candidate import GIB, _configure, _reset  # noqa: F401
from test_input_delivery import _delivery
from test_license_labels import add, extra_snapshot, snap, spec_of, stage, up
from test_licensed_admission import (
    POLICY,
    REQUEST,
    _agent,
    _decide,
    _post,
    _profile,
    _world,
)
from test_licensed_inputs import _db, _declare_cut, _on, _scope
from test_provider_inputs import _issue, _operation
from test_provider_inputs_trust import DENIED, _bind_route
from test_salad_interruption_retry import interrupted
from test_salad_interruption_retry import stage as retried_stage
from test_salad_stage_adapter import NEAR, cpu_world, near  # noqa: F401
from test_salad_stage_adapter import spec_of as salad_spec_of

from tessera_control import license_labels, licensed_inputs, provider_trust
from tessera_control.campaign_store import CampaignStore, LicenseRefused
from tessera_control.data_class import DataClassRefused, admit_provider_input
from tessera_control.licensed_admission import LicensedAdmissionRefused, evaluate
from tessera_control.licensed_inputs import (
    LICENSED_INPUT_REFUSED,
    LICENSED_TIER_REFUSED,
    LicensedInputRefused,
    LicensedSnapshotRefused,
    require_snapshot_allowed,
    require_stage_allowed,
)
from tessera_control.provider_trust import install_policy, policy_from_document, record_policy
from tessera_control.salad_workload_admission import check_workload_admission
from tessera_control.store import _connect, utc_now

SHARED = ["operator_host", "third_party_shared"]
EVERY = [*BOTH_TIERS, "third_party_shared"]


def _trust(state, principals, labels=(ONE, TWO), local=None):
    """Salad may receive these licence labels by the trust setting, which the licence policy does
    not replace (ADR 0113)."""
    allowed = {"allowed_license_labels": ["unlabelled", *labels]}
    providers = {
        "salad": {"data_classes": ["public"], "worker_principal_ids": principals, **allowed}
    }
    if local is not None:
        providers[NEAR] = {"data_classes": ["public"], "worker_principal_ids": [local], **allowed}
    policy = policy_from_document(
        {"schema": "tessera.provider-trust.v1", "providers": providers}, "file"
    )
    install_policy(policy)
    with _connect(state / "tessera.sqlite3") as db:
        record_policy(db, policy, "operator", utc_now())


def _revoke(env, label):
    env.execute(
        "UPDATE storage_licence_policies SET status='revoked', revoked_at=?, revoked_by=? "
        "WHERE licence_label=? AND status='approved'",
        utc_now(),
        env.owner["id"],
        label,
    )


@pytest.fixture
def world(tmp_path):
    made = SaladWorld(tmp_path)
    _trust(made.env.state, [made.env.worker["id"]])
    return made


@pytest.fixture
def env(world):
    return world.env


def _refused(env, provider="salad", code=LICENSED_INPUT_REFUSED):
    with _db(env) as db, pytest.raises(LicensedSnapshotRefused) as refused:
        provider_trust.provider_admits(db, provider, env.worker["id"], env.snapshot_id)
    assert refused.value.code == code and str(refused.value).startswith(code)
    return str(refused.value)


def _admitted(env):
    with _db(env) as db:
        provider_trust.provider_admits(db, "salad", env.worker["id"], env.snapshot_id)


# -- refused by default, and by anything short of full cover ------------------------------------


@pytest.mark.parametrize("tiers", ["no policy", None, ["operator_host"], BOTH_TIERS])
def test_shared_compute_is_refused_without_a_policy_that_names_it(world, tiers):
    add(world.env, world.env.snapshot_id, [ONE])
    if tiers != "no policy":
        _policy(world.env, ONE, tiers)
    text = _refused(world.env)
    assert "naming third_party_shared in compute_tiers" in text
    with pytest.raises(LicensedInputRefused, match=LICENSED_INPUT_REFUSED) as refused:
        world.env.submit(spec=world.spec)
    assert refused.value.code == LICENSED_INPUT_REFUSED
    assert not world.env.query("SELECT * FROM campaigns")


def test_every_label_needs_its_own_approved_policy(env):
    add(env, env.snapshot_id, [ONE, TWO])
    _policy(env, ONE, SHARED)
    _refused(env)
    _policy(env, TWO, BOTH_TIERS)
    _refused(env)
    _policy(env, TWO, SHARED, status="proposed")
    _refused(env)
    _policy(env, TWO, SHARED, org_id="org_other")
    _refused(env)
    _policy(env, TWO, SHARED)
    _admitted(env)


def test_an_unknown_lineage_is_refused_whatever_policy_is_on_record(env):
    """The policy API refuses the reserved label; a row written past it admits nothing either."""
    unknown = license_labels.UNKNOWN_LINEAGE
    _declare_cut(env, env.snapshot_id, [ONE, None])  # a source without a readable label
    _policy(env, ONE, EVERY)
    _refused(env)
    _policy(env, unknown, EVERY)
    _refused(env)
    with _db(env) as db:
        org = env.owner["org_id"]
        for labels in ([unknown], [ONE, unknown], []):
            assert not licensed_inputs.provider_may_receive_licensed(
                "salad", labels, connection=db, org_id=org
            )
        for missing in ({"connection": db}, {"org_id": org}, {}):  # cannot be shown: refused
            assert not licensed_inputs.provider_may_receive_licensed("salad", [ONE], **missing)


def test_an_unregistered_provider_is_refused_whatever_the_policy_says(env):
    add(env, env.snapshot_id, [ONE])
    _policy(env, ONE, EVERY)
    assert "is not registered" in _refused(env, "not-registered")
    with _db(env) as db, pytest.raises(LicensedSnapshotRefused):
        require_snapshot_allowed(db, None, env.snapshot_id)


def test_naming_shared_compute_does_not_admit_a_dedicated_machine(env):
    from test_custody_tiers import RENTED, _rented_entry

    from tessera_control import campaign_provider_worker

    campaign_provider_worker.register_from_config({"self_hosted": [_rented_entry(env)]})
    add(env, env.snapshot_id, [ONE])
    _policy(env, ONE, SHARED)
    _admitted(env)
    _refused(env, RENTED, LICENSED_TIER_REFUSED)


def test_the_trust_setting_still_limits_what_the_policy_admits(world):
    """The policy is not a substitute for the provider's licence-label allowlist (ADR 0113)."""
    add(world.env, world.env.snapshot_id, [ONE])
    _policy(world.env, ONE, SHARED)
    _trust(world.env.state, [world.env.worker["id"]], labels=())
    with pytest.raises(LicenseRefused) as refused:
        world.env.submit(spec=world.spec)
    assert not isinstance(refused.value, LicensedInputRefused)


def _not_listed(error):
    """The ordinary ADR 0113 refusal: provider and label named, none of the licensed codes."""
    text = str(error)
    assert not isinstance(error, (LicensedInputRefused, LicensedSnapshotRefused))
    assert LICENSED_INPUT_REFUSED not in text and LICENSED_TIER_REFUSED not in text
    assert f"not allowed: ['{ONE}']" in text
    return text


def _snapshot_not_listed(env, provider="salad"):
    with _db(env) as db, pytest.raises(DataClassRefused) as refused:
        provider_trust.provider_admits(db, provider, env.worker["id"], env.snapshot_id)
    assert repr(provider) in _not_listed(refused.value)


def test_a_label_only_the_cut_declares_must_be_in_the_trust_allowlist(world):
    env = world.env
    _declare_cut(env, env.snapshot_id, [ONE])
    assert not env.query("SELECT * FROM snapshot_license_labels")
    _policy(env, ONE, SHARED)
    _trust(env.state, [env.worker["id"]], labels=(TWO,))
    _snapshot_not_listed(env)
    with pytest.raises(LicenseRefused) as refused:
        env.submit(spec=world.spec)
    _not_listed(refused.value)
    assert refused.value.labels == [ONE] and not env.query("SELECT * FROM campaigns")
    _trust(env.state, [env.worker["id"]], labels=(ONE,))
    _admitted(env)
    env.submit(spec=world.spec)
    assert len(env.query("SELECT * FROM campaigns")) == 1


@pytest.mark.parametrize("declared", [False, True])
def test_workload_routes_need_the_label_in_the_trust_allowlist(env, declared):
    (_declare_cut if declared else add)(env, env.snapshot_id, [ONE])
    _policy(env, ONE, SHARED)
    selection = _selection_for(env.snapshot_digest)

    def admit(db):
        return admit_provider_input(db, "salad_container", env.snapshot_id, env.worker["id"])

    def check(db):
        return check_workload_admission(db, env.project["id"], selection, env.worker["id"])

    _trust(env.state, [env.worker["id"]], labels=())
    for call in (admit, check):
        with _db(env) as db, pytest.raises(DataClassRefused) as refused:
            call(db)
        _not_listed(refused.value)
    _trust(env.state, [env.worker["id"]], labels=(ONE,))
    with _db(env) as db:
        admit(db)
        assert check(db)["provider_id"] == "salad"


def test_a_dedicated_machine_needs_the_label_in_its_trust_allowlist(tmp_path):
    from campaign_runner_harness import World
    from test_custody_tiers import RENTED, _rented_entry, _rented_spec

    from tessera_control import campaign_provider_worker

    rented = World(tmp_path)
    env = rented.env
    campaign_provider_worker.register_from_config({"self_hosted": [_rented_entry(env)]})
    _declare_cut(env, env.snapshot_id, [ONE])
    _policy(env, ONE, BOTH_TIERS)

    def trust(**entry):
        listed = {"data_classes": ["public", "private_derived"]}
        listed |= {"worker_principal_ids": [env.worker["id"]], **entry}
        document = {"schema": "tessera.provider-trust.v1", "providers": {RENTED: listed}}
        install_policy(policy_from_document(document, "file"))

    def admitted():
        with _db(env) as db:
            provider_trust.provider_admits(db, RENTED, env.worker["id"], env.snapshot_id)

    trust(allowed_license_labels=["unlabelled"])
    _snapshot_not_listed(env, RENTED)
    with pytest.raises(LicenseRefused) as refused:
        env.submit(spec=_rented_spec(rented))
    _not_listed(refused.value)
    trust(allowed_license_labels=["unlabelled", ONE])
    admitted()
    env.submit(spec=_rented_spec(rented))
    trust()  # listed without the key: the operator's own capacity is not limited by label
    admitted()


def test_an_unreadable_trust_setting_or_label_refuses_and_a_busy_database_does_not(
    env, monkeypatch
):
    import sqlite3

    add(env, env.snapshot_id, [ONE])
    _policy(env, ONE, SHARED)
    spec = _on(spec_of(env, [stage("s1", [snap(env, "a", env.snapshot_id)])]), "s1", "salad")

    def outcomes(error):
        with _db(env) as db, pytest.raises(error):
            require_snapshot_allowed(db, "salad", env.snapshot_id)
        stage_error = LicenseRefused if error is DataClassRefused else error
        with _db(env) as db, pytest.raises(stage_error):
            require_stage_allowed(db, spec.stage("s1"), spec, _scope(env))

    for module, name in ((provider_trust, "current_policy"), (license_labels, "snapshot_labels")):
        for raised, expected in (
            (ValueError("unreadable"), DataClassRefused),
            (sqlite3.OperationalError("database is locked"), sqlite3.OperationalError),
        ):

            def fail(*_args, _raised=raised, **_kwargs):
                raise _raised

            with monkeypatch.context() as patch:
                patch.setattr(module, name, fail)
                outcomes(expected)
    with _db(env) as db:
        require_snapshot_allowed(db, "salad", env.snapshot_id)


@pytest.mark.parametrize(
    "tiers",
    [
        "third_party_shared",
        "operator_host third_party_shared",
        ["third_party_shared"],
        ["operator_host", "Third_Party_Shared"],
        {"operator_host": True, "third_party_shared": True},
        "digest mismatch",
    ],
)
def test_a_malformed_stored_policy_admits_nothing_on_shared_compute(world, tiers):
    """Rows the policy API never accepts, written past it."""
    env = world.env
    add(env, env.snapshot_id, [ONE])
    if tiers == "digest mismatch":
        _policy(env, ONE, BOTH_TIERS)
        (row,) = env.query("SELECT policy_json FROM storage_licence_policies")
        edited = json.dumps(json.loads(row[0]) | {"compute_tiers": SHARED})
        env.execute("UPDATE storage_licence_policies SET policy_json=?", edited)
        (row,) = env.query("SELECT policy_json FROM storage_licence_policies")
        assert json.loads(row[0])["compute_tiers"] == SHARED
    else:
        _policy(env, ONE, tiers)
    _refused(env)
    with pytest.raises(LicensedInputRefused):
        env.submit(spec=world.spec)


# -- admitted under full cover, step by step ----------------------------------------------------


def test_a_covered_campaign_is_submitted_approved_reserved_and_leased(world):
    add(world.env, world.env.snapshot_id, [ONE, TWO])
    _policy(world.env, ONE, SHARED)
    _policy(world.env, TWO, EVERY)
    world.to_awaiting_review()
    assert world.salad()["lease_id"] and not world.events(STAGE_REFUSED)


@pytest.mark.parametrize("revoked", [True, False])
def test_a_policy_revoked_or_narrowed_after_approval_stops_the_reservation(world, revoked):
    add(world.env, world.env.snapshot_id, [ONE])
    _policy(world.env, ONE, SHARED)
    world.start()
    sourced = "SELECT source_id FROM campaign_salad_stages WHERE source_id IS NOT NULL"
    world.tick_until(lambda: world.row(sourced) is not None)
    if revoked:
        _revoke(world.env, ONE)
    else:
        _policy(world.env, ONE, BOTH_TIERS)
    world.assess_source()
    world.tick_until(lambda: bool(world.events(STAGE_REFUSED)))
    (event,) = world.events(STAGE_REFUSED)
    assert event["labels"] == [ONE] and event["reason"].startswith(LICENSED_INPUT_REFUSED)
    _nothing_leased(world)


@pytest.mark.parametrize("revoked", [False, True])
def test_a_retry_is_admitted_again_under_the_policy_in_force(tmp_path, revoked):
    world = SaladWorld(tmp_path, stages=lambda env: [retried_stage(env)])
    _trust(world.env.state, [world.env.worker["id"]])
    add(world.env, world.env.snapshot_id, [ONE])
    _policy(world.env, ONE, SHARED)
    interrupted(world)
    if revoked:
        _revoke(world.env, ONE)
        world.tick_until(lambda: world.status() == "failed")
        assert "input_not_admitted" in world.row("SELECT stop_reason FROM campaigns")[0]
    else:
        world.tick_until(lambda: world.attempt()["attempt"] == 2)
    grants = world.env.query("SELECT DISTINCT grant_id FROM campaign_stage_attempts "
                             "WHERE grant_id IS NOT NULL")  # fmt: skip
    assert len(grants) == (1 if revoked else 2)


@pytest.mark.parametrize("covered", [True, False])
def test_placement_uses_salad_only_when_the_policy_covers_it(tmp_path, near, covered):
    _configure()
    world = cpu_world(tmp_path, near, slots=1)
    _trust(world.env.state, [world.env.worker["id"]], local=near.principal["id"])
    world.spec = salad_spec_of(world, memory_bytes=2 * GIB)  # heavy: Salad goes first
    add(world.env, world.env.snapshot_id, [ONE])
    _policy(world.env, ONE, SHARED)
    world.start()
    if not covered:
        _revoke(world.env, ONE)
    world.tick_until(lambda: bool(world.events("campaign.stage_placed")))
    (placed,) = world.events("campaign.stage_placed")
    assert placed["provider_id"] == ("salad" if covered else NEAR)
    skips = [s for s in placed["skipped"] if s["provider_id"] == "salad"]
    assert [s["reason"] for s in skips] == ([] if covered else ["license_label"])


def test_the_policy_covers_what_is_derived_from_the_data(env):
    other = extra_snapshot(env)
    _declare_cut(env, other, [ONE])
    spec = spec_of(env, [stage("s1", [snap(env, "a", other)]), stage("s2", [up("one", "s1")])])
    spec = _on(spec, "s2", "salad")
    with _db(env) as db, pytest.raises(LicensedInputRefused) as refused:
        CampaignStore.check_stage_inputs(db, spec.stage("s2"), None, spec=spec, scope=_scope(env))
    assert refused.value.labels == [ONE]
    _policy(env, ONE, SHARED)
    with _db(env) as db:
        require_stage_allowed(db, spec.stage("s2"), spec, _scope(env))


def test_without_a_scope_the_organization_comes_from_the_snapshot(env):
    add(env, env.snapshot_id, [ONE])
    spec = _on(spec_of(env, [stage("s1", [snap(env, "a", env.snapshot_id)])]), "s1", "salad")
    _policy(env, ONE, SHARED, org_id="org_other")
    with _db(env) as db, pytest.raises(LicensedInputRefused):
        require_stage_allowed(db, spec.stage("s1"), None, None)
    _policy(env, ONE, SHARED)
    with _db(env) as db:
        require_stage_allowed(db, spec.stage("s1"), None, None)


def test_tickets_are_issued_and_every_pull_checks_the_policy_again(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from tessera_control.api import create_app

    state, _execution, owner, principal, grant, lease = _delivery(tmp_path)
    client = TestClient(create_app(state))
    operation = _operation(state, principal, lease)
    _bind_route(state, operation, "salad_container")
    _trust(state, [principal["id"]])

    def query(sql, *args):
        with _connect(state / "tessera.sqlite3") as db:
            return db.execute(sql, args).fetchall()

    env = SimpleNamespace(owner=owner, query=query, execute=query, state=state)
    add(env, grant["snapshot_id"], [ONE])
    refused = _issue(client, operation, lease)
    assert refused.status_code == 403 and LICENSED_INPUT_REFUSED in refused.json()["detail"]

    _policy(env, ONE, SHARED)
    issued = _issue(client, operation, lease)
    assert issued.status_code == 201, issued.text
    headers = {"Authorization": "Ticket " + issued.json()["token"]}
    assert client.get("/provider-inputs/manifest", headers=headers).status_code == 200
    # A label only the cut declares is held to the trust allowlist on both as well. Declared by a
    # patch: the delivered snapshot's retained files must stay as recorded.
    monkeypatch.setattr(licensed_inputs, "cut_source_labels", lambda *_: frozenset({TWO}))
    _policy(env, TWO, SHARED)
    _trust(state, [principal["id"]], labels=(ONE,))
    denied = client.get("/provider-inputs/manifest", headers=headers)
    assert denied.status_code == 401 and denied.json() == DENIED
    unlisted = _issue(client, operation, lease)
    assert unlisted.status_code == 403
    assert f"not allowed: ['{TWO}']" in unlisted.json()["detail"]
    _trust(state, [principal["id"]])
    assert client.get("/provider-inputs/manifest", headers=headers).status_code == 200
    _revoke(env, ONE)
    denied = client.get("/provider-inputs/manifest", headers=headers)
    assert denied.status_code == 401 and denied.json() == DENIED
    assert _issue(client, operation, lease).status_code == 403


def test_workload_routes_are_admitted_under_the_policy(env):
    add(env, env.snapshot_id, [ONE])
    selection = _selection_for(env.snapshot_digest)

    def check():
        with _db(env) as db:
            for target in ("salad_container", "salad_inference"):
                admit_provider_input(db, target, env.snapshot_id, env.worker["id"])
            return check_workload_admission(db, env.project["id"], selection, env.worker["id"])

    with pytest.raises(LicensedSnapshotRefused, match=LICENSED_INPUT_REFUSED):
        check()
    with _db(env) as db, pytest.raises(LicensedSnapshotRefused):
        check_workload_admission(db, env.project["id"], selection, env.worker["id"])
    _policy(env, ONE, SHARED)
    assert check()["provider_id"] == "salad"
    _revoke(env, ONE)
    with _db(env) as db, pytest.raises(LicensedSnapshotRefused):
        check_workload_admission(db, env.project["id"], selection, env.worker["id"])


# -- the owner's decision, through the API ------------------------------------------------------


def test_the_owner_opts_in_and_out_through_the_policy_api(tmp_path):
    env, client, owner = _world(tmp_path)
    _trust(env.state, [env.worker["id"]])
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    add(env, env.snapshot_id, [ONE])

    def propose(tiers, key):
        body = POLICY | {"licence_label": ONE, "compute_tiers": tiers}
        made = _post(client, "/data/licence-policies", body, proposer, key)
        assert made.status_code == 201, made.text
        assert made.json()["policy"] == body
        return made.json()

    row = propose(SHARED, "p1")
    assert _decide(client, row, "approve", proposer, "a0").status_code == 403
    _refused(env)
    assert _decide(client, row, "approve", owner, "a1").status_code == 200
    _admitted(env)
    narrower = propose(BOTH_TIERS, "p2")
    _admitted(env)  # only proposed: the approved version still stands
    assert _decide(client, narrower, "approve", owner, "a2").status_code == 200
    _refused(env)
    wider = propose(EVERY, "p3")
    assert _decide(client, wider, "approve", owner, "a3").status_code == 200
    _admitted(env)
    assert _decide(client, wider, "revoke", owner, "r1").status_code == 200
    _refused(env)


# -- storage placement is not loosened ----------------------------------------------------------


@pytest.mark.parametrize(
    ("destination", "code"),
    [
        ({"audience": "public"}, "destination_shared_or_public"),
        ({"audience": "shared"}, "destination_shared_or_public"),
        ({"cloud": "salad"}, "destination_salad"),
        ({"endpoint_host": "storage.salad.example"}, "destination_salad"),
    ],
)
def test_a_shared_compute_policy_opens_no_storage_destination(destination, code):
    with pytest.raises(LicensedAdmissionRefused) as refused:
        evaluate(REQUEST, POLICY | {"compute_tiers": EVERY}, _profile(**destination), set())
    assert refused.value.code == code
