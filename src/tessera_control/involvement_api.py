"""The owner's routes for involvement levels (``involvement``): read them, and set one scope."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from .agent_talk import AgentName
from .api import idempotency_key
from .external_agent_api import Actor
from .involvement import SetInvolvement, read_involvement, set_involvement
from .route_access import declare_routes
from .store import canonical_digest

router = APIRouter()


@router.get("/projects/{project_id}/involvement")
def get_involvement(
    project_id: str,
    request: Request,
    actor: Actor,
    campaign_id: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    agent: AgentName | None = None,
) -> dict[str, Any]:
    """The configured and effective level, the scope that set it, and why it was lowered."""
    return read_involvement(
        request.app.state.store, actor, project_id, campaign_id=campaign_id, agent=agent
    )


@router.post("/projects/{project_id}/involvement")
def post_involvement(
    project_id: str,
    body: SetInvolvement,
    request: Request,
    actor: Actor,
    key: Annotated[str, Depends(idempotency_key)],
) -> JSONResponse:
    """Set the level of the project, or of one campaign or agent in it."""
    payload = body.model_dump(mode="json")
    status, content = set_involvement(
        request.app.state.store, actor, project_id, key, canonical_digest(payload), payload
    )
    return JSONResponse(status_code=status, content=content)


declare_routes(
    router,
    {
        "GET /projects/{project_id}/involvement": "owner",
        "POST /projects/{project_id}/involvement": "owner",
    },
)
