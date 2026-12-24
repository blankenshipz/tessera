"""HTTP routes for recorded agent-loop pause requests (ADR 0089)."""

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import JSONResponse

from .agent_loop_control import (
    ID_PATTERN,
    AnswerOwnerQuestion,
    AskOwner,
    PauseAgentLoop,
    StopAgentRun,
)
from .agent_loop_control_errors import LoopErrorRoute, error_responses
from .external_agent_api import Actor, Key
from .route_access import declare_routes

# Refusals carry {detail, code, guidance}; recording routes can also answer 409.
router = APIRouter(route_class=LoopErrorRoute, responses=error_responses(400, 401, 403, 404, 422))
CONFLICT = error_responses(409)


@router.post("/projects/{project_id}/agent-loop/pause", responses=CONFLICT)
def pause(project_id: str, body: PauseAgentLoop, request: Request, actor: Actor, key: Key):
    status, response = request.app.state.agent_loop_control.pause(
        actor, project_id, key, body.model_dump(mode="json")
    )
    return JSONResponse(status_code=status, content=response)


@router.get("/projects/{project_id}/agent-loop/pauses")
def pauses(
    project_id: str,
    request: Request,
    actor: Actor,
    offset: int = Query(0, ge=0, le=2**63 - 1),
    limit: int = Query(100, ge=1, le=200),
):
    return {
        "pauses": request.app.state.agent_loop_control.list_pauses(actor, project_id, offset, limit)
    }


def _store(request):
    return request.app.state.agent_loop_control


def _json(result):
    status, response = result
    return JSONResponse(status_code=status, content=response)


@router.post("/projects/{project_id}/agent-runs/{run_id}/stop", responses=CONFLICT)
def stop_run(
    project_id: str,
    body: StopAgentRun,
    request: Request,
    actor: Actor,
    key: Key,
    run_id: str = Path(pattern=ID_PATTERN),
):
    return _json(_store(request).stop_run(actor, project_id, run_id, key, body.model_dump()))


# The kill and answer routes are owner-only: classified `owner` in the route-access table below,
# and the store still requires a human credential.
@router.post("/projects/{project_id}/agent-loop/kill", responses=CONFLICT)
def kill(project_id: str, body: StopAgentRun, request: Request, actor: Actor, key: Key):
    return _json(_store(request).kill(actor, project_id, key, body.model_dump()))


@router.post("/projects/{project_id}/agent-loop/kill/clear", responses=CONFLICT)
def clear_kill(project_id: str, body: StopAgentRun, request: Request, actor: Actor, key: Key):
    return _json(_store(request).clear_kill(actor, project_id, key, body.model_dump()))


@router.post("/projects/{project_id}/agent-runs/{run_id}/questions", responses=CONFLICT)
def ask(
    project_id: str,
    body: AskOwner,
    request: Request,
    actor: Actor,
    key: Key,
    run_id: str = Path(pattern=ID_PATTERN),
):
    return _json(_store(request).ask(actor, project_id, run_id, key, body.model_dump()))


@router.post(
    "/projects/{project_id}/agent-runs/{run_id}/questions/{question_id}/answer", responses=CONFLICT
)
def answer(
    project_id: str,
    body: AnswerOwnerQuestion,
    request: Request,
    actor: Actor,
    key: Key,
    run_id: str = Path(pattern=ID_PATTERN),
    question_id: str = Path(pattern=ID_PATTERN),
):
    return _json(
        _store(request).answer(actor, project_id, run_id, question_id, key, body.model_dump())
    )


@router.get("/projects/{project_id}/agent-runs/{run_id}/questions")
def questions(
    project_id: str, request: Request, actor: Actor, run_id: str = Path(pattern=ID_PATTERN)
):
    return _store(request).list_questions(actor, project_id, run_id)


@router.get("/projects/{project_id}/agent-runs/{run_id}/signals")
def signals(
    project_id: str, request: Request, actor: Actor, run_id: str = Path(pattern=ID_PATTERN)
):
    return _store(request).signals(actor, project_id, run_id)


declare_routes(
    router,
    {
        "POST /projects/{project_id}/agent-loop/pause": "propose",
        "GET /projects/{project_id}/agent-loop/pauses": "read",
        # A run may stop itself (the store checks the run's own credential or the owner).
        "POST /projects/{project_id}/agent-runs/{run_id}/stop": "propose",
        # The global kill, clearing it and answering a run's question are the owner's.
        "POST /projects/{project_id}/agent-loop/kill": "owner",
        "POST /projects/{project_id}/agent-loop/kill/clear": "owner",
        "POST /projects/{project_id}/agent-runs/{run_id}/questions": "propose",
        "POST /projects/{project_id}/agent-runs/{run_id}/questions/{question_id}/answer": "owner",
        "GET /projects/{project_id}/agent-runs/{run_id}/questions": "read",
        "GET /projects/{project_id}/agent-runs/{run_id}/signals": "read",
    },
)
