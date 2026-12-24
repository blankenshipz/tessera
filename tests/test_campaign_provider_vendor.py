"""The compute vendor route provider, from the operator file to a settled campaign receipt.

No vendor is contacted. The lifecycle tests drive the real runner, stores, launch ledger and
watchdog against an in-memory vendor (``vendor_campaign_fixture``).
"""

from __future__ import annotations

import dataclasses
import json
import threading
from datetime import timedelta

import pytest
from campaign_runner_harness import admit
from test_campaign_models_v2 import _spec2
from test_license_labels import add
from vendor_campaign_fixture import (  # noqa: F401
    CONTROL_URL,
    CREDENTIAL,
    POD,
    AppFreeWorld,
    VendorWorld,
    entry,
    provider_of,
    registry,
    shared,
    vendor_stage,
)

from tessera_control import campaign_provider_vendor as vendor_module
from tessera_control import campaign_providers as cp
from tessera_control.campaign_models import normalize, parse_spec
from tessera_control.campaign_placement import _check
from tessera_control.campaign_provider_vendor import (
    ENV_GRANT_ID,
    ENV_WORKER_CREDENTIAL,
    LAUNCH_REFUSED,
    NOT_CONFIGURED,
    PLACEABLE_VENDORS,
    UNPLACEABLE_VENDORS,
    VENDOR_ROUTE_KIND,
    VENDOR_RUNTIME,
    VendorRouteProvider,
    register_from_config,
    unplaceable_reason,
)
from tessera_control.campaign_provider_worker import ProvidersFile
from tessera_control.campaign_receipts import build_receipt
from tessera_control.campaign_slot_reclaim import UNLEASED_RELEASE_KINDS
from tessera_control.compute_vendor_fixture import ScriptedFailure
from tessera_control.compute_vendor_ledger import CLEANUP_PENDING, LAUNCHED, SETTLED
from tessera_control.compute_vendors import (
    BUILTIN_VENDOR_MODULES,
    VendorUnavailable,
    parse_utc,
    vendor_class,
)
from tessera_control.licensed_inputs import LicensedInputRefused, provider_may_receive_licensed
from tessera_control.provider_trust import custody_tier_of
from tessera_control.store import Conflict, StoreError, _connect

PLUGIN = "tessera_control.campaign_provider_vendor"
NO_EXIT_CODE = "vendor_reports_no_exit_code"
NO_BILL = "vendor_reports_no_billed_cost"
REFUSED = [("vast", NO_EXIT_CODE), ("lambda", NO_EXIT_CODE), ("modal", NO_BILL)]


def _register_all(world):
    worker = world.env.worker["id"]
    vendors = [entry(f"{vendor}-gpu", vendor, worker) for vendor, _ in REFUSED]
    register_from_config({"providers": [entry(worker=worker), *vendors]})
    world.env.trust(provider=POD)
    return world


@pytest.fixture
def world(tmp_path):
    return _register_all(AppFreeWorld(tmp_path))


@pytest.fixture
def read_world(shared, tmp_path_factory):  # noqa: F811
    """One world for every test that only checks or refuses a stage."""
    if "world" not in shared:
        shared["world"] = AppFreeWorld(tmp_path_factory.mktemp("read"))
    return _register_all(shared["world"])


# -- descriptor ---------------------------------------------------------------------------------


def test_the_descriptor_is_a_billable_third_party_route():
    provider = provider_of()
    d = cp.validate_provider(provider)
    assert d.kind == VENDOR_ROUTE_KIND == "vendor_route"
    assert d.target == "vendor_runpod" and d.worker_principal_id == "worker-1"
    assert d.billable is True and d.third_party is True
    assert d.runtimes == {VENDOR_RUNTIME}
    assert isinstance(provider, cp.ComputeProvider)


@pytest.mark.parametrize("changes", [{"target": None}, {"third_party": False}, {"kind": "Bad"}])
def test_a_contradictory_descriptor_is_refused(changes):
    with pytest.raises(ValueError):
        cp.validate_descriptor(dataclasses.replace(provider_of().descriptor, **changes))


