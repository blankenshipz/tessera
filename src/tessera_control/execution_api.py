"""Typed control admission and separately authenticated worker authority routes."""

import logging
from contextlib import contextmanager
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from .api import idempotency_key, principal, worker_principal
from .execution import ExecutionStore
from .execution_models import (
    AcquireExecutionLease,
    AttestKubernetesNeverClaimed,
    AttestKubernetesNeverSubmitted,
    AttestKubernetesPreparationNotSubmitted,
    ConfigureProjectExecution,
    IssueExecutionGrant,
    IssueNeverClaimedMaintenance,
    OwnerPreManifestNoStart,
    PrepareExecutionPackage,
    ReconcileAttestedNeverSubmitted,
    ReconcileAttestedPreparationNotSubmitted,
    ReconcileExecutionGrant,
    ReconcileExpiredUnattemptedGrant,
    ReconcileMaintenanceNeverClaimed,
    RecoveryReconciliation,
    RenewExecutionLease,
    ReportExecutionObservation,
    ReportExternalOperationReceipt,
    RevokeExecutionGrant,
)
from .input_delivery import DeliverInputs, InputDeliveryStore
from .remote_workflows import (
    RemoteWorkflowCheckpoint,
    RemoteWorkflowHeartbeat,
    RemoteWorkflowReconnect,
    RemoteWorkflowStore,
)
from .result_acceptances import ResultAcceptanceRequest, ResultAcceptanceStore
from .result_checkpoints import CommitExecutionResultCheckpoint, ResultCheckpointStore
from .route_access import declare_routes
from .runtime_packages import RuntimePackageStore
from .snapshot_releases import ReleaseSnapshot, RevokeSnapshotRelease, SnapshotReleaseStore
from .store import canonical_digest
from .worker_models import RegisterWorker, WorkerHeartbeat, WorkerLifecycle
from .workers import WorkerRegistryStore

router = APIRouter()
Actor = Annotated[dict[str, Any], Depends(principal)]
Worker = Annotated[dict[str, Any], Depends(worker_principal)]
Key = Annotated[str, Depends(idempotency_key)]


def execution(request: Request) -> ExecutionStore:
    return request.app.state.execution


def workers(request: Request) -> WorkerRegistryStore:
    return WorkerRegistryStore(request.app.state.execution.database_path.parent)


def input_delivery(request: Request) -> InputDeliveryStore:
    return InputDeliveryStore(request.app.state.execution.database_path.parent)


def releases(request: Request) -> SnapshotReleaseStore:
    return request.app.state.snapshot_releases


Authority = Annotated[ExecutionStore, Depends(execution)]
Workers = Annotated[WorkerRegistryStore, Depends(workers)]
Delivery = Annotated[InputDeliveryStore, Depends(input_delivery)]
Releases = Annotated[SnapshotReleaseStore, Depends(releases)]


def result_checkpoints(request: Request) -> ResultCheckpointStore:
    return ResultCheckpointStore(request.app.state.execution.database_path.parent)


Checkpoints = Annotated[ResultCheckpointStore, Depends(result_checkpoints)]


log = logging.getLogger(__name__)


def result_acceptances(request: Request) -> ResultAcceptanceStore:
    return ResultAcceptanceStore(request.app.state.execution.database_path.parent)


Acceptances = Annotated[ResultAcceptanceStore, Depends(result_acceptances)]


def remote_workflows(request: Request) -> RemoteWorkflowStore:
    return RemoteWorkflowStore(request.app.state.execution.database_path.parent)


RemoteWorkflows = Annotated[RemoteWorkflowStore, Depends(remote_workflows)]


def _owns_lease(store, worker, lease_id) -> bool:
    """True when ``lease_id`` is a lease of this worker; any failure answers False.

    Both False outcomes are logged at debug level only: a lease of another worker is an expected
    probe (it answers 404 exactly like a missing lease and records nothing), and a failed
    ownership query must never change the refusal. No lease or worker id is logged."""
    from .store import _connect

    try:
        connection = _connect(store.database_path)
        try:
            owned = (
                connection.execute(
                    "SELECT 1 FROM execution_leases WHERE id = ? AND worker_principal_id = ?",
                    (lease_id, worker["id"]),
                ).fetchone()
                is not None
            )
        finally:
            connection.close()
    except Exception as error:  # noqa: BLE001 - recording must never change the refusal
        log.debug("lease ownership check failed (%s); nothing is recorded", type(error).__name__)
        return False
    if not owned:
        log.debug("a worker step named a lease it does not own; nothing is recorded")
    return owned


