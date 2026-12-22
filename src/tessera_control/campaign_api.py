"""Campaign submission, human approval, cancel and read routes (ADR 0038).

Submission grants nothing: approval is a human-only store check, and cancel is
reduce-only. Authorization lives in CampaignStore, not in these routes.
"""

import json
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .api import idempotency_key
from .campaign_bookkeeping_hold import ReplayBookkeeping
from .campaign_completion_cancel import ReconcileCompletionCancels
from .campaign_gate_models import RecordGateDecision
from .campaign_late_outputs import RejudgeLateOutputs
from .campaign_models import ApproveCampaign, CancelCampaign, SubmitCampaign, approve_payload
from .campaign_remeasure import RemeasureCampaign
from .campaign_rerun import RerunCampaign
from .campaign_results_digest import read_campaign_digest
from .campaign_salad_retry_default import request_payload
from .campaign_standing import CreateStandingApproval, RevokeStandingApproval
from .campaign_steering import (
    CancelCampaignStage,
    EndHungLiveCheck,
    LimitCampaignConcurrency,
    PauseCampaign,
    ReduceCampaignBudget,
    ResumeCampaign,
    RevokeCampaignRelease,
    SteerCampaignPlacement,
)
from .campaign_store import CampaignStore
from .campaign_unclaimed_recovery import ReconcileUnclaimedAttempts
from .campaign_wave import ExpandWave, ExpandWaveRequest, WaveInvalid, preview_wave, submit_wave
from .external_agent_api import Actor as external_actor_dep
from .route_access import declare_routes
from .store import canonical_digest

router = APIRouter()


Actor = external_actor_dep
Key = Annotated[str, Depends(idempotency_key)]


def campaigns(request: Request) -> CampaignStore:
    return request.app.state.campaigns


Campaigns = Annotated[CampaignStore, Depends(campaigns)]


def result(value: tuple[int, dict[str, Any]]) -> JSONResponse:
    status, body = value
    return JSONResponse(status_code=status, content=body)