def test_another_kind_is_not_a_vendor_provider():
    with pytest.raises(ValueError, match="vendor_route"):
        VendorRouteProvider(cp.get_provider("local-docker").descriptor, "runpod")


def test_it_is_not_a_built_in_provider_or_kind():
    assert PLUGIN not in cp.BUILTIN_MODULES
    assert VENDOR_ROUTE_KIND not in cp.KNOWN_KINDS


# -- registration -------------------------------------------------------------------------------


def test_the_operator_file_registers_every_configured_instance():
    section = {"providers": [entry(), entry("vast-gpu", "vast", "worker-2")]}
    document = {"plugins": {PLUGIN: section}}
    assert ProvidersFile.model_validate(document).plugins == {PLUGIN: section}
    cp.configure_providers(document)
    assert cp.get_provider(POD).vendor_id == "runpod"
    assert cp.get_provider("vast-gpu").descriptor.worker_principal_id == "worker-2"
    assert cp.plugin_of(POD) == PLUGIN
    # The file is read again at every start: the same ids are replaced, not refused.
    cp.load_plugin(PLUGIN, {"providers": [entry(worker="worker-3")]})
    assert cp.get_provider(POD).descriptor.worker_principal_id == "worker-3"


def test_without_the_plugin_no_vendor_provider_exists():
    cp.configure_providers(None)
    assert not [
        pid for pid in cp.provider_ids() if cp.get_provider(pid).descriptor.kind == "vendor_route"
    ]


@pytest.mark.parametrize(
    ("section", "where"),
    [
        (None, "the section"),
        ({}, "providers"),
        ({"providers": []}, "providers"),
        ({"providers": [entry("Bad_ID")]}, "providers.0.id"),
        ({"providers": [entry(vendor="acme")]}, "providers.0.vendor"),
        ({"providers": [entry(worker="")]}, "providers.0.worker_principal_id"),
        ({"providers": [entry(), entry()]}, "unique"),
        ({"providers": [entry(custody_tier="operator_dedicated")]}, "unknown key"),
    ],
)
def test_an_invalid_section_registers_nothing(section, where):
    before = cp.provider_ids()
    with pytest.raises(ValueError, match=where):
        cp.load_plugin(PLUGIN, section)
    assert cp.provider_ids() == before


def test_a_refused_section_never_repeats_what_it_held():
    with pytest.raises(ValueError) as refused:
        register_from_config({"providers": [entry(**{"sk-key": "sk-value"})]})
    assert "sk-" not in str(refused.value)


def test_an_id_another_provider_holds_is_refused_and_registers_nothing():
    before = cp.get_provider("local-docker")
    with pytest.raises(ValueError, match="already registered"):
        cp.load_plugin(PLUGIN, {"providers": [entry(), entry("local-docker")]})
    assert cp.get_provider("local-docker") is before
    with pytest.raises(KeyError):
        cp.get_provider(POD)


# -- placement ----------------------------------------------------------------------------------


def test_the_decision_covers_every_vendor_and_agrees_with_the_manifests():
    assert set(BUILTIN_VENDOR_MODULES) == PLACEABLE_VENDORS | set(UNPLACEABLE_VENDORS)
    needed = {"native_deadline", "exit_code", "billed_cost"}
    capabilities = {v: vendor_class(v).manifest.capabilities for v in BUILTIN_VENDOR_MODULES}
    assert {v for v, found in capabilities.items() if needed <= found} == PLACEABLE_VENDORS
    for vendor, code in REFUSED:
        lacking = "exit_code" if code == NO_EXIT_CODE else "billed_cost"
        assert lacking not in capabilities[vendor]


def test_only_runpod_is_placeable():
    assert unplaceable_reason("runpod") is None
    for vendor, code in REFUSED:
        assert unplaceable_reason(vendor).startswith(code)
        assert provider_of(vendor).unplaceable_reason() == unplaceable_reason(vendor)
    assert unplaceable_reason("someone-new").startswith("vendor_not_admitted")


@pytest.mark.parametrize("vendor", sorted(BUILTIN_VENDOR_MODULES))
def test_every_instance_reports_remote_gpu_capacity(vendor):
    found = cp.placement_capability_of(provider_of(vendor), object())
    assert found == cp.PlacementCapability("remote", "gpu")


