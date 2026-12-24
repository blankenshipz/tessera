"""Control API for research data: connectors, ingests, journal, log checks, cuts (ADR 0199)
and the fold-cut builder (ADR 0342).

Agents with ``data:read`` read; agents with ``data:propose`` propose an ingest or a cut. Only
the instance owner runs an ingest or executes a cut (no agent route does). Every action has a
typed request and response model, and every POST documents its 409 codes (the prefix of
``detail``, listed in ``DATA_CONFLICT_CODES``), as the module and experiment APIs do.

GET reads take ``as_of_cursor`` and answer with ``cursor`` (``research_read_cursor``;
the revision covers the data tables, the operator config, installed connectors and the
data-root files): the same cursor gives the same bytes, or ``cursor_moved``.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_serializer,
    model_validator,
)

from .dated_rows import DatedRowError, check_event_bound, check_event_floor, parse_utc
from .execution_api import Key
from .external_agent_api import Actor
from .licensed_admission import POLICY_CONFLICT_CODES, LicencePolicy
from .research_api_errors import CodedErrorRoute, RefusalOut
from .research_data_commands import (
    DEFAULT_STALE_SECONDS,
    MIN_STALE_SECONDS,
    ResearchDataStore,
)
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
    "connector_secret_unavailable": "a secret the connector needs has no ref, or its file is "
    "missing, unreadable or unsafe (the detail names the connector and the file)",
    "ingest_request_invalid": "the request does not match the connector's request schema, "
    "or names a secret-looking field",
    "ingest_window_too_long": "the window is longer than the connector or operator allows",
    "ingest_rate_limited": "the connector already ran its allowed runs this UTC day "
    "(failed runs and replays do not count)",
    "ingest_cost_limited": "the declared cost would pass the operator's daily_cost_cents_max",
    "connector_replay_unavailable": "custody holds no complete download that matches; run or "
    "validate the ingest again",
    "data_request_not_running": "the request is not running, so there is nothing to clear",
    "data_request_active": "this service is still executing the request",
    "cut_files_missing": "the cut has no local files to publish or adopt",
    "cut_files_changed": "the cut's local files are not the ones it recorded",
    "connector_log_missing": "the connector has no local log or custody to sync",
    "data_not_configured": "the operator has not configured research data",
    "data_config_invalid": "research-data.json is unsafe or invalid",
    "data_request_not_pending": "the request was already run, rejected or withdrawn",
    "data_request_digest_stale": "expected_request_digest does not match",
    "data_request_kind_mismatch": "the request is not of the kind this action takes",
    "storage_unavailable": "the configured storage provider is missing, misconfigured or "
    "failed (fails closed; never falls back to local files)",
    **POLICY_CONFLICT_CODES,  # licence policies
    "plan_unresolvable": "the module's locked plan, split policy, test-input tail or pinned "
    "inputs cannot be read",
    "scoring_terms_not_enforced": "the locked plan sets a scoring term core does not enforce yet",
    "plan_terms_not_enforced": "the locked plan sets another term core does not enforce yet",
    "fold_cut_lock_not_policy_fold": "a split lock, checked on its own against the plan's "
    "split policy, is not a valid purged walk-forward fold (or declares a different "
    "test-input tail)",
    "fold_cut_sessions_mismatch": "the sessions do not hold every lock key, the sealed window "
    "or pre_test_last",
    "fold_cut_sessions_unpinned": "the sessions' sha256 is not the plan's pin named sessions_pin",
    "fold_cut_reaches_sealed_window": "a derived train, test or pre_test cut would reach the "
    "sealed window",
    "fold_cut_sealed_incomplete": "sealed_as_of is before the end of the sealed window",
    "fold_cut_pre_test_reaches_test": "pre_test_last is not before the plan's first test day",
    "fold_cut_mode_required": "the locked plan declares a data_contract, so mode must be given",
    "fold_cut_mode_invalid": "mode is unknown, or allow_latest_reason is given without mode latest",
    "fold_cut_latest_reason_required": "mode latest needs a non-empty allow_latest_reason",
    "fold_cut_connectors_invalid": "connector_ids is malformed or omits connector_id, or fields "
    "names a connector outside it",
    "fold_cut_before_coverage_start": "a fold trains before a connector's declared coverage_start",
    "sealed_window_refused": "the connector's rows in a window a locked plan seals could "
    "leave: only an as_of_cut whose event_bound is before the window or whose event_floor is "
    "after it may (ADR 0345; the seal binds every principal, the owner included)",
    "plan_seal_unreadable": "the locked plans' seals or sealed windows cannot be read; every "
    "cut and export of every connector is refused (fails closed)",
    "cut_not_ready": "the request is not an executed cut",
    "cut_bundle_size_invalid": "an adoption takes 1 to 8 cuts",
    "cut_bundle_request_repeated": "a cut is listed more than once",
    "cut_bundle_shape_mismatch": "the cuts differ in kind, mode, as_of, recorded_by, event_bound "
    "or event_floor",
    "cut_bundle_connector_repeated": "two of the cuts are of the same connector",
    "cut_bundle_segment_conflict": "two of the cuts list different bytes for one segment path",
    "cut_bundle_manifest_too_large": "the merged manifest is over 4 MiB",
    "cut_member_not_segmented": "a cut is not a segmented (tessera-dated-rows-v2) cut",
    "cut_member_invalid": "a cut's manifest is malformed or does not match its own segments",
    "cut_verification_mismatch": "the verified segments are not the merged manifest's",
    "cut_bundle_already_adopted": "the project holds these cuts under another data class",
    "cut_too_large": "the cut's files are larger than an inline snapshot allows (16 MiB)",
    "dated_rows_invalid": "the cut's files fail the dated-rows checks",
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
    drops every row dated after it; the executed cut then reports its ``row_date_coverage``.
    ``format`` ``segmented`` keeps the rows in segment files for ``POST /data/cuts/adopt``;
    ``inline``, the default, is not recorded in the stored request."""

    connector_id: ConnectorId
    kind: Literal["as_of_cut", "log_export"] = "as_of_cut"
    as_of: Instant | None = None
    mode: Literal["latest", "vintages"] | None = None
    recorded_by: Instant | None = None
    fields: Annotated[list[Name], Field(min_length=1, max_length=1000)] | None = None
    entities: Annotated[list[Name], Field(min_length=1, max_length=10_000)] | None = None
    event_bound: Day | Instant | None = None
    event_floor: Day | Instant | None = None
    format: Literal["inline", "segmented"] | None = None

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
                self.event_floor,
                self.format,
            )
        ):
            raise ValueError("a log export takes only connector_id")
        if self.event_bound is not None:
            try:
                check_event_bound(self.event_bound)
            except DatedRowError as error:
                raise ValueError(str(error)) from None
        if self.event_floor is not None:
            try:
                check_event_floor(self.event_floor, self.event_bound)
            except DatedRowError as error:
                raise ValueError(str(error)) from None
        return self


