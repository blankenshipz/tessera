"""Authenticated goal-to-decision record routes."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from .api import idempotency_key, principal, worker_principal
from .experiment_budget_models import (
    AuthorizeExperimentBudget,
    RecordExperimentCharge,
    ResolveExperimentBudgetBounds,
)
from .experiments import EXPORT_DEFAULT_BYTES, EXPORT_MAX_BYTES, ExperimentStore
from .experiments_models import (
    AdmitExperimentAttempt,
    AmendConclusion,
    AssessAttemptResult,
    ClaimKubernetesDispatch,
    CreateConclusion,
    CreateExperiment,
    DeriveOutputMeasurement,
    DispatchAdmittedAttempt,
    LinkAttemptArtifacts,
    RecordAttempt,
    RecordMeasurement,
    ResolveAdmittedAttempt,
    ReviewConclusion,
    ReviseExperimentDesign,
    UpdateConclusion,
)
from .route_access import declare_routes
from .store import canonical_digest

router = APIRouter()
Actor = Annotated[dict[str, Any], Depends(principal)]
Key = Annotated[str, Depends(idempotency_key)]


def store(request: Request) -> ExperimentStore:
    return request.app.state.experiments


Experiments = Annotated[ExperimentStore, Depends(store)]


def response(value: tuple[int, dict[str, Any]]) -> JSONResponse:
    return JSONResponse(status_code=value[0], content=value[1])


@router.get("/experiments/{experiment_id}/budget")
def budget(experiment_id: str, actor: Actor, records: Experiments) -> dict[str, Any]:
    return records.get_budget(actor, experiment_id)


@router.post("/experiments/{experiment_id}/budget/authorization")
def authorize_budget(
    experiment_id: str,
    body: AuthorizeExperimentBudget,
    actor: Actor,
    key: Key,
    records: Experiments,
) -> JSONResponse:
    return response(records.budget_command(actor, experiment_id, key, body))


@router.post("/experiments/{experiment_id}/budget/charges")
def record_budget_charge(
    experiment_id: str, body: RecordExperimentCharge, actor: Actor, key: Key, records: Experiments
) -> JSONResponse:
    return response(records.budget_command(actor, experiment_id, key, body, charge=True))


@router.post("/experiments/{experiment_id}/budget/bounds")
def resolve_budget_bounds(
    experiment_id: str,
    body: ResolveExperimentBudgetBounds,
    actor: Actor,
    key: Key,
    records: Experiments,
) -> JSONResponse:
    return response(records.budget_command(actor, experiment_id, key, body, bounds=True))


@router.get("/projects/{project_id}/experiments")
def list_experiments(
    project_id: str,
    request: Request,
    actor: Actor,
    records: Experiments,
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    limit: int = Query(default=100, ge=1, le=200),
    experiment_type: Literal["run", "plan", "gate"] | None = Query(default=None, alias="type"),
) -> dict[str, Any]:
    """List this project's run experiments by default. ``type`` defaults to ``run`` so
    the default JSON is identical to today's. Plan and gate lists are org-scoped."""
    chosen = experiment_type or "run"
    if chosen == "run":
        return {"experiments": records.list_experiments(actor, project_id, offset, limit)}
    return request.app.state.experiment_definitions.list_experiments(actor, kind=chosen)


@router.post("/projects/{project_id}/experiments")
def create(
    project_id: str, body: CreateExperiment, actor: Actor, key: Key, records: Experiments
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.create_experiment(actor, project_id, key, canonical_digest(payload), payload)
    )


@router.post("/experiments/{experiment_id}/designs")
def revise(
    experiment_id: str, body: ReviseExperimentDesign, actor: Actor, key: Key, records: Experiments
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.revise_design(actor, experiment_id, key, canonical_digest(payload), payload)
    )


@router.post("/experiment-variants/{variant_id}/attempts")
def attempt(
    variant_id: str, body: RecordAttempt, actor: Actor, key: Key, records: Experiments
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.record_attempt(actor, variant_id, key, canonical_digest(payload), payload)
    )


@router.post("/experiment-variants/{variant_id}/admitted-attempts")
def admit_attempt(
    variant_id: str, body: AdmitExperimentAttempt, actor: Actor, key: Key, records: Experiments
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.admit_attempt(actor, variant_id, key, canonical_digest(payload), payload)
    )