def _placement_skip(shared, world, provider_id):  # noqa: F811
    """What placement's own candidate check says, for a stage of an approved campaign."""
    if "campaign" not in shared:
        shared["campaign"] = world.campaign(_spec2(vendor_stage(world.env)))
    ctx = world.runner._load(shared["campaign"]["id"])
    base = ctx.spec.stage("a")
    stage = dataclasses.replace(base, provider=provider_id)
    return _check(world.runner, ctx, stage, stage, lambda _connection: False)


def test_placement_accepts_runpod(shared, read_world):  # noqa: F811
    assert _placement_skip(shared, read_world, POD) is None


@pytest.mark.parametrize(("vendor", "code"), REFUSED)
def test_placement_skips_an_unplaceable_vendor_with_the_reason(
    shared,  # noqa: F811
    read_world,
    vendor,
    code,
):
    skip = _placement_skip(shared, read_world, f"{vendor}-gpu")
    assert skip.reason == "provider_invalid" and code in skip.detail


@pytest.mark.parametrize(("vendor", "code"), REFUSED)
def test_submit_and_the_database_check_refuse_an_unplaceable_vendor(read_world, vendor, code):
    env, provider_id = read_world.env, f"{vendor}-gpu"
    before = len(env.query("SELECT * FROM campaigns"))
    with pytest.raises(StoreError, match=code):
        env.submit(spec=_spec2(vendor_stage(env, provider_id)))
    assert len(env.query("SELECT * FROM campaigns")) == before
    stage = normalize(parse_spec(_spec2(vendor_stage(env)))).stage("a")
    with _connect(env.state / "tessera.sqlite3") as db, pytest.raises(Conflict, match=code):
        cp.get_provider(provider_id).check_stage(db, env.project["id"], stage)


@pytest.mark.parametrize(
    ("extra", "match"),
    [
        ({"env": {"A": "b"}}, "env is not supported"),
        ({"scratch_bytes": 1024 * 1024}, "scratch_bytes is not supported"),
        ({"max_exposure_cents": 0}, "max_exposure_cents >= 1"),
        ({"provider_config": {"gpu": "x"}}, "takes no provider_config"),
        ({"grant_ttl_seconds": 120}, "grant_ttl_seconds must be at least"),
    ],
)
def test_a_stage_the_vendor_cannot_honour_is_refused(read_world, extra, match):
    with pytest.raises(StoreError, match=match):
        read_world.env.submit(spec=_spec2(vendor_stage(read_world.env, **extra)))


# -- licensed data ------------------------------------------------------------------------------


def test_a_vendor_is_shared_custody_and_never_receives_licensed_data(world):
    assert custody_tier_of(POD) == "third_party_shared"
    assert provider_may_receive_licensed(POD) is False
    add(world.env, world.env.snapshot_id, ["vendor-x"])
    with pytest.raises(LicensedInputRefused, match="licensed_input_refused"):
        world.env.submit(spec=_spec2(vendor_stage(world.env)))


# -- the execution section ----------------------------------------------------------------------


def _execution(directory="/srv/example", **changes):
    return {
        "vendors_file": f"{directory}/vendors.json",
        "ledger_path": f"{directory}/launches.sqlite",
        "receipts_path": f"{directory}/receipts",
        "control_url": CONTROL_URL,
        "worker_credential": {"source": "file", "path": f"{directory}/worker"},
        "gpu": {"vendor_gpu_id": "example-gpu"},
    } | changes


@pytest.mark.parametrize(
    ("changes", "where"),
    [
        ({"vendors_file": "vendors.json"}, "vendors_file"),
        ({"ledger_path": "/srv/a\x00b"}, "ledger_path"),
        ({"receipts_path": "/"}, "receipts_path"),
        ({"control_url": "http://control.example.test"}, "control_url"),
        ({"control_url": "https://user:sk-value@control.example.test"}, "control_url"),
        ({"gpu": {}}, "gpu"),
        ({"gpu": {"vendor_gpu_id": "example-gpu", "gpu_count": 0}}, "gpu.gpu_count"),
        ({"provisioning_allowance_seconds": 59}, "provisioning_allowance_seconds"),
        ({"provisioning_allowance_seconds": 901}, "provisioning_allowance_seconds"),
        ({"worker_credential": "sk-value"}, "worker_credential"),
        ({"api_key": "sk-value"}, "unknown key"),
    ],
)
def test_an_invalid_execution_section_is_refused_without_its_values(changes, where):
    section = {"providers": [entry(execution=_execution(**changes))]}
    with pytest.raises(ValueError, match=where) as refused:
        cp.load_plugin(PLUGIN, section)
    assert "sk-value" not in str(refused.value)
    assert POD not in cp.provider_ids()


