"""What a ``docker-gpu-v1`` worker is about to compute on, recorded before it starts.

The worker posts one attestation after it has staged the inputs and before it creates the
container: the composed snapshot, every cut manifest as it is on disk, the GPUs it reserved and
the pinned image. Control compares each value with its own records and refuses any difference
with ``input_attestation_mismatch`` (HTTP 409); the worker then never starts the container.
After the container has exited the worker deletes the inputs and says so once.

Both are append-only events. They are the worker's statements, checked against what control
knows; they do not prove what the hardware did. A ``docker-cpu-v1`` operation has neither.

Nothing stops a worker that skips the report from running the container, so the receipt of a
``docker-gpu-v1`` operation without one says ``"input_attestation": "missing"``.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .api import idempotency_key, worker_principal
from .campaign_models import DOCKER_GPU_RUNTIME
from .cut_manifest_reader import CUT_MANIFEST_PATH, CutManifestUnreadable, read_cut_manifest
from .dated_rows import CUT_VERSION
from .egress_journal import LOCAL_CPU_ADAPTER
from .execution import ExecutionStore, _parse_utc
from .migrations import plan_payload
from .route_access import declare_routes
from .store import Conflict, NotFound, canonical_digest

ATTESTED_EVENT = "execution.input_attested"
SCRUBBED_EVENT = "execution.inputs_scrubbed"
INPUT_ATTESTATION_MISMATCH = "input_attestation_mismatch"
# The receipt's value for a docker-gpu-v1 operation whose worker recorded no attestation.
INPUT_ATTESTATION_MISSING = "missing"

Hex64 = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
GpuText = Annotated[str, StringConstraints(min_length=1, max_length=128)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class AttestedCut(_Strict):
    """One ``<name>/dated-rows.json`` as staged; ``segments_root`` is absent for a v1 cut."""

    name: Annotated[str, StringConstraints(pattern=r"^[^/\x00]{1,255}$")]
    manifest_sha256: Hex64
    segments_root: Hex64 | None = None


class AttestedGpu(_Strict):
    uuid: Annotated[str, StringConstraints(pattern=r"^GPU-[A-Za-z0-9-]{1,64}$")]
    model: GpuText
    driver: GpuText


class ReportInputAttestation(_Strict):
    snapshot_digest: Hex64
    cuts: Annotated[list[AttestedCut], Field(max_length=256)]
    gpu: Annotated[list[AttestedGpu], Field(max_length=64)]
    image_digest: Hex64  # the pinned image's sha256, without the ``sha256:`` prefix


class ReportInputsScrubbed(_Strict):
    snapshot_digest: Hex64


class InputAttestationMismatch(Conflict):
    """The worker's inputs, GPUs or image are not the ones control planned."""

    code = INPUT_ATTESTATION_MISMATCH
    coded_refusal = True

    def __init__(self, problem: str) -> None:
        super().__init__(f"{INPUT_ATTESTATION_MISMATCH}: {problem}")


def _event_for(
    connection: sqlite3.Connection, event_type: str, operation_id: str
) -> dict[str, Any] | None:
    row = connection.execute(
        """SELECT payload_json FROM events WHERE event_type = ?
        AND json_extract(payload_json, '$.operation_id') = ? ORDER BY rowid LIMIT 1""",
        (event_type, operation_id),
    ).fetchone()
    return None if row is None else json.loads(row[0])


def attestation_for_operation(
    connection: sqlite3.Connection, operation_id: str
) -> dict[str, Any] | None:
    return _event_for(connection, ATTESTED_EVENT, operation_id)


def inputs_scrubbed_for_operation(connection: sqlite3.Connection, operation_id: str) -> bool:
    return _event_for(connection, SCRUBBED_EVENT, operation_id) is not None


def is_gpu_operation(connection: sqlite3.Connection, operation_id: str) -> bool:
    """Whether the operation's approved plan runs on docker-gpu-v1, by control's own records.

    A plan that cannot be read counts as one: a receipt then says that no attestation was
    recorded instead of leaving it out."""
    grant = connection.execute(
        """SELECT g.* FROM execution_grants g JOIN external_operations o ON o.grant_id=g.id
        WHERE o.operation_id=?""",
        (operation_id,),
    ).fetchone()
    if grant is None:
        return False  # no such operation, so nothing ran for it
    try:
        spec = InputAttestationStore._approved_spec(connection, grant)
    except Conflict:
        return True
    return spec.get("runtime") == DOCKER_GPU_RUNTIME


def normalized(report: ReportInputAttestation) -> dict[str, Any]:
    """The stored form: rows in one order and an absent ``segments_root`` left out."""
    value = report.model_dump(mode="json", exclude_none=True)
    value["cuts"].sort(key=lambda cut: cut["name"])
    value["gpu"].sort(key=lambda gpu: gpu["uuid"])
    return value