@router.post("/experiment-admitted-attempts/{attempt_id}/dispatch")
def dispatch_admitted_attempt(
    attempt_id: str, body: DispatchAdmittedAttempt, actor: Actor, key: Key, records: Experiments
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.dispatch_admitted_attempt(
            actor, attempt_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/worker/kubernetes-dispatches/next/claim")
def claim_next_kubernetes_dispatch(
    body: ClaimKubernetesDispatch,
    worker: Annotated[dict[str, Any], Depends(worker_principal)],
    key: Key,
    records: Experiments,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.claim_next_kubernetes_dispatch(worker, key, canonical_digest(payload), payload)
    )


@router.post("/worker/kubernetes-dispatches/{dispatch_id}/claim")
def claim_kubernetes_dispatch(
    dispatch_id: str,
    body: ClaimKubernetesDispatch,
    worker: Annotated[dict[str, Any], Depends(worker_principal)],
    key: Key,
    records: Experiments,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.claim_kubernetes_dispatch(
            worker, dispatch_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/experiment-admitted-attempts/{attempt_id}/resolve")
def resolve_admitted_attempt(
    attempt_id: str, body: ResolveAdmittedAttempt, actor: Actor, key: Key, records: Experiments
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.resolve_admitted_attempt(actor, attempt_id, key, canonical_digest(payload), payload)
    )


@router.post("/experiment-admitted-attempts/{attempt_id}/result-assessment")
def assess_attempt_result(
    attempt_id: str, body: AssessAttemptResult, actor: Actor, key: Key, records: Experiments
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.assess_attempt_result(actor, attempt_id, key, canonical_digest(payload), payload)
    )


@router.post("/experiment-attempts/{attempt_id}/artifacts")
def artifacts(
    attempt_id: str, body: LinkAttemptArtifacts, actor: Actor, key: Key, records: Experiments
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.link_attempt_artifacts(actor, attempt_id, key, canonical_digest(payload), payload)
    )


@router.post("/experiment-attempts/{attempt_id}/measurements")
def measurement(
    attempt_id: str, body: RecordMeasurement, actor: Actor, key: Key, records: Experiments
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.record_measurement(actor, attempt_id, key, canonical_digest(payload), payload)
    )


@router.post("/experiment-attempts/{attempt_id}/derived-measurements")
def derived_measurement(
    attempt_id: str, body: DeriveOutputMeasurement, actor: Actor, key: Key, records: Experiments
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.derive_output_measurement(
            actor, attempt_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/experiments/{experiment_id}/conclusions")
def conclusion(
    experiment_id: str, body: CreateConclusion, actor: Actor, key: Key, records: Experiments
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.create_conclusion(actor, experiment_id, key, canonical_digest(payload), payload)
    )


@router.put("/conclusions/{conclusion_id}")
def update(
    conclusion_id: str, body: UpdateConclusion, actor: Actor, key: Key, records: Experiments
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.update_conclusion(actor, conclusion_id, key, canonical_digest(payload), payload)
    )


@router.post("/conclusions/{conclusion_id}/review")
def review(
    conclusion_id: str, body: ReviewConclusion, actor: Actor, key: Key, records: Experiments
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.review_conclusion(actor, conclusion_id, key, canonical_digest(payload), payload)
    )


@router.post("/conclusions/{conclusion_id}/amendments")
def amend(
    conclusion_id: str, body: AmendConclusion, actor: Actor, key: Key, records: Experiments
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return response(
        records.amend_conclusion(actor, conclusion_id, key, canonical_digest(payload), payload)
    )


@router.get("/experiments/{experiment_id}/export")
def export(
    experiment_id: str,
    actor: Actor,
    records: Experiments,
    max_bytes: int = Query(default=EXPORT_DEFAULT_BYTES, ge=256, le=EXPORT_MAX_BYTES),
) -> dict[str, Any]:
    return records.export_experiment(actor, experiment_id, {"max_bytes": max_bytes})


declare_routes(
    router,
    {
        "GET /experiments/{experiment_id}/budget": "read",
        "POST /experiments/{experiment_id}/budget/authorization": "decide_delegated",
        "POST /experiments/{experiment_id}/budget/charges": "owner",
        "POST /experiments/{experiment_id}/budget/bounds": "owner",
        "GET /projects/{project_id}/experiments": "read",
        "POST /projects/{project_id}/experiments": "decide_delegated",
        "POST /experiments/{experiment_id}/designs": "owner",
        "POST /experiment-variants/{variant_id}/attempts": "owner",
        "POST /experiment-variants/{variant_id}/admitted-attempts": "decide_delegated",
        "POST /experiment-admitted-attempts/{attempt_id}/dispatch": "owner",
        "POST /worker/kubernetes-dispatches/next/claim": "worker",
        "POST /worker/kubernetes-dispatches/{dispatch_id}/claim": "worker",
        "POST /experiment-admitted-attempts/{attempt_id}/resolve": "decide_delegated",
        "POST /experiment-admitted-attempts/{attempt_id}/result-assessment": "owner",
        "POST /experiment-attempts/{attempt_id}/artifacts": "decide_delegated",
        "POST /experiment-attempts/{attempt_id}/measurements": "owner",
        "POST /experiment-attempts/{attempt_id}/derived-measurements": "decide_delegated",
        "POST /experiments/{experiment_id}/conclusions": "owner",
        "PUT /conclusions/{conclusion_id}": "owner",
        "POST /conclusions/{conclusion_id}/review": "owner",
        "POST /conclusions/{conclusion_id}/amendments": "owner",
        "GET /experiments/{experiment_id}/export": "read",
        # GET /experiments/{experiment_id} moved to research_experiment_api (ADR 0194) and is
        # declared there.
    },
)
