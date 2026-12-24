"""The owner's read of involvement levels (``involvement``). There is no route that sets one."""

from typing import Annotated, Any

from fastapi import APIRouter, Query, Request

from .agent_talk import AgentName
from .external_agent_api import Actor
from .involvement import read_involvement
from .route_access import declare_routes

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


declare_routes(router, {"GET /projects/{project_id}/involvement": "owner"})