def _planned_segments_root(
    connection: sqlite3.Connection, snapshot_id: str, name: str
) -> str | None:
    """The root the stored manifest names; None for a v1 cut. Anything unreadable mismatches."""
    problem = f"the stored manifest of cut {name!r} cannot be compared"
    try:
        raw = read_cut_manifest(connection, snapshot_id, f"{name}/{CUT_MANIFEST_PATH}")
        manifest = None if raw is None else json.loads(raw)
    except (CutManifestUnreadable, ValueError, RecursionError):
        raise InputAttestationMismatch(problem) from None
    if not isinstance(manifest, dict):
        raise InputAttestationMismatch(problem)
    root = manifest.get("segments_root")
    if root is None and manifest.get("version") == CUT_VERSION:
        return None
    if not isinstance(root, str):
        raise InputAttestationMismatch(problem)
    return root


def check_attestation(
    connection: sqlite3.Connection,
    grant: sqlite3.Row,
    spec: dict[str, Any],
    report: dict[str, Any],
) -> None:
    """Compare every attested value with control's own record of the grant."""
    if report["snapshot_digest"] != grant["snapshot_digest"]:
        raise InputAttestationMismatch("the input snapshot is not the granted one")
    if report["image_digest"] != grant["pinned_image"].rpartition("@sha256:")[2]:
        raise InputAttestationMismatch("the image is not the planned one")
    uuids = {gpu["uuid"] for gpu in report["gpu"]}
    if len(uuids) != len(report["gpu"]) or len(uuids) != spec["gpu_count"]:
        raise InputAttestationMismatch("the GPUs are not gpu_count distinct devices")
    row = connection.execute(
        "SELECT manifest_json FROM source_snapshots WHERE id=? AND project_id=?",
        (grant["snapshot_id"], grant["project_id"]),
    ).fetchone()
    try:
        entries = json.loads(row[0])["entries"]
        planned = {
            entry["relative_path"].partition("/")[0]: entry["sha256"]
            for entry in entries
            if entry["relative_path"].partition("/")[2] == CUT_MANIFEST_PATH
        }
    except (AttributeError, KeyError, TypeError, ValueError):
        raise InputAttestationMismatch("the granted inventory cannot be read") from None
    names = [cut["name"] for cut in report["cuts"]]
    if len(set(names)) != len(names) or set(names) != set(planned):
        raise InputAttestationMismatch("the cuts are not the ones the snapshot holds")
    for cut in report["cuts"]:
        name = cut["name"]
        if cut["manifest_sha256"] != planned[name]:
            raise InputAttestationMismatch(f"the manifest of cut {name!r} differs")
        root = _planned_segments_root(connection, grant["snapshot_id"], name)
        if cut.get("segments_root") != root:
            raise InputAttestationMismatch(f"the segments root of cut {name!r} differs")


