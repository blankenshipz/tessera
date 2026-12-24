"""HTTP routes of the owner's talk surface for live agents (ADR 0256; ``agent_talk``)."""

from typing import Literal

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import JSONResponse

from .agent_talk import (
    AGENT_PATTERN,
    MEMORY_KEY_PATTERN,
    PROPOSAL_PATTERN,
    AgentControl,
    AgentHostBind,
    AgentReport,
    SayToAgent,
)
from .external_agent_api import Actor, Key
from .route_access import declare_routes

router = APIRouter()
AgentPath = Path(pattern=AGENT_PATTERN)


def _store(request):
    return request.app.state.agent_talk


def _json(result):
    status, response = result
    return JSONResponse(status_code=status, content=response)


# -- owner ------------------------------------------------------------------------------------
@router.get("/projects/{project_id}/agents")
def list_agents(project_id: str, request: Request, actor: Actor):
    return _store(request).list_agents(actor, project_id)


@router.get("/projects/{project_id}/agents/{agent}")
def agent_status(project_id: str, request: Request, actor: Actor, agent: str = AgentPath):
    return _store(request).status(actor, project_id, agent)


@router.post("/projects/{project_id}/agents/{agent}/messages")
def say(
    project_id: str,
    body: SayToAgent,
    request: Request,
    actor: Actor,
    key: Key,
    agent: str = AgentPath,
):
    return _json(_store(request).say(actor, project_id, agent, key, body.model_dump()))


@router.post("/projects/{project_id}/agents/{agent}/pause")
def pause(
    project_id: str, body: AgentControl, request: Request, actor: Actor, key: Key,
    agent: str = AgentPath,
):  # fmt: skip
    return _json(_store(request).pause(actor, project_id, agent, key, body.model_dump()))


@router.post("/projects/{project_id}/agents/{agent}/resume")
def resume(
    project_id: str, body: AgentControl, request: Request, actor: Actor, key: Key,
    agent: str = AgentPath,
):  # fmt: skip
    return _json(_store(request).resume(actor, project_id, agent, key, body.model_dump()))


@router.post("/projects/{project_id}/agents/{agent}/stop")
def stop(
    project_id: str, body: AgentControl, request: Request, actor: Actor, key: Key,
    agent: str = AgentPath,
):  # fmt: skip
    return _json(_store(request).stop(actor, project_id, agent, key, body.model_dump()))


@router.post("/projects/{project_id}/agents/{agent}/host")
def bind_host(
    project_id: str, body: AgentHostBind, request: Request, actor: Actor, key: Key,
    agent: str = AgentPath,
):  # fmt: skip
    return _json(_store(request).bind_host(actor, project_id, agent, key, body.model_dump()))


@router.get("/projects/{project_id}/agents/{agent}/log")
def agent_log(
    project_id: str,
    request: Request,
    actor: Actor,
    agent: str = AgentPath,
    after: int = Query(0, ge=0, le=2**63 - 1),
    run_id: str | None = Query(None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$"),
    limit: int = Query(200, ge=1, le=200),
):
    return _store(request).log(actor, project_id, agent, after=after, run_id=run_id, limit=limit)


@router.get("/projects/{project_id}/agent-experiment-proposals")
def proposals(
    project_id: str,
    request: Request,
    actor: Actor,
    agent: str | None = Query(None, pattern=AGENT_PATTERN),
    state: str | None = Query(None, pattern=r"^[a-z]{1,16}$"),
):
    return _store(request).proposals(actor, project_id, agent=agent, state=state)


@router.get("/projects/{project_id}/agent-experiment-proposals/{proposal_id}")
def proposal(
    project_id: str,
    request: Request,
    actor: Actor,
    proposal_id: str = Path(pattern=PROPOSAL_PATTERN),
):
    return _store(request).proposal(actor, project_id, proposal_id)


@router.get("/projects/{project_id}/agent-questions")
def questions(project_id: str, request: Request, actor: Actor):
    return _store(request).open_questions(actor, project_id)


@router.get("/projects/{project_id}/agent-memory")
def memory(
    project_id: str,
    request: Request,
    actor: Actor,
    kind: Literal["memory", "notes"] = "memory",
    agent: str | None = Query(None, pattern=AGENT_PATTERN),
    key: str | None = Query(None, pattern=MEMORY_KEY_PATTERN),
    after: int = Query(0, ge=0, le=2**63 - 1),
    limit: int = Query(200, ge=1, le=200),
):
    return _store(request).memory(
        actor, project_id, kind=kind, agent=agent, key=key, after=after, limit=limit
    )


# -- agent host -------------------------------------------------------------------------------
@router.post("/projects/{project_id}/agents/{agent}/reports")
def report(
    project_id: str, body: AgentReport, request: Request, actor: Actor, key: Key,
    agent: str = AgentPath,
):  # fmt: skip
    return _json(_store(request).report(actor, project_id, agent, key, body.model_dump()))


@router.get("/projects/{project_id}/agents/{agent}/inbox")
def inbox(
    project_id: str,
    request: Request,
    actor: Actor,
    agent: str = AgentPath,
    after: int = Query(0, ge=0, le=2**63 - 1),
):
    return _store(request).inbox(actor, project_id, agent, after=after)


declare_routes(
    router,
    {
        # The owner talks to the agents; no agent, worker or loop credential reaches these.
        "GET /projects/{project_id}/agents": "owner",
        "GET /projects/{project_id}/agents/{agent}": "owner",
        "POST /projects/{project_id}/agents/{agent}/messages": "owner",
        "POST /projects/{project_id}/agents/{agent}/pause": "owner",
        "POST /projects/{project_id}/agents/{agent}/resume": "owner",
        "POST /projects/{project_id}/agents/{agent}/stop": "owner",
        "POST /projects/{project_id}/agents/{agent}/host": "owner",
        "GET /projects/{project_id}/agents/{agent}/log": "owner",
        "GET /projects/{project_id}/agent-experiment-proposals": "owner",
        "GET /projects/{project_id}/agent-experiment-proposals/{proposal_id}": "owner",
        "GET /projects/{project_id}/agent-questions": "owner",
        "GET /projects/{project_id}/agent-memory": "owner",
        # The agent host's own channel: it reports and reads what the owner said to it.
        "POST /projects/{project_id}/agents/{agent}/reports": "propose",
        "GET /projects/{project_id}/agents/{agent}/inbox": "read",
    },
)
