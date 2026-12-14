"""Control API for research data: connectors, ingests, journal, log checks, cuts (ADR 0199).

Agents with ``data:read`` read; agents with ``data:propose`` propose an ingest or a cut. Only
the instance owner runs an ingest or executes a cut (no agent route does). Every action has a
typed request and response model, and every POST documents its 409 codes (the prefix of
``detail``, listed in ``DATA_CONFLICT_CODES``), as the module and experiment APIs do.

GET reads take ``as_of_cursor`` and answer with ``cursor`` (``research_read_cursor``;
the revision covers the data tables, the operator config, installed connectors and the
data-root files): the same cursor gives the same bytes, or ``cursor_moved``.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .dated_rows import DatedRowError, check_event_bound
from .execution_api import Key
from .external_agent_api import Actor
from .licensed_admission import POLICY_CONFLICT_CODES, LicencePolicy
from .research_api_errors import CodedErrorRoute, RefusalOut
from .research_data_commands import ResearchDataStore
from .research_read_cursor import CURSOR_MOVED, CURSOR_UNSTABLE, AsOfCursor, pinned_read
from .route_access import declare_routes

# refusals from this router carry a machine-readable ``code`` beside ``detail``.
router = APIRouter(route_class=CodedErrorRoute)
ConnectorId = Annotated[
    str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$", max_length=128)
]
RequestId = Annotated[str, StringConstraints(pattern=r"^dreq_[0-9a-f]{32}$")]
SnapshotId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Day = Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
Instant = Annotated[
    str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
]
Rationale = Annotated[str, StringConstraints(min_length=1, max_length=500)]
Name = Annotated[str, StringConstraints(min_length=1, max_length=256)]

DATA_CONFLICT_CODES: dict[str, str] = {
    "connector_unknown": "no installed connector has that id",
    "connector_broken": "the connector's entry point failed to load",
    "connector_not_runnable": "the connector has no control-API runner or request schema",
    "connector_not_configured": "the operator config does not list the connector",
    "connector_secret_unavailable": "a secret ref the connector needs is missing or unsafe",
    "ingest_request_invalid": "the request does not match the connector's request schema, "
    "or names a secret-looking field",
    "ingest_window_too_long": "the window is longer than the connector or operator allows",
    "ingest_rate_limited": "the connector already ran its allowed runs this UTC day",
    "ingest_cost_limited": "the declared cost would pass the operator's daily_cost_cents_max",
    "data_not_configured": "the operator has not configured research data",
    "data_config_invalid": "research-data.json is unsafe or invalid",
    "data_request_not_pending": "the request was already run, rejected or withdrawn",
    "data_request_digest_stale": "expected_request_digest does not match",
    "data_request_kind_mismatch": "the request is not of the kind this action takes",
    "storage_unavailable": "the configured storage provider is missing, misconfigured or "
    "failed (fails closed; never falls back to local files)",
    **POLICY_CONFLICT_CODES,  # licence policies
    CURSOR_MOVED: "the data state changed since as_of_cursor; read again without it",
    CURSOR_UNSTABLE: "the data state kept changing during the read; retry",
}


def _conflicts(*codes: str) -> dict[int | str, dict[str, Any]]:
    listed = "; ".join(f"`{code}`: {DATA_CONFLICT_CODES[code]}" for code in codes)
    return {409: {"model": RefusalOut, "description": "Conflict. Codes: " + listed}}


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Out(BaseModel):
    model_config = ConfigDict(extra="allow")


class Window(_In):
    start: Day
    end: Day


class ProposeIngest(_In):
    """``request`` must validate against the connector's ``request_schema`` (GET
    /data/connectors). Vendor keys are never part of it: the operator config names them."""

    connector_id: ConnectorId
    request: dict[str, Any]
    window: Window
    full_file: bool = False


class ProposeCut(_In):
    """``as_of_cut``: the view knowable at ``as_of`` (``latest`` or every ``vintages``
    release). ``log_export``: every release; available only at its latest known time.
    ``event_bound`` (a UTC day or ``...Z`` instant, optional, may be after ``as_of``) also
    drops every row dated after it; the executed cut then reports its ``row_date_coverage``."""

    connector_id: ConnectorId
    kind: Literal["as_of_cut", "log_export"] = "as_of_cut"
    as_of: Instant | None = None
    mode: Literal["latest", "vintages"] | None = None
    recorded_by: Instant | None = None
    fields: Annotated[list[Name], Field(min_length=1, max_length=1000)] | None = None
    entities: Annotated[list[Name], Field(min_length=1, max_length=10_000)] | None = None
    event_bound: Day | Instant | None = None

    @model_validator(mode="after")
    def _shape(self) -> ProposeCut:
        if self.kind == "as_of_cut" and self.as_of is None:
            raise ValueError("an as_of cut needs as_of")
        if self.kind == "log_export" and any(
            value is not None
            for value in (
                self.as_of,
                self.mode,
                self.recorded_by,
                self.fields,
                self.entities,
                self.event_bound,
            )
        ):
            raise ValueError("a log export takes only connector_id")
        if self.event_bound is not None:
            try:
                check_event_bound(self.event_bound)
            except DatedRowError as error:
                raise ValueError(str(error)) from None
        return self


class DecideRequest(_In):
    """Name the exact request digest you decide (read it with GET /data/requests/{id})."""

    expected_request_digest: Digest
    rationale: Rationale | None = None


class CheckAvailability(_In):
    """A campaign spec as you would submit it; nothing is stored or submitted."""

    spec: dict[str, Any]


class LimitsOut(_Out):
    max_runs_per_day: int
    max_window_days: int
    cost_cents_per_run: int


class ConnectorOut(_Out):
    connector_id: str
    installed: bool
    broken: str | None = None
    connector_version: str | None = None
    licence_label: str | None = None
    licence_verification: str | None = None
    known_at_basis: Literal["retrieved", "source"] | None = None
    request_schema: dict[str, Any] | None = None
    secret_names: list[str] = []
    declared_limits: LimitsOut | None = None
    limits: LimitsOut | None = None
    runnable: bool = False
    configured: bool = False
    has_log: bool = False


class StorageProviderOut(_Out):
    provider_id: str
    installed: bool
    broken: str | None = None
    active: bool = False
    provider_version: str | None = None
    summary: str | None = None
    config_schema: dict[str, Any] | None = None
    secret_names: list[str] = []
    supports_object_lock: bool = False
    immutable_custody: bool = False
    capabilities: list[str] = []
    manifest_digest: str | None = None


class StorageListOut(_Out):
    configured: bool
    active_provider: str
    configured_secret_names: list[str] = []
    providers: list[StorageProviderOut]
    cursor: str


class ConnectorListOut(_Out):
    connectors: list[ConnectorOut]
    configured: bool
    daily_cost_cents_max: int | None = None
    cursor: str


class DataRequestOut(_Out):
    id: str
    kind: Literal["ingest", "cut"]
    connector_id: str
    request: dict[str, Any]
    request_digest: str
    status: Literal["proposed", "running", "succeeded", "failed", "rejected"]
    approval_class: str | None = None
    created_at: str
    created_by: str
    decided_at: str | None = None
    decided_by: str | None = None
    rationale: str | None = None
    cost_cents: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    result: dict[str, Any] | None = None


class DataRequestListOut(_Out):
    requests: list[DataRequestOut]
    cursor: str


class DataRequestReadOut(DataRequestOut):
    cursor: str


class JournalOut(_Out):
    connector_id: str
    ingests: list[dict[str, Any]]
    interrupted: list[dict[str, Any]]
    raw_payloads: int
    cursor: str


class LogVerifyOut(_Out):
    connector_id: str
    ok: bool
    entries: int | None = None
    head: str | None = None
    knowable_through: str | None = None
    problem: str | None = None
    cursor: str


class CutFileOut(_Out):
    relative_path: str
    size: int
    sha256: str
    content: str


class CutExportOut(_Out):
    request_id: str
    available_at: str | None
    files: list[CutFileOut]
    cursor: str


class CutAvailabilityOut(_Out):
    request_id: str
    available_at: str | None
    kind: str | None = None
    as_of: str | None = None
    known_through: str | None = None
    row_count: int | None = None
    log_head: str | None = None
    log_head_in_current_log: bool
    availability: str
    cursor: str


class SnapshotAvailabilityOut(_Out):
    snapshot_id: str
    available_at: str | None
    refused: str | None = None
    detail: str | None = None
    cursor: str


class AvailabilityCheckOut(_Out):
    admitted: bool
    strict: bool
    code: str | None = None
    detail: str | None = None


def data(request: Request) -> ResearchDataStore:
    return request.app.state.research_data


Data = Annotated[ResearchDataStore, Depends(data)]


def _result(value: tuple[int, dict[str, Any]]) -> JSONResponse:
    status, body = value
    return JSONResponse(status_code=status, content=body)


_PINNED = (CURSOR_MOVED, CURSOR_UNSTABLE)
_READ_CONFLICTS = _conflicts(
    "connector_unknown", "data_not_configured", "data_config_invalid", *_PINNED
)
_PINNED_CONFLICTS = _conflicts(*_PINNED)


def _pinned(store: ResearchDataStore, read, as_of: str | None) -> dict[str, Any]:
    return pinned_read(store.read_revision, read, as_of)


@router.get("/data/storage", response_model=StorageListOut, responses=_PINNED_CONFLICTS)
def list_storage(actor: Actor, store: Data, as_of_cursor: AsOfCursor = None) -> dict[str, Any]:
    """Storage providers: built-in ``local`` and installed plugins, each with its
    manifest (version, config schema, secret names, lock/immutability flags, capabilities)
    and which one the operator config selects. Never a secret value, bucket or endpoint."""
    return _pinned(store, lambda: store.list_storage(actor), as_of_cursor)


@router.get("/data/connectors", response_model=ConnectorListOut, responses=_PINNED_CONFLICTS)
def list_connectors(actor: Actor, store: Data, as_of_cursor: AsOfCursor = None) -> dict[str, Any]:
    """Installed connectors: version, licence label (declared vocabulary, not legal
    verification), known_at basis, request schema, secret names (never values) and limits."""
    return _pinned(store, lambda: store.list_connectors(actor), as_of_cursor)


@router.get("/data/requests", response_model=DataRequestListOut, responses=_PINNED_CONFLICTS)
def list_requests(
    actor: Actor,
    store: Data,
    kind: Literal["ingest", "cut"] | None = Query(default=None),
    status: Literal["proposed", "running", "succeeded", "failed", "rejected"] | None = Query(
        default=None
    ),
    as_of_cursor: AsOfCursor = None,
) -> dict[str, Any]:
    return _pinned(
        store, lambda: store.list_requests(actor, kind=kind, status=status), as_of_cursor
    )


@router.get(
    "/data/requests/{request_id}",
    response_model=DataRequestReadOut,
    responses=_PINNED_CONFLICTS,
)
def get_request(
    request_id: RequestId, actor: Actor, store: Data, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    return _pinned(store, lambda: store.get_request(actor, request_id), as_of_cursor)


@router.get("/data/journal/{connector_id}", response_model=JournalOut, responses=_READ_CONFLICTS)
def read_journal(
    connector_id: ConnectorId, actor: Actor, store: Data, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    """Finished ingest reports, and ``started`` entries with no report (``interrupted``)."""
    return _pinned(store, lambda: store.journal(actor, connector_id), as_of_cursor)


@router.get(
    "/data/logs/{connector_id}/verify", response_model=LogVerifyOut, responses=_READ_CONFLICTS
)
def verify_log(
    connector_id: ConnectorId, actor: Actor, store: Data, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    """Re-read and re-verify every line of the connector's hash-chained log."""
    return _pinned(store, lambda: store.verify_log(actor, connector_id), as_of_cursor)


