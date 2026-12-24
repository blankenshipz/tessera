"""Structured refusals for the agent-loop control routes: ``{detail, code, guidance}``.

``CATALOG`` is the one list of codes with their HTTP status, meaning and next step;
``docs/agent-loop-troubleshooting.md`` repeats it and a test keeps the two in step.
``detail`` and the status are what the app-wide handlers answer; a ``code`` the exception already
carries (route access, ADR 0202) is kept. Guidance is fixed catalog text and never contains
request input.

``LoopErrorRoute`` wraps the route handler, so it also sees refusals raised by the dependencies
(authentication, ``Idempotency-Key``) and by request validation. Refusals made before a route runs
(middleware, unknown paths) and unexpected errors are not rewritten.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel
from starlette.exceptions import HTTPException

from .research_api_errors import refusal_status
from .route_access import AUTOMATION_LABEL_NOT_OWNER, OWNER_ROUTE_DENIED
from .store import StoreError

_PREFIX = re.compile(r"^([a-z][a-z0-9_]{2,63}):\s")


class LoopErrorOut(BaseModel):
    """Every refusal of an agent-loop control route."""

    detail: str
    code: str
    guidance: str


@dataclass(frozen=True)
class LoopError:
    code: str
    status: int
    meaning: str
    guidance: str
    details: tuple[str, ...] = ()  # the exact ``detail`` texts this code stands for


_ENTRIES = (
    LoopError(
        "unauthorized",
        401,
        "The bearer token is missing, malformed, expired, revoked or for another audience.",
        "Send a current control credential as a Bearer token in the Authorization header. "
        "If it has expired or was revoked, ask the project owner for a new one.",
        ("Unauthorized",),
    ),
    LoopError(
        "idempotency_key_required",
        400,
        "The Idempotency-Key header is missing, blank or longer than 128 characters.",
        "Send an Idempotency-Key header of 1 to 128 characters. Use a new key for each new "
        "request and the same key only to retry that request.",
        ("A valid Idempotency-Key is required.",),
    ),
    LoopError(
        "automation_label_invalid",
        400,
        "The X-Tessera-Automation header is empty, too long or otherwise not a valid label.",
        "Send a non-empty X-Tessera-Automation label of at most 128 characters, or remove the "
        "header.",
        ("X-Tessera-Automation must be a non-empty label of at most 128 characters.",),
    ),
    LoopError(
        "automation_label_required",
        400,
        "X-Tessera-Delegation was sent without X-Tessera-Automation.",
        "Send X-Tessera-Automation together with X-Tessera-Delegation, or remove both headers.",
        ("X-Tessera-Delegation requires an X-Tessera-Automation label.",),
    ),
    LoopError(
        "delegation_label_invalid",
        400,
        "The X-Tessera-Delegation header is empty, too long or otherwise not a valid label.",
        "Send a non-empty X-Tessera-Delegation label of at most 128 characters, or remove the "
        "header.",
        ("X-Tessera-Delegation must be a non-empty label of at most 128 characters.",),
    ),
    LoopError(
        "invalid",
        400,
        "The request was refused for a reason without its own code.",
        "Read the detail, correct the request and send it again.",
    ),
    LoopError(
        OWNER_ROUTE_DENIED,
        403,
        "The route is for the owner, and this credential is not an owner credential.",
        "Ask the project owner to do this with the owner credential or an enrolled person's "
        "session. Agent and worker credentials cannot be given access to this route.",
    ),
    LoopError(
        AUTOMATION_LABEL_NOT_OWNER,
        403,
        "A credential that is not an owner credential sent an automation or delegation label.",
        "Remove the X-Tessera-Automation and X-Tessera-Delegation headers. They only label "
        "requests made with an owner credential.",
    ),
    LoopError(
        "smoke_grant_approval_only",
        403,
        "A smoke approver credential tried to record something on a loop control route.",
        "Use an owner credential, or an agent credential enrolled with the loop:pause action. "
        "A smoke approver credential can only read and approve its paired campaign.",
    ),
    LoopError(
        "agent_not_enrolled",
        403,
        "The agent credential has no external-agent enrollment.",
        "Ask the project owner to issue an agent credential enrolled with the loop:pause action.",
        ("An enrolled external-agent credential is required.",),
    ),
    LoopError(
        "agent_destination_mismatch",
        403,
        "The X-Agent-Destination header is missing or differs from the enrolled destination.",
        "Send the X-Agent-Destination header with exactly the destination this credential was "
        "enrolled with.",
        ("External-agent destination does not match enrollment.",),
    ),
    LoopError(
        "loop_scope_required",
        403,
        "The agent credential is enrolled without the loop:pause action.",
        "Ask the project owner for an agent credential whose enrollment includes the loop:pause "
        "action.",
        ("External-agent action is outside enrolled scope.",),
    ),
    LoopError(
        "loop_role_not_allowed",
        403,
        "The credential belongs to neither a person nor an agent.",
        "Use a person's credential, or an agent credential enrolled with the loop:pause action.",
        ("Only a human or an enrolled agent may control the agent loop.",),
    ),
    LoopError(
        "owner_required",
        403,
        "The action needs a person's credential.",
        "Ask the project owner to do this with their own credential.",
        ("Only the project owner (a human) may do this.",),
    ),
    LoopError(
        "credential_not_active",
        403,
        "The credential expired or was revoked while the request was being handled.",
        "Get a current credential from the project owner, then send the request again.",
        ("Unauthorized",),
    ),
    LoopError(
        "control_state_held",
        403,
        "The control state was restored from a backup and is held, so nothing can be recorded.",
        "Do not keep retrying. Ask the operator which control service is active and use that one; "
        "a held service only answers reads.",
        ("Control state is held after restore; mutations are disabled.",),
    ),
    LoopError(
        "forbidden",
        403,
        "The credential may not do this, for a reason without its own code.",
        "Read the detail, then ask the project owner which credential may do this.",
    ),
    LoopError(
        "project_not_found",
        404,
        "The project does not exist or this credential cannot see it.",
        "Check the project id and that the credential belongs to that project. A project of "
        "another organization is also reported as not found.",
        ("Project was not found.",),
    ),
    LoopError(
        "question_not_found",
        404,
        "The run has no recorded question with that id.",
        "List the questions of the run and use a question_id from that list with the same run id.",
        ("Question was not found.",),
    ),
    LoopError(
        "not_found",
        404,
        "Something the request names was not found, for a reason without its own code.",
        "Check the ids in the request and that the credential can see them.",
    ),
    LoopError(
        "idempotency_key_reused",
        409,
        "The same Idempotency-Key was already used on this route with a different body.",
        "Use a new Idempotency-Key for a new request. To retry the earlier request, send its "
        "original body unchanged.",
        ("Idempotency key was already used with a different request.",),
    ),
    LoopError(
        "question_id_exists",
        409,
        "The run already has a question with that question_id.",
        "List the questions of the run to see the recorded one. To ask something else, choose a "
        "new question_id.",
        ("That question_id already exists for this run.",),
    ),
    LoopError(
        "question_already_answered",
        409,
        "The question already has a recorded answer, which cannot be replaced.",
        "Read the recorded answer in the run's signals. If more is needed, have the run ask a new "
        "question.",
        ("That question was already answered.",),
    ),
    LoopError(
        "conflict",
        409,
        "The request conflicts with recorded state, for a reason without its own code.",
        "Read the current state, then decide whether the request is still needed.",
    ),
    LoopError(
        "invalid_request",
        422,
        "The body, an id in the path or a query parameter does not match the route's schema.",
        "Check the field names, lengths, ids and query limits against the request rules in the "
        "agent loop troubleshooting guide. The response does not say which field was wrong.",
        ("Invalid request.",),
    ),
)

CATALOG: dict[str, LoopError] = {entry.code: entry for entry in _ENTRIES}
_BY_DETAIL = {(entry.status, detail): entry for entry in _ENTRIES for detail in entry.details}
_FALLBACK = {
    400: "invalid",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    422: "invalid_request",
}


def classify(status: int, detail: Any, code: str | None = None) -> tuple[str, str]:
    """The ``(code, guidance)`` for a refusal; an existing ``code`` always wins."""
    fallback = CATALOG[_FALLBACK.get(status, "invalid")]
    if code:
        entry = CATALOG.get(code)
        return code, (entry or fallback).guidance
    if isinstance(detail, str):
        entry = _BY_DETAIL.get((status, detail))
        if entry is None and (match := _PREFIX.match(detail)) is not None:
            entry = CATALOG.get(match.group(1))
        if entry is not None and entry.status == status:
            return entry.code, entry.guidance
    return fallback.code, fallback.guidance


def error_responses(*statuses: int) -> dict[int | str, dict[str, Any]]:
    """OpenAPI ``responses`` for these statuses, naming the codes each one can carry."""
    return {
        status: {
            "model": LoopErrorOut,
            "description": "Refused: "
            + ", ".join(f"`{entry.code}`" for entry in _ENTRIES if entry.status == status)
            + ".",
        }
        for status in statuses
    }


def _refusal(status: int, detail: Any, code: Any = None, headers: Any = None) -> JSONResponse:
    found, guidance = classify(status, detail, code if isinstance(code, str) else None)
    return JSONResponse(
        status_code=status,
        content={"detail": detail, "code": found, "guidance": guidance},
        headers=headers,
    )


class LoopErrorRoute(APIRoute):
    """An ``APIRoute`` whose refusals carry ``code`` and ``guidance`` next to ``detail``."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def structured(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                return _refusal(422, "Invalid request.")
            except StoreError as error:
                return _refusal(refusal_status(error), str(error), getattr(error, "code", None))
            except HTTPException as error:
                return _refusal(error.status_code, error.detail, headers=error.headers)

        return structured
