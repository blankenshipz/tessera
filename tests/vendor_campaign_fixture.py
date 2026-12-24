"""A compute vendor campaign without a vendor: real stores, runner, ledger and watchdog.

The vendor is ``FakeComputeVendor`` under RunPod's id, and ``VendorWorld.work`` writes the rows a
worker inside the pod would report (lease, package, output, exit). ``live=True`` only labels the
fake's receipts ``live``, to test what the label leads to; nothing here is evidence of a run.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
from concurrent.futures import Future
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock

import campaign_runner_harness
import pytest
from campaign_runner_harness import World, admit
from test_campaign_models_v2 import _spec2
from test_campaign_placement import _stage

from tessera_control import campaign_providers as cp
from tessera_control.artifact_manifests import ArtifactManifestStore
from tessera_control.artifacts import ArtifactStore
from tessera_control.campaign_provider_vendor import (
    EXECUTION_ADAPTER,
    NO_COST,
    VENDOR_RUNTIME,
    VendorExecution,
    VendorProviderConfig,
    VendorRouteProvider,
    build_provider,
    register_from_config,
)
from tessera_control.compute_vendor_fixture import FAKE_GPU_ID, FakeComputeVendor, ManualClock
from tessera_control.compute_vendor_ledger import LaunchLedger, LedgerEntry
from tessera_control.compute_vendor_receipts import MemoryReceiptSink
from tessera_control.compute_vendor_watchdog import VendorWatchdog
from tessera_control.compute_vendors import CostObservation, OperatorLimits, ResourceProfile
from tessera_control.execution import ExecutionStore
from tessera_control.runtime_packages import RuntimePackageStore
from tessera_control.store import canonical_digest

POD = "runpod-gpu"
CREDENTIAL = "synthetic-worker-credential"
CONTROL_URL = "https://control.example.test"


def entry(provider_id=POD, vendor="runpod", worker="worker-1", **extra) -> dict[str, Any]:
    return {"id": provider_id, "vendor": vendor, "worker_principal_id": worker, **extra}


def vendor_stage(env, provider=POD, /, **extra) -> dict[str, Any]:
    stage = _stage(env, "a", provider=provider, alternates=(), exposure=5)
    return stage | {"runtime": VENDOR_RUNTIME, "grant_ttl_seconds": 900} | extra


def provider_of(vendor="runpod", provider_id=POD) -> VendorRouteProvider:
    return build_provider(VendorProviderConfig(**entry(provider_id, vendor)))


@pytest.fixture(autouse=True)
def registry():
    """The provider registry is process-wide: leave it exactly as it was found."""
    providers, plugins = dict(cp._PROVIDERS), dict(cp._PLUGIN_MODULES)
    yield
    for provider_id in set(cp.provider_ids()) - set(providers):
        cp.unregister_provider(provider_id)
    cp._PLUGIN_MODULES.clear()
    cp._PLUGIN_MODULES.update(plugins)
    assert cp._PROVIDERS.keys() == providers.keys()


@pytest.fixture(scope="module")
def shared() -> dict[str, Any]:
    """What the tests of one module share. A test fills it on first use, not this fixture: the
    trust policy and the owner's label, which a campaign needs, are set up around each test."""
    return {}


class AppFreeWorld(World):
    """A world without the HTTP app, for tests in which no local worker runs: building the app
    takes longer than the rest of the world together."""

    def __init__(self, tmp_path: Path) -> None:
        with mock.patch.object(campaign_runner_harness, "ApiChannel", lambda state: mock.Mock()):
            super().__init__(tmp_path)


def admitted(shared, tmp_path_factory, provider_type):
    """A world with one admitted attempt on a ``provider_type``, made once per module. The world
    is for reading: a test may not change its rows. The provider is new for every test."""

    def register(env):
        register_from_config({"providers": [entry(worker=env.worker["id"])]})
        env.trust(provider=POD)
        return cp.replace_provider(provider_type(cp.get_provider(POD).descriptor, "runpod"))

    if "admitted" in shared:
        world, campaign_id = shared["admitted"]
        return world, register(world.env), campaign_id
    world = AppFreeWorld(tmp_path_factory.mktemp("admitted"))
    provider = register(world.env)
    campaign_id = world.campaign(_spec2(vendor_stage(world.env)))["id"]
    admit(world, campaign_id)
    shared["admitted"] = world, campaign_id
    return world, provider, campaign_id


class FakeRunPod(FakeComputeVendor):
    """The in-memory vendor under RunPod's id, with a bill that becomes final when told to."""

    manifest = dataclasses.replace(FakeComputeVendor.manifest, vendor_id="runpod")

    def __init__(self) -> None:
        super().__init__(
            limits=OperatorLimits(
                max_hourly_rate_cents=500, max_launch_cents=1000, max_runtime_seconds=3600
            ),
            clock=lambda: datetime.now(UTC),
        )
        self.hourly_rate = "0.10"
        self.bill_cents: int | None = None
        self.bill_final = False

    @property
    def limits(self) -> OperatorLimits:
        return self._limits

    def operations(self) -> list[str]:
        return [request.operation for request in self.requests]

    def billed_cost(self, external_id, started_at, ended_at):
        self._read("read_billing", "/billing")
        if self.bill_cents is None:
            return NO_COST
        return CostObservation(
            None, None, None, self.bill_cents, "vendor_billed", self.bill_final, False
        )


def run_inline(work) -> Future:
    """The provider's background thread, but done before the tick goes on."""
    done: Future = Future()
    try:
        done.set_result(work())
    except Exception as error:  # noqa: BLE001 - handed over as a real thread would
        done.set_exception(error)
    return done