def _private(path, text):
    path.write_text(text)
    path.chmod(0o600)


def test_the_execution_side_opens_only_when_a_stage_needs_it(tmp_path):
    tmp_path.chmod(0o700)
    limits = {"max_hourly_rate_cents": 100, "max_launch_cents": 50, "max_runtime_seconds": 3600}
    vendor = {
        "vendor": "runpod",
        "enabled": False,
        "credential": {"source": "file", "path": str(tmp_path / "vendor-key")},
        "limits": limits,
    }
    document = {"schema": "tessera.compute-vendors.v1", "vendors": [vendor]}
    cp.load_plugin(PLUGIN, {"providers": [entry(execution=_execution(str(tmp_path)))]})
    assert not list(tmp_path.iterdir())  # registration read and made nothing
    provider = cp.get_provider(POD)
    _private(tmp_path / "vendors.json", json.dumps(document))
    with pytest.raises(VendorUnavailable, match="not enabled"):
        provider._run()
    vendor["enabled"] = True
    _private(tmp_path / "vendors.json", json.dumps(document))
    run = provider._run()
    assert run is provider._run()
    assert run.ledger.path == tmp_path / "launches.sqlite" and not run.ledger.list_all()
    assert run.limits.max_launch_cents == 50
    _private(tmp_path / "worker", CREDENTIAL)
    assert run.worker_credential() == CREDENTIAL
    run.ledger.close()


# -- nothing is pretended -----------------------------------------------------------------------


def test_a_provider_without_an_execution_section_fails_before_anything_is_reserved(world):
    campaign = world.campaign(_spec2(vendor_stage(world.env)))
    for _ in range(5):
        world.runner.tick()
    assert world.attempts(campaign["id"]) == []
    assert not world.env.query("SELECT * FROM execution_grants WHERE status='active'")
    (failed,) = world.events_of("campaign.stage_failed")
    assert NOT_CONFIGURED in str(failed["payload"])


class _Grants:
    """Just enough of the runner for ``settle`` and ``observe``: the grant, and no event."""

    def __init__(self, grant):
        self.grant = grant

    def one(self, sql, params=()):
        return None if "FROM events" in sql else self.grant


def test_no_outcome_or_cost_is_invented():
    provider = provider_of()
    attempt = {"id": "a1", "grant_id": "g1", "exit_code": 0, "manifest_id": "m1"}
    assert provider.observe(_Grants(None), attempt).outcome == "unknown"
    for grant in (
        None,
        {"status": "active", "settlement_cents": None},
        {"status": "reconciled", "settlement_cents": None},
    ):
        with pytest.raises(cp.Waiting):
            provider.settle(_Grants(grant), attempt)
    human = provider.settle(_Grants({"status": "reconciled", "settlement_cents": 7}), attempt)
    assert (human.cents, human.basis, human.final) == (7, "human_reconcile", True)
    for call in (provider.advance, provider.cancel):
        with pytest.raises(cp.Waiting):
            call(_Grants(None), None, "a", attempt)
    assert provider.receipt_fields(_Grants(None), attempt) == {}


# -- the lifecycle ------------------------------------------------------------------------------


REMOVALS = {"stop_workload", "delete_workload"}


def _receipt_entry(world):
    with _connect(world.env.state / "tessera.sqlite3") as db:
        campaign = db.execute("SELECT * FROM campaigns WHERE id=?", (world.id,)).fetchone()
        receipt, _ = build_receipt(db, campaign, campaign["status"])
    (stage,) = receipt["stages"]
    return stage["attempts"][-1]