class InputAttestationStore(ExecutionStore):
    def _gpu_operation(
        self, connection: sqlite3.Connection, worker: dict[str, Any], operation_id: str
    ) -> tuple[sqlite3.Row, sqlite3.Row, dict[str, Any]]:
        """The worker's own docker-gpu-v1 operation, its grant and its approved spec."""
        operation = connection.execute(
            "SELECT * FROM external_operations WHERE operation_id=?", (operation_id,)
        ).fetchone()
        if (
            operation is None
            or operation["worker_principal_id"] != worker["id"]
            or operation["org_id"] != worker["org_id"]
        ):
            raise NotFound("External operation was not found.")
        self._fence_recovered_operation(connection, operation_id)
        if operation["adapter_version"] != LOCAL_CPU_ADAPTER:
            raise Conflict("Input attestations are accepted only for local-cpu operations.")
        grant = self._grant(connection, worker, operation["grant_id"])
        spec = self._approved_spec(connection, grant)
        if spec.get("runtime") != DOCKER_GPU_RUNTIME:
            raise Conflict(f"Input attestations are accepted only for {DOCKER_GPU_RUNTIME}.")
        return operation, grant, spec

    @staticmethod
    def _approved_spec(connection: sqlite3.Connection, grant: sqlite3.Row) -> dict[str, Any]:
        revision = connection.execute(
            """SELECT * FROM task_revisions WHERE task_id = ? AND plan_digest = ?
            AND revision < ? ORDER BY revision DESC LIMIT 1""",
            (grant["task_id"], grant["plan_digest"], grant["task_revision"]),
        ).fetchone()
        if revision is None:
            raise Conflict("Approved execution plan is missing.")
        try:
            spec = json.loads(revision["execution_spec_json"])
            plan = plan_payload(
                revision["title"],
                revision["purpose"],
                revision["budget_cents"],
                revision["max_duration_seconds"],
                spec,
            )
        except (ValueError, TypeError) as error:
            raise Conflict("Approved execution plan is invalid.") from error
        if canonical_digest(plan) != grant["plan_digest"]:
            raise Conflict("Approved execution plan checksum is invalid.")
        return spec

    def _require_not_started(
        self,
        connection: sqlite3.Connection,
        worker: dict[str, Any],
        operation: sqlite3.Row,
    ) -> None:
        """A first attestation needs live authority and an operation nothing has run for."""
        lease = connection.execute(
            "SELECT * FROM execution_leases WHERE id=?", (operation["lease_id"],)
        ).fetchone()
        grant = self._active_worker_grant(connection, worker, operation["grant_id"])
        if (
            lease is None
            or lease["epoch"] != operation["epoch"]
            or grant["epoch"] != operation["epoch"]
            or _parse_utc(lease["expires_at"]) <= self._now()
        ):
            raise Conflict("Input attestation lease is no longer current.")
        if operation["observed_state"] != "unknown":
            raise Conflict("Inputs are attested before the container starts, not after.")

    def report_input_attestation(
        self, principal: dict[str, Any], operation_id: str, key: str, report: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        def command(
            connection: sqlite3.Connection, worker: dict[str, Any]
        ) -> tuple[int, dict[str, Any]]:
            operation, grant, spec = self._gpu_operation(connection, worker, operation_id)
            event = {"operation_id": operation_id, **report}
            recorded = attestation_for_operation(connection, operation_id)
            if recorded is None:
                self._require_not_started(connection, worker, operation)
                check_attestation(connection, grant, spec, report)
                self._append(connection, worker, operation, ATTESTED_EVENT, event)
            elif recorded != event:
                raise InputAttestationMismatch("a different attestation is already recorded")
            return 200, event | {"recorded": True}

        path = f"/worker/operations/{operation_id}/input-attestation"
        return self._mutate(
            principal, key, "POST", path, canonical_digest(report), command, audience="worker"
        )

    def report_inputs_scrubbed(
        self, principal: dict[str, Any], operation_id: str, key: str, report: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        def command(
            connection: sqlite3.Connection, worker: dict[str, Any]
        ) -> tuple[int, dict[str, Any]]:
            operation, _, _ = self._gpu_operation(connection, worker, operation_id)
            attested = attestation_for_operation(connection, operation_id)
            if attested is None or attested["snapshot_digest"] != report["snapshot_digest"]:
                raise Conflict("The scrubbed inputs are not the attested ones.")
            if operation["observed_state"] != "exited":
                raise Conflict("Inputs are scrubbed only after the container has exited.")
            event = {"operation_id": operation_id, **report}
            if not inputs_scrubbed_for_operation(connection, operation_id):
                self._append(connection, worker, operation, SCRUBBED_EVENT, event)
            return 200, event | {"recorded": True}

        path = f"/worker/operations/{operation_id}/inputs-scrubbed"
        return self._mutate(
            principal, key, "POST", path, canonical_digest(report), command, audience="worker"
        )

    def _append(
        self,
        connection: sqlite3.Connection,
        worker: dict[str, Any],
        operation: sqlite3.Row,
        event_type: str,
        event: dict[str, Any],
    ) -> None:
        self._event(
            connection,
            worker,
            operation["project_id"],
            operation["task_id"],
            event_type,
            operation["epoch"],
            event,
        )


router = APIRouter()
Worker = Annotated[dict[str, Any], Depends(worker_principal)]
Key = Annotated[str, Depends(idempotency_key)]


def input_attestation_store(request: Request) -> InputAttestationStore:
    return InputAttestationStore(request.app.state.execution.database_path.parent)


Store = Annotated[InputAttestationStore, Depends(input_attestation_store)]


@router.post("/worker/operations/{operation_id}/input-attestation")
def report_input_attestation(
    operation_id: str, body: ReportInputAttestation, worker: Worker, key: Key, store: Store
) -> JSONResponse:
    status, response = store.report_input_attestation(worker, operation_id, key, normalized(body))
    return JSONResponse(response, status_code=status)


@router.post("/worker/operations/{operation_id}/inputs-scrubbed")
def report_inputs_scrubbed(
    operation_id: str, body: ReportInputsScrubbed, worker: Worker, key: Key, store: Store
) -> JSONResponse:
    status, response = store.report_inputs_scrubbed(
        worker, operation_id, key, body.model_dump(mode="json")
    )
    return JSONResponse(response, status_code=status)


declare_routes(
    router,
    {
        "POST /worker/operations/{operation_id}/input-attestation": "worker",
        "POST /worker/operations/{operation_id}/inputs-scrubbed": "worker",
    },
)