class AdoptCuts(_In):
    """Executed segmented cuts to store as one snapshot. They must share ``kind``, ``mode``,
    ``as_of``, ``recorded_by``, ``event_bound`` and ``event_floor``, one cut per connector."""

    request_ids: Annotated[list[RequestId], Field(min_length=1, max_length=8)]
    project_id: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    data_class: Literal["private_derived"] = "private_derived"


FieldList = Annotated[list[Name], Field(min_length=1, max_length=1000)]
FoldRole = Literal["train", "test", "sealed", "pre_test"]
LockId = Annotated[str, StringConstraints(min_length=1, max_length=128)]


class FoldCutFields(_In):
    """Per-role ``fields`` (as in ``ProposeCut``); an absent role takes every field."""

    train: FieldList | None = None
    test: FieldList | None = None
    sealed: FieldList | None = None
    pre_test: FieldList | None = None


class ProposeFoldCuts(_In):
    """Derive every cut of a walk-forward plan from the module's locked plan, the named fold
    locks and a pinned session list (ADR 0342). No field sets ``as_of``, ``event_bound`` or
    ``event_floor``: the builder derives them. ``sessions`` must be strictly ascending real
    days; their canonical bytes (compact JSON array plus newline) must hash to the plan's
    pin named ``sessions_pin``. ``sealed_as_of`` is required exactly when ``sealed`` is a
    role, ``pre_test_last`` exactly when ``pre_test`` is.

    ``mode`` or ``connector_ids`` asks for a v2 set: the same cuts once per connector, each
    stored with its ``mode``. With ``connector_ids``, ``connector_id`` may be left out and
    ``fields`` is keyed by connector. A plan that declares a ``data_contract`` requires
    ``mode``, and ``latest`` then needs ``allow_latest_reason``.

    ``format`` ``segmented`` makes every cut of the set a segmented one. Left out, a plan's
    ``data_contract`` decides through its ``cut_format``, and otherwise the cuts are inline."""

    connector_id: ConnectorId | None = None
    connector_ids: Annotated[list[ConnectorId], Field(min_length=1, max_length=8)] | None = None
    mode: Literal["vintages", "latest"] | None = None
    allow_latest_reason: Annotated[str, StringConstraints(max_length=500)] | None = None
    format: Literal["inline", "segmented"] | None = None
    module_id: Name
    split_lock_ids: Annotated[list[LockId], Field(min_length=1, max_length=64)]
    sessions: Annotated[list[Day], Field(min_length=1, max_length=20_000)]
    sessions_pin: Name
    roles: Annotated[list[FoldRole], Field(min_length=1, max_length=4)] = [
        "train",
        "test",
        "sealed",
    ]
    fields: Annotated[
        FoldCutFields | dict[ConnectorId, FoldCutFields], Field(union_mode="left_to_right")
    ] = FoldCutFields()
    entities: Annotated[list[Name], Field(min_length=1, max_length=10_000)] | None = None
    recorded_by: Instant | None = None
    sealed_as_of: Instant | None = None
    pre_test_last: Day | None = None
    require_last_key: bool = False
    last_key_fields: Annotated[list[Name], Field(min_length=1, max_length=16)] | None = None

    @model_validator(mode="after")
    def _shape(self) -> ProposeFoldCuts:
        if self.connector_ids is None:
            if self.connector_id is None:
                raise ValueError("connector_id or connector_ids is required")
        elif len(set(self.connector_ids)) != len(self.connector_ids):
            raise ValueError("connector_ids must be unique")
        if len(set(self.split_lock_ids)) != len(self.split_lock_ids):
            raise ValueError("split_lock_ids must be unique")
        if len(set(self.roles)) != len(self.roles):
            raise ValueError("roles must be unique")
        if self.last_key_fields is not None and len(set(self.last_key_fields)) != len(
            self.last_key_fields
        ):
            raise ValueError("last_key_fields must be unique")
        for day in self.sessions:
            try:
                date.fromisoformat(day)
            except ValueError:
                raise ValueError(f"session {day} is not a real day") from None
        if any(a >= b for a, b in zip(self.sessions, self.sessions[1:], strict=False)):
            raise ValueError("sessions must be strictly ascending")
        if ("sealed" in self.roles) != (self.sealed_as_of is not None):
            raise ValueError("sealed_as_of is required exactly when sealed is a role")
        if ("pre_test" in self.roles) != (self.pre_test_last is not None):
            raise ValueError("pre_test_last is required exactly when pre_test is a role")
        for name in ("sealed_as_of", "recorded_by"):
            value = getattr(self, name)
            if value is not None:
                try:
                    parse_utc(value, name=name)
                except DatedRowError as error:
                    raise ValueError(str(error)) from None
        if self.pre_test_last is not None:
            try:
                date.fromisoformat(self.pre_test_last)
            except ValueError:
                raise ValueError("pre_test_last is not a real day") from None
        if isinstance(self.fields, dict):
            if self.connector_ids is None:
                raise ValueError("fields is keyed by connector only with connector_ids")
            filters = list(self.fields.values())
        else:
            if self.connector_ids is not None and self.fields.model_dump(exclude_none=True):
                raise ValueError("fields must be keyed by connector with connector_ids")
            filters = [self.fields]
        for item in filters:
            self._check_filter(item.model_dump(exclude_none=True))
        return self

    def _check_filter(self, by_role: dict[str, list[str]]) -> None:
        extra = set(by_role) - set(self.roles)
        if extra:
            raise ValueError(f"fields names a role that is not requested: {sorted(extra)}")
        for role, names in by_role.items():
            excluded = sorted(set(self.last_key_fields or ()) - set(names))
            if excluded:
                raise ValueError(
                    f"last_key_fields names a field that fields.{role} excludes: {excluded}"
                )