@contextmanager
def _refusals(store, worker, step, *, grant_id=None, lease_id=None):
    """Record a control refusal of a worker step on its stage (ADR-free, record-only).

    A lease of another worker records nothing, even when the lease's grant is this worker's:
    its refusal is the same 404 as a lease that does not exist, and nothing is written.
    """
    from .campaign_store import CampaignStore
    from .stage_rejections import recording

    try:
        yield
    except Exception:
        if lease_id is not None and not _owns_lease(store, worker, lease_id):
            raise
        with recording(
            CampaignStore(store.database_path.parent),
            worker,
            step,
            grant_id=grant_id,
            lease_id=lease_id,
        ):
            raise


def result(value) -> JSONResponse:
    status, body = value
    return JSONResponse(status_code=status, content=body)


@router.put("/projects/{project_id}/execution-limits")
def configure_limits(
    project_id: str, body: ConfigureProjectExecution, actor: Actor, key: Key, store: Authority
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.configure_project_execution(
            actor, project_id, key, canonical_digest(payload), payload
        )
    )


@router.get("/projects/{project_id}/execution-limits")
def get_limits(project_id: str, actor: Actor, store: Authority) -> dict[str, Any]:
    return store.get_project_execution(actor, project_id)


@router.post("/projects/{project_id}/execution-grants")
def issue_grant(
    project_id: str, body: IssueExecutionGrant, actor: Actor, key: Key, store: Authority
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.issue_execution_grant(actor, project_id, key, canonical_digest(payload), payload)
    )


