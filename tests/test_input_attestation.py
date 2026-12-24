"""What a ``docker-gpu-v1`` worker attests before its container starts, and the scrub after it.

The control side runs the real routes and stores; the worker side runs the real ``CpuRuntime``
against them with a fake container adapter. No Docker, no GPU.
"""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
import test_execution as fx
from fastapi.testclient import TestClient
from test_runtime import ApiChannel
from test_sandbox_egress_control import _approved_task
from test_supervisor import FakeAdapter

from tessera_control import campaign_provider_worker as provider_worker
from tessera_control.api import create_app
from tessera_control.dated_rows import CUT_VERSION
from tessera_control.input_attestation_report import (
    ATTESTED_EVENT,
    INPUT_ATTESTATION_MISMATCH,
    SCRUBBED_EVENT,
)
from tessera_control.runtime_packages import RuntimePackageStore
from tessera_control.snapshot_releases import SnapshotReleaseStore
from tessera_control.snapshots import SnapshotStore
from tessera_control.store import Store, _connect, canonical_digest, initialize_state
from tessera_control.workspace import capture_workspace, inventory_digest
from tessera_worker.control_channel import ControlChannelError
from tessera_worker.cpu import CpuLaunchError
from tessera_worker.development_runtime import DevelopmentCpuRuntime, DevelopmentOutputProfile
from tessera_worker.runtime import CpuRuntime
from tessera_worker.service import DevelopmentWorkerService