class DecideRequest(_In):
    """Name the exact request digest you decide (read it with GET /data/requests/{id})."""

    expected_request_digest: Digest
    rationale: Rationale | None = None


class ValidateConnector(_In):
    """An ingest to try out, as in ``ProposeIngest``. No row is written."""

    request: dict[str, Any]
    window: Window
    full_file: bool = False


class ReplayConnector(_In):
    """Which earlier download to write: its ``ingest_id`` (from the journal), or its exact
    ``request`` and ``window``, or neither for the newest complete one."""

    ingest_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")] | None = None
    request: dict[str, Any] | None = None
    window: Window | None = None
    rationale: Rationale | None = None

    @model_validator(mode="after")
    def _shape(self) -> ReplayConnector:
        if (self.request is None) != (self.window is None):
            raise ValueError("request and window go together")
        return self


class ClearStaleRuns(_In):
    """``request_id`` names one request whatever its age; otherwise every running request at
    least ``max_age_seconds`` old, of one connector when ``connector_id`` is given."""

    request_id: RequestId | None = None
    connector_id: ConnectorId | None = None
    max_age_seconds: Annotated[int, Field(ge=MIN_STALE_SECONDS, le=31_536_000)] = (
        DEFAULT_STALE_SECONDS
    )


class ResyncConnector(_In):
    """``cut_id`` publishes that executed cut's files instead of the log and custody."""

    cut_id: RequestId | None = None


