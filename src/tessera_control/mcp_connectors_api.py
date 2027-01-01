"""HTTP routes of the MCP connector hub (``mcp_connector_hub``), contract ``mcp-hub-contract/1``.

Every route but the sign-in callback is for an owner principal: the root owner or an enrolled
person. Any other credential is refused with 403 before the handler runs. What one person may see
of another's is decided by the hub, which refuses the call audit to everyone but the root owner
with 403 ``forbidden``. Bodies are closed: an unknown field is refused, and no route
takes or returns a token. Every refusal has a ``code``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Annotated, Any, Literal
from urllib.parse import parse_qsl

from fastapi import APIRouter, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import Field, StringConstraints
from starlette.background import BackgroundTask

from .external_agent_api import Actor, Key
from .json_text_guard import INVALID_REQUEST
from .mcp_connector_hub import CALLBACK_PATH, McpConnectorHub
from .mcp_connector_store import (
    ConfirmConnection,
    CreateConnection,
    Digest,
    Effect,
    Flag,
    Ident,
    Kind,
    Names,
    Url,
)
from .mcp_sign_in_cookie import nonce_of, set_sign_in_cookie
from .models import NonBlank200, StrictRequest, StrictRevision
from .route_access import declare_routes
from .store import Conflict, Forbidden, NotFound, StoreError
from .web_session import LoginLimiter

CALLBACK_LIMIT = 20  # replies a minute from one address, as in the web interface
MAX_CALLBACK_QUERY = 8 * 1024
# The same bytes for every outcome: the page never says whether a state or code was accepted.
CALLBACK_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Return to Tessera</title>
</head>
<body>
  <main>
    <h1>Return to Tessera</h1>
    <p>You can close this page. It does not show whether the sign-in succeeded.</p>
    <p>In Tessera, refresh your connections, then check the account and confirm it.
    Nothing is connected until you confirm. If no account appears, start the connection again.</p>
  </main>
</body>
</html>
"""
_CALLBACK_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


class _CodedRoute(APIRoute):
    """Gives a ``code`` to the refusals that have none elsewhere in the control API."""

    def get_route_handler(self) -> Callable[..., Any]:
        handle = super().get_route_handler()

        async def coded(request: Request) -> Response:
            try:
                return await handle(request)
            except RequestValidationError:
                return JSONResponse(INVALID_REQUEST, status_code=422)
            except StoreError as error:
                if getattr(error, "code", None) or isinstance(error, NotFound):
                    raise  # the application's own handler answers with its code
                status, code = 400, "invalid_request"
                if isinstance(error, Conflict):
                    status, code = 409, "conflict"
                elif isinstance(error, Forbidden):
                    status, code = 403, "forbidden"
                return JSONResponse({"detail": str(error), "code": code}, status_code=status)

        return coded


router = APIRouter(route_class=_CodedRoute)

Id = Annotated[str, Path(min_length=1, max_length=200)]
IdFilter = Annotated[str | None, Query(min_length=1, max_length=200)]
Offset = Annotated[int, Query(ge=0, le=2**63 - 1)]
Limit = Annotated[int, Query(ge=1, le=200)]
ShortReason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
RuleName = Literal["always", "default", "relaxed"]


# -- bodies -----------------------------------------------------------------------------------


class EgressDestination(StrictRequest):
    host: Annotated[str, StringConstraints(min_length=1, max_length=253)]
    port: Literal[443]


class CatalogConnector(StrictRequest):
    kind: Literal["catalog"]
    catalog_key: NonBlank200


class CustomConnector(StrictRequest):
    kind: Literal["custom"]
    slug: Annotated[str, StringConstraints(min_length=1, max_length=32)]
    display_name: NonBlank200
    endpoint_url: Url
    # OAuth and personal connections are limited to reviewed catalog connectors.
    auth_mode: Literal["none", "static_token"]
    egress_destinations: Annotated[list[EgressDestination], Field(min_length=1, max_length=32)]


NewConnector = Annotated[CatalogConnector | CustomConnector, Field(discriminator="kind")]


class Admission(StrictRequest):
    expected_revision: StrictRevision
    expected_admission_digest: Digest
    acknowledge_data_flow: Literal[True]


class ConnectorRevocation(StrictRequest):
    expected_revision: StrictRevision
    reason: ShortReason


