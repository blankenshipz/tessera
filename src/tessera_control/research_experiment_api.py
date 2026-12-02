"""Control API for the unified Experiments surface (ADR 0194).

Experiment types:

* ``run`` — the existing goal-to-decision research ledger (table ``research_experiments``).
  List and create stay at ``/projects/{project_id}/experiments``; read is
  ``GET /experiments/{experiment_id}`` (byte-compatible with today's export).
* ``plan`` and ``gate`` — governed pre-registration and gate experiments (tables
  ``experiment_definitions*``). Create, read, propose-version, lock and reject live
  under ``/experiments``.

``GET /experiments`` lists one type at a time, or every type with ``type=all`` (one typed
list). ``type`` defaults to ``run`` so the default output, given ``project_id``, is
identical to ``GET /projects/{project_id}/experiments``. Reads take ``as_of_cursor`` and answer
with ``cursor`` (``research_read_cursor``). ``GET /experiment-definitions`` is a
compatibility alias for plan and gate routes only (its unfiltered list is still
every plan and gate, not runs).

Agents with ``experiments:read`` or ``experiments:propose`` can read and propose
plan and gate experiments. Only the instance owner can lock or reject. There is
no lock tool and no delegated-decision route on this slice.

Error codes (HTTP status, and the ``detail`` string or conflict class):

* ``400`` — invalid plan/gate content, kind change, missing amendment reason,
  missing ``project_id`` when ``type=run``.
* ``403`` — not a reader, proposer, or the instance owner (agents cannot lock).
* ``404`` — experiment or version not found.
* ``409`` — a stable code prefixes ``detail`` (``EXPERIMENT_CONFLICT_CODES``; each
  route lists its codes in OpenAPI).
* ``422`` — request-body or query-parameter validation.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, WithJsonSchema

from .execution_api import Key, result
from .experiments import EXPORT_DEFAULT_BYTES, EXPORT_MAX_BYTES, ExperimentStore
from .external_agent_api import Actor
from .research_api_errors import CodedErrorRoute
from .research_experiment_commands import ResearchExperimentStore
from .research_experiments import Experiment, ExperimentId
from .research_module_api import ErrorOut
from .research_read_cursor import (
    CURSOR_MOVED,
    CURSOR_UNSTABLE,
    EXPERIMENTS_DOMAIN,
    AsOfCursor,
    domain_revision,
    pinned_read,
)
from .store import StoreError

router = APIRouter(route_class=CodedErrorRoute)
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
VersionId = Annotated[str, StringConstraints(pattern=r"^rexver_[0-9a-f]{32}$")]
Rationale = Annotated[str, StringConstraints(min_length=1, max_length=500)]
ExperimentType = Literal["run", "plan", "gate"]
ListType = Literal["run", "plan", "gate", "all"]


def _inline_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON Schema with local ``$defs`` inlined, for an OpenAPI field."""
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def inline(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                return inline(defs[ref.split("/")[-1]])
            return {key: inline(value) for key, value in node.items()}
        if isinstance(node, list):
            return [inline(value) for value in node]
        return node

    return inline(schema)


# Review 2, M-6: the content is documented with the Experiment schema. It is still validated by
# the store (400 with the reason), because module extensions validate against the live registry.
ExperimentContent = Annotated[dict[str, Any], WithJsonSchema(_inline_schema(Experiment))]

# Stable 409 codes (the prefix of ``detail``).
EXPERIMENT_CONFLICT_CODES: dict[str, str] = {
    "experiment_version_pending": "the experiment already has a pending version",
    "experiment_content_unchanged": "the proposed content equals the current locked version",
    "experiment_current_changed": "the current locked version changed",
    "experiment_version_not_pending": "the version was already decided",
    "experiment_digest_stale": "expected_content_digest does not match",
    "experiment_content_invalid": "the content no longer validates (e.g. its module is off)",
    "experiment_content_digest_changed": "the content no longer matches its digest",
    "experiment_lock_stops_campaigns": "locking supersedes a module's plan and stops pinned "
    "campaigns; read module_refs and send accept_impact",
    "experiment_not_locked": "only a locked version can be judged",
    CURSOR_MOVED: "the state changed since as_of_cursor; read again without it",
    CURSOR_UNSTABLE: "the state kept changing during the read; retry",
}


def _conflicts(*codes: str) -> dict[int | str, dict[str, Any]]:
    listed = "; ".join(f"`{code}`: {EXPERIMENT_CONFLICT_CODES[code]}" for code in codes)
    return {409: {"model": ErrorOut, "description": "Conflict. Codes: " + listed}}


class CreatePlanOrGate(BaseModel):
    """Create a plan or gate experiment. ``content.kind`` is the type (plan or gate)."""

    model_config = ConfigDict(extra="forbid")

    content: ExperimentContent


class ProposeVersion(BaseModel):
    """A new version. After the experiment has a locked version, ``reason`` is required."""

    model_config = ConfigDict(extra="forbid")

    content: ExperimentContent
    reason: Annotated[str, StringConstraints(min_length=1, max_length=2000)] | None = None
    expected_current_version: Annotated[int, Field(strict=True, ge=1)] | None = None


class DecideVersion(BaseModel):
    """Owner lock or reject of a pending plan or gate version."""

    model_config = ConfigDict(extra="forbid")

    expected_content_digest: Digest
    rationale: Rationale | None = None
    # Lock only: confirms the owner read ``module_refs`` (a lock that supersedes the plan an
    # enabled module runs on stops its pinned campaigns and is refused without it).
    accept_impact: bool = False


class WithdrawVersion(BaseModel):
    """The proposer (or the owner) closes a pending version unlocked (review 2, M-4)."""

    model_config = ConfigDict(extra="forbid")

    expected_content_digest: Digest
    reason: Rationale | None = None


class ExperimentVersionOut(BaseModel):
    """A single append-only plan or gate version."""

    model_config = ConfigDict(extra="forbid")

    id: str
    experiment_id: str
    version: int
    status: Literal["proposed", "locked", "rejected"]
    content: dict[str, Any]
    content_digest: str
    proposal_digest: str
    amends_version: int | None = None
    reason: str | None = None
    created_at: str
    created_by: str
    created_credential_id: str | None = None
    created_org_id: str
    decided_at: str | None = None
    decided_by: str | None = None
    rationale: str | None = None
    approval_class: str | None = None
    delegation_id: str | None = None


class ExperimentSummaryOut(BaseModel):
    """A plan or gate experiment in a list or as the header of a detail read."""

    model_config = ConfigDict(extra="forbid")

    id: str
    type: Literal["plan", "gate"]
    kind: Literal["plan", "gate"]
    title: str
    org_id: str
    created_at: str
    created_by: str
    state: Literal["draft", "locked"]
    current_version: int | None = None
    current_content_digest: str | None = None
    pending_version: ExperimentVersionOut | None = None
    latest_title: str | None = None
    attempts: int


class ModuleRefOut(BaseModel):
    module_id: str
    enabled: bool
    content_digest: str
    impact: dict[str, int]


class ExperimentDetailOut(ExperimentSummaryOut):
    """One plan or gate experiment, every version, and the (empty on this slice) ledger."""

    versions: list[ExperimentVersionOut]
    delegated_decisions: list[dict[str, Any]]
    # Enabled modules whose config names this experiment (review 2, H-8).
    module_refs: list[ModuleRefOut] = []
    cursor: str


class ExperimentListOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    experiments: list[ExperimentSummaryOut]
    cursor: str


class VersionReadOut(ExperimentVersionOut):
    """``GET /experiments/versions/{version_id}``: the version and the read's cursor."""

    cursor: str


class RunItemOut(BaseModel):
    """A run experiment in the unified list (the ``research_experiments`` row, typed)."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["run"]
    id: str
    project_id: str
    goal: str
    success_criterion: str
    current_design_revision: int
    created_at: str
    updated_at: str
    created_by_principal_id: str


AnyExperimentOut = Annotated[RunItemOut | ExperimentSummaryOut, Field(discriminator="type")]


class AllExperimentsOut(BaseModel):
    """``type=all``: runs of ``project_id`` (paged by offset/limit) then every readable plan
    and gate, in one typed list (the client no longer merges three reads)."""

    model_config = ConfigDict(extra="forbid")

    experiments: list[AnyExperimentOut]
    project_id: str | None = None
    runs_offset: int
    runs_limit: int
    cursor: str


class ModuleRecheckOut(BaseModel):
    module_id: str
    active: bool
    activation_problem: str | None = None


class CreatedExperimentOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    kind: Literal["plan", "gate"]
    title: str
    org_id: str
    created_at: str
    created_by: str
    version: ExperimentVersionOut


class DecidedVersionOut(ExperimentVersionOut):
    """A lock also re-checks every enabled module (a lock can supersede a module's plan)."""

    modules: list[ModuleRecheckOut] | None = None


class RunListOut(BaseModel):
    """``type=run``: the existing run list items, unchanged (cursor in ``X-Tessera-Cursor``)."""

    model_config = ConfigDict(extra="forbid")

    experiments: list[dict[str, Any]]


class RunExportOut(BaseModel):
    """A run id: today's export, unchanged (its shape is the run export format)."""

    model_config = ConfigDict(extra="allow")


# Run list items and ``GET /experiments/{experiment_id}`` for a run keep the existing
# unmodeled dict shapes from ``ExperimentStore`` so those responses stay byte-compatible.


def experiments(request: Request) -> ResearchExperimentStore:
    return request.app.state.experiment_definitions


Experiments = Annotated[ResearchExperimentStore, Depends(experiments)]


def _payload(body: BaseModel) -> dict[str, Any]:
    return body.model_dump(mode="json", exclude_none=True)


def _runs(request: Request) -> ExperimentStore:
    return request.app.state.experiments


_READ = _conflicts(CURSOR_MOVED, CURSOR_UNSTABLE)


def _pinned(store: ResearchExperimentStore, read, as_of: str | None) -> dict[str, Any]:
    return pinned_read(
        lambda: domain_revision(store.database_path, EXPERIMENTS_DOMAIN), read, as_of
    )


CURSOR_HEADER = "X-Tessera-Cursor"


def _compat(body: dict[str, Any], response: Response) -> dict[str, Any]:
    """Run reads stay byte-compatible with their original routes: the cursor is a header."""
    response.headers[CURSOR_HEADER] = body.pop("cursor")
    return body


@router.get(
    "/experiments",
    response_model=ExperimentListOut | RunListOut | AllExperimentsOut,
    responses=_READ,
)
def list_experiments(
    request: Request,
    response: Response,
    actor: Actor,
    store: Experiments,
    project_id: str | None = Query(default=None),
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    limit: int = Query(default=100, ge=1, le=200),
    experiment_type: ListType | None = Query(default=None, alias="type"),  # noqa: B008
    as_of_cursor: AsOfCursor = None,
) -> dict[str, Any]:
    """List experiments of one type, or of every type with ``type=all`` (runs need
    ``project_id``; without it ``type=all`` lists plan and gate only). ``type`` defaults
    to ``run``. A ``type=run`` list stays identical to the project route; its cursor is the
    ``X-Tessera-Cursor`` header."""
    chosen = experiment_type or "run"
    if chosen == "run" and not project_id:
        raise StoreError("project_id is required when listing run experiments")

    def runs() -> list[dict[str, Any]]:
        if not project_id:
            return []
        return _runs(request).list_experiments(actor, project_id, offset, limit)

    def read() -> dict[str, Any]:
        if chosen == "run":
            return {"experiments": runs()}
        if chosen != "all":
            return store.list_experiments(actor, kind=chosen)
        typed = [{**row, "type": "run"} for row in runs()]
        return {
            "experiments": typed + store.list_experiments(actor)["experiments"],
            "project_id": project_id,
            "runs_offset": offset,
            "runs_limit": limit,
        }

    body = _pinned(store, read, as_of_cursor)
    return _compat(body, response) if chosen == "run" else body


@router.get("/experiment-definitions", response_model=ExperimentListOut, responses=_READ)
def list_plan_and_gate_alias(
    actor: Actor,
    store: Experiments,
    kind: Literal["plan", "gate"] | None = Query(default=None),
    as_of_cursor: AsOfCursor = None,
) -> dict[str, Any]:
    """Compatibility alias: list plan and gate experiments (not runs)."""
    return _pinned(store, lambda: store.list_experiments(actor, kind=kind), as_of_cursor)


@router.get(
    "/experiments/{experiment_id}",
    response_model=ExperimentDetailOut | RunExportOut,
    responses=_READ,
)
def get_experiment(
    experiment_id: str,
    request: Request,
    response: Response,
    actor: Actor,
    store: Experiments,
    max_bytes: int = Query(default=EXPORT_DEFAULT_BYTES, ge=256, le=EXPORT_MAX_BYTES),
    as_of_cursor: AsOfCursor = None,
) -> dict[str, Any]:
    """Read one experiment. A run id returns today's export; a plan or gate id returns
    the experiment, every version, and the delegated-decision ledger. A run export is
    unchanged; its cursor is the ``X-Tessera-Cursor`` header."""
    if experiment_id.startswith("rexp_"):
        return _pinned(store, lambda: store.get_experiment(actor, experiment_id), as_of_cursor)
    body = _pinned(
        store,
        lambda: _runs(request).export_experiment(actor, experiment_id, {"max_bytes": max_bytes}),
        as_of_cursor,
    )
    return _compat(body, response)


@router.get(
    "/experiment-definitions/{experiment_id}", response_model=ExperimentDetailOut, responses=_READ
)
def get_plan_or_gate_alias(
    experiment_id: ExperimentId, actor: Actor, store: Experiments, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    """Compatibility alias for a plan or gate experiment (run ids are not valid here)."""
    return _pinned(store, lambda: store.get_experiment(actor, experiment_id), as_of_cursor)


@router.post("/experiments", status_code=201, response_model=CreatedExperimentOut)
@router.post("/experiment-definitions", status_code=201, response_model=CreatedExperimentOut)
def create_experiment(
    body: CreatePlanOrGate, actor: Actor, key: Key, store: Experiments
) -> JSONResponse:
    """Propose a new plan or gate experiment. Its first version is a draft until locked.
    Run experiments are still created at ``POST /projects/{project_id}/experiments``."""
    return result(store.create(actor, key, _payload(body)))


_PROPOSE = _conflicts(
    "experiment_version_pending", "experiment_content_unchanged", "experiment_current_changed"
)


@router.post(
    "/experiments/{experiment_id}/versions",
    status_code=201,
    response_model=ExperimentVersionOut,
    responses=_PROPOSE,
)
@router.post(
    "/experiment-definitions/{experiment_id}/versions",
    status_code=201,
    response_model=ExperimentVersionOut,
    responses=_PROPOSE,
)
def propose_version(
    experiment_id: ExperimentId, body: ProposeVersion, actor: Actor, key: Key, store: Experiments
) -> JSONResponse:
    return result(store.propose_version(actor, key, experiment_id, _payload(body)))


_DECIDE = _conflicts(
    "experiment_version_not_pending",
    "experiment_digest_stale",
    "experiment_current_changed",
    "experiment_content_invalid",
    "experiment_content_digest_changed",
    "experiment_lock_stops_campaigns",
)


@router.post(
    "/experiments/versions/{version_id}/lock", response_model=DecidedVersionOut, responses=_DECIDE
)
@router.post(
    "/experiment-definitions/versions/{version_id}/lock",
    response_model=DecidedVersionOut,
    responses=_DECIDE,
)
def lock_version(
    version_id: VersionId, body: DecideVersion, actor: Actor, key: Key, store: Experiments
) -> JSONResponse:
    return result(store.lock(actor, key, version_id, _payload(body)))


@router.post(
    "/experiments/versions/{version_id}/reject",
    response_model=DecidedVersionOut,
    responses=_DECIDE,
)
@router.post(
    "/experiment-definitions/versions/{version_id}/reject",
    response_model=DecidedVersionOut,
    responses=_DECIDE,
)
def reject_version(
    version_id: VersionId, body: DecideVersion, actor: Actor, key: Key, store: Experiments
) -> JSONResponse:
    return result(store.reject(actor, key, version_id, _payload(body)))


_METRIC_KEY = r"^([A-Za-z0-9][A-Za-z0-9_.-]{0,127}:)?[a-z][a-z0-9_.]{0,63}$"
MetricKey = Annotated[str, StringConstraints(pattern=_METRIC_KEY)]
Measured = Annotated[float, Field(allow_inf_nan=False)]


class ObservedMetric(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: Measured
    samples: Annotated[int, Field(ge=0, le=2**63 - 1)] | None = None


class JudgeRequest(BaseModel):
    """Observed metrics, keyed ``metric`` or ``stage_key:metric`` (review 2, H-5)."""

    model_config = ConfigDict(extra="forbid")

    version: Annotated[int, Field(ge=1)] | None = None
    metrics: Annotated[dict[MetricKey, Measured | ObservedMetric], Field(max_length=64)]


class CriterionResultOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    metric: str
    comparison: str
    threshold: float
    status: Literal["holds", "fails", "unmeasured", "too_few_samples"]
    observed: float | None = None
    samples: int | None = None


class JudgementOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    experiment_id: str
    type: ExperimentType
    version: int
    version_id: str
    content_digest: str
    current: bool
    outcome: Literal["pass", "fail", "killed", "continue", "incomplete", "not_machine_readable"]
    results: list[CriterionResultOut]


@router.post(
    "/experiments/{experiment_id}/judge",
    response_model=JudgementOut,
    responses=_conflicts("experiment_not_locked"),
)
@router.post(
    "/experiment-definitions/{experiment_id}/judge",
    response_model=JudgementOut,
    responses=_conflicts("experiment_not_locked"),
)
def judge_experiment(
    experiment_id: ExperimentId, body: JudgeRequest, actor: Actor, store: Experiments
) -> dict[str, Any]:
    """Read-only: evaluate a locked version's ``criteria`` (gate) or ``kill_conditions`` (plan)
    against observed metrics. Nothing is stored; the answer names the version and digest."""
    return store.judge(actor, experiment_id, _payload(body))


@router.get("/experiments/versions/{version_id}", response_model=VersionReadOut, responses=_READ)
def get_version(
    version_id: VersionId, actor: Actor, store: Experiments, as_of_cursor: AsOfCursor = None
) -> dict[str, Any]:
    """One plan or gate version (the same read rules as its experiment)."""
    return _pinned(store, lambda: store.get_version(actor, version_id), as_of_cursor)


@router.post(
    "/experiments/versions/{version_id}/withdraw",
    response_model=ExperimentVersionOut,
    responses=_conflicts("experiment_version_not_pending", "experiment_digest_stale"),
)
def withdraw_version(
    version_id: VersionId, body: WithdrawVersion, actor: Actor, key: Key, store: Experiments
) -> JSONResponse:
    """Closed as ``status=rejected``, ``approval_class=withdrawn``; a new version can follow."""
    return result(store.withdraw(actor, key, version_id, _payload(body)))