def test_a_stage_runs_on_runpod_and_settles_at_the_final_bill(tmp_path):
    world = VendorWorld(tmp_path, live=True).launched()

    # Launched: the watchdog has all it needs, with the deadline the vendor enforces too.
    row, (workload,) = world.launch, world.vendor.workloads.values()
    assert (row.state, row.external_id) == (LAUNCHED, workload.external_id)
    assert row.binding.deadline_at == workload.deadline
    assert row.binding.deadline < parse_utc(world.grant()["expires_at"])
    assert [open_row.token for open_row in world.ledger.list_open()] == [row.token]
    assert workload.env[ENV_GRANT_ID] == world.attempt["grant_id"]
    assert workload.env[ENV_WORKER_CREDENTIAL] == CREDENTIAL

    # Running, once the worker in the pod has the lease.
    world.lease()
    world.until(lambda: world.attempt["status"] == "running")

    # Exited with code 0, a confirmed exit and the outputs in custody.
    world.upload()
    world.confirm_exit()
    world.vendor.exit(0)
    world.until(lambda: world.attempt["status"] not in ("admitted", "running"))
    assert world.attempt["exit_code"] == 0 and world.attempt["manifest_id"]
    assert (world.launch.state, world.launch.reason) == (CLEANUP_PENDING, "exit_observed")

    # The runner removes nothing, and settles nothing while the workload may still exist.
    world.vendor.bill_cents, world.vendor.bill_final = 3, True
    world.tick(3)
    assert not REMOVALS & set(world.vendor.operations())
    assert "read_billing" not in world.vendor.operations()
    assert world.attempt["settled_cents"] is None

    # Gone, but the bill may still grow: the attempt waits.
    world.vendor.bill_final = False
    assert world.watchdog.run_once().clean and world.launch.state == SETTLED
    world.tick(3)
    assert "read_billing" in world.vendor.operations()
    assert world.attempt["settled_cents"] is None and world.status(world.id) == "running"

    world.vendor.bill_cents, world.vendor.bill_final = 4, True
    world.until(lambda: world.status(world.id) != "running")
    assert world.status(world.id) == "succeeded"
    assert world.attempt["settled_cents"] == 4
    assert world.attempt["settlement_basis"] == "provider_billed"
    assert world.vendor.operations().count("create_workload") == 1

    (seen,) = world.events_of(vendor_module.VENDOR_EXIT_EVENT)
    found = _receipt_entry(world)
    assert found["evidence_kind"] == "vendor_live_receipt"
    assert found["evidence_digest"] == seen["payload"]["receipt_digest"]
    assert found["vendor_receipt"]["launch_token"] == row.token
    assert found["settlement_final"] is True
    events = world.env.query("SELECT payload_json FROM events")
    assert not any(CREDENTIAL in event["payload_json"] for event in events)


def test_a_tick_never_waits_for_the_vendor_or_for_the_removal(tmp_path):
    """On the provider's real threads. A tick that waited would never get to ``release.set()``,
    so the vendor's answer would time out and ``answered`` would be false."""
    world = VendorWorld(tmp_path, submit=None)
    entered, release, answered = threading.Event(), threading.Event(), []
    read = world.vendor.observe

    def slow(external_id):
        entered.set()
        answered.append(release.wait(60))
        return read(external_id)

    def settle_calls():
        for call in list(world.provider._calls.values()):
            call.exception(timeout=60)

    def drive(done):
        for _ in range(60):
            if done():
                return
            world.tick()
            settle_calls()
        raise AssertionError(f"not reached: {dict(world.attempt)}")

    drive(lambda: bool(world.ledger.list_all()) and world.launch.state == LAUNCHED)
    world.vendor.observe = slow
    world.tick(3)
    assert entered.wait(60) and not answered  # three ticks returned; the vendor has not answered
    release.set()
    settle_calls()
    assert all(answered)
    world.vendor.observe = read

    # The removal fails: that is the watchdog's to repeat, and ticks go on without it.
    world.work(0)
    drive(lambda: world.launch.state == CLEANUP_PENDING)
    world.vendor.fail_next("stop", ScriptedFailure(status=500))
    world.vendor.fail_next("delete", ScriptedFailure(status=500))
    world.vendor.fail_next("delete", ScriptedFailure(status=500))
    assert world.watchdog.run_once().alert == "cleanup_incomplete"
    asked = len(world.vendor.requests)
    world.tick(3)
    settle_calls()
    assert not REMOVALS & set(world.vendor.operations()[asked:])
    assert world.launch.state == CLEANUP_PENDING and world.attempt["settled_cents"] is None
    assert world.watchdog.run_once().clean and world.launch.state == SETTLED