ROOT_HASH = "e" * 64
CUT = json.dumps(
    {
        "version": "tessera-dated-rows-v2",
        "segments_root": ROOT_HASH,
        "sources": [{"licence_label": "us-gov-public"}],
    }
).encode()
OLD_CUT = json.dumps({"version": CUT_VERSION}).encode()  # a v1 cut names no segments root
GPUS = [
    {"uuid": "GPU-a", "model": "Test GPU", "driver": "550.1"},
    {"uuid": "GPU-b", "model": "Test GPU", "driver": "550.1"},
]
GPU_SPEC = {"runtime": "docker-gpu-v1", "gpu_count": 2, "stage_seed": 7}


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _snapshot(state, owner, project_id, worker_id):
    """A released composed snapshot: code, one current cut and one v1 cut."""
    root = state.parent / "workspace"
    for name, content in (
        ("code/main.py", b"print(1)\n"),
        ("prices/dated-rows.json", CUT),
        ("older/dated-rows.json", OLD_CUT),
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    capture = capture_workspace(root.absolute())
    digest = inventory_digest(capture.inventory)
    _, snapshot = SnapshotStore(state).adopt_snapshot(
        owner, project_id, "snapshot", digest, capture
    )
    release = {
        "expected_digest": digest,
        "worker_principal_id": worker_id,
        "classification": "public",
        "permits_worker_transfer": True,
        "rationale": "Synthetic attestation input.",
        "expires_at": (datetime.now(UTC) + timedelta(minutes=30)).isoformat(),
    }
    SnapshotReleaseStore(state).release_snapshot(
        owner, snapshot["id"], "release", canonical_digest(release), release
    )
    return snapshot


class World:
    """One leased operation of an approved local-cpu plan with ``spec_extra``."""

    def __init__(self, tmp_path, spec_extra) -> None:
        tmp_path.chmod(0o700)
        self.tmp = tmp_path
        self.state = tmp_path / "state"
        initialize_state(self.state)
        owner = fx._owner(self.state)
        _, project = Store(self.state).create_project(
            owner, "p", canonical_digest({"n": "P"}), {"name": "P"}
        )
        self.worker = fx._worker(self.state, owner, project["id"], "worker-token")
        self.snapshot = _snapshot(self.state, owner, project["id"], self.worker["id"])
        task = _approved_task(self.state, owner, project["id"], self.snapshot["digest"], spec_extra)
        self.execution = RuntimePackageStore(self.state)
        limits = {
            "expected_revision": 0,
            "currency": "USD",
            "monetary_limit_cents": 100,
            "max_concurrency": 1,
        }
        self.execution.configure_project_execution(
            owner, project["id"], "limits", canonical_digest(limits), limits
        )
        _, grant = self.execution.issue_execution_grant(
            owner,
            project["id"],
            "grant",
            "grant",
            fx._grant_payload(task, self.worker, self.snapshot),
        )
        _, self.lease = self.execution.acquire_execution_lease(
            self.worker, grant["id"], "lease", "lease"
        )
        self.client = TestClient(create_app(self.state))
        self.keys = 0

    def package(self) -> str:
        """Prepare the operation as a worker would; returns its id."""
        _, reply = self.execution.execution_package(
            self.worker, self.lease["id"], "package", "package", self.lease["epoch"]
        )
        return reply["package"]["operation_id"]

    def report(self) -> dict:
        """The attestation that matches this operation."""
        return {
            "snapshot_digest": self.snapshot["digest"],
            "cuts": [
                {"name": "older", "manifest_sha256": _sha(OLD_CUT)},
                {
                    "name": "prices",
                    "manifest_sha256": _sha(CUT),
                    "segments_root": ROOT_HASH,
                },
            ],
            "gpu": copy.deepcopy(GPUS),
            "image_digest": "a" * 64,
        }

    def post(self, operation_id, route, body, key=None):
        self.keys += 1
        return self.client.post(
            f"/worker/operations/{operation_id}/{route}",
            json=body,
            headers={
                "Authorization": "Bearer worker-token",
                "Idempotency-Key": key or f"key-{self.keys}",
            },
        )

    def exited(self, operation_id) -> None:
        body = {
            "expected_epoch": self.lease["epoch"],
            "operation_id": operation_id,
            "observed_state": "exited",
            "observed_at": datetime.now(UTC).isoformat(),
            "provider_id": "container-1",
            "termination_confirmed": True,
        }
        self.execution.report_execution_observation(
            self.worker, self.lease["id"], "exited", canonical_digest(body), body
        )

    def events(self, event_type) -> list[dict]:
        connection = _connect(self.state / "tessera.sqlite3")
        try:
            rows = connection.execute(
                "SELECT payload_json FROM events WHERE event_type=? ORDER BY cursor", (event_type,)
            ).fetchall()
        finally:
            connection.close()
        return [json.loads(row[0]) for row in rows]

    def receipt_fields(self, operation_id) -> dict:
        provider = provider_worker.WorkerGrantProvider(
            provider_worker._descriptor("gpu-lab", self.worker["id"])
        )
        connection = _connect(self.state / "tessera.sqlite3")
        try:
            return provider.receipt_fields(connection, {"operation_id": operation_id})
        finally:
            connection.close()


@pytest.fixture
def world(tmp_path):
    return World(tmp_path, GPU_SPEC)


# -- control: a matching report -----------------------------------------------------------------


def test_a_matching_report_is_recorded_once_and_repeats_idempotently(world):
    operation, report = world.package(), world.report()
    first = world.post(operation, "input-attestation", report, "same-key")
    assert first.status_code == 200, first.text
    assert first.json() == {"operation_id": operation, **report, "recorded": True}
    replay = world.post(operation, "input-attestation", report, "same-key")
    # Another key, and rows in another order, are still the same statement.
    shuffled = report | {"cuts": report["cuts"][::-1], "gpu": report["gpu"][::-1]}
    again = world.post(operation, "input-attestation", shuffled)
    for reply in (replay, again):
        assert reply.status_code == 200 and reply.json() == first.json()
    assert world.events(ATTESTED_EVENT) == [{"operation_id": operation, **report}]


def test_a_second_different_report_is_a_mismatch(world):
    operation, report = world.package(), world.report()
    assert world.post(operation, "input-attestation", report).status_code == 200
    report["gpu"][1]["uuid"] = "GPU-c"  # still two distinct devices, but not the recorded ones
    refused = world.post(operation, "input-attestation", report)
    assert refused.status_code == 409 and refused.json()["code"] == INPUT_ATTESTATION_MISMATCH
    assert len(world.events(ATTESTED_EVENT)) == 1


def test_an_attestation_after_the_container_ran_is_refused(world):
    operation = world.package()
    world.exited(operation)
    assert world.post(operation, "input-attestation", world.report()).status_code == 409
    assert world.events(ATTESTED_EVENT) == []


# -- a report that differs, on both sides -------------------------------------------------------


def _set(name, value):
    return lambda report: report.update({name: value})


MISMATCHES = {
    "composed-digest": _set("snapshot_digest", "0" * 64),
    "manifest-sha256": lambda report: report["cuts"][1].update(manifest_sha256="0" * 64),
    "segments-root": lambda report: report["cuts"][1].update(segments_root="0" * 64),
    "segments-root-absent": lambda report: report["cuts"][1].pop("segments_root"),
    "segments-root-on-a-v1-cut": lambda report: report["cuts"][0].update(segments_root=ROOT_HASH),
    "missing-cut": lambda report: report["cuts"].pop(),
    "image-digest": _set("image_digest", "0" * 64),
    "too-few-gpus": lambda report: report["gpu"].pop(),
    "too-many-gpus": lambda report: report["gpu"].append({**GPUS[0], "uuid": "GPU-c"}),
    "one-gpu-twice": lambda report: report["gpu"][1].update(uuid="GPU-a"),
}


@pytest.mark.parametrize("name", MISMATCHES)
def test_a_differing_report_answers_409_and_records_nothing(world, name):
    operation, report = world.package(), world.report()
    MISMATCHES[name](report)
    refused = world.post(operation, "input-attestation", report)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == INPUT_ATTESTATION_MISMATCH
    assert world.events(ATTESTED_EVENT) == []
    assert world.receipt_fields(operation) == {"input_attestation": "missing"}


class GpuAdapter(FakeAdapter):
    """The fake container adapter with the GPU methods the runtime needs."""

    def __init__(self, world) -> None:
        super().__init__()
        self.world = world
        self.reserved: list[str] = []
        self.released: list[str] = []
        self.attested_before_create: int | None = None

    def gpu_operation_limits(self, requested_scratch=None):
        return {"memory_bytes": 256 * 1024**2, "scratch_bytes": 16 * 1024**2}

    def reserve_gpus(self, operation_id, count, expires_at):
        self.reserved.append(operation_id)
        return copy.deepcopy(GPUS[:count])

    def release_gpus(self, operation_id):
        self.released.append(operation_id)

    def prepare(self, operation):
        self.attested_before_create = len(self.world.events(ATTESTED_EVENT))
        self.operation = operation
        return super().prepare(operation)


class TamperedChannel(ApiChannel):
    """Changes the attestation on its way to the real control."""

    def __init__(self, state, mutate=None) -> None:
        super().__init__(state)
        self.mutate = mutate

    def post(self, path, body, key):
        if self.mutate is not None and path.endswith("/input-attestation"):
            body = copy.deepcopy(body)
            self.mutate(body)
        return super().post(path, body, key)


def _staged(world) -> list:
    """The staged input trees (the root also keeps the runtime's own lease binding)."""
    return list((world.tmp / "inputs").glob("tessera-input-*"))


def _runtime(world, adapter, mutate=None) -> CpuRuntime:
    inputs = world.tmp / "inputs"
    inputs.mkdir(mode=0o700)
    return CpuRuntime(
        world.tmp / "runtime",
        inputs,
        TamperedChannel(world.state, mutate),
        adapter,
        worker_id=world.worker["id"],
    )


@pytest.mark.parametrize("name", MISMATCHES)
def test_the_worker_never_starts_a_container_after_a_mismatch(world, name):
    adapter = GpuAdapter(world)
    with _runtime(world, adapter, MISMATCHES[name]) as runtime:
        with pytest.raises(ConnectionError, match="409"):
            runtime.start(world.lease["id"], world.lease["epoch"])
        assert runtime.operation is None
    assert "prepare" not in adapter.calls and "start" not in adapter.calls
    assert not (world.tmp / "runtime" / "runtime.json").exists()
    assert _staged(world) == []  # the staged inputs are gone
    assert len(adapter.released) == 1
    assert world.events(ATTESTED_EVENT) == []


def test_the_worker_attests_before_create_and_scrubs_after_exit(world):
    adapter = GpuAdapter(world)
    with _runtime(world, adapter) as runtime:
        started = runtime.start(world.lease["id"], world.lease["epoch"])
        assert started.phase == "running"
        operation = runtime.operation.operation_id
        assert adapter.attested_before_create == 1
        assert adapter.operation.gpu_devices == ("GPU-a", "GPU-b")
        assert adapter.operation.stage_seed == 7
        assert world.events(ATTESTED_EVENT) == [{"operation_id": operation, **world.report()}]
        assert world.receipt_fields(operation) == {"input_attestation": world.report()}
        assert adapter.released == [] and len(_staged(world)) == 1
        adapter.state = "exited"
        runtime.report(runtime.tick())
    assert _staged(world) == []
    assert operation in adapter.released
    assert world.events(SCRUBBED_EVENT) == [
        {"operation_id": operation, "snapshot_digest": world.snapshot["digest"]}
    ]
    assert world.receipt_fields(operation)["inputs_scrubbed"] is True


# -- when the GPUs are given back ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "kept"),
    [
        (ControlChannelError("control transport unavailable"), True),
        (ControlChannelError("control rejected request", 503), True),
        (TimeoutError("no answer in time"), True),
        (ControlChannelError("control rejected request", 409), False),
    ],
    ids=["no-connection", "503", "timeout", "409"],
)
def test_only_a_transient_attestation_failure_keeps_the_gpus(world, error, kept):
    adapter = GpuAdapter(world)

    def fail(_):
        raise error

    with _runtime(world, adapter, fail) as runtime:
        with pytest.raises(type(error)) as raised:
            runtime.start(world.lease["id"], world.lease["epoch"])
        assert raised.value is error
        assert runtime.operation is None
    assert len(adapter.reserved) == 1
    assert adapter.released == ([] if kept else adapter.reserved)
    # Either way nothing was started and the staged inputs are gone.
    assert "prepare" not in adapter.calls and _staged(world) == []
    assert not (world.tmp / "runtime" / "runtime.json").exists()


