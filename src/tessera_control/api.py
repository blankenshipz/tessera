"""FastAPI routes for the intentionally small local control API."""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Annotated, Any, NoReturn

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .approval_trust import (
    AUTOMATION_HEADER,
    AUTOMATION_KEY,
    DELEGATION_HEADER,
    DELEGATION_KEY,
    valid_automation_label,
)
from .campaign_problems import body_fields, is_campaign_path, request_error_body
from .campaign_providers import providers_configured
from .concurrency_ceiling import operator_concurrency_ceiling
from .deployment import DeploymentConfig, RequestGate, readiness_status
from .json_text_guard import INVALID_REQUEST, RefuseSurrogateTextMiddleware
from .models import (
    ApproveTask,
    CreateCredential,
    CreateProject,
    CreateTask,
    RenewWorkerCredential,
    ReviseTaskPlan,
)
from .request_limits import RequestLimitsMiddleware
from .route_access import (
    AUTOMATION_LABEL_NOT_OWNER,
    OWNER_ROUTE_DENIED,
    declare_routes,
    route_permission,
)
from .store import (
    DATABASE_NAME,
    Conflict,
    Forbidden,
    NotFound,
    Store,
    StoreError,
    _token_hash,
    canonical_digest,
)


class RejectBrowserOriginsMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Any) -> Any:
        if "origin" in request.headers:
            return JSONResponse(
                status_code=403, content={"detail": "Browser origins are not accepted."}
            )
        return await call_next(request)


