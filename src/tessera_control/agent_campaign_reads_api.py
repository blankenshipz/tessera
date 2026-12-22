"""Scoped read routes for external agents driving campaigns; authorization is in the store."""

from fastapi import APIRouter, Query, Request

from .campaign_results_digest import MAX_WAVE_PAGE, read_wave_digest
from .external_agent_api import Actor
from .route_access import declare_routes

router = APIRouter()


@router.get("/projects/{project_id}/agent-snapshots")
def snapshots(
    project_id: str,
    request: Request,
    actor: Actor,
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    limit: int = Query(default=50, ge=1, le=200),
):
    return request.app.state.agent_campaign_reads.list_snapshots(actor, project_id, offset, limit)


@router.get("/projects/{project_id}/agent-snapshots/{snapshot_id}")
def snapshot(project_id: str, snapshot_id: str, request: Request, actor: Actor):
    return request.app.state.agent_campaign_reads.get_snapshot(actor, project_id, snapshot_id)


@router.get("/campaigns/{campaign_id}/outputs")
def outputs(campaign_id: str, request: Request, actor: Actor):
    return request.app.state.agent_campaign_reads.campaign_outputs(actor, campaign_id)


@router.get("/campaigns/{campaign_id}/logs")
def logs(campaign_id: str, request: Request, actor: Actor):
    return request.app.state.agent_campaign_reads.campaign_logs(actor, campaign_id)


@router.get("/campaigns/{campaign_id}/stage-status")
def stage_status(campaign_id: str, request: Request, actor: Actor):
    return request.app.state.agent_campaign_reads.campaign_stage_status(actor, campaign_id)


@router.get("/campaigns/{campaign_id}/watch-facts")
def watch_facts(campaign_id: str, request: Request, actor: Actor):
    return request.app.state.agent_campaign_reads.campaign_watch_facts(actor, campaign_id)


@router.get("/projects/{project_id}/campaign-waves/{wave_label}/results-digest")
def wave_results_digest(
    project_id: str,
    wave_label: str,
    request: Request,
    actor: Actor,
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    limit: int = Query(default=MAX_WAVE_PAGE, ge=1, le=MAX_WAVE_PAGE),
):
    """Every campaign sharing a wave label: counts, total cost and per-stage results."""
    store = request.app.state.agent_campaign_reads
    return read_wave_digest(store, actor, project_id, wave_label, offset, limit)


@router.get("/campaigns/{campaign_id}/grants")
def grants(campaign_id: str, request: Request, actor: Actor):
    return request.app.state.agent_campaign_reads.campaign_grants(actor, campaign_id)


@router.get("/campaigns/{campaign_id}/retries")
def retries(campaign_id: str, request: Request, actor: Actor):
    return request.app.state.agent_campaign_reads.campaign_retries(actor, campaign_id)


@router.get("/campaigns/{campaign_id}/holdout")
def holdout(campaign_id: str, request: Request, actor: Actor):
    return request.app.state.agent_campaign_reads.campaign_holdout(actor, campaign_id)


@router.get("/projects/{project_id}/holdout-claims")
def holdout_claims(
    project_id: str,
    request: Request,
    actor: Actor,
    partition_digest: str | None = Query(default=None, pattern=r"^[0-9a-f]{64}$"),
):
    return request.app.state.agent_campaign_reads.holdout_claims(
        actor, project_id, partition_digest
    )


@router.get("/campaigns/{campaign_id}/budget")
def budget(campaign_id: str, request: Request, actor: Actor):
    return request.app.state.agent_campaign_reads.campaign_budget(actor, campaign_id)


@router.get("/projects/{project_id}/agent-standing-status")
def standing_status(project_id: str, request: Request, actor: Actor):
    return request.app.state.agent_campaign_reads.standing_status(actor, project_id)


@router.get("/projects/{project_id}/agent-spend")
def project_spend(project_id: str, request: Request, actor: Actor):
    return request.app.state.agent_campaign_reads.project_spend(actor, project_id)


declare_routes(
    router,
    {
        "GET /projects/{project_id}/agent-snapshots": "read",
        "GET /projects/{project_id}/agent-snapshots/{snapshot_id}": "read",
        "GET /campaigns/{campaign_id}/outputs": "read",
        "GET /campaigns/{campaign_id}/logs": "read",
        "GET /campaigns/{campaign_id}/stage-status": "read",
        "GET /campaigns/{campaign_id}/watch-facts": "read",
        "GET /projects/{project_id}/campaign-waves/{wave_label}/results-digest": "read",
        "GET /campaigns/{campaign_id}/grants": "read",
        "GET /campaigns/{campaign_id}/retries": "read",
        "GET /campaigns/{campaign_id}/holdout": "read",
        "GET /projects/{project_id}/holdout-claims": "read",
        "GET /campaigns/{campaign_id}/budget": "read",
        "GET /projects/{project_id}/agent-standing-status": "read",
        "GET /projects/{project_id}/agent-spend": "read",
    },
)