@pytest.mark.parametrize("confirmed", [True, False])
def test_a_cancel_ends_gpu_custody_only_once_the_stop_is_confirmed(world, confirmed):
    """Through the worker service's own cancel path, which reports no exit here."""
    inputs, outputs = world.tmp / "inputs", world.tmp / "outputs"
    inputs.mkdir(mode=0o700)
    outputs.mkdir(mode=0o700)
    adapter = GpuAdapter(world)
    adapter.development_output_root = outputs / "development-only-cpu-outputs" / "workspaces"
    adapter.cancel_unknown = not confirmed
    with DevelopmentCpuRuntime(
        world.tmp / "runtime",
        inputs,
        ApiChannel(world.state),
        adapter,
        worker_id=world.worker["id"],
        development_profile=DevelopmentOutputProfile(outputs, 1024, 10),
    ) as runtime:
        assert runtime.start(world.lease["id"], world.lease["epoch"]).phase == "running"
        operation = runtime.operation.operation_id
        assert adapter.released == [] and len(_staged(world)) == 1
        outcome = DevelopmentWorkerService._cancel_unresolved(runtime, "test_cancel")
    assert outcome["state"] == "unknown" and adapter.calls.count("cancel") == 1
    assert adapter.released == ([operation] if confirmed else [])
    assert len(_staged(world)) == (0 if confirmed else 1)