class Revocation(StrictRequest):
    reason: ShortReason


class ConnectorTest(StrictRequest):
    connection_id: Ident = None


class SnapshotReview(StrictRequest):
    decision: Literal["approve", "reject"]
    expected_catalog_sha256: Digest
    reason: ShortReason


class ToolRule(StrictRequest):
    upstream_name: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    effect_class: Effect
    approval_rule: RuleName


class ToolRules(StrictRequest):
    expected_revision: StrictRevision
    tools: Annotated[list[ToolRule], Field(min_length=1, max_length=200)]
    confirm_loosening: Literal[True] = None


class SignIn(StrictRequest):
    principal_kind: Kind
    connection_id: Ident = None


class SignInConfirmation(StrictRequest):
    expected_account_label: Annotated[str, StringConstraints(min_length=1, max_length=500)]


class NewGrant(StrictRequest):
    """Names either exact tools or one tool class."""

    agent_principal_id: Ident
    connection_id: Ident
    tool_names: Annotated[Names, Field(min_length=1, max_length=200)] = None
    tool_class: Effect = None
    max_effect_class: Effect
    allow_unattended: Flag
    max_calls_per_day: Annotated[int, Field(strict=True, ge=1, le=100_000)]
    expires_at: Annotated[str, StringConstraints(min_length=1, max_length=64)]


class ApprovalDecision(StrictRequest):
    decision: Literal["approve", "deny"]
    expected_args_sha256: Digest
    reason: ShortReason = None


def _hub(request: Request) -> McpConnectorHub:
    return request.app.state.mcp_connectors


def _answer(result: tuple[int, dict[str, Any]]) -> JSONResponse:
    status, content = result
    return JSONResponse(status_code=status, content=content)


# -- connectors -------------------------------------------------------------------------------


@router.get("/mcp-connectors")
def list_connectors(request: Request, actor: Actor):
    return _hub(request).connectors(actor)


@router.get("/mcp-connectors/{connector_id}")
def show_connector(connector_id: Id, request: Request, actor: Actor):
    return _hub(request).connector(actor, connector_id)


@router.post("/mcp-connectors")
def register_connector(body: NewConnector, request: Request, actor: Actor, key: Key):
    """A draft, from the catalog or custom. No agent can use it."""
    return _answer(_hub(request).register(actor, key, body.model_dump()))


@router.post("/mcp-connectors/{connector_id}/admit")
def admit_connector(connector_id: Id, body: Admission, request: Request, actor: Actor, key: Key):
    return _answer(_hub(request).admit(actor, connector_id, key, body.model_dump()))


@router.post("/mcp-connectors/{connector_id}/revoke")
def revoke_connector(
    connector_id: Id, body: ConnectorRevocation, request: Request, actor: Actor, key: Key
):
    return _answer(_hub(request).end_connector(actor, connector_id, key, body.model_dump()))


@router.post("/mcp-connectors/{connector_id}/test")
def test_connector(connector_id: Id, body: ConnectorTest, request: Request, actor: Actor, key: Key):
    """A real handshake and tool list. No tool is called; ``ok: false`` is an answer, not an
    error."""
    return _answer(_hub(request).test(actor, connector_id, key, body.connection_id))


@router.get("/mcp-connectors/{connector_id}/snapshots")
def list_snapshots(connector_id: Id, request: Request, actor: Actor):
    return _hub(request).snapshots(actor, connector_id)


@router.post("/mcp-connectors/{connector_id}/snapshots/{snapshot_id}/review")
def review_snapshot(
    connector_id: Id, snapshot_id: Id, body: SnapshotReview, request: Request, actor: Actor,
    key: Key,
):  # fmt: skip
    return _answer(_hub(request).review(actor, connector_id, snapshot_id, key, body.model_dump()))


@router.put("/mcp-connectors/{connector_id}/tool-policy")
def set_tool_policy(connector_id: Id, body: ToolRules, request: Request, actor: Actor, key: Key):
    """Every named tool or none. A change that allows more needs ``confirm_loosening``."""
    return _answer(_hub(request).set_policies(actor, connector_id, key, body.model_dump()))


# -- connections ------------------------------------------------------------------------------