class AccessRefused(Forbidden):
    """A 403 with a stable machine-readable ``code`` next to ``detail`` (ADR 0202)."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


def _route_permission(request: Request) -> str | None:
    route = request.scope.get("route")
    return None if route is None else route_permission(route, request.method)


def _owner_only(permission: str | None) -> bool:
    # An undeclared route is owner-only until it is classified (fail closed).
    return permission is None or permission == "owner"


def _refuse_label(automation: str | None, delegation: str | None) -> None:
    if automation is not None or delegation is not None:
        raise AccessRefused(
            AUTOMATION_LABEL_NOT_OWNER,
            "X-Tessera-Automation and X-Tessera-Delegation label owner credentials only; "
            "this credential is not an owner principal.",
        )


def _refuse_owner_route() -> NoReturn:
    raise AccessRefused(
        OWNER_ROUTE_DENIED,
        "This route is for the owner: only the root owner credential or an enrolled person's "
        "session may use it.",
    )


def principal(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
    automation: Annotated[str | None, Header(alias=AUTOMATION_HEADER)] = None,
    delegation: Annotated[str | None, Header(alias=DELEGATION_HEADER)] = None,
) -> dict[str, str]:
    """Authenticate the bearer token and decide route access from the credential (ADR 0202).

    Owner routes admit only an owner principal (``Store.owner_access``); every other
    credential is refused before the handler runs. The automation and delegation headers are
    labels an owner principal may put on its own requests; they never decide access, and a
    non-owner credential that sends one is refused rather than silently labelled.
    """
    if authorization is None or not authorization.startswith("Bearer "):
        _unauthorized()
    token = authorization.removeprefix("Bearer ")
    if not token or token.strip() != token:
        _unauthorized()
    store = request.app.state.store
    permission = _route_permission(request)
    try:
        actor = store.authenticate(token)
    except Forbidden:
        _refuse_worker_token(request, store, token, permission, automation, delegation)
        _unauthorized()
    try:
        if not store.owner_access(actor):
            _refuse_label(automation, delegation)
            if _owner_only(permission):
                _refuse_owner_route()
        store.check_credential_route(actor, request.method, request.url.path)
    except Forbidden:
        _record_refused_write(request, store, actor)
        raise
    if automation is not None:
        # Only a label on an owner principal: it never grants authority, it marks decisions
        # as automation.
        if not valid_automation_label(automation):
            raise StoreError(
                "X-Tessera-Automation must be a non-empty label of at most 128 characters."
            )
        actor[AUTOMATION_KEY] = automation
    if delegation is not None:
        # A reference to the owner delegation the helper acts under; a label only, and never
        # accepted without the automation label it qualifies.
        if automation is None:
            raise StoreError("X-Tessera-Delegation requires an X-Tessera-Automation label.")
        if not valid_automation_label(delegation):
            raise StoreError(
                "X-Tessera-Delegation must be a non-empty label of at most 128 characters."
            )
        actor[DELEGATION_KEY] = delegation
    return actor


def _record_refused_write(request: Request, store: Store, actor: dict[str, Any]) -> None:
    """Audit an authenticated write refused here, before ``Store._command`` could record it.

    Reads are not commands and write nothing. The record names the route's template, never the
    requested path: the caller chose that text, and it may hold a secret.
    """
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    path = getattr(request.scope.get("route"), "path", None) or "(unknown route)"
    store.record_route_denial(actor, request.method, path)


def _refuse_worker_token(
    request: Request,
    store: Store,
    token: str,
    permission: str | None,
    automation: str | None,
    delegation: str | None,
) -> None:
    """A worker token never authenticates on a control route; say why on owner routes and on
    a spoofed label, and keep the plain 401 everywhere else."""
    if not (_owner_only(permission) or automation is not None or delegation is not None):
        return
    try:
        actor = store.authenticate_worker(token)
    except Forbidden:
        return
    _record_refused_write(request, store, actor)
    _refuse_label(automation, delegation)
    _refuse_owner_route()


def idempotency_key(value: Annotated[str | None, Header(alias="Idempotency-Key")] = None) -> str:
    if value is None or not value.strip() or len(value) > 128:
        raise StoreError("A valid Idempotency-Key is required.")
    return value


def worker_principal(
    request: Request, authorization: Annotated[str | None, Header()] = None
) -> dict[str, Any]:
    """Worker routes use a separate audience; worker tokens never admit control routes."""
    if authorization is None or not authorization.startswith("Bearer "):
        _unauthorized()
    token = authorization.removeprefix("Bearer ")
    if not token or token.strip() != token:
        _unauthorized()
    try:
        return request.app.state.store.authenticate_worker(token)
    except Forbidden:
        _unauthorized()


def _state_dir_digest(state_dir: Path) -> str:
    """SHA-256 of the resolved state directory path; the path itself is never published."""
    return hashlib.sha256(str(state_dir.resolve()).encode("utf-8", "surrogateescape")).hexdigest()


def _stored_identity(state_dir: Path, reason: str | None) -> dict[str, Any]:
    """Which control database this is, for the unauthenticated readiness probe.

    ``instance_id`` is the digest ``backend_identity`` uses (the raw incarnation stays behind
    authentication), but it is also given while the database is held or at another schema.
    ``schema_version`` is the stored version, or None when it is not an integer. Both are None
    when the state cannot be read.
    """
    identity: dict[str, Any] = {"instance_id": None, "schema_version": None}
    if reason == "state_unavailable":
        # The probe refused the path or ran out of lock wait: do not read it a second time.
        return identity
    uri = (state_dir.resolve() / DATABASE_NAME).as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
            schema = connection.execute(
                "SELECT schema_version FROM schema_meta WHERE singleton=1"
            ).fetchone()
            # SQLite columns are loosely typed: never echo a corrupt value of another type.
            if schema is not None and type(schema[0]) is int:
                identity["schema_version"] = schema[0]
            recovery = connection.execute(
                "SELECT incarnation FROM control_recovery WHERE singleton=1"
            ).fetchone()
            if recovery is not None:
                incarnation = str(recovery[0]).encode("utf-8")
                identity["instance_id"] = hashlib.sha256(incarnation).hexdigest()[:24]
    except (OSError, sqlite3.Error):
        pass
    return identity


def create_app(
    state_dir: Path,
    deployment: DeploymentConfig | None = None,
    *,
    runtime_binding_adapter: Any = None,
    agent_sandbox_backend: Any = None,
    campaign_runner_interval: float | None = None,
    campaign_scheduler: bool = True,
    campaign_stuck_scan_seconds: float = 300.0,
    campaign_unclaimed_autoreconcile_limit: int = 2,
    campaign_stuck_act_settings: Any = None,
    review_single_owner: bool = False,
    storage_retention: bool = False,
    code_review_git_remotes: Path | str | None = None,
    review_destinations: Any = None,
    mcp_broker: Any = None,
    mcp_oauth_origin: str | None = None,
    mcp_destination_data_classes: Any = None,
) -> FastAPI:
    """Build a control API with an explicit serving profile around initialized state."""

    from .admin import AdminStore
    from .admin_api import router as admin_router
    from .agent_authority import AgentAuthorityStore
    from .agent_authority_api import router as agent_authority_router
    from .agent_provenance_api import router as agent_provenance_router
    from .agent_provenance_store import AgentProvenanceStore
    from .agent_research import AgentResearchStore
    from .artifact_api import router as artifact_router
    from .artifact_disposition_api import router as artifact_disposition_router
    from .artifact_lineage_api import router as artifact_lineage_router
    from .astra import AstraStore
    from .astra_api import router as astra_router
    from .astra_status import AstraStatusStore
    from .astra_status_api import router as astra_status_router
    from .autonomy_api import router as autonomy_router
    from .capability_api import router as capability_router
    from .credential_health_api import router as credential_health_router
    from .credential_lease_api import router as credential_lease_router
    from .credential_leases import _FakeSecretBackend
    from .dataset_ingestion import DatasetIngestionStore
    from .dataset_ingestion_api import router as dataset_ingestion_router
    from .deploy_check_api import router as deploy_check_router
    from .deploy_request_api import router as deploy_request_router
    from .execution import ConcurrencyAboveCeiling, ExecutionStore
    from .execution_api import router as execution_router
    from .execution_run_receipt_api import router as execution_run_receipt_router
    from .experiments import ExperimentStore
    from .experiments_api import router as experiments_router
    from .external_agent_api import router as external_agent_router
    from .external_agents import ExternalAgentStore
    from .handoff_api import router as handoff_router
    from .handoffs import WorkspaceHandoffStore
    from .interaction import InteractionStore
    from .interaction_api import router as interaction_router
    from .interaction_api import worker_router as interaction_worker_router
    from .large_artifact_api import router as large_artifact_router
    from .observability import OperatorObservabilityStore
    from .provider_inputs import ProviderInputStore
    from .provider_inputs_api import router as provider_inputs_router
    from .provider_registration_api import router as provider_registration_router
    from .remote_execution import RemoteExecutionStore
    from .remote_execution_api import router as remote_execution_router
    from .research_api import router as research_router
    from .skill_api import router as skill_router
    from .skills import SkillStore
    from .snapshot_releases import SnapshotReleaseStore
    from .snapshots import SnapshotStore
    from .storage_retention_api import router as storage_retention_router

    # A malformed or out-of-range operator concurrency ceiling stops startup (ADR 0171).
    operator_concurrency_ceiling()
    deployment = deployment or DeploymentConfig.local()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    # Added first, so innermost: it reads the body RequestLimitsMiddleware has already bounded in
    # size and time, after the origin, host and readiness checks. Like FastAPI's own refusal of
    # malformed JSON, its 422 comes before the route authenticates the caller.
    app.add_middleware(RefuseSurrogateTextMiddleware)
    app.add_middleware(RequestLimitsMiddleware)
    app.state.deployment = deployment
    # Readiness (not the request gate) also waits for the first completed runner tick; set by
    # the runner thread. Without an in-process runner there is no tick to wait for.
    app.state.runner_ticked = threading.Event() if campaign_runner_interval is not None else None
    # ``tessera serve`` sets this once provider registration completed; plain apps leave None.
    app.state.providers_required = False

    # Resolved once: a relative path keeps naming the directory the app was started with.
    state_dir_digest = _state_dir_digest(state_dir)
    request_gate = RequestGate(state_dir)
    app.state.request_gate = request_gate

    @app.middleware("http")
    async def readiness_gate(request: Request, call_next: Any) -> Any:
        if request.url.path not in {"/health", "/health/live", "/health/ready"}:
            # The probe is a blocking SQLite read that may wait out a lock: run it off the
            # event loop so one locked probe never stalls every other request (ADR 0267).
            status = await run_in_threadpool(request_gate.status)
            # A held recovery is intentionally served for authenticated forensics;
            # Store rejects every mutation there. Schema/state failures admit no API.
            if status["status"] != "ready" and status["reason"] != "recovery_hold":
                return JSONResponse(
                    status_code=503, content={"detail": "Control plane is not ready."}
                )
        return await call_next(request)

    @app.get("/health/live")
    def liveness() -> dict[str, str]:
        return {"status": "live"}

    @app.get("/health")
    def legacy_health() -> dict[str, str]:
        """Keep the established local Compose probe response stable."""
        return {"status": "ok"}

    @app.get("/health/ready")
    def readiness() -> JSONResponse:
        ticked = app.state.runner_ticked
        status = readiness_status(
            state_dir,
            runner_ticked=None if ticked is None else ticked.is_set(),
            providers_registered=(providers_configured() if app.state.providers_required else None),
        )
        payload = {
            **status,
            **_stored_identity(state_dir, status["reason"]),
            "state_dir_digest": state_dir_digest,
            "deployment_profile": deployment.profile,
            "public_origin": deployment.public_origin,
        }
        # A requested Salad settlement policy that could not be used means the mode is off;
        # the closed code is shown here, and only then (the reply is otherwise unchanged).
        from . import salad_settlement_policy

        policy_warning = salad_settlement_policy.warning()
        if policy_warning is not None:
            payload["warnings"] = [policy_warning]
        return JSONResponse(
            status_code=200 if status["status"] == "ready" else 503, content=payload
        )

    try:
        store = Store(state_dir)
    except ValueError as error:
        # An older/newer schema must keep a Pod alive long enough for its readiness
        # probe to state the migration problem, while all authority remains closed.
        if "schema version" not in str(error) and "requires an explicit" not in str(error):
            raise
        app.state.store = None
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(deployment.trusted_hosts))
        app.add_middleware(RejectBrowserOriginsMiddleware)
        return app
    app.state.store = store
    from .dataset_snapshot_api import router as dataset_snapshot_router

    app.include_router(dataset_snapshot_router)
    from .runtime_binding_api import router as runtime_binding_router
    from .runtime_bindings import NativeBridgeUnavailable, RuntimeBindingStore

    app.state.runtime_bindings = RuntimeBindingStore(state_dir, runtime_binding_adapter)
    app.include_router(runtime_binding_router)
    from tessera_worker.agent_sandbox import SandboxUnsafe

    from .agent_sandbox_api import router as agent_sandbox_router

    app.state.agent_sandbox_backend = agent_sandbox_backend
    app.include_router(agent_sandbox_router)

    @app.exception_handler(SandboxUnsafe)
    async def unresolved_sandbox(request: Request, error: SandboxUnsafe):
        return JSONResponse(status_code=409, content={"detail": "sandbox_evidence_unresolved"})

    @app.exception_handler(NativeBridgeUnavailable)
    async def unavailable_runtime_bridge(request: Request, error: NativeBridgeUnavailable):
        return JSONResponse(status_code=503, content={"detail": "native_bridge_unavailable"})

    from .generated_output_api import router as generated_output_router

    app.include_router(generated_output_router)
    from .ordinary_docker_api import router as ordinary_docker_router

    app.include_router(ordinary_docker_router)
    from .capture_context_api import router as capture_context_router

    app.include_router(capture_context_router)
    app.state.admin = AdminStore(state_dir)
    app.include_router(admin_router)
    app.include_router(provider_registration_router)
    from .research_module_api import router as research_module_router
    from .research_module_commands import ResearchModuleStore

    app.state.research_modules = ResearchModuleStore(state_dir)
    app.include_router(research_module_router)
    from .research_experiment_api import router as experiment_router
    from .research_experiment_commands import ResearchExperimentStore

    app.state.experiment_definitions = ResearchExperimentStore(state_dir)
    app.include_router(experiment_router)
    from .plan_seals_api import PlanSealReadStore
    from .plan_seals_api import router as plan_seals_router

    # Read-only: the caller's project's plan seals; other projects' only as a count.
    app.state.plan_seal_reads = PlanSealReadStore(state_dir)
    app.include_router(plan_seals_router)
    from .research_experiment_validate_api import ExperimentValidateStore
    from .research_experiment_validate_api import router as experiment_validate_router

    # Read-only: dry-run plan validation and the experiment/extension schemas; stores nothing.
    app.state.experiment_validation = ExperimentValidateStore(state_dir)
    app.include_router(experiment_validate_router)
    from .gate_evidence_read_api import GateEvidenceReadStore
    from .gate_evidence_read_api import router as gate_evidence_read_router

    # Read-only: split locks and attempt split bindings for a person or an enrolled agent.
    app.state.gate_evidence_reads = GateEvidenceReadStore(state_dir)
    app.include_router(gate_evidence_read_router)
    from .attempt_ledger_api import router as attempt_ledger_router
    from .attempt_ledger_commands import AttemptLedgerStore

    app.state.attempt_ledger = AttemptLedgerStore(state_dir)
    app.include_router(attempt_ledger_router)
    from .cut_export_limit import ConfiguredResearchDataStore
    from .research_data_api import router as research_data_router

    app.state.research_data = ConfiguredResearchDataStore(state_dir)
    app.include_router(research_data_router)
    from .sealed_window_release_api import router as sealed_window_release_router

    app.include_router(sealed_window_release_router)
    from .trading_plugins import mount_trading_routers

    # Installed Trading plugin routers (tessera.trading.routers); each refuses with
    # trading_module_disabled until the module is enabled.
    mount_trading_routers(app)
    from .module_plugins import mount_module_routers

    # Other research modules' routers (tessera.module.routers). A module that is not enabled is
    # not loaded: core answers <namespace>_module_disabled in its place.
    mount_module_routers(app)
    from .license_labels_api import router as license_labels_router

    app.include_router(license_labels_router)
    from .model_spend_api import router as model_spend_router

    app.include_router(model_spend_router)
    # Declared here rather than in the router module, which another change owns (ADR 0202).
    declare_routes(
        model_spend_router,
        {
            "POST /model-spend/reservations": "propose",
            "POST /model-spend/reservations/{call_id}/settlement": "propose",
            "POST /model-spend/reservations/{call_id}/release": "propose",
            "POST /model-spend/reservations/{call_id}/resolution": "owner",
            "GET /model-spend/reservations/{call_id}": "read",
            "GET /model-spend": "read",
            "GET /model-spend/limits": "read",
            "PUT /model-spend/limits": "owner",
        },
    )
    app.state.storage_retention_state_dir = state_dir
    app.include_router(storage_retention_router)
    app.include_router(credential_health_router)
    app.include_router(deploy_check_router)
    app.include_router(deploy_request_router)
    app.state.external_agents = ExternalAgentStore(state_dir)
    app.include_router(external_agent_router)
    app.state.agent_authority = AgentAuthorityStore(state_dir)
    app.state.agent_research = AgentResearchStore(state_dir)
    app.include_router(agent_authority_router)
    from .review_jobs import NoDestinationsPolicy, ReviewJobStore
    from .review_jobs_api import router as review_jobs_router

    app.state.review_single_owner = review_single_owner
    app.state.review_jobs = ReviewJobStore(state_dir)
    app.state.review_jobs.single_owner = review_single_owner
    # Operator-attested review destinations (a file path or a loaded policy); none: every
    # submit is refused. A refused file raises ReviewDestinationsRefused (a ValueError) here,
    # so startup fails closed.
    if review_destinations is None:
        app.state.review_policy = NoDestinationsPolicy()
    else:
        from .review_destination_policy import (
            ReviewDestinationPolicy,
            load_review_destination_policy,
        )

        app.state.review_policy = (
            review_destinations
            if isinstance(review_destinations, ReviewDestinationPolicy)
            else load_review_destination_policy(review_destinations)
        )
    # Operator git remotes for code review submit (ADR 0108); none: submit is refused. A
    # malformed file raises ValueError/OSError here, so startup fails closed.
    app.state.code_review_git = None
    if code_review_git_remotes is not None:
        from .code_review_git import load_git_remotes

        app.state.code_review_git = load_git_remotes(code_review_git_remotes)
    app.include_router(review_jobs_router)
    from .agent_loop_control import AgentLoopControlStore
    from .agent_loop_control_api import router as agent_loop_control_router

    app.state.agent_loop_control = AgentLoopControlStore(state_dir)
    app.include_router(agent_loop_control_router)
    from .agent_talk import AgentTalkStore
    from .agent_talk_api import router as agent_talk_router

    app.state.agent_talk = AgentTalkStore(state_dir)
    app.include_router(agent_talk_router)
    from .agent_memory_api import router as agent_memory_router
    from .agent_memory_records import AgentMemoryStore

    app.state.agent_memory_records = AgentMemoryStore(state_dir)
    app.include_router(agent_memory_router)
    from .context_search_api import ContextSearchStore
    from .context_search_api import router as context_search_router

    app.state.context_search = ContextSearchStore(state_dir)
    # An owner's delete also removes the record from the full-text index.
    app.state.agent_memory_records.context_index = app.state.context_search.index
    app.include_router(context_search_router)
    from .people import PeopleStore
    from .people_api import router as people_router

    app.state.people = PeopleStore(state_dir)
    app.include_router(people_router)
    from .agent_research_results import AgentResultStore
    from .agent_research_results_api import router as agent_results_router

    app.state.agent_results = AgentResultStore(state_dir)
    app.include_router(agent_results_router)
    app.state.agent_provenance = AgentProvenanceStore(state_dir)
    app.include_router(agent_provenance_router)
    app.state.observability = OperatorObservabilityStore(state_dir)
    # Private in-memory development/test seam.  It has no persisted values or API
    # for inserting/resolving secret values.
    app.state.fake_secret_backend = _FakeSecretBackend()
    app.state.execution = ExecutionStore(state_dir)
    from .dataset_staging import DatasetStagingStore
    from .dataset_staging_api import router as dataset_staging_router
    from .egress_journal import EgressJournalStore
    from .egress_journal_api import router as egress_journal_router
    from .image_build_report import ImageBuildStore
    from .image_build_report import router as image_build_router
    from .public_fetch_report import PublicFetchStore
    from .public_fetch_report import router as public_fetch_router
    from .snapshot_chunks import ChunkedSnapshotStore
    from .snapshot_chunks_api import router as snapshot_chunks_router
    from .stage_watch import StageWatchStore
    from .stage_watch_api import router as stage_watch_router

    app.state.egress_journal = EgressJournalStore(state_dir)
    app.state.stage_watch = StageWatchStore(state_dir)
    app.state.public_fetch = PublicFetchStore(state_dir)
    app.state.image_build = ImageBuildStore(state_dir)
    app.state.dataset_staging = DatasetStagingStore(state_dir)
    app.state.chunked_snapshots = ChunkedSnapshotStore(state_dir)
    app.state.remote_execution = RemoteExecutionStore(state_dir)
    app.state.snapshot_releases = SnapshotReleaseStore(state_dir)
    app.state.skills = SkillStore(state_dir)
    app.state.handoffs = WorkspaceHandoffStore(state_dir)
    app.state.provider_inputs = ProviderInputStore(state_dir)
    app.include_router(execution_router)
    app.include_router(execution_run_receipt_router)
    declare_routes(
        execution_run_receipt_router,
        {
            "POST /worker/external-operations/{operation_id}/run-receipt": "worker",
            "GET /external-operations/{operation_id}/run-receipt": "read",
        },
    )
    app.include_router(provider_inputs_router)
    app.include_router(egress_journal_router)
    app.include_router(stage_watch_router)
    app.include_router(public_fetch_router)
    from .input_attestation_report import router as input_attestation_router

    app.include_router(input_attestation_router)
    app.include_router(image_build_router)
    app.include_router(dataset_staging_router)
    app.include_router(snapshot_chunks_router)
    app.include_router(credential_lease_router)
    app.include_router(capability_router)
    app.include_router(autonomy_router)
    app.include_router(remote_execution_router)
    app.include_router(skill_router)
    from .campaign_api import router as campaign_router
    from .campaign_store import CampaignStore
    from .snapshot_composition import SnapshotCompositionStore
    from .snapshot_composition_api import router as snapshot_composition_router
    from .worker_grants_api import router as worker_grants_router

    app.state.campaigns = CampaignStore(state_dir)
    app.state.snapshot_composition = SnapshotCompositionStore(state_dir)
    app.include_router(campaign_router)
    from .adaptive_series_api import router as adaptive_series_router
    from .campaign_stuck_api import router as campaign_stuck_router
    from .fidelity_cascade_api import router as fidelity_cascade_router

    app.include_router(adaptive_series_router)
    app.include_router(fidelity_cascade_router)
    app.include_router(campaign_stuck_router)
    declare_routes(
        campaign_stuck_router,
        {
            "GET /projects/{project_id}/campaign-stuck": "read",
            "GET /projects/{project_id}/campaign-stuck/heavy-local-audit": "read",
            "POST /projects/{project_id}/campaign-stuck/scan": "propose",
            "PUT /projects/{project_id}/campaign-stuck/settings": "owner",
            "POST /projects/{project_id}/campaign-stuck/{finding_id}/acknowledge": "propose",
        },
    )
    from .agent_campaign_reads import AgentCampaignReads
    from .agent_campaign_reads_api import router as agent_campaign_reads_router

    app.state.agent_campaign_reads = AgentCampaignReads(state_dir)
    app.include_router(agent_campaign_reads_router)
    from .stage_watch_read import StageWatchRead
    from .stage_watch_read import router as stage_watch_read_router

    app.state.stage_watch_read = StageWatchRead(state_dir)
    app.include_router(stage_watch_read_router)
    from .campaign_submissions import AgentSubmissionConfig, CampaignSubmissionStore
    from .campaign_submissions_api import router as campaign_submissions_router

    app.state.campaign_submissions = CampaignSubmissionStore(state_dir)
    # Off by default (ADR 0143): serve, or the embedding operator, replaces it.
    app.state.agent_submission = AgentSubmissionConfig()
    app.include_router(campaign_submissions_router)
    from .approval_delegations_api import router as approval_delegations_router
    from .delegated_decisions import DelegatedDecisionStore
    from .delegated_decisions_api import router as delegated_decisions_router

    # One store serves the delegation records and the decisions made under them (ADR 0122).
    app.state.delegated_decisions = DelegatedDecisionStore(state_dir)
    app.state.approval_delegations = app.state.delegated_decisions
    app.include_router(approval_delegations_router)
    declare_routes(
        approval_delegations_router,
        {
            "POST /projects/{project_id}/approval-delegations": "owner",
            "GET /projects/{project_id}/approval-delegations": "read",
            "GET /approval-delegations/{delegation_id}": "read",
            "POST /approval-delegations/{delegation_id}/renew": "owner",
            "POST /approval-delegations/{delegation_id}/revoke": "owner",
            "GET /approval-delegations/{delegation_id}/decisions": "read",
            "GET /approval-delegations/{delegation_id}/pending-campaigns": "read",
            "GET /projects/{project_id}/unattended-authority": "read",
        },
    )
    app.include_router(delegated_decisions_router)
    declare_routes(
        delegated_decisions_router,
        {
            "POST /campaigns/{campaign_id}/delegated-approval": "decide_delegated",
            "POST /campaigns/{campaign_id}/delegated-gate-decision": "decide_delegated",
            "GET /projects/{project_id}/delegation-escalations": "read",
        },
    )
    from .involvement_api import router as involvement_router
    from .owner_inbox_api import router as owner_inbox_router
    from .project_modules_api import router as project_modules_router

    app.include_router(owner_inbox_router)
    app.include_router(involvement_router)
    app.include_router(project_modules_router)
    from .mcp_connectors_api import mount as mount_mcp_connectors

    # Third-party MCP connectors. Without a broker nothing outside is contacted: tests and
    # sign-ins say so.
    mount_mcp_connectors(app, state_dir, mcp_broker, mcp_oauth_origin or deployment.public_origin)
    from .agent_external_mcp_api import mount as mount_agent_external_mcp

    # The granted connector tools, for an agent host that has only its own credential.
    # Without the operator's data classes every destination is refused.
    mount_agent_external_mcp(app, mcp_destination_data_classes)
    from .reasoning_admissions import ReasoningAdmissionCommands
    from .reasoning_admissions_api import router as reasoning_admissions_router

    # A person's or the host owner's recorded admission of the reasoning service (ADR 0163).
    app.state.reasoning_admissions = ReasoningAdmissionCommands(state_dir)
    app.include_router(reasoning_admissions_router)
    app.include_router(snapshot_composition_router)
    app.include_router(worker_grants_router)
    from .salad_unclaimed import SaladUnclaimedStore
    from .salad_unclaimed_api import router as salad_unclaimed_router

    app.state.salad_unclaimed = SaladUnclaimedStore(state_dir)
    app.include_router(salad_unclaimed_router)
    declare_routes(
        salad_unclaimed_router,
        {"POST /execution-grants/{grant_id}/reconcile-unclaimed-salad": "owner"},
    )
    from .salad_trueup import SaladTrueupStore
    from .salad_trueup_api import router as salad_trueup_router

    # Evidence-based Salad settlement: the true-up commands refuse while the policy is off.
    app.state.salad_trueup = SaladTrueupStore(state_dir)
    app.include_router(salad_trueup_router)
    declare_routes(
        salad_trueup_router,
        {
            "POST /salad/settlement/trueups": "owner",
            "POST /salad/settlement/release-enablement": "owner",
            "POST /salad/settlement/latch/ack": "owner",
            "GET /salad/settlement/status": "owner",
        },
    )
    from .salad_retryable_reconcile import SaladRetryableReconcileStore
    from .salad_retryable_reconcile_api import router as salad_retryable_router

    # ADR 0216: a person's reconcile of an unknown attempt as retryable infrastructure.
    app.state.salad_retryable_reconcile = SaladRetryableReconcileStore(state_dir)
    declare_routes(
        salad_retryable_router,
        {"POST /execution-grants/{grant_id}/reconcile-retryable-salad": "owner"},
    )
    app.include_router(salad_retryable_router)
    from .salad_group_state_api import SaladGroupStateStore
    from .salad_group_state_api import router as salad_group_state_router

    # Read-only operator read of an attempt's Salad group, made by its guardian; receipted.
    app.state.salad_group_state = SaladGroupStateStore(state_dir)
    declare_routes(
        salad_group_state_router,
        {"POST /campaign-attempts/{attempt_id}/salad-group-state": "owner"},
    )
    app.include_router(salad_group_state_router)
    app.include_router(artifact_router)
    app.include_router(large_artifact_router)
    app.include_router(artifact_disposition_router)
    app.include_router(artifact_lineage_router)
    app.state.research = DatasetIngestionStore(state_dir)
    app.state.experiments = ExperimentStore(state_dir)
    from .gate_evidence import GateEvidenceStore
    from .gate_evidence_api import router as gate_evidence_router
    from .gate_evidence_metrics_api import router as gate_evidence_metrics_router
    from .gate_evidence_programs_api import router as gate_evidence_programs_router

    app.state.gate_evidence = GateEvidenceStore(state_dir)
    app.state.interactions = InteractionStore(store)
    app.state.astra = AstraStore(store)
    app.state.astra_status = AstraStatusStore(store)
    snapshots = SnapshotStore(state_dir)
    app.include_router(research_router)
    app.include_router(dataset_ingestion_router)
    app.include_router(experiments_router)
    app.include_router(gate_evidence_router)
    app.include_router(gate_evidence_metrics_router)
    app.include_router(gate_evidence_programs_router)
    app.include_router(interaction_router)
    app.include_router(interaction_worker_router)
    app.include_router(astra_router)
    app.include_router(astra_status_router)
    app.include_router(handoff_router)
    from .agent_tools_api import router as agent_tools_router
    from .tool_registry import ESCALATION_CODES

    app.include_router(agent_tools_router)
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=list(deployment.trusted_hosts),
    )
    app.add_middleware(RejectBrowserOriginsMiddleware)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
        content: dict[str, Any] = {"detail": "Invalid request."}
        if is_campaign_path(request.url.path):
            # Campaign routes also say which fields and why, never the submitted values.
            content = request_error_body(error.errors(), error.body)
        return JSONResponse(status_code=422, content=content)

    @app.exception_handler(StoreError)
    async def store_error(_: Request, error: StoreError) -> JSONResponse:
        if isinstance(error, NotFound):
            status = 404
        elif isinstance(error, Conflict):
            status = 409
        elif isinstance(error, Forbidden):
            status = 403
        elif isinstance(error, ConcurrencyAboveCeiling):
            status = 422
        else:
            status = 400
        content: dict[str, Any] = {"detail": str(error)}
        if status == 404:
            # Every record that is missing or not visible answers the same generic code; a more
            # specific published code below replaces it.
            content["code"] = "not_found"
        code = getattr(error, "code", None)
        if isinstance(error, AccessRefused):
            content["code"] = error.code
        elif getattr(error, "registry_refusal", False) and isinstance(code, str) and code:
            # Route-access refusals, registry refusals and refusals relayed by the
            # registry-wrapped agent tool routes (ADR 0201) gain a stable code; apart from the
            # generic 404 code above and the coded holdout/plan-seal refusals below, every other
            # body stays {detail}.
            content["code"] = code
            if code in ESCALATION_CODES:
                content["escalation"] = True
        elif getattr(error, "coded_refusal", False) and isinstance(code, str) and code:
            # The documented holdout / plan-seal refusals of campaign submit, approval and
            # the other admission routes running the same sealed-input check (ADR 0068,
            # docs/trading-module-v1.md) carry their typed code; they are never escalations.
            content["code"] = code
        problems = getattr(error, "problems", None)
        if problems:
            # Campaign validate and submit: every problem, with its code and field path.
            content.update(body_fields(problems))
        return JSONResponse(status_code=status, content=content)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, error: StarletteHTTPException) -> Any:
        # One code for every 401, whatever was wrong with the credential. Other HTTP exceptions
        # (an unknown route's 404, a 405) keep the framework's own body.
        if error.status_code != 401 or not isinstance(error.detail, str):
            return await http_exception_handler(request, error)
        return JSONResponse(
            status_code=401,
            content={"detail": error.detail, "code": "unauthorized"},
            headers=error.headers,
        )

    # An integer the request model admitted but SQLite cannot hold is the caller's error. Only
    # that exact cause is: any other overflow is ours and stays a 500.
    @app.exception_handler(OverflowError)
    async def integer_out_of_range(_: Request, error: OverflowError) -> JSONResponse:
        if "SQLite INTEGER" not in str(error):
            raise error
        return JSONResponse(status_code=422, content=INVALID_REQUEST)

    @app.exception_handler(sqlite3.OperationalError)
    async def store_busy(_: Request, error: sqlite3.OperationalError) -> JSONResponse:
        # SQLITE_BUSY and SQLITE_LOCKED (extended codes keep the primary code in the low byte).
        if (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF not in {5, 6}:
            raise error
        return JSONResponse(
            status_code=503,
            content={"detail": "The control store is busy; retry shortly.", "code": "store_busy"},
            headers={"Retry-After": "1"},
        )

    @app.exception_handler(Exception)
    async def internal_error(_: Request, error: Exception) -> JSONResponse:
        # Fixed text only. Starlette re-raises the exception after this reply, so the server
        # log still has the traceback.
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error.", "code": "internal_error"},
        )

    @app.get("/me")
    def me(actor: Annotated[dict[str, Any], Depends(principal)]) -> dict[str, Any]:
        return store.me(actor)

    @app.get("/recovery")
    def recovery(actor: Annotated[dict[str, Any], Depends(principal)]) -> dict[str, Any]:
        return store.recovery_status(actor)

    @app.get("/operator/health")
    def operator_health(actor: Annotated[dict[str, Any], Depends(principal)]) -> dict[str, Any]:
        return app.state.observability.health(actor)

    @app.get("/operator/audit")
    def operator_audit(
        actor: Annotated[dict[str, Any], Depends(principal)],
        after: int = Query(default=0, ge=0, le=2**63 - 1),
        limit: int = Query(default=100, ge=1, le=200),
    ) -> dict[str, list[dict[str, Any]]]:
        return {"events": app.state.observability.audit_events(actor, after, limit)}

    @app.get("/credentials")
    def list_credentials(
        actor: Annotated[dict[str, Any], Depends(principal)],
        offset: int = Query(default=0, ge=0, le=2**63 - 1),
        limit: int = Query(default=100, ge=1, le=200),
    ) -> dict[str, list[dict[str, Any]]]:
        return {"credentials": store.list_credentials(actor, offset, limit)}

    @app.post("/credentials")
    def issue_credential(
        body: CreateCredential,
        actor: Annotated[dict[str, Any], Depends(principal)],
        key: Annotated[str, Depends(idempotency_key)],
    ) -> JSONResponse:
        token = body.token.get_secret_value()
        payload = body.model_dump(mode="json", exclude={"token"})
        # Preserve the pre-v50 command digest for ordinary credential retries.
        if payload.get("external_agent") is None:
            payload.pop("external_agent", None)
        payload["token_hash"] = _token_hash(token)
        status, response = store.issue_credential(
            actor, key, canonical_digest(payload), payload, token
        )
        return JSONResponse(status_code=status, content=response)

    @app.post("/credentials/{credential_id}/revoke")
    def revoke_credential(
        credential_id: str,
        actor: Annotated[dict[str, Any], Depends(principal)],
        key: Annotated[str, Depends(idempotency_key)],
    ) -> JSONResponse:
        payload = {"credential_id": credential_id}
        status, response = store.revoke_credential(
            actor, credential_id, key, canonical_digest(payload)
        )
        return JSONResponse(status_code=status, content=response)

    @app.post("/credentials/{credential_id}/renew")
    def renew_worker(
        credential_id: str,
        body: RenewWorkerCredential,
        actor: Annotated[dict[str, Any], Depends(principal)],
        key: Annotated[str, Depends(idempotency_key)],
    ) -> JSONResponse:
        payload = body.model_dump(mode="json")
        status, response = store.renew_worker_credential(
            actor, credential_id, key, canonical_digest(payload), payload
        )
        return JSONResponse(status_code=status, content=response)

    @app.get("/projects")
    def list_projects(
        actor: Annotated[dict[str, str], Depends(principal)],
        offset: int = Query(default=0, ge=0, le=2**63 - 1),
        limit: int = Query(default=100, ge=1, le=200),
    ) -> dict[str, Any]:
        return {"projects": store.list_projects(actor, offset, limit)}

    @app.post("/projects")
    def create_project(
        body: CreateProject,
        actor: Annotated[dict[str, str], Depends(principal)],
        key: Annotated[str, Depends(idempotency_key)],
    ) -> JSONResponse:
        # Omitted options stay out of the digest, so a retry of an earlier request still matches.
        payload = body.model_dump(mode="json", exclude_none=True)
        status, response = store.create_project(actor, key, canonical_digest(payload), payload)
        return JSONResponse(status_code=status, content=response)

    @app.get("/projects/{project_id}")
    def get_project(
        project_id: str, actor: Annotated[dict[str, str], Depends(principal)]
    ) -> dict[str, Any]:
        return store.get_project(actor, project_id)

    @app.get("/projects/{project_id}/tasks")
    def list_tasks(
        project_id: str,
        actor: Annotated[dict[str, str], Depends(principal)],
        offset: int = Query(default=0, ge=0, le=2**63 - 1),
        limit: int = Query(default=100, ge=1, le=200),
    ) -> dict[str, Any]:
        return {"tasks": store.list_tasks(actor, project_id, offset, limit)}

    @app.post("/projects/{project_id}/tasks")
    def create_task(
        project_id: str,
        body: CreateTask,
        actor: Annotated[dict[str, str], Depends(principal)],
        key: Annotated[str, Depends(idempotency_key)],
    ) -> JSONResponse:
        payload = body.model_dump(mode="json")
        status, response = store.create_task(
            actor, project_id, key, canonical_digest(payload), payload
        )
        return JSONResponse(status_code=status, content=response)

    @app.get("/tasks/{task_id}")
    def get_task(
        task_id: str, actor: Annotated[dict[str, str], Depends(principal)]
    ) -> dict[str, Any]:
        return store.get_task(actor, task_id)

    @app.get("/tasks/{task_id}/revisions")
    def list_task_revisions(
        task_id: str,
        actor: Annotated[dict[str, str], Depends(principal)],
        offset: int = Query(default=0, ge=0, le=2**63 - 1),
        limit: int = Query(default=100, ge=1, le=200),
    ) -> dict[str, list[dict[str, Any]]]:
        return {"revisions": store.list_task_revisions(actor, task_id, offset, limit)}

    @app.get("/tasks/{task_id}/plans/{plan_digest}")
    def get_current_task_plan(
        task_id: str,
        plan_digest: str,
        actor: Annotated[dict[str, str], Depends(principal)],
    ) -> dict[str, Any]:
        return store.get_current_task_plan(actor, task_id, plan_digest)

    @app.put("/tasks/{task_id}/plan")
    def revise_task_plan(
        task_id: str,
        body: ReviseTaskPlan,
        actor: Annotated[dict[str, str], Depends(principal)],
        key: Annotated[str, Depends(idempotency_key)],
    ) -> JSONResponse:
        payload = body.model_dump(mode="json")
        status, response = store.revise_task_plan(
            actor, task_id, key, canonical_digest(payload), payload
        )
        return JSONResponse(status_code=status, content=response)

    @app.post("/tasks/{task_id}/approve")
    def approve_task(
        task_id: str,
        body: ApproveTask,
        actor: Annotated[dict[str, str], Depends(principal)],
        key: Annotated[str, Depends(idempotency_key)],
    ) -> JSONResponse:
        payload = body.model_dump(mode="json", exclude_none=True)
        status, response = store.approve_task(
            actor,
            task_id,
            key,
            canonical_digest(payload),
            body.expected_revision,
            body.expected_plan_digest,
        )
        return JSONResponse(status_code=status, content=response)

    @app.get("/projects/{project_id}/labbook")
    def labbook(
        project_id: str,
        actor: Annotated[dict[str, str], Depends(principal)],
        after: int = Query(default=0, ge=0, le=2**63 - 1),
        limit: int = Query(default=100, ge=1, le=200),
    ) -> dict[str, list[dict[str, Any]]]:
        return {"events": store.labbook(actor, project_id, after, limit)}

    @app.get("/projects/{project_id}/snapshots")
    def list_snapshots(
        project_id: str,
        actor: Annotated[dict[str, Any], Depends(principal)],
        offset: int = Query(default=0, ge=0, le=2**63 - 1),
        limit: int = Query(default=100, ge=1, le=200),
    ) -> dict[str, Any]:
        return {"snapshots": snapshots.list_snapshots(actor, project_id, offset, limit)}

    @app.get("/snapshots/{snapshot_id}")
    def get_snapshot(
        snapshot_id: str, actor: Annotated[dict[str, Any], Depends(principal)]
    ) -> dict[str, Any]:
        return snapshots.get_snapshot(actor, snapshot_id)

    declare_routes(
        app.router,
        {
            "GET /health/live": "public",
            "GET /health": "public",
            "GET /health/ready": "public",
            "GET /me": "read",
            "GET /recovery": "read",
            "GET /operator/health": "owner",
            "GET /operator/audit": "owner",
            "GET /credentials": "owner",
            "POST /credentials": "owner",
            # Any credential may revoke itself; revoking another needs the owner (store.py).
            "POST /credentials/{credential_id}/revoke": "propose",
            "POST /credentials/{credential_id}/renew": "owner",
            "GET /projects": "read",
            "POST /projects": "owner",
            "GET /projects/{project_id}": "read",
            "GET /projects/{project_id}/tasks": "read",
            "POST /projects/{project_id}/tasks": "propose",
            "GET /tasks/{task_id}": "read",
            "GET /tasks/{task_id}/revisions": "read",
            "GET /tasks/{task_id}/plans/{plan_digest}": "read",
            "PUT /tasks/{task_id}/plan": "owner",
            "POST /tasks/{task_id}/approve": "owner",
            "GET /projects/{project_id}/labbook": "read",
            "GET /projects/{project_id}/snapshots": "read",
            "GET /snapshots/{snapshot_id}": "read",
        },
    )

    if campaign_runner_interval is not None:
        # In-process campaign runner: started and stopped with the ASGI lifespan, composed
        # with (never replacing) the existing lifespan.
        previous_lifespan = app.router.lifespan_context

        @asynccontextmanager
        async def runner_lifespan(application: FastAPI):
            from . import campaign_runner

            handle = campaign_runner.start_background(
                state_dir,
                campaign_runner_interval,
                scheduler=campaign_scheduler,
                unclaimed_autoreconcile_limit=campaign_unclaimed_autoreconcile_limit,
                on_tick=application.state.runner_ticked.set,
            )
            try:
                async with previous_lifespan(application) as state:
                    yield state
            finally:
                handle.stop()

        app.router.lifespan_context = runner_lifespan

    # The stuck-campaign scanner reads findings only and is independent of the runner: it runs
    # whenever the service does (interval 0 disables it), including with --no-campaign-runner.
    scanner_previous = app.router.lifespan_context

    @asynccontextmanager
    async def scanner_lifespan(application: FastAPI):
        from . import campaign_stuck, campaign_stuck_act

        # ADR 0295 addendum: the optional acting step, off unless the operator's config key
        # turns it on; it calls the sanctioned commands' own store methods.
        act_settings = campaign_stuck_act_settings or campaign_stuck_act.ActSettings()
        after_pass = campaign_stuck_act.make_pass(
            state_dir / "tessera.sqlite3",
            act_settings,
            application.state.campaigns,
            application.state.salad_retryable_reconcile,
        )
        scanner = campaign_stuck.start_background(
            state_dir / "tessera.sqlite3",
            campaign_stuck_scan_seconds,
            **({} if after_pass is None else {"after_pass": after_pass}),
        )
        try:
            async with scanner_previous(application) as state:
                yield state
        finally:
            scanner.stop()

    app.router.lifespan_context = scanner_lifespan

    # Worker enrollment expiry (ADR 0240): records one operator audit event when a registered
    # worker credential nears or passes its renewable expiry or seven-day bound.
    enrollment_previous = app.router.lifespan_context

    @asynccontextmanager
    async def enrollment_lifespan(application: FastAPI):
        from . import worker_enrollment_health

        handle = worker_enrollment_health.start_background(state_dir / "tessera.sqlite3")
        try:
            async with enrollment_previous(application) as state:
                yield state
        finally:
            handle.stop()

    app.router.lifespan_context = enrollment_lifespan

    # The context search index: copies what changed in the allowlisted sources. A search reads
    # rows the pass has not reached from their own tables, so it never waits for one.
    context_previous = app.router.lifespan_context

    @asynccontextmanager
    async def context_lifespan(application: FastAPI):
        from . import context_index

        search = application.state.context_search
        handle = context_index.start_background(search.database_path, search.index)
        try:
            async with context_previous(application) as state:
                yield state
        finally:
            handle.stop()

    app.router.lifespan_context = context_lifespan

    if storage_retention:
        # Retention timer: reports (dry run) or, only when the operator's policy sets
        # auto_apply, applies; composed with the existing lifespan like the runner.
        retention_previous = app.router.lifespan_context

        @asynccontextmanager
        async def retention_lifespan(application: FastAPI):
            from . import storage_retention as retention

            handle = retention.start_background(state_dir)
            try:
                async with retention_previous(application) as state:
                    yield state
            finally:
                handle.stop()

        app.router.lifespan_context = retention_lifespan

    return app


def _unauthorized() -> NoReturn:
    raise HTTPException(
        status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Bearer"}
    )
