"""Delegated decision routes (ADR 0122): approve a campaign or record a gate go/no-go under an
owner-signed delegation. Authorization and every rule live in ``DelegatedDecisionStore``."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse

from .api import idempotency_key
from .delegated_decisions import (
    DelegatedApprove,
    DelegatedDecisionStore,
    DelegatedGateDecision,
    DelegationRefused,
)
from .delegation_guidance import explain_reasons, with_guidance
from .external_agent_api import Actor
from .self_approval import RUN_HEADER, RUN_ROOT_HEADER, agent_run
from .store import canonical_digest

router = APIRouter()
Key = Annotated[str, Depends(idempotency_key)]


def decisions(request: Request) -> DelegatedDecisionStore:
    return request.app.state.delegated_decisions


Decisions = Annotated[DelegatedDecisionStore, Depends(decisions)]


def _refused(error: DelegationRefused) -> JSONResponse:
    """``escalated_to`` names who decides; ``escalation_recorded`` says whether they were asked."""
    return JSONResponse(
        status_code=409,
        content={
            "detail": str(error),
            "outside_delegation": True,
            "reasons": error.reasons,
            "escalated_to": "owner",
            "escalation_recorded": error.escalation_recorded,
            "guidance": explain_reasons(error.reasons),
        },
    )


@router.post("/campaigns/{campaign_id}/delegated-approval")
def delegated_approval(
    campaign_id: str,
    body: DelegatedApprove,
    actor: Actor,
    key: Key,
    store: Decisions,
    run_id: Annotated[str | None, Header(alias=RUN_HEADER)] = None,
    root_run_id: Annotated[str | None, Header(alias=RUN_ROOT_HEADER)] = None,
) -> JSONResponse:
    """Approve a submitted campaign only if the named delegation's written rule is met, and
    never for the principal or agent-run tree that submitted it (``self_approval``)."""
    payload = body.model_dump(mode="json")
    try:
        status, content = store.delegated_approve(
            actor,
            campaign_id,
            key,
            canonical_digest(payload),
            payload,
            agent_run=agent_run(run_id, root_run_id),
        )
    except DelegationRefused as error:
        return _refused(error)
    return JSONResponse(status_code=status, content=store.agent_view(actor, content))


@router.post("/campaigns/{campaign_id}/delegated-gate-decision")
def delegated_gate_decision(
    campaign_id: str, body: DelegatedGateDecision, actor: Actor, key: Key, store: Decisions
) -> JSONResponse:
    """Record a gate go or no-go only if the delegation's written rule computes to one."""
    payload = body.model_dump(mode="json")
    try:
        status, content = store.delegated_gate_decision(
            actor, campaign_id, key, canonical_digest(payload), payload
        )
    except DelegationRefused as error:
        return _refused(error)
    return JSONResponse(status_code=status, content=content)


@router.get("/projects/{project_id}/delegation-escalations")
def delegation_escalations(
    project_id: str,
    actor: Actor,
    store: Decisions,
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    limit: int = Query(default=50, ge=1, le=200),
    explain: bool = Query(default=False),
) -> dict[str, Any]:
    """What the owner has been asked to decide: requests outside a delegation. ``explain`` adds
    ``guidance`` for each item's reasons."""
    found = store.list_delegation_escalations(actor, project_id, offset, limit)
    if not explain:
        return found
    return {**found, "escalations": [with_guidance(item) for item in found["escalations"]]}