@router.get("/mcp-connections")
def list_connections(
    request: Request,
    actor: Actor,
    connector_id: IdFilter = None,
    offset: Offset = 0,
    limit: Limit = 100,
):
    return _hub(request).connections(actor, connector_id=connector_id, offset=offset, limit=limit)


@router.post("/mcp-connections")
def create_connection(body: CreateConnection, request: Request, actor: Actor, key: Key):
    """An account of a connector that does not sign in with OAuth. It stays pending, and nothing
    can be granted on it, until it is confirmed."""
    return _answer(_hub(request).add_connection(actor, key, body.model_dump()))


@router.post("/mcp-connections/{connection_id}/confirm")
def confirm_connection(
    connection_id: Id, body: ConfirmConnection, request: Request, actor: Actor, key: Key
):
    return _answer(_hub(request).confirm_account(actor, connection_id, key, body.model_dump()))


@router.post("/mcp-connections/{connection_id}/revoke")
def revoke_connection(
    connection_id: Id, body: Revocation, request: Request, actor: Actor, key: Key
):
    return _answer(_hub(request).end_connection(actor, connection_id, key, body.model_dump()))


@router.post("/mcp-connectors/{connector_id}/oauth/start")
def start_sign_in(connector_id: Id, body: SignIn, request: Request, actor: Actor, key: Key):
    """The provider's address as JSON; the client checks its origin and opens it, in the browser
    that got the cookie of this answer."""
    hub = _hub(request)
    status, content, cookie = hub.start_sign_in(actor, connector_id, key, body.model_dump())
    response = _answer((status, content))
    set_sign_in_cookie(response, cookie, secure=hub.callback_is_https)
    return response


@router.post("/mcp-oauth-flows/{flow_id}/confirm")
def confirm_sign_in(
    flow_id: Id, body: SignInConfirmation, request: Request, actor: Actor, key: Key
):
    return _answer(_hub(request).confirm_sign_in(actor, flow_id, key, body.model_dump()))


def _callback_values(raw: bytes) -> tuple[str, str | None, str | None] | None:
    """``state``, ``code`` and ``error``, or ``None`` when the reply cannot be a provider's."""
    if len(raw) > MAX_CALLBACK_QUERY:
        return None
    try:
        pairs = parse_qsl(
            raw.decode("ascii"), keep_blank_values=True, errors="strict", max_num_fields=32
        )
    except ValueError:
        return None
    given = [(name, value) for name, value in pairs if name in ("state", "code", "error")]
    values = dict(given)
    if len(values) != len(given) or "state" not in values:
        return None
    return values["state"], values.get("code"), values.get("error")


@router.get(CALLBACK_PATH, include_in_schema=False)
def sign_in_callback(request: Request):
    """Where a provider sends the browser back. It is not signed in: only a live, unused ``state``
    does anything, and only with the cookie of the browser that started. The answer is sent before
    the reply is looked at, so neither the page nor the time it takes says whether the state was
    known."""
    peer = request.client.host if request.client else "unknown"
    if request.app.state.mcp_callback_limiter.reserve(peer) is None:
        return HTMLResponse(CALLBACK_PAGE, 429, {**_CALLBACK_HEADERS, "Retry-After": "60"})
    values = _callback_values(request.scope.get("query_string", b""))
    work = None
    if values is not None:
        nonce = nonce_of(request.cookies, values[0])
        work = BackgroundTask(_hub(request).finish_sign_in, *values, nonce)
    return HTMLResponse(CALLBACK_PAGE, 200, _CALLBACK_HEADERS, background=work)


# -- grants, approvals and calls --------------------------------------------------------------


@router.get("/projects/{project_id}/mcp-grants")
def list_grants(
    project_id: Id,
    request: Request,
    actor: Actor,
    connection_id: IdFilter = None,
    status: Literal["active", "revoked"] | None = None,
    offset: Offset = 0,
    limit: Limit = 100,
):
    return _hub(request).grants(
        actor, project_id, connection_id=connection_id, status=status, offset=offset, limit=limit
    )


@router.post("/projects/{project_id}/mcp-grants")
def create_grant(project_id: Id, body: NewGrant, request: Request, actor: Actor, key: Key):
    return _answer(_hub(request).add_grant(actor, project_id, key, body.model_dump()))