@router.post("/projects/{project_id}/campaigns")
def submit_campaign(
    project_id: str, body: SubmitCampaign, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    payload = request_payload(body)  # explicit retry 0s survive the store's re-parse (ADR 0270)
    return result(store.submit_campaign(actor, project_id, key, canonical_digest(payload), payload))


@router.get("/projects/{project_id}/campaigns")
def list_campaigns(
    project_id: str,
    actor: Actor,
    store: Campaigns,
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    return store.list_campaigns(actor, project_id, offset, limit)


@router.post("/projects/{project_id}/campaign-waves/expand")
def expand_campaign_wave(
    project_id: str, body: ExpandWaveRequest, actor: Actor, store: Campaigns
) -> dict[str, Any]:
    """Dry run: expand a template over arms and seeds and check every campaign as submit would.

    Always 200 for a readable request: ``valid`` is false with every problem in ``errors``."""
    return preview_wave(store, actor, project_id, body)


@router.post("/projects/{project_id}/campaign-waves")
def submit_campaign_wave(
    project_id: str, body: ExpandWave, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    """Submit every campaign of a wave in one transaction, or none (422 with ``errors``).

    It grants nothing: each campaign waits for its own approval like any submission."""
    digest = canonical_digest(body.model_dump(mode="json"))
    try:
        return result(submit_wave(store, actor, project_id, key, digest, body))
    except WaveInvalid as error:
        return JSONResponse(
            status_code=422,
            content={
                "detail": str(error),
                "code": error.code,
                "error_count": error.error_count,
                "errors": error.errors,
            },
        )


@router.get("/projects/{project_id}/salad-slots")
def salad_slots(project_id: str, actor: Actor, store: Campaigns) -> dict[str, Any]:
    """ADR 0241: the one slot ledger (held slots, the control, executor and guardian limits,
    free slots and the binding limit) of each Salad provider instance."""
    from .campaign_salad_slots import project_ledgers

    return project_ledgers(store, actor, project_id)


@router.get("/campaigns/{campaign_id}")
def get_campaign(campaign_id: str, actor: Actor, store: Campaigns) -> dict[str, Any]:
    return store.get_campaign(actor, campaign_id)


@router.get("/campaigns/{campaign_id}/preflight")
def get_campaign_preflight(campaign_id: str, actor: Actor, store: Campaigns) -> dict[str, Any]:
    """The derived preflight spec of a campaign and whether it has passed (ADR 0276)."""
    return store.get_campaign_preflight(actor, campaign_id)


@router.post("/campaigns/{campaign_id}/approve")
def approve_campaign(
    campaign_id: str, body: ApproveCampaign, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    payload = approve_payload(body)
    return result(
        store.approve_campaign(actor, campaign_id, key, canonical_digest(payload), payload)
    )


@router.post("/campaigns/{campaign_id}/cancel")
def cancel_campaign(
    campaign_id: str, body: CancelCampaign, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.cancel_campaign(actor, campaign_id, key, canonical_digest(payload), payload)
    )


@router.get("/campaigns/{campaign_id}/completion-cancels")
def list_completion_cancels(campaign_id: str, actor: Actor, store: Campaigns) -> dict[str, Any]:
    """Dry run (ADR 0075 amendment): each Salad attempt's completion-cancel recovery verdict."""
    return store.list_completion_cancels(actor, campaign_id)


@router.post("/campaigns/{campaign_id}/reconcile-completion-cancels")
def reconcile_completion_cancels(
    campaign_id: str, body: ReconcileCompletionCancels, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    """Recover attempts a completion shutdown cancel failed; idempotent, audited, no charge."""
    payload = body.model_dump(mode="json")
    return result(
        store.reconcile_completion_cancels(
            actor, campaign_id, key, canonical_digest(payload), payload
        )
    )


@router.get("/campaigns/{campaign_id}/late-outputs")
def list_late_outputs(campaign_id: str, actor: Actor, store: Campaigns) -> dict[str, Any]:
    """Dry run: what the completion-output rule would re-judge on time; changes nothing."""
    return store.list_late_outputs(actor, campaign_id)


@router.post("/campaigns/{campaign_id}/rejudge-late-outputs")
def rejudge_late_outputs(
    campaign_id: str, body: RejudgeLateOutputs, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    """Owner-only, audited re-judge of late Salad outputs; grants, leases and settles nothing."""
    payload = body.model_dump(mode="json")
    return result(
        store.rejudge_late_outputs(actor, campaign_id, key, canonical_digest(payload), payload)
    )


@router.get("/campaigns/{campaign_id}/unclaimed-attempts")
def list_unclaimed_attempts(campaign_id: str, actor: Actor, store: Campaigns) -> dict[str, Any]:
    """Dry run (ADR 0205 amendment): each unknown attempt's unclaimed recovery verdict."""
    return store.list_unclaimed_attempts(actor, campaign_id)


@router.post("/campaigns/{campaign_id}/reconcile-unclaimed-attempts")
def reconcile_unclaimed_attempts(
    campaign_id: str, body: ReconcileUnclaimedAttempts, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    """Ask the runner to unwind provably unclaimed unknown attempts at zero; audited, no charge."""
    payload = body.model_dump(mode="json")
    return result(
        store.reconcile_unclaimed_attempts(
            actor, campaign_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/campaigns/{campaign_id}/replay-bookkeeping")
def replay_bookkeeping(
    campaign_id: str, body: ReplayBookkeeping, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    """ADR 0237: one more try of a verified run's held bookkeeping step past its automatic
    replays; audited, grants nothing new, settles and frees nothing."""
    payload = body.model_dump(mode="json")
    return result(
        store.replay_bookkeeping(actor, campaign_id, key, canonical_digest(payload), payload)
    )


@router.post("/campaigns/{campaign_id}/re-measure")
def remeasure_campaign(
    campaign_id: str, body: RemeasureCampaign, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    """ADR 0253: re-derive a settled metrics_incomplete attempt from its retained file;
    audited, idempotent, grants nothing new, spend unchanged."""
    payload = body.model_dump(mode="json")
    return result(
        store.remeasure_campaign(actor, campaign_id, key, canonical_digest(payload), payload)
    )


@router.post("/projects/{project_id}/campaign-specs/validate")
def validate_campaign_spec(
    project_id: str, body: SubmitCampaign, actor: Actor, store: Campaigns
) -> dict[str, Any]:
    """Dry-run of submit (ADR 0055): the same checks, nothing stored, nothing granted."""
    return store.validate_campaign_spec(actor, project_id, request_payload(body))


@router.post("/campaigns/{campaign_id}/rerun")
def rerun_campaign(
    campaign_id: str, body: RerunCampaign, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    """ADR 0069: submit a new campaign that re-runs a finished one's failed stages (or its
    identical spec), reusing succeeded outputs by digest. It grants nothing; a person approves."""
    payload = body.model_dump(mode="json", exclude_none=True)
    return result(store.rerun_campaign(actor, campaign_id, key, canonical_digest(payload), payload))


@router.post("/campaigns/{campaign_id}/budget-reduction")
def reduce_campaign_budget(
    campaign_id: str, body: ReduceCampaignBudget, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    """Reduce-only (ADR 0055): lowers an approved cap, never raises it."""
    payload = body.model_dump(mode="json")
    return result(
        store.reduce_campaign_budget(actor, campaign_id, key, canonical_digest(payload), payload)
    )


@router.post("/campaigns/{campaign_id}/pause")
def pause_campaign(
    campaign_id: str, body: PauseCampaign, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    """ADR 0061: stops new stage reservations; running attempts are not touched."""
    payload = body.model_dump(mode="json")
    return result(store.pause_campaign(actor, campaign_id, key, canonical_digest(payload), payload))


@router.post("/campaigns/{campaign_id}/resume")
def resume_campaign(
    campaign_id: str, body: ResumeCampaign, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.resume_campaign(actor, campaign_id, key, canonical_digest(payload), payload)
    )


@router.post("/campaigns/{campaign_id}/concurrency-limit")
def limit_campaign_concurrency(
    campaign_id: str, body: LimitCampaignConcurrency, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    """ADR 0061/0254: cap on stages with an unfinished attempt, raised or lowered. A raise above
    the binding layer is 422; a limit a person set is raised only by a person (403)."""
    payload = body.model_dump(mode="json")
    return result(
        store.limit_campaign_concurrency(
            actor, campaign_id, key, canonical_digest(payload), payload
        )
    )


@router.get("/campaigns/{campaign_id}/concurrency-limits")
def campaign_concurrency_limits(campaign_id: str, actor: Actor, store: Campaigns) -> dict[str, Any]:
    """ADR 0254: every concurrency layer (campaign, project, operator ceiling, Salad route
    width, executor and guardian limits), which one binds, and what is in flight. Read-only."""
    return store.campaign_concurrency_limits(actor, campaign_id)


@router.post("/campaigns/{campaign_id}/stages/{stage_key}/cancel")
def cancel_campaign_stage(
    campaign_id: str,
    stage_key: str,
    body: CancelCampaignStage,
    actor: Actor,
    key: Key,
    store: Campaigns,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.cancel_campaign_stage(
            actor, campaign_id, stage_key, key, canonical_digest(payload), payload
        )
    )


@router.post("/campaigns/{campaign_id}/stages/{stage_key}/end-hung-live-check")
def end_hung_live_check(
    campaign_id: str,
    stage_key: str,
    body: EndHungLiveCheck,
    actor: Actor,
    key: Key,
    store: Campaigns,
) -> JSONResponse:
    """ADR 0281: end a fenced live check that outlived its route window by 30 minutes."""
    payload = body.model_dump(mode="json")
    return result(
        store.end_hung_live_check(
            actor, campaign_id, stage_key, key, canonical_digest(payload), payload
        )
    )


@router.post("/campaigns/{campaign_id}/placement-steering")
def steer_campaign_placement(
    campaign_id: str, body: SteerCampaignPlacement, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    """ADR 0060: pin or exclude a stage's approved provider candidates (latest call replaces)."""
    payload = body.model_dump(mode="json")
    return result(
        store.steer_campaign_placement(actor, campaign_id, key, canonical_digest(payload), payload)
    )


@router.post("/campaigns/{campaign_id}/releases/{release_id}/revoke")
def revoke_campaign_release(
    campaign_id: str,
    release_id: str,
    body: RevokeCampaignRelease,
    actor: Actor,
    key: Key,
    store: Campaigns,
) -> JSONResponse:
    """Reduce-only (ADR 0055): withdraws a data release a finished campaign used."""
    payload = body.model_dump(mode="json")
    return result(
        store.revoke_campaign_release(
            actor, campaign_id, release_id, key, canonical_digest(payload), payload
        )
    )


@router.post("/campaigns/{campaign_id}/gate-decision")
def record_gate_decision(
    campaign_id: str, body: RecordGateDecision, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    """Human-only (ADR 0045): a gate go/no_go on a finished campaign."""
    payload = body.model_dump(mode="json")
    return result(
        store.record_gate_decision(actor, campaign_id, key, canonical_digest(payload), payload)
    )


@router.get("/campaigns/{campaign_id}/gate-decisions")
def list_gate_decisions(campaign_id: str, actor: Actor, store: Campaigns) -> dict[str, Any]:
    return store.list_gate_decisions(actor, campaign_id)


@router.get("/campaigns/{campaign_id}/report")
def get_campaign_report(
    campaign_id: str, actor: Actor, store: Campaigns, detail: bool = False
) -> dict[str, Any]:
    """A plain-words report of the campaign (no internal ids unless detail=true)."""
    return store.get_campaign_report(actor, campaign_id, detail=detail)


@router.get("/projects/{project_id}/campaign-report")
def get_campaign_window_report(
    project_id: str,
    actor: Actor,
    store: Campaigns,
    since: str,
    until: str,
    detail: bool = False,
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    """A plain-words report of the project's campaigns created in [since, until)."""
    return store.get_campaign_window_report(
        actor, project_id, since, until, detail=detail, limit=limit
    )


@router.get("/campaigns/{campaign_id}/receipt")
def get_campaign_receipt(campaign_id: str, actor: Actor, store: Campaigns) -> dict[str, Any]:
    return store.get_campaign_receipt(actor, campaign_id)


@router.get("/campaigns/{campaign_id}/results-digest")
def get_campaign_results_digest(campaign_id: str, actor: Actor, store: Campaigns) -> dict[str, Any]:
    """Per-stage final metrics, failure origin and cost of one campaign, compactly.

    The digest of a whole wave is ``GET /projects/{project_id}/campaign-waves/{wave_label}/
    results-digest`` (``agent_campaign_reads_api``)."""
    return read_campaign_digest(store, actor, campaign_id)


def _names(values: list[str], field: str, limit: int) -> list[str]:
    """A repeated query parameter's values, or the one JSON list the agent loop sends for it.

    The loop's GET encoder writes a list argument as one JSON text (``["a","b"]``). No stage,
    metric or input name starts with ``[``, so the two forms cannot be confused."""
    if len(values) != 1 or not values[0].startswith("["):
        return values
    try:
        found = json.loads(values[0])
    except (ValueError, RecursionError):  # not JSON, or nested too deeply to be a list of names
        found = None
    if (
        not isinstance(found, list)
        or len(found) > limit
        or not all(isinstance(item, str) for item in found)
    ):
        raise RequestValidationError(
            [
                {
                    "type": "list_type",
                    "loc": ("query", field),
                    "msg": f"Give at most {limit} names",
                    "input": None,
                }
            ]
        )
    return found


@router.get("/campaigns/{campaign_id}/comparison")
def get_campaign_comparison(
    campaign_id: str,
    actor: Actor,
    store: Campaigns,
    baseline: Annotated[str, Query(min_length=1, max_length=200)],
    intervention: Annotated[list[str], Query(max_length=8)],
    metric: Annotated[list[str], Query(max_length=16)] = [],  # noqa: B006
    evaluation_input: Annotated[list[str], Query(max_length=8)] = [],  # noqa: B006
    validation_metric: Annotated[list[str], Query(max_length=16)] = [],  # noqa: B006
    test_metric: Annotated[list[str], Query(max_length=16)] = [],  # noqa: B006
    validation_input: Annotated[list[str], Query(max_length=8)] = [],  # noqa: B006
    test_input: Annotated[list[str], Query(max_length=8)] = [],  # noqa: B006
    select_by: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    select_direction: Annotated[Literal["max", "min"] | None, Query()] = None,
) -> dict[str, Any]:
    """Recorded-number deltas between a baseline stage and intervention stages (read-only).

    With select_by the intervention arm is chosen on validation metrics only; test metrics
    are reported for the baseline and the selected arm alone.
    """
    intervention = _names(intervention, "intervention", 8)
    metric = _names(metric, "metric", 16)
    evaluation_input = _names(evaluation_input, "evaluation_input", 8)
    validation_metric = _names(validation_metric, "validation_metric", 16)
    test_metric = _names(test_metric, "test_metric", 16)
    validation_input = _names(validation_input, "validation_input", 8)
    test_input = _names(test_input, "test_input", 8)
    if select_by is None and not (metric and evaluation_input):
        missing = "metric" if not metric else "evaluation_input"
        raise RequestValidationError(
            [{"type": "missing", "loc": ("query", missing), "msg": "Field required", "input": None}]
        )
    return store.get_campaign_comparison(
        actor,
        campaign_id,
        baseline=baseline,
        interventions=intervention,
        metrics=metric,
        evaluation_inputs=evaluation_input,
        validation_metrics=validation_metric,
        test_metrics=test_metric,
        validation_inputs=validation_input,
        test_inputs=test_input,
        select_by=select_by,
        select_direction=select_direction,
    )


# Standing approvals (ADR 0042): human-only routes.
@router.post("/projects/{project_id}/standing-approvals")
def create_standing_approval(
    project_id: str, body: CreateStandingApproval, actor: Actor, key: Key, store: Campaigns
) -> JSONResponse:
    payload = request_payload(body)
    return result(
        store.create_standing_approval(actor, project_id, key, canonical_digest(payload), payload)
    )


@router.get("/projects/{project_id}/standing-approvals")
def list_standing_approvals(
    project_id: str,
    actor: Actor,
    store: Campaigns,
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    return store.list_standing_approvals(actor, project_id, offset, limit)


@router.get("/projects/{project_id}/standing-approvals/{standing_id}")
def get_standing_approval(
    project_id: str, standing_id: str, actor: Actor, store: Campaigns
) -> dict[str, Any]:
    return store.get_standing_approval(actor, project_id, standing_id)


@router.post("/projects/{project_id}/standing-approvals/{standing_id}/revoke")
def revoke_standing_approval(
    project_id: str,
    standing_id: str,
    body: RevokeStandingApproval,
    actor: Actor,
    key: Key,
    store: Campaigns,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return result(
        store.revoke_standing_approval(
            actor, project_id, standing_id, key, canonical_digest(payload), payload
        )
    )


declare_routes(
    router,
    {
        "POST /projects/{project_id}/campaigns": "propose",
        "GET /projects/{project_id}/campaigns": "read",
        "GET /campaigns/{campaign_id}": "read",
        # The derived preflight spec and whether it passed (ADR 0276), like the campaign read.
        "GET /campaigns/{campaign_id}/preflight": "read",
        "POST /campaigns/{campaign_id}/approve": "decide_delegated",
        "POST /campaigns/{campaign_id}/cancel": "propose",
        "POST /projects/{project_id}/campaign-specs/validate": "propose",
        "POST /campaigns/{campaign_id}/rerun": "propose",
        "POST /campaigns/{campaign_id}/budget-reduction": "propose",
        "POST /campaigns/{campaign_id}/pause": "propose",
        "POST /campaigns/{campaign_id}/resume": "propose",
        "POST /campaigns/{campaign_id}/concurrency-limit": "propose",
        "GET /campaigns/{campaign_id}/concurrency-limits": "read",
        "POST /campaigns/{campaign_id}/stages/{stage_key}/cancel": "propose",
        "POST /campaigns/{campaign_id}/stages/{stage_key}/end-hung-live-check": "propose",
        "POST /campaigns/{campaign_id}/placement-steering": "propose",
        "POST /campaigns/{campaign_id}/releases/{release_id}/revoke": "propose",
        "POST /campaigns/{campaign_id}/gate-decision": "owner",
        "GET /campaigns/{campaign_id}/gate-decisions": "read",
        "GET /campaigns/{campaign_id}/report": "read",
        "GET /projects/{project_id}/campaign-report": "read",
        "GET /campaigns/{campaign_id}/receipt": "read",
        "GET /campaigns/{campaign_id}/results-digest": "read",
        "GET /campaigns/{campaign_id}/comparison": "read",
        # The dry run needs the submit scope, like campaign-specs/validate.
        "POST /projects/{project_id}/campaign-waves/expand": "propose",
        "POST /projects/{project_id}/campaign-waves": "propose",
        "POST /projects/{project_id}/standing-approvals": "owner",
        "GET /projects/{project_id}/standing-approvals": "owner",
        "GET /projects/{project_id}/standing-approvals/{standing_id}": "owner",
        "POST /projects/{project_id}/standing-approvals/{standing_id}/revoke": "owner",
        # Read-only Salad slot ledger (ADR 0241); the store applies project scope.
        "GET /projects/{project_id}/salad-slots": "read",
        # Operator recovery (ADR 0075/0205 amendments, ADR 0237): the stores already require a
        # human control credential, dry runs included; the table makes them owner-only.
        "GET /campaigns/{campaign_id}/completion-cancels": "owner",
        "POST /campaigns/{campaign_id}/reconcile-completion-cancels": "owner",
        "GET /campaigns/{campaign_id}/unclaimed-attempts": "owner",
        "POST /campaigns/{campaign_id}/reconcile-unclaimed-attempts": "owner",
        "POST /campaigns/{campaign_id}/replay-bookkeeping": "owner",
        # Re-measure (ADR 0253) and late-output rejudging (ADR 0260) are operator recovery too:
        # owner-only, the dry-run read included.
        "POST /campaigns/{campaign_id}/re-measure": "owner",
        "GET /campaigns/{campaign_id}/late-outputs": "owner",
        "POST /campaigns/{campaign_id}/rejudge-late-outputs": "owner",
    },
)