class CheckAvailability(_In):
    """A campaign spec as you would submit it; nothing is stored or submitted."""

    spec: dict[str, Any]


class LimitsOut(_Out):
    max_runs_per_day: int
    max_window_days: int
    cost_cents_per_run: int


class SuggestedWindowOut(_Out):
    start: str
    end: str
    after_request_id: str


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
    suggested_next_window: SuggestedWindowOut | None = Field(
        default=None,
        description="Inclusive days after the furthest window a succeeded ingest reached, "
        "through today (UTC) and within the window limit. It is per connector, whatever each "
        "request asked for. Null before the first succeeded ingest, or when it is up to date.",
    )
    runnable: bool = False
    configured: bool = False
    has_log: bool | None = Field(
        default=False, description="Null when the storage could not answer (``storage_error``)."
    )
    storage_error: str | None = None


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


class FoldCutCheckOut(_Out):
    code: str
    ok: bool
    detail: str


class _OmitUnset(_Out):
    """Leaves out the fields only a v2 fold-cut set has when they are null, so a v1 set's
    response is unchanged."""

    @model_serializer(mode="wrap")
    def _omit_unset(self, handler):
        # Unannotated so the response schema keeps the fields (as ``SealedWindowOut``).
        data = handler(self)
        for key in ("connector_id", "missing"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


class FoldCutSpecOut(_OmitUnset):
    name: str
    connector_id: str | None = Field(default=None, description="v2 sets only.")
    role: FoldRole
    lock_id: str | None = None
    as_of: str
    event_bound: str
    event_floor: str | None = None
    ceiling: str | None = None
    declared_test_input: bool
    clamped_by_sealed_window: bool
    last_key: str


class FoldCutSetOut(_Out):
    plan_digest: str
    sessions_sha256: str
    cuts: list[FoldCutSpecOut]
    requests: list[DataRequestOut] | None = None


class FoldCutReadOut(FoldCutSpecOut):
    request_id: str
    request_digest: str
    status: Literal["proposed", "running", "succeeded", "failed", "rejected"]
    available_at: str | None = None
    row_date_coverage: dict[str, Any] | None = None
    last_key_covered: bool
    checks: list[FoldCutCheckOut]
    request_count: int


class FoldCutSetReadOut(_OmitUnset):
    plan_digest: str
    sessions_sha256: str
    cuts: list[FoldCutReadOut]
    missing: list[str] | None = Field(
        default=None, description="v2 sets only: the names of cuts with no stored request."
    )
    complete: bool
    cursor: str


class SealedWindowOut(_Out):
    """A connector and the inclusive UTC days a locked plan seals. ``installed`` is false when
    no available connector has this id: the window then seals nothing until one does (a
    typo in the plan shows here). Only the instance owner also sees ``module_id`` and
    ``experiment_id``; for everyone else they are absent, not null."""

    connector_id: str
    start: str
    end: str
    installed: bool
    module_id: str | None = Field(default=None, description="Owner only.")
    experiment_id: str | None = Field(default=None, description="Owner only.")

    @model_serializer(mode="wrap")
    def _omit_owner_fields(self, handler):
        # Unannotated so the response schema keeps the fields (as ``ScoreBindingOut``).
        data = handler(self)
        for key in ("module_id", "experiment_id"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


class SealedWindowRefusalOut(_Out):
    code: str
    detail: str


class SealedWindowListOut(_Out):
    windows: list[SealedWindowOut]
    state: Literal["ok", "unreadable"]
    refusal: SealedWindowRefusalOut | None = None
    cursor: str


class JournalOut(_Out):
    connector_id: str
    ingests: list[dict[str, Any]]
    interrupted: list[dict[str, Any]]
    repairs: list[dict[str, Any]] = []
    validations: list[dict[str, Any]] = []
    raw_payloads: int
    cursor: str


class ValidateOut(_Out):
    """``started`` is only the answer to a same-key retry: read the journal's ``validations``
    for that ``ingest_id``."""

    connector_id: str
    ingest_id: str
    status: Literal["started", "validated", "halted"]
    report: dict[str, Any] | None = None


class ClearStaleOut(_Out):
    cleared: list[str]
    active: list[str] = Field(description="Old enough, but this service is executing them.")


class ResyncOut(_Out):
    connector_id: str
    cut_id: str | None = None
    storage_sync: dict[str, Any]


class LogVerifyOut(_Out):
    connector_id: str
    ok: bool
    entries: int | None = None
    head: str | None = None
    knowable_through: str | None = None
    torn_tail_bytes: int | None = None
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


class AdoptedCutsOut(_Out):
    """The adopted snapshot. ``created`` is false when the project already held one of exactly
    these cuts. ``digest`` is what a campaign input or a composition names."""

    id: str
    created: bool
    project_id: str
    digest: str
    chunked: bool
    file_count: int
    total_bytes: int
    request_ids: list[str]
    manifest_sha256: str
    row_count: int
    available_at: str
    created_at: str
    actor_principal_id: str
    transfer_authorized: bool
    data_class: dict[str, Any]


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


def _fold_proposer(actor: Actor, store: Data) -> dict[str, Any]:
    store.authorize_fold_cuts(actor, "propose")
    return actor


def _fold_reader(actor: Actor, store: Data) -> dict[str, Any]:
    store.authorize_fold_cuts(actor, "read")
    return actor


def _data_reader(actor: Actor, store: Data) -> dict[str, Any]:
    store.authorize(actor, "read")
    return actor


# Gates as dependencies: a refused caller gets 403 before body validation (ADR 0342).
FoldProposer = Annotated[dict[str, Any], Depends(_fold_proposer)]
FoldReader = Annotated[dict[str, Any], Depends(_fold_reader)]
DataReader = Annotated[dict[str, Any], Depends(_data_reader)]


def _result(value: tuple[int, dict[str, Any]]) -> JSONResponse:
    status, body = value
    return JSONResponse(status_code=status, content=body)


_PINNED = (CURSOR_MOVED, CURSOR_UNSTABLE)
_READ_CONFLICTS = _conflicts(
    "connector_unknown", "data_not_configured", "data_config_invalid", *_PINNED
)
_PINNED_CONFLICTS = _conflicts(*_PINNED)
_SEALED = ("sealed_window_refused", "plan_seal_unreadable")
_EXPORT_CONFLICTS = _conflicts(
    "cut_not_ready", "cut_too_large", "dated_rows_invalid", *_SEALED, *_PINNED
)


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


@router.get("/data/sealed-windows", response_model=SealedWindowListOut, responses=_PINNED_CONFLICTS)
def list_sealed_windows(
    actor: DataReader, store: Data, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    """The connectors and inclusive UTC days locked plans seal (ADR 0345): no cut or export of
    those rows leaves the data API. ``state`` ``unreadable`` (``plan_seal_unreadable``) means
    every cut and export is refused. Only the instance owner sees ``module_id`` and
    ``experiment_id``."""
    return _pinned(store, lambda: store.sealed_windows_read(actor), as_of_cursor)


@router.get("/data/journal/{connector_id}", response_model=JournalOut, responses=_READ_CONFLICTS)
def read_journal(
    connector_id: ConnectorId, actor: Actor, store: Data, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    """Finished ingest reports, ``started`` entries with no report (``interrupted``), and dry
    runs (``validations``)."""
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
    "/data/cuts/{request_id}/export", response_model=CutExportOut, responses=_EXPORT_CONFLICTS
)
def export_cut(
    request_id: RequestId, actor: Actor, store: Data, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    """The executed cut's ``dated-rows.json`` and ``dated-rows.jsonl``, ready to upload as an
    inline snapshot (16 MiB at most; a chunked dated-rows snapshot is refused at admission).
    A cut of a connector a locked plan seals leaves only when its verified ``event_bound`` or
    ``event_floor`` clears every sealed window (ADR 0345); a cut made before the lock too."""
    return _pinned(store, lambda: store.cut_files(actor, request_id), as_of_cursor)


@router.get(
    "/data/cuts/{request_id}/availability",
    response_model=CutAvailabilityOut,
    responses=_EXPORT_CONFLICTS,
)
def cut_availability(
    request_id: RequestId, actor: Actor, store: Data, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    """The ``available_at`` admission will derive from this cut, and whether the cut's
    ``log_head`` is in the connector's current chain. Refused exactly as the export is."""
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
    responses=_conflicts("connector_unknown", "connector_broken", *_SEALED),
)
def propose_cut(body: ProposeCut, actor: Actor, key: Key, store: Data) -> JSONResponse:
    """Propose a cut. Nothing is written until the instance owner executes it. For a connector
    a locked plan seals, only an ``as_of_cut`` whose ``event_bound`` is before every sealed
    window or whose ``event_floor`` is after it is accepted (ADR 0345)."""
    payload = body.model_dump(mode="json", exclude_none=True)
    return _result(store.propose_cut(actor, key, payload))


_ADOPT = (
    "cut_not_ready",
    "cut_files_missing",
    "cut_files_changed",
    "cut_bundle_size_invalid",
    "cut_bundle_request_repeated",
    "cut_bundle_shape_mismatch",
    "cut_bundle_connector_repeated",
    "cut_bundle_segment_conflict",
    "cut_bundle_manifest_too_large",
    "cut_member_not_segmented",
    "cut_member_invalid",
    "cut_verification_mismatch",
    "cut_bundle_already_adopted",
    "dated_rows_invalid",
    "data_not_configured",
    "data_config_invalid",
    "storage_unavailable",
    *_SEALED,
)


@router.post(
    "/data/cuts/adopt",
    status_code=201,
    response_model=AdoptedCutsOut,
    responses={
        200: {"model": AdoptedCutsOut, "description": "The project already holds these cuts."},
        404: {"model": RefusalOut, "description": "No such request or project (`not_found`)."},
        **_conflicts(*_ADOPT),
    },
)
def adopt_cuts(body: AdoptCuts, actor: Actor, key: Key, store: Data) -> JSONResponse:
    """Owner only. Stores 1 to 8 executed segmented cuts as one snapshot of the project,
    without copying their segments. Every segment is read and verified first. Refused when a
    cut can reach a window a locked plan seals for its connector (ADR 0345). The licensed
    labels the connectors declared become the snapshot's own, so a composition inherits them."""
    return _result(store.adopt_cuts(actor, key, body.model_dump(mode="json")))


_FOLD = {
    **_conflicts(
        "connector_unknown",
        "connector_broken",
        "plan_unresolvable",
        "scoring_terms_not_enforced",
        "plan_terms_not_enforced",
        "fold_cut_lock_not_policy_fold",
        "fold_cut_sessions_mismatch",
        "fold_cut_sessions_unpinned",
        "fold_cut_reaches_sealed_window",
        "fold_cut_sealed_incomplete",
        "fold_cut_pre_test_reaches_test",
        "fold_cut_mode_required",
        "fold_cut_mode_invalid",
        "fold_cut_latest_reason_required",
        "fold_cut_connectors_invalid",
        "fold_cut_before_coverage_start",
        *_SEALED,
    ),
    404: {"model": RefusalOut, "description": "A named split lock was not found (`not_found`)."},
}


@router.post("/data/fold-cuts", status_code=201, response_model=FoldCutSetOut, responses=_FOLD)
def propose_fold_cuts(
    actor: FoldProposer, key: Key, body: ProposeFoldCuts, store: Data
) -> JSONResponse:
    """Propose every cut of a walk-forward plan at once: per fold lock a ``train`` and a
    ``test`` cut, and a ``pre_test`` and a ``sealed`` cut, each with a derived ``as_of`` and
    ``event_bound`` (ADR 0342). All rows are stored in one transaction, or none. Nothing is
    written until the instance owner executes each request. Needs ``data:propose`` and, for
    an agent, ``experiments:read``. A set with any cut that meets a window a locked plan seals
    (such as ``sealed`` after the plan locks ``connectors``) is refused whole (ADR 0345)."""
    payload = body.model_dump(mode="json", exclude_none=True)
    return _result(store.propose_fold_cuts(actor, key, payload))


@router.post("/data/fold-cuts/plan", response_model=FoldCutSetOut, responses=_FOLD)
def plan_fold_cuts(actor: FoldReader, body: ProposeFoldCuts, store: Data) -> dict[str, Any]:
    """Dry run of ``POST /data/fold-cuts``: the same derivation and refusals, nothing stored
    (``requests`` is null). Needs ``data:read`` and, for an agent, ``experiments:read``."""
    return store.plan_fold_cuts(actor, body.model_dump(mode="json", exclude_none=True))


@router.get(
    "/data/fold-cuts/{plan_digest}",
    response_model=FoldCutSetReadOut,
    responses=_PINNED_CONFLICTS,
)
def read_fold_cuts(
    plan_digest: Digest, actor: DataReader, store: Data, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    """The proposed set's cuts with each one's best request (succeeded, running, proposed,
    failed, rejected), ``available_at``, ``row_date_coverage``, ``last_key_covered`` and
    checks (``fold_cut_manifest_mismatch``, ``fold_cut_availability_mismatch``,
    ``fold_cut_last_key_missing``). Read from stored requests and results only."""
    return _pinned(store, lambda: store.fold_cut_set(actor, plan_digest), as_of_cursor)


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
    the same idempotency key returns the ``running`` record; read the request for the result.
    ``storage_sync`` in the result says whether the rows also reached the configured storage; a
    failure there leaves the ingest ``succeeded`` (resync it, do not run it again)."""
    return _result(store.run_ingest(actor, key, request_id, body.model_dump(mode="json")))


_RUNNABLE = (
    "data_not_configured",
    "data_config_invalid",
    "connector_unknown",
    "connector_broken",
    "connector_not_configured",
    "connector_not_runnable",
    "connector_secret_unavailable",
    "ingest_request_invalid",
    "ingest_window_too_long",
    "storage_unavailable",
)


@router.post(
    "/data/connectors/{connector_id}/validate",
    response_model=ValidateOut,
    responses=_conflicts(*_RUNNABLE, "ingest_cost_limited"),
)
def validate_connector(
    connector_id: ConnectorId, body: ValidateConnector, actor: Actor, key: Key, store: Data
) -> JSONResponse:
    """Owner only. Fetches from the vendor, checks every row and reports what an ingest would
    append, but writes no row and spends no daily run. A declared cost still counts towards
    ``daily_cost_cents_max``. The download is kept, so ``replay`` can write it."""
    payload = body.model_dump(mode="json")
    return _result(store.validate_connector(actor, connector_id, key, payload))


@router.post(
    "/data/connectors/{connector_id}/replay",
    response_model=DataRequestOut,
    responses=_conflicts(*_RUNNABLE, "connector_replay_unavailable"),
)
def replay_connector(
    connector_id: ConnectorId, body: ReplayConnector, actor: Actor, key: Key, store: Data
) -> JSONResponse:
    """Owner only. Writes the rows of an earlier download from custody with the installed
    connector version: no vendor request, daily run or cost. Rows keep the ``known_at`` of the
    download. Recorded as an ingest request whose ``request.replay_of`` names the download."""
    payload = body.model_dump(mode="json")
    return _result(store.replay_connector(actor, connector_id, key, payload))


@router.post(
    "/data/requests/clear-stale",
    response_model=ClearStaleOut,
    responses=_conflicts("data_request_not_running", "data_request_active"),
)
def clear_stale_requests(
    body: ClearStaleRuns, actor: Actor, key: Key, store: Data
) -> dict[str, Any]:
    """Owner only. Marks requests a dead process left ``running`` as ``failed``
    (``cleared_stale_running``). Never one this service is still executing."""
    return store.clear_stale_running(actor, key, **body.model_dump(mode="json"))


@router.post(
    "/data/connectors/{connector_id}/resync",
    response_model=ResyncOut,
    responses=_conflicts(
        "connector_log_missing",
        "cut_not_ready",
        "cut_files_missing",
        "cut_files_changed",
        "data_request_kind_mismatch",
        "data_not_configured",
        "data_config_invalid",
        "connector_unknown",
        "connector_broken",
        "storage_unavailable",
        *_SEALED,
    ),
)
def resync_connector(
    connector_id: ConnectorId,
    actor: Actor,
    key: Key,
    store: Data,
    body: Annotated[ResyncConnector, Body(default_factory=ResyncConnector)],
) -> dict[str, Any]:
    """Owner only. Copies the connector's local log and custody to the configured storage
    again, after an ingest whose ``storage_sync`` failed. Idempotent, and never calls the
    vendor. ``skipped`` says why there was nothing to copy (``licensed_local_only`` or
    ``local_storage``). With ``cut_id``, publishes that succeeded cut's local files instead,
    after a cut whose ``storage_publish`` failed, and records the new state in the cut
    request. A cut that can reach a sealed window is refused (ADR 0345)."""
    if body.cut_id is not None:
        return store.resync_cut(actor, connector_id, body.cut_id, key)
    return store.resync_connector(actor, connector_id, key)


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
        *_SEALED,
    ),
)
def execute_cut(
    request_id: RequestId, body: DecideRequest, actor: Actor, key: Key, store: Data
) -> JSONResponse:
    """Owner only. Writes the cut into a new directory and records its derived availability.
    The sealed-window check is repeated here; a refused cut stays ``proposed`` (ADR 0345)."""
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
        "POST /data/connectors/{connector_id}/replay": "owner",
        "POST /data/connectors/{connector_id}/resync": "owner",
        "POST /data/connectors/{connector_id}/validate": "owner",
        "POST /data/cuts": "propose",
        "POST /data/cuts/adopt": "owner",
        "POST /data/fold-cuts": "propose",
        "POST /data/fold-cuts/plan": "read",
        "GET /data/fold-cuts/{plan_digest}": "read",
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
        "GET /data/sealed-windows": "read",
        "POST /data/requests/clear-stale": "owner",
        "POST /data/requests/{request_id}/reject": "owner",
        "POST /data/requests/{request_id}/withdraw": "propose",
        "GET /data/snapshots/{snapshot_id}/availability": "read",
        "GET /data/storage": "read",
    },
)