@router.post("/projects/{project_id}/mcp-grants/{grant_id}/revoke")
def revoke_grant(
    project_id: Id, grant_id: Id, body: Revocation, request: Request, actor: Actor, key: Key
):
    return _answer(_hub(request).end_grant(actor, project_id, grant_id, key, body.model_dump()))


@router.get("/projects/{project_id}/agent-tool-approvals")
def list_tool_approvals(
    project_id: Id,
    request: Request,
    actor: Actor,
    status: Literal["pending", "approved", "denied", "expired", "consumed"] = "pending",
    offset: Offset = 0,
    limit: Limit = 100,
):
    return _hub(request).approvals(actor, project_id, status=status, offset=offset, limit=limit)


@router.post("/projects/{project_id}/agent-tool-approvals/{approval_id}/decide")
def decide_tool_approval(
    project_id: Id, approval_id: Id, body: ApprovalDecision, request: Request, actor: Actor,
    key: Key,
):  # fmt: skip
    """Decides one exact call. An approval is not evidence that the call ran."""
    return _answer(_hub(request).decide(actor, project_id, approval_id, key, body.model_dump()))


@router.get("/projects/{project_id}/mcp-calls")
def list_calls(
    project_id: Id,
    request: Request,
    actor: Actor,
    agent_id: IdFilter = None,
    person_id: IdFilter = None,
    connector_id: IdFilter = None,
    outcome: Literal["intent", "succeeded", "failed_definite", "outcome_unknown", "refused"]
    | None = None,
    offset: Offset = 0,
    limit: Limit = 100,
):
    """Everyone's calls in the project, so the hub refuses anyone but the root owner."""
    return _hub(request).calls(
        actor, project_id, agent_id=agent_id, person_id=person_id, connector_id=connector_id,
        outcome=outcome, offset=offset, limit=limit,
    )  # fmt: skip


declare_routes(
    router,
    {
        "GET /mcp-connectors": "owner",
        "GET /mcp-connectors/{connector_id}": "owner",
        "POST /mcp-connectors": "owner",
        "POST /mcp-connectors/{connector_id}/admit": "owner",
        "POST /mcp-connectors/{connector_id}/revoke": "owner",
        "POST /mcp-connectors/{connector_id}/test": "owner",
        "GET /mcp-connectors/{connector_id}/snapshots": "owner",
        "POST /mcp-connectors/{connector_id}/snapshots/{snapshot_id}/review": "owner",
        "PUT /mcp-connectors/{connector_id}/tool-policy": "owner",
        "GET /mcp-connections": "owner",
        "POST /mcp-connections": "owner",
        "POST /mcp-connections/{connection_id}/confirm": "owner",
        "POST /mcp-connections/{connection_id}/revoke": "owner",
        "POST /mcp-connectors/{connector_id}/oauth/start": "owner",
        "POST /mcp-oauth-flows/{flow_id}/confirm": "owner",
        "GET /mcp-oauth/callback": "public",
        "GET /projects/{project_id}/mcp-grants": "owner",
        "POST /projects/{project_id}/mcp-grants": "owner",
        "POST /projects/{project_id}/mcp-grants/{grant_id}/revoke": "owner",
        "GET /projects/{project_id}/agent-tool-approvals": "owner",
        "POST /projects/{project_id}/agent-tool-approvals/{approval_id}/decide": "owner",
        "GET /projects/{project_id}/mcp-calls": "owner",
    },
)


def _hide_callback_query(record: logging.LogRecord) -> bool:
    """The server's access log must not keep a provider's ``state`` and ``code``."""
    if isinstance(record.args, tuple):
        record.args = tuple(
            f"{CALLBACK_PATH}?[hidden]"
            if isinstance(value, str) and value.startswith(f"{CALLBACK_PATH}?")
            else value
            for value in record.args
        )
    return True


def mount(app: Any, state_dir: Any, broker: Any = None, origin: str | None = None) -> None:
    app.state.mcp_connectors = McpConnectorHub(state_dir, broker, origin)
    app.state.mcp_callback_limiter = LoginLimiter(limit=CALLBACK_LIMIT)
    # A filter stays when uvicorn configures its loggers later. Adding it twice does nothing.
    logging.getLogger("uvicorn.access").addFilter(_hide_callback_query)
    app.include_router(router)