class VendorWorld(AppFreeWorld):
    def __init__(
        self, tmp_path: Path, *, live: bool = False, submit=run_inline, **stage: Any
    ) -> None:
        super().__init__(tmp_path)
        self.vendor = FakeRunPod()
        self.vendor.evidence_class = "live" if live else "synthetic"
        # Hand-driven: ``clock`` paces the provider's polls, ``pause`` the watchdog's.
        self.clock, self.pause = ManualClock(), ManualClock()
        directory = tmp_path / "vendor"
        directory.mkdir(mode=0o700)
        self.ledger = LaunchLedger(directory / "launches.sqlite")
        self.sink = MemoryReceiptSink()
        register_from_config({"providers": [entry(worker=self.env.worker["id"])]})
        self.env.trust(provider=POD)
        self.execution = VendorExecution(
            ledger=self.ledger,
            sink=self.sink,
            limits=self.vendor.limits,
            profile=ResourceProfile(vendor_gpu_id=FAKE_GPU_ID),
            open_adapter=lambda: self.vendor,
            control_url=CONTROL_URL,
            worker_credential=lambda: CREDENTIAL,
            provisioning_allowance_seconds=600,
            submit=submit,
            sleep=self.clock.sleep,
            clock=self.clock.monotonic,
        )
        self.provider = self.new_provider()
        self.campaign_row = self.campaign(_spec2(vendor_stage(self.env, **stage)))
        self.id = self.campaign_row["id"]
        self.watchdog = VendorWatchdog(
            self.ledger,
            lambda vendor_id: self.vendor,
            self.sink,
            sleep=self.pause.sleep,
            clock=self.pause.monotonic,
        )

    def new_provider(self) -> VendorRouteProvider:
        """As after a restart of the runner's process: nothing in memory is kept."""
        return cp.replace_provider(
            VendorRouteProvider(
                cp.get_provider(POD).descriptor, "runpod", execution=lambda: self.execution
            )
        )

    # -- driving -----------------------------------------------------------------------------

    def tick(self, count: int = 1) -> None:
        """Runner ticks, each late enough for the next vendor poll."""
        for _ in range(count):
            self.clock.advance(400)
            self.runner.tick()

    def until(self, predicate, limit: int = 40) -> None:
        for _ in range(limit):
            if predicate():
                return
            self.tick()
        raise AssertionError(f"condition not reached: {dict(self.attempt)} {self.stop_reason}")

    def launched(self) -> VendorWorld:
        self.until(lambda: bool(self.vendor.workloads))
        self.tick()
        return self

    @property
    def attempt(self):
        found = self.attempts(self.id)
        return found[-1] if found else {}

    @property
    def stop_reason(self):
        return self.row("SELECT stop_reason FROM campaigns WHERE id=?", self.id)["stop_reason"]

    @property
    def launch(self) -> LedgerEntry:
        (found,) = self.ledger.list_all()
        return found

    def grant(self):
        return self.row("SELECT * FROM execution_grants WHERE id=?", self.attempt["grant_id"])

    def expire_grant(self) -> None:
        self.env.execute(
            "UPDATE execution_grants SET expires_at='2000-01-01T00:00:00Z' WHERE id=?",
            self.attempt["grant_id"],
        )

    # -- the worker in the pod (test double) -----------------------------------------------------

    def _command(self, call, target: str, name: str, body: dict[str, Any]):
        key = f"{name}-{self.attempt['id'][-12:]}"
        return call(self.env.worker, target, key, canonical_digest(body), body)[1]

    def lease(self) -> None:
        """Lease the grant and take its package, as the image's worker does first."""
        attempt, state = self.attempt, self.env.state
        _, self.held = ExecutionStore(state).acquire_execution_lease(
            self.env.worker, attempt["grant_id"], "lease-" + attempt["id"][-12:], "lease"
        )
        body = {
            "expected_epoch": self.held["epoch"],
            "admitted_attempt_id": attempt["admitted_attempt_id"],
            "execution_adapter": EXECUTION_ADAPTER,
        }
        _, response = RuntimePackageStore(state).execution_package(
            self.env.worker,
            self.held["id"],
            "package-" + attempt["id"][-12:],
            canonical_digest(body),
            self.held["epoch"],
            admitted_attempt_id=attempt["admitted_attempt_id"],
            execution_adapter=EXECUTION_ADAPTER,
        )
        self.base = {
            "expected_epoch": self.held["epoch"],
            "operation_id": response["package"]["operation_id"],
        }

    def upload(self, content: bytes = b'{"score": 3}') -> None:
        body = self.base | {
            "relative_path": "data.json",
            "sha256": hashlib.sha256(content).hexdigest(),
            "content_base64": base64.b64encode(content).decode(),
        }
        store = ArtifactStore(self.env.state)
        artifact = self._command(store.upload_artifact, self.held["id"], "artifact", body)
        listed = {key: artifact[key] for key in ("id", "relative_path", "sha256", "size")}
        body = self.base | {"artifacts": [listed]}
        manifests = ArtifactManifestStore(self.env.state)
        self._command(manifests.create_manifest, self.held["id"], "manifest", body)

    def confirm_exit(self) -> None:
        body = self.base | {
            "observed_state": "exited",
            "observed_at": datetime.now(UTC).isoformat(),
            "provider_id": "pod-process-1",
            "termination_confirmed": True,
        }
        store = ExecutionStore(self.env.state)
        self._command(store.report_execution_observation, self.held["id"], "exit", body)

    def work(self, code: int = 0, *, outputs: bool = True) -> None:
        """The whole run: lease, outputs, confirmed exit, then the container ends."""
        self.lease()
        if outputs:
            self.upload()
        self.confirm_exit()
        self.vendor.exit(code)