def test_a_launch_error_ends_gpu_custody(world):
    class RefusingAdapter(GpuAdapter):
        def prepare(self, operation):
            self.calls.append("prepare")
            raise CpuLaunchError("Docker refused the container.", "container_create_failed")

    adapter = RefusingAdapter(world)
    with _runtime(world, adapter) as runtime:
        result = runtime.start(world.lease["id"], world.lease["epoch"])
        assert result.launch_error == "container_create_failed"
        assert adapter.released == [runtime.operation.operation_id]
    assert "prepare" in adapter.calls and "start" not in adapter.calls
    assert _staged(world) == []


# -- receipts -----------------------------------------------------------------------------------


def test_receipt_fields_follow_the_recorded_events(world):
    operation, report = world.package(), world.report()
    scrubbed = {"snapshot_digest": report["snapshot_digest"]}
    assert world.receipt_fields(operation) == {"input_attestation": "missing"}
    assert world.post(operation, "inputs-scrubbed", scrubbed).status_code == 409  # not attested

    assert world.post(operation, "input-attestation", report).status_code == 200
    assert world.receipt_fields(operation) == {"input_attestation": report}
    assert world.post(operation, "inputs-scrubbed", scrubbed).status_code == 409  # not exited

    world.exited(operation)
    assert world.receipt_fields(operation) == {"input_attestation": report}
    other = {"snapshot_digest": "0" * 64}
    assert world.post(operation, "inputs-scrubbed", other).status_code == 409
    for _ in range(2):  # a repeat records nothing new
        assert world.post(operation, "inputs-scrubbed", scrubbed).status_code == 200
    assert len(world.events(SCRUBBED_EVENT)) == 1
    assert world.receipt_fields(operation) == {
        "input_attestation": report,
        "inputs_scrubbed": True,
    }


def test_a_worker_that_never_attests_leaves_that_on_the_receipt(world):
    """Control accepts the run's observations, but the receipt does not stay silent about it."""
    operation = world.package()
    world.exited(operation)
    assert world.receipt_fields(operation) == {"input_attestation": "missing"}
    # Too late now: an attestation is a statement from before the start.
    assert world.post(operation, "input-attestation", world.report()).status_code == 409
    assert world.receipt_fields(operation) == {"input_attestation": "missing"}
    for value in (None, "0" * 32):  # nothing ran
        assert world.receipt_fields(value) == {}


def test_a_cpu_receipt_keeps_its_exact_bytes(tmp_path):
    world = World(tmp_path, {})
    operation = world.package()
    refused = world.post(operation, "input-attestation", world.report())
    assert refused.status_code == 409 and "code" not in refused.json()
    world.exited(operation)
    for value in (operation, None):
        assert json.dumps(world.receipt_fields(value)) == "{}"