@router.get(
    "/data/cuts/{request_id}/export", response_model=CutExportOut, responses=_PINNED_CONFLICTS
)
def export_cut(
    request_id: RequestId, actor: Actor, store: Data, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    """The executed cut's ``dated-rows.json`` and ``dated-rows.jsonl``, ready to upload as an
    inline snapshot (16 MiB at most; a chunked dated-rows snapshot is refused at admission)."""
    return _pinned(store, lambda: store.cut_files(actor, request_id), as_of_cursor)


@router.get(
    "/data/cuts/{request_id}/availability",
    response_model=CutAvailabilityOut,
    responses=_PINNED_CONFLICTS,
)
def cut_availability(
    request_id: RequestId, actor: Actor, store: Data, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    """The ``available_at`` admission will derive from this cut, and whether the cut's
    ``log_head`` is in the connector's current chain."""
    return _pinned(store, lambda: store.cut_availability(actor, request_id), as_of_cursor)


@router.get(
    "/data/snapshots/{snapshot_id}/availability",
    response_model=SnapshotAvailabilityOut,
    responses=_PINNED_CONFLICTS,
)
def snapshot_availability(
    snapshot_id: SnapshotId, actor: Actor, store: Data, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    """What admission reads from an uploaded snapshot, or the code it would refuse with."""
    return _pinned(store, lambda: store.snapshot_availability(actor, snapshot_id), as_of_cursor)


@router.post("/data/availability-check", response_model=AvailabilityCheckOut)
def check_availability(body: CheckAvailability, actor: Actor, store: Data) -> dict[str, Any]:
    """Dry run of admission's as-of check for a spec, before submit. Read-only: it never
    conflicts; a refusal is ``admitted: false`` with admission's code."""
    return store.check_availability(actor, body.spec)


@router.post(
    "/data/ingests",
    status_code=201,
    response_model=DataRequestOut,
    responses=_conflicts(
        "connector_unknown",
        "connector_broken",
        "connector_not_runnable",
        "ingest_request_invalid",
        "ingest_window_too_long",
    ),
)
def propose_ingest(body: ProposeIngest, actor: Actor, key: Key, store: Data) -> JSONResponse:
    """Propose an ingest. Nothing is fetched until the instance owner runs it."""
    return _result(store.propose_ingest(actor, key, body.model_dump(mode="json")))


@router.post(
    "/data/cuts",
    status_code=201,
    response_model=DataRequestOut,
    responses=_conflicts("connector_unknown", "connector_broken"),
)
def propose_cut(body: ProposeCut, actor: Actor, key: Key, store: Data) -> JSONResponse:
    """Propose a cut. Nothing is written until the instance owner executes it."""
    payload = body.model_dump(mode="json", exclude_none=True)
    return _result(store.propose_cut(actor, key, payload))


_DECIDE = ("data_request_not_pending", "data_request_digest_stale")


@router.post(
    "/data/ingests/{request_id}/run",
    response_model=DataRequestOut,
    responses=_conflicts(
        *_DECIDE,
        "data_request_kind_mismatch",
        "data_not_configured",
        "data_config_invalid",
        "connector_unknown",
        "connector_broken",
        "connector_not_configured",
        "connector_secret_unavailable",
        "ingest_window_too_long",
        "ingest_rate_limited",
        "ingest_cost_limited",
        "storage_unavailable",
    ),
)
def run_ingest(
    request_id: RequestId, body: DecideRequest, actor: Actor, key: Key, store: Data
) -> JSONResponse:
    """Owner only. Runs the proposed ingest now and returns the recorded outcome. A replay of
    the same idempotency key returns the ``running`` record; read the request for the result."""
    return _result(store.run_ingest(actor, key, request_id, body.model_dump(mode="json")))


@router.post(
    "/data/cuts/{request_id}/execute",
    response_model=DataRequestOut,
    responses=_conflicts(
        *_DECIDE,
        "data_request_kind_mismatch",
        "data_not_configured",
        "data_config_invalid",
        "connector_unknown",
        "connector_broken",
        "storage_unavailable",
    ),
)
def execute_cut(
    request_id: RequestId, body: DecideRequest, actor: Actor, key: Key, store: Data
) -> JSONResponse:
    """Owner only. Writes the cut into a new directory and records its derived availability."""
    return _result(store.execute_cut(actor, key, request_id, body.model_dump(mode="json")))


@router.post(
    "/data/requests/{request_id}/reject",
    response_model=DataRequestOut,
    responses=_conflicts(*_DECIDE),
)
def reject_request(
    request_id: RequestId, body: DecideRequest, actor: Actor, key: Key, store: Data
) -> JSONResponse:
    """Owner only: close a proposed ingest or cut without running it."""
    return _result(store.reject(actor, key, request_id, body.model_dump(mode="json")))


@router.post(
    "/data/requests/{request_id}/withdraw",
    response_model=DataRequestOut,
    responses=_conflicts(*_DECIDE),
)
def withdraw_request(
    request_id: RequestId, body: DecideRequest, actor: Actor, key: Key, store: Data
) -> JSONResponse:
    """The proposer (or the owner) closes a proposed request (``approval_class=withdrawn``)."""
    return _result(store.withdraw(actor, key, request_id, body.model_dump(mode="json")))


# -- licence policies for licensed-input admission --------------------------------

PolicyId = Annotated[str, StringConstraints(pattern=r"^lpol_[0-9a-f]{32}$")]


class LicencePolicyOut(_Out):
    policy_id: str
    licence_label: str
    version: int
    policy: dict[str, Any]
    policy_digest: str
    status: Literal["proposed", "approved", "rejected", "withdrawn", "superseded", "revoked"]
    project_id: str | None = None
    created_at: str
    created_by: str
    decided_at: str | None = None
    decided_by: str | None = None
    approval_class: str | None = None
    rationale: str | None = None
    revoked_at: str | None = None
    revoked_by: str | None = None
    # set on a revoke's response: what the reconcile job does with existing objects
    on_cancel: Literal["keep", "delete"] | None = None


class LicencePolicyListOut(_Out):
    policies: list[LicencePolicyOut]


class DecideLicencePolicy(_In):
    """Name the exact policy digest you decide (read it with GET /data/licence-policies)."""

    expected_policy_digest: Digest
    rationale: Rationale | None = None


_POLICY_DECIDE = _conflicts("licence_policy_not_pending", "licence_policy_digest_stale")


@router.get(
    "/data/licence-policies", response_model=LicencePolicyListOut, responses=_PINNED_CONFLICTS
)
def list_licence_policies(
    actor: Actor,
    store: Data,
    licence_label: str | None = Query(default=None, max_length=32),
    as_of_cursor: AsOfCursor = None,
) -> dict[str, Any]:
    """Licence policies for licensed-input admission, every version and status. Only an
    ``approved`` policy admits a ``dated_licensed`` placement."""
    return _pinned(
        store, lambda: store.list_licence_policies(actor, licence_label=licence_label), as_of_cursor
    )


@router.get(
    "/data/licence-policies/{policy_id}",
    response_model=LicencePolicyOut,
    responses=_PINNED_CONFLICTS,
)
def get_licence_policy(
    policy_id: PolicyId, actor: Actor, store: Data, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    return _pinned(store, lambda: store.get_licence_policy(actor, policy_id), as_of_cursor)


@router.post(
    "/data/licence-policies",
    status_code=201,
    response_model=LicencePolicyOut,
    responses=_conflicts("licence_policy_label_reserved"),
)
def propose_licence_policy(
    body: LicencePolicy, actor: Actor, key: Key, store: Data
) -> JSONResponse:
    """Propose a policy (a new version for its label). Nothing is admitted until the
    instance owner approves it."""
    return _result(store.propose_licence_policy(actor, key, body.model_dump(mode="json")))


@router.post(
    "/data/licence-policies/{policy_id}/approve",
    response_model=LicencePolicyOut,
    responses=_POLICY_DECIDE,
)
def approve_licence_policy(
    policy_id: PolicyId, body: DecideLicencePolicy, actor: Actor, key: Key, store: Data
) -> JSONResponse:
    """Owner only. Approves the policy and supersedes the label's previous approved one."""
    payload = body.model_dump(mode="json")
    return _result(store.decide_licence_policy(actor, key, policy_id, "approve", payload))


@router.post(
    "/data/licence-policies/{policy_id}/reject",
    response_model=LicencePolicyOut,
    responses=_POLICY_DECIDE,
)
def reject_licence_policy(
    policy_id: PolicyId, body: DecideLicencePolicy, actor: Actor, key: Key, store: Data
) -> JSONResponse:
    """Owner only: close a proposed policy without approving it."""
    payload = body.model_dump(mode="json")
    return _result(store.decide_licence_policy(actor, key, policy_id, "reject", payload))


@router.post(
    "/data/licence-policies/{policy_id}/withdraw",
    response_model=LicencePolicyOut,
    responses=_POLICY_DECIDE,
)
def withdraw_licence_policy(
    policy_id: PolicyId, body: DecideLicencePolicy, actor: Actor, key: Key, store: Data
) -> JSONResponse:
    """The proposer (or the owner) closes a proposed policy."""
    payload = body.model_dump(mode="json")
    return _result(store.decide_licence_policy(actor, key, policy_id, "withdraw", payload))


@router.post(
    "/data/licence-policies/{policy_id}/revoke",
    response_model=LicencePolicyOut,
    responses=_conflicts("licence_policy_not_active", "licence_policy_digest_stale"),
)
def revoke_licence_policy(
    policy_id: PolicyId, body: DecideLicencePolicy, actor: Actor, key: Key, store: Data
) -> JSONResponse:
    """Owner only: revoke an approved policy (the licence ended). Every licensed placement
    under its label is refused from now on; ``on_cancel`` in the reply says whether the
    reconcile job keeps or deletes the existing objects."""
    payload = body.model_dump(mode="json")
    return _result(store.revoke_licence_policy(actor, key, policy_id, payload))


# Route access (ADR 0202). Each class carries over the permission this router's handlers
# already enforce, as listed in the research tool manifest (``tessera_mcp.tool_manifest``):
# agent reads ``read``, agent proposals ``propose``, owner-signed delegated decisions
# ``decide_delegated``, and the instance owner's decisions ``owner``.
declare_routes(
    router,
    {
        "POST /data/availability-check": "read",
        "GET /data/connectors": "read",
        "POST /data/cuts": "propose",
        "GET /data/cuts/{request_id}/availability": "read",
        "POST /data/cuts/{request_id}/execute": "owner",
        "GET /data/cuts/{request_id}/export": "read",
        "POST /data/ingests": "propose",
        "POST /data/ingests/{request_id}/run": "owner",
        "GET /data/journal/{connector_id}": "read",
        "GET /data/licence-policies": "read",
        "POST /data/licence-policies": "propose",
        "GET /data/licence-policies/{policy_id}": "read",
        "POST /data/licence-policies/{policy_id}/approve": "owner",
        "POST /data/licence-policies/{policy_id}/reject": "owner",
        "POST /data/licence-policies/{policy_id}/revoke": "owner",
        "POST /data/licence-policies/{policy_id}/withdraw": "propose",
        "GET /data/logs/{connector_id}/verify": "read",
        "GET /data/requests": "read",
        "GET /data/requests/{request_id}": "read",
        "POST /data/requests/{request_id}/reject": "owner",
        "POST /data/requests/{request_id}/withdraw": "propose",
        "GET /data/snapshots/{snapshot_id}/availability": "read",
        "GET /data/storage": "read",
    },
)