def test_a_dead_runner_leaves_the_deadline_to_the_watchdog(tmp_path):
    world = VendorWorld(tmp_path).launched()
    deadline = world.launch.binding.deadline
    assert world.watchdog.run_once().deadlines_enforced == 0
    assert world.launch.state == LAUNCHED
    world.watchdog._now = lambda: deadline + timedelta(seconds=1)
    world.watchdog._timing["now"] = world.watchdog._now
    assert world.watchdog.run_once().deadlines_enforced == 1
    assert world.launch.state == SETTLED
    assert [w.status for w in world.vendor.workloads.values()] == ["deleted"]


def test_a_failed_run_is_billed_and_its_synthetic_receipt_is_not_evidence(tmp_path):
    world = VendorWorld(tmp_path).launched()
    world.work(3, outputs=False)
    world.until(lambda: world.launch.state == CLEANUP_PENDING)
    assert world.attempt["exit_code"] == 3
    world.watchdog.run_once()
    world.vendor.bill_cents, world.vendor.bill_final = 2, True
    world.until(lambda: world.attempt["settled_cents"] is not None)
    assert (world.attempt["settled_cents"], world.attempt["settlement_basis"]) == (
        2,
        "provider_billed",
    )
    world.until(lambda: world.attempt["failure_class"] is not None)
    assert world.attempt["failure_class"] == "undeclared_exit_code"
    assert world.status(world.id) != "succeeded"
    found = _receipt_entry(world)
    assert found["vendor_receipt"]["evidence_class"] == "synthetic"
    assert found["evidence_kind"] is None


@pytest.mark.parametrize("case", ["unconfirmed", "no_exit_code", "no_outputs"])
def test_an_exit_that_proves_too_little_is_unknown(tmp_path, case):
    world = VendorWorld(tmp_path).launched()
    if case == "unconfirmed":
        world.vendor.exit(0)
    else:
        world.work(None if case == "no_exit_code" else 0, outputs=case != "no_outputs")
    world.until(lambda: world.launch.state == CLEANUP_PENDING)
    expected = "missing_manifest" if case == "no_outputs" else "observed_unknown"
    assert (world.attempt["status"], world.attempt["failure_class"]) == ("unknown", expected)
    assert world.status(world.id) != "succeeded" and world.attempt["settled_cents"] is None


def test_a_lost_create_answer_is_looked_up_and_never_created_again(tmp_path):
    world = VendorWorld(tmp_path)
    world.vendor.lose_next_create_reply = True
    world.launched()
    world.new_provider()  # the runner restarts as well
    world.tick(2)
    assert world.launch.state == LAUNCHED
    assert world.launch.external_id in world.vendor.workloads
    assert world.vendor.operations().count("create_workload") == 1


def test_a_refused_create_settles_at_zero(tmp_path):
    world = VendorWorld(tmp_path)
    world.vendor.fail_next("create", ScriptedFailure(status=400))
    world.until(lambda: bool(world.attempt) and world.attempt["status"] == "failed_permanent")
    assert world.launch.state == SETTLED
    world.tick(2)
    assert world.attempt["settled_cents"] is None  # its grant could still be leased
    world.expire_grant()
    world.until(lambda: world.attempt["settled_cents"] is not None)
    assert world.launch.settlement["reason"] == LAUNCH_REFUSED
    assert (world.attempt["settled_cents"], world.attempt["settlement_basis"]) == (
        0,
        "unclaimed_zero",
    )
    assert not world.vendor.workloads and "read_billing" not in world.vendor.operations()