@router.get("/projects/{project_id}/execution-grants")
def list_grants(
    project_id: str,
    actor: Actor,
    store: Authority,
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    return {"grants": store.list_execution_grants(actor, project_id, offset, limit)}


@router.get("/projects/{project_id}/remote-workflows")
def list_remote_workflows(
    project_id: str,
    actor: Actor,
    store: RemoteWorkflows,
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    return {"remote_workflows": store.list_workflows(actor, project_id, offset, limit)}


@router.get("/remote-workflows/{operation_id}")
def get_remote_workflow(operation_id: str, actor: Actor, store: RemoteWorkflows) -> dict[str, Any]:
    return store.get_workflow(actor, operation_id)


@router.get("/execution-grants/{grant_id}")
def get_grant(grant_id: str, actor: Actor, store: Authority) -> dict[str, Any]:
    return store.get_execution_grant(actor, grant_id)


@router.get("/execution-grants/{grant_id}/recovery-reconciliations")
def list_recovery_reconciliations(grant_id: str, actor: Actor, store: Authority) -> dict[str, Any]:
    return {"recovery_reconciliations": store.list_recovery_reconciliations(actor, grant_id)}


@router.post("/execution-grants/{grant_id}/recovery-reconciliations")
def reconcile_lost_worker_operation(
    grant_id: str,
    body: RecoveryReconciliation,
    actor: Actor,
    key: Key,
    store: Authority,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.reconcile_lost_worker_operation(
            actor, grant_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/execution-grants/{grant_id}/revoke")
def revoke_grant(
    grant_id: str, body: RevokeExecutionGrant, actor: Actor, key: Key, store: Authority
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.revoke_execution_grant(
            actor, grant_id, key, canonical_digest(payload), body.expected_revision
        )
    )


@router.post("/execution-grants/{grant_id}/reconcile")
def reconcile_grant(
    grant_id: str, body: ReconcileExecutionGrant, actor: Actor, key: Key, store: Authority
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.reconcile_execution_grant(actor, grant_id, key, canonical_digest(payload), payload)
    )


@router.post("/execution-grants/{grant_id}/reconcile-expired-unattempted")
def reconcile_expired_unattempted_grant(
    grant_id: str,
    body: ReconcileExpiredUnattemptedGrant,
    actor: Actor,
    key: Key,
    store: Authority,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.reconcile_expired_unattempted_grant(
            actor, grant_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/execution-grants/{grant_id}/reconcile-expired-undispatched")
def reconcile_expired_undispatched_grant(
    grant_id: str,
    body: ReconcileExpiredUnattemptedGrant,
    actor: Actor,
    key: Key,
    store: Authority,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.reconcile_expired_undispatched_grant(
            actor, grant_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/worker/execution-grants/{grant_id}/attest-never-submitted")
def attest_kubernetes_never_submitted(
    grant_id: str, body: AttestKubernetesNeverSubmitted, actor: Worker, key: Key, store: Authority
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.attest_kubernetes_never_submitted(
            actor, grant_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/worker/execution-grants/{grant_id}/attest-never-claimed")
def attest_kubernetes_never_claimed(
    grant_id: str, body: AttestKubernetesNeverClaimed, actor: Worker, key: Key, store: Authority
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.attest_kubernetes_never_claimed(
            actor, grant_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/execution-grants/{grant_id}/reconcile-attested-never-claimed")
def reconcile_attested_never_claimed(
    grant_id: str, body: ReconcileAttestedNeverSubmitted, actor: Actor, key: Key, store: Authority
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.reconcile_attested_never_claimed(
            actor, grant_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/worker/execution-grants/{grant_id}/attest-preparation-not-submitted")
def attest_preparation_not_submitted(
    grant_id: str,
    body: AttestKubernetesPreparationNotSubmitted,
    actor: Worker,
    key: Key,
    store: Authority,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.attest_kubernetes_preparation_not_submitted(
            actor, grant_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/execution-grants/{grant_id}/never-claimed-maintenance")
def issue_never_claimed_maintenance(
    grant_id: str, body: IssueNeverClaimedMaintenance, actor: Actor, key: Key, store: Authority
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.issue_never_claimed_maintenance(
            actor, grant_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/execution-grants/{grant_id}/reconcile-maintenance-never-claimed")
def reconcile_maintenance_never_claimed(
    grant_id: str, body: ReconcileMaintenanceNeverClaimed, actor: Actor, key: Key, store: Authority
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.reconcile_maintenance_never_claimed(
            actor, grant_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/execution-grants/{grant_id}/reconcile-attested-preparation-not-submitted")
def reconcile_preparation_not_submitted(
    grant_id: str,
    body: ReconcileAttestedPreparationNotSubmitted,
    actor: Actor,
    key: Key,
    store: Authority,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.reconcile_attested_preparation_not_submitted(
            actor, grant_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/execution-grants/{grant_id}/reconcile-attested-never-submitted")
def reconcile_attested_never_submitted(
    grant_id: str, body: ReconcileAttestedNeverSubmitted, actor: Actor, key: Key, store: Authority
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.reconcile_attested_never_submitted(
            actor, grant_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/execution-grants/{grant_id}/reconcile-owner-pre-manifest-no-start")
def reconcile_owner_pre_manifest_no_start(
    grant_id: str, body: OwnerPreManifestNoStart, actor: Actor, key: Key, store: Authority
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.reconcile_owner_pre_manifest_no_start(
            actor, grant_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/execution-grants/{grant_id}/result-checkpoint")
def commit_result_checkpoint(
    grant_id: str,
    body: CommitExecutionResultCheckpoint,
    actor: Actor,
    key: Key,
    store: Checkpoints,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(store.commit(actor, grant_id, key, canonical_digest(payload), payload))


@router.get("/projects/{project_id}/result-checkpoints")
def list_result_checkpoints(
    project_id: str,
    actor: Actor,
    store: Checkpoints,
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    return {"result_checkpoints": store.list_checkpoints(actor, project_id, offset, limit)}


@router.post("/result-checkpoints/{checkpoint_id}/acceptances")
def record_result_acceptance(
    checkpoint_id: str,
    body: ResultAcceptanceRequest,
    actor: Actor,
    key: Key,
    store: Acceptances,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(store.record(actor, checkpoint_id, key, canonical_digest(payload), payload))


@router.get("/result-checkpoints/{checkpoint_id}/acceptances")
def list_result_acceptances(
    checkpoint_id: str,
    actor: Actor,
    store: Acceptances,
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    return {"result_acceptances": store.list_records(actor, checkpoint_id, offset, limit)}


@router.post("/projects/{project_id}/workers")
def register_worker(
    project_id: str, body: RegisterWorker, actor: Actor, key: Key, store: Workers
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(store.register_worker(actor, project_id, key, canonical_digest(payload), payload))


@router.get("/projects/{project_id}/workers")
def list_worker_discovery(
    project_id: str,
    actor: Actor,
    store: Workers,
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    return {"workers": store.list_discovery(actor, project_id, offset, limit)}


@router.post("/workers/{worker_id}/drain")
@router.post("/workers/{worker_id}/quarantine")
@router.post("/workers/{worker_id}/retire")
@router.post("/workers/{worker_id}/retire-stale")
def lifecycle_worker(
    worker_id: str, body: WorkerLifecycle, actor: Actor, key: Key, store: Workers, request: Request
) -> JSONResponse:
    action = request.url.path.rsplit("/", 1)[1]
    payload = body.model_dump(mode="json")
    return result(
        store.lifecycle_worker(actor, worker_id, action, key, canonical_digest(payload), payload)
    )


@router.post("/worker/leases")
def acquire_lease(
    body: AcquireExecutionLease, worker: Worker, key: Key, store: Authority
) -> JSONResponse:
    """Lease a grant of this worker. A grant of another worker answers 404, exactly as a
    grant that does not exist, and records no stage rejection."""
    payload = body.model_dump(mode="json")
    with _refusals(store, worker, "lease", grant_id=body.grant_id):
        return result(
            store.acquire_execution_lease(worker, body.grant_id, key, canonical_digest(payload))
        )


@router.post("/worker/leases/renew")
def renew_lease(
    body: RenewExecutionLease, worker: Worker, key: Key, store: Authority
) -> JSONResponse:
    """Renew a lease of this worker. A lease of another worker answers 404, exactly as a
    lease that does not exist, and records no stage rejection."""
    payload = body.model_dump(mode="json")
    with _refusals(store, worker, "renew", lease_id=body.lease_id):
        return result(
            store.renew_execution_lease(
                worker, body.lease_id, key, canonical_digest(payload), body.expected_epoch
            )
        )


@router.post("/worker/observations")
def report_observation(
    body: ReportExecutionObservation, worker: Worker, key: Key, store: Authority
) -> JSONResponse:
    """Report an observation on a lease of this worker. A lease of another worker answers
    404, exactly as a lease that does not exist, and records no stage rejection."""
    payload = body.model_dump(mode="json")
    if payload.get("launch_error") is None:
        # Absent stays absent so an older client's replayed request keeps its digest.
        payload.pop("launch_error", None)
    if payload.get("exit_code") is None:
        payload.pop("exit_code", None)
    if payload.get("termination_evidence") is None:
        payload.pop("termination_evidence", None)
    with _refusals(store, worker, "observe", lease_id=body.lease_id):
        return result(
            store.report_execution_observation(
                worker, body.lease_id, key, canonical_digest(payload), payload
            )
        )


@router.post("/worker/external-operations/{operation_id}/receipt")
def report_provider_receipt(
    operation_id: str,
    body: ReportExternalOperationReceipt,
    worker: Worker,
    key: Key,
    store: Authority,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.report_external_operation_receipt(
            worker, operation_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/worker/heartbeat")
def heartbeat(body: WorkerHeartbeat, worker: Worker, key: Key, store: Workers) -> JSONResponse:
    payload = {k: v for k, v in body.model_dump(mode="json").items() if v is not None}
    return result(store.heartbeat(worker, key, canonical_digest(payload), payload))


@router.post("/worker/remote-workflows/{operation_id}/heartbeat")
def remote_workflow_heartbeat(
    operation_id: str,
    body: RemoteWorkflowHeartbeat,
    worker: Worker,
    key: Key,
    store: RemoteWorkflows,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(store.heartbeat(worker, operation_id, key, canonical_digest(payload), payload))


@router.post("/worker/remote-workflows/{operation_id}/checkpoints")
def remote_workflow_checkpoint(
    operation_id: str,
    body: RemoteWorkflowCheckpoint,
    worker: Worker,
    key: Key,
    store: RemoteWorkflows,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(store.checkpoint(worker, operation_id, key, canonical_digest(payload), payload))


@router.post("/worker/remote-workflows/{operation_id}/reconnect")
def remote_workflow_reconnect(
    operation_id: str,
    body: RemoteWorkflowReconnect,
    worker: Worker,
    key: Key,
    store: RemoteWorkflows,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(store.reconnect(worker, operation_id, key, canonical_digest(payload), payload))


@router.get("/worker/status")
def worker_status(worker: Worker, store: Workers) -> dict[str, Any]:
    return store.worker_status(worker)


@router.post("/worker/leases/{lease_id}/inputs")
def deliver_inputs(
    lease_id: str, body: DeliverInputs, worker: Worker, key: Key, store: Delivery
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.deliver_inputs(worker, lease_id, key, canonical_digest(payload), body.expected_epoch)
    )


@router.post("/worker/leases/{lease_id}/inputs/chunks/{seq}")
def deliver_input_chunk(
    lease_id: str, seq: int, body: DeliverInputs, worker: Worker, store: Delivery
) -> dict[str, Any]:
    """Read-only chunk fetch (ADR 0037); an Idempotency-Key header is accepted and ignored."""
    return store.read_input_chunk(worker, lease_id, seq, body.expected_epoch)


@router.post("/worker/leases/{lease_id}/package")
def execution_package(
    lease_id: str, body: PrepareExecutionPackage, worker: Worker, key: Key, store: Authority
) -> JSONResponse:
    """Package a lease of this worker. A lease of another worker answers 404, exactly as a
    lease that does not exist, and records no stage rejection."""
    payload = body.model_dump(mode="json")
    with _refusals(store, worker, "package", lease_id=lease_id):
        return result(
            RuntimePackageStore(store.database_path.parent).execution_package(
                worker,
                lease_id,
                key,
                canonical_digest(payload),
                body.expected_epoch,
                body.persistent_output_collection is True,
                body.persistent_output_storage,
                body.admitted_attempt_id,
                body.restart_intent is True,
                body.execution_adapter,
            )
        )


@router.post("/snapshots/{snapshot_id}/releases")
def release_snapshot(
    snapshot_id: str, body: ReleaseSnapshot, actor: Actor, key: Key, store: Releases
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.release_snapshot(actor, snapshot_id, key, canonical_digest(payload), payload)
    )


@router.get("/snapshots/{snapshot_id}/releases")
def list_releases(
    snapshot_id: str,
    actor: Actor,
    store: Releases,
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    return {"releases": store.list_snapshot_releases(actor, snapshot_id, offset, limit)}


@router.post("/snapshot-releases/{release_id}/revoke")
def revoke_release(
    release_id: str, body: RevokeSnapshotRelease, actor: Actor, key: Key, store: Releases
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.revoke_snapshot_release(
            actor, release_id, key, canonical_digest(payload), body.expected_revision
        )
    )


declare_routes(
    router,
    {
        "PUT /projects/{project_id}/execution-limits": "owner",
        "GET /projects/{project_id}/execution-limits": "read",
        "POST /projects/{project_id}/execution-grants": "owner",
        "GET /projects/{project_id}/execution-grants": "read",
        "GET /projects/{project_id}/remote-workflows": "read",
        "GET /remote-workflows/{operation_id}": "read",
        "GET /execution-grants/{grant_id}": "read",
        "GET /execution-grants/{grant_id}/recovery-reconciliations": "read",
        "POST /execution-grants/{grant_id}/recovery-reconciliations": "owner",
        "POST /execution-grants/{grant_id}/revoke": "owner",
        "POST /execution-grants/{grant_id}/reconcile": "owner",
        "POST /execution-grants/{grant_id}/reconcile-expired-unattempted": "owner",
        "POST /execution-grants/{grant_id}/reconcile-expired-undispatched": "owner",
        "POST /worker/execution-grants/{grant_id}/attest-never-submitted": "worker",
        "POST /worker/execution-grants/{grant_id}/attest-never-claimed": "worker",
        "POST /execution-grants/{grant_id}/reconcile-attested-never-claimed": "owner",
        "POST /worker/execution-grants/{grant_id}/attest-preparation-not-submitted": "worker",
        "POST /execution-grants/{grant_id}/never-claimed-maintenance": "owner",
        "POST /execution-grants/{grant_id}/reconcile-maintenance-never-claimed": "owner",
        "POST /execution-grants/{grant_id}/reconcile-attested-preparation-not-submitted": "owner",
        "POST /execution-grants/{grant_id}/reconcile-attested-never-submitted": "owner",
        "POST /execution-grants/{grant_id}/reconcile-owner-pre-manifest-no-start": "owner",
        "POST /execution-grants/{grant_id}/result-checkpoint": "owner",
        "GET /projects/{project_id}/result-checkpoints": "read",
        "POST /result-checkpoints/{checkpoint_id}/acceptances": "owner",
        "GET /result-checkpoints/{checkpoint_id}/acceptances": "read",
        "POST /projects/{project_id}/workers": "owner",
        "GET /projects/{project_id}/workers": "read",
        "POST /workers/{worker_id}/retire-stale": "worker",
        "POST /workers/{worker_id}/retire": "worker",
        "POST /workers/{worker_id}/quarantine": "worker",
        "POST /workers/{worker_id}/drain": "worker",
        "POST /worker/leases": "worker",
        "POST /worker/leases/renew": "worker",
        "POST /worker/observations": "worker",
        "POST /worker/external-operations/{operation_id}/receipt": "worker",
        "POST /worker/heartbeat": "worker",
        "POST /worker/remote-workflows/{operation_id}/heartbeat": "worker",
        "POST /worker/remote-workflows/{operation_id}/checkpoints": "worker",
        "POST /worker/remote-workflows/{operation_id}/reconnect": "worker",
        "GET /worker/status": "worker",
        "POST /worker/leases/{lease_id}/inputs": "worker",
        "POST /worker/leases/{lease_id}/inputs/chunks/{seq}": "worker",
        "POST /worker/leases/{lease_id}/package": "worker",
        "POST /snapshots/{snapshot_id}/releases": "owner",
        "GET /snapshots/{snapshot_id}/releases": "read",
        "POST /snapshot-releases/{release_id}/revoke": "owner",
    },
)