def test_a_cancel_hands_the_workload_to_the_watchdog_and_waits_for_the_bill(tmp_path):
    world = VendorWorld(tmp_path).launched()
    world.lease()
    world.until(lambda: world.attempt["status"] == "running")
    world.cancel(world.campaign_row)
    world.tick()
    assert world.launch.state == LAUNCHED  # the worker has time to stop
    world.confirm_exit()
    world.until(lambda: world.launch.state == CLEANUP_PENDING)
    world.tick(2)
    assert world.attempt["settled_cents"] is None
    assert not REMOVALS & set(world.vendor.operations())
    world.watchdog.run_once()
    world.vendor.bill_cents, world.vendor.bill_final = 1, True
    world.until(lambda: world.status(world.id) == "cancelled")
    assert (world.attempt["settled_cents"], world.attempt["settlement_basis"]) == (
        1,
        "provider_billed",
    )


# -- slot reclaim -------------------------------------------------------------------------------


class _Granting(VendorRouteProvider):
    """The provider once it can prepare a stage: the runner then grants it as any other."""

    def prepare(self, rt, ctx, key):
        return "ready"


def test_reclaim_covers_the_vendor_route_kind():
    assert VENDOR_ROUTE_KIND in UNLEASED_RELEASE_KINDS


def _stopped_with_a_grant(path, status, *, leased):
    """One admitted vendor campaign in a world of its own, stopped, then ticked. A campaign holds
    its input snapshot, so two of them cannot both be admitted in one world."""
    path.mkdir(mode=0o700)
    world = _register_all(AppFreeWorld(path))
    provider = cp.replace_provider(_Granting(cp.get_provider(POD).descriptor, "runpod"))
    campaign_id = world.campaign(_spec2(vendor_stage(world.env)))["id"]
    admit(world, campaign_id)
    held = world.attempts(campaign_id)[0]
    if leased:
        world.env.execute(
            """INSERT INTO execution_leases (id, grant_id, worker_principal_id, epoch, issued_at,
            expires_at, hard_expires_at, renewed_at) SELECT 'lease-1', id, worker_principal_id,
            epoch, created_at, expires_at, expires_at, created_at FROM execution_grants
            WHERE id=?""",
            held["grant_id"],
        )
    world.env.execute(
        "UPDATE campaigns SET status=?, stop_reason=? WHERE id=?",
        status,
        "budget_overrun: test" if status == "blocked" else None,
        campaign_id,
    )
    for _ in range(3):
        world.runner.tick()
    attempt = world.row("SELECT * FROM campaign_stage_attempts WHERE id=?", held["id"])
    grant = world.row("SELECT * FROM execution_grants WHERE id=?", held["grant_id"])
    with _connect(world.env.state / "tessera.sqlite3") as db:
        exposure_open = provider.exposure_open(db, campaign_id)
    return attempt, grant, world.events_of("campaign.slot_freed"), exposure_open


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("blocked", "blocked_unleased_grant"),
        ("paused_delegation_lapsed", "paused_unleased_grant"),
    ],
)
def test_reclaim_gives_back_only_an_unleased_vendor_grant(tmp_path, status, reason):
    attempt, grant, freed, exposure_open = _stopped_with_a_grant(
        tmp_path / "leased", status, leased=True
    )
    assert grant["status"] == "active" and attempt["settled_cents"] is None
    assert not freed
    assert exposure_open is True

    attempt, grant, freed, exposure_open = _stopped_with_a_grant(
        tmp_path / "unleased", status, leased=False
    )
    assert grant["status"] == "reconciled" and grant["settlement_cents"] == 0
    assert attempt["status"] == "failed_transient" and attempt["settled_cents"] == 0
    (event,) = freed
    assert event["payload"]["reason"] == reason
    assert exposure_open is False


def test_reclaim_never_gives_back_a_grant_once_a_launch_was_begun(tmp_path):
    """No worker leased it yet, but a workload may exist and cost money."""
    world = VendorWorld(tmp_path).launched()
    world.env.execute(
        "UPDATE campaigns SET status='blocked', stop_reason='budget_overrun: test' WHERE id=?",
        world.id,
    )
    world.tick(3)
    assert world.grant()["status"] != "reconciled"
    assert world.attempt["settled_cents"] is None
    assert not world.events_of("campaign.slot_freed")
