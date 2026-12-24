"""Authenticated metadata-only administration. No plaintext or provider transport."""

import json
import re
from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException

from .admin import AdminStore, ProviderTrustStore
from .admin_models import (
    AdminCommand,
    AdminCreate,
    AdminRecord,
    AdminRefusal,
    AdminWorkspace,
    Identifier,
    ProviderTrustReloadRefusal,
    SaladSetupView,
)
from .execution_api import Actor, Key, result
from .external_agent_api import Actor as ExternalActor
from .protected_secrets import ProtectedSecretStore
from .route_access import AUTOMATION_LABEL_NOT_OWNER, OWNER_ROUTE_DENIED, declare_routes
from .smoke_credentials import ROUTE_REFUSAL
from .store import Forbidden, StoreError

REMOTE_ENROLLMENT_UNAVAILABLE = (
    "Remote enrollment requires a server-side broker; desktop custody is unavailable."
)

# The code of a refusal without a more specific one. docs/admin-api-errors.md lists every
# code below; tests/test_admin_api_errors_docs.py keeps the two in step.
GENERIC_CODES: dict[int, str] = {
    400: "invalid",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    422: "invalid_request",
}
# Fixed administration messages whose remedy differs from the generic one: (status, message) to
# code. Only exact constant messages match, so submitted text can never choose a code.
MESSAGE_CODES: dict[tuple[int, str], str] = {
    (403, REMOTE_ENROLLMENT_UNAVAILABLE): "remote_enrollment_unavailable",
    (403, "Production secret enrollment is unavailable."): "secret_backend_unavailable",
    (403, "Root human administration is required."): "root_owner_required",
    (
        403,
        "No current exact administrative scope permits this action.",
    ): "admin_scope_required",
    (403, "Self-approval or subject review is forbidden."): "independent_review_required",
    (
        403,
        "Live enablement is unavailable; configuration is not conformance.",
    ): "live_enablement_unavailable",
    (409, "Administrative revision is no longer current."): "revision_stale",
    (409, "Replay is stale; inspect current administration state."): "replay_stale",
    (409, "Verification bindings are stale; inspect current state."): "replay_stale",
    (409, "Only a pending proposal can be reviewed."): "proposal_not_pending",
    (409, "Administrative record is already terminal."): "record_terminal",
    (409, "Administrative record limit reached."): "record_limit_reached",
    (409, "Expiry must be in the bounded future."): "expiry_out_of_range",
    (
        409,
        "Secret metadata binding is unavailable or has the wrong purpose.",
    ): "secret_binding_unavailable",
    (
        409,
        "No provider trust file is configured for this service.",
    ): "provider_trust_not_configured",
}
PROVIDER_TRUST_REFUSED = "provider_trust_refused"
# Codes other layers decide before the handler runs; passed through unchanged.
ACCESS_CODES: dict[str, int] = {
    OWNER_ROUTE_DENIED: 403,
    AUTOMATION_LABEL_NOT_OWNER: 403,
    ROUTE_REFUSAL: 403,
}
_CODE = re.compile(r"[a-z][a-z0-9_]{1,63}")
_DESCRIPTIONS = {
    400: "Malformed request or a missing `Idempotency-Key`.",
    401: "Missing or invalid credential.",
    403: "The credential may not do this, or the action is unavailable.",
    404: "No such project or record is visible to this credential.",
    409: "The request conflicts with current state.",
    422: "The path, query or body is not valid.",
}


def documented_codes() -> set[tuple[int, str]]:
    """Every ``(status, code)`` an administration route is documented to answer with."""
    return {
        *GENERIC_CODES.items(),
        *((status, code) for (status, _), code in MESSAGE_CODES.items()),
        *((status, code) for code, status in ACCESS_CODES.items()),
        (409, PROVIDER_TRUST_REFUSED),
    }


def refusal_code(error: Exception, status: int) -> str | None:
    """The stable code of a refusal the application answered with ``status``."""
    if isinstance(error, StoreError):
        code = getattr(error, "code", None)
        if isinstance(code, str) and _CODE.fullmatch(code):
            return code
        message = str(error)
        if (status, message) in MESSAGE_CODES:
            return MESSAGE_CODES[status, message]
        if status == 403 and message.startswith(f"{ROUTE_REFUSAL}: "):
            return ROUTE_REFUSAL
    return GENERIC_CODES.get(status)


async def _application_answer(request: Request, error: Exception) -> Response | None:
    """What the application's own exception handler answers, or None when it has none."""
    handlers = request.app.exception_handlers
    for kind in type(error).__mro__:
        if kind in handlers:
            return await handlers[kind](request, error)
    return None


class AdminErrorRoute(APIRoute):
    """Adds ``code`` to every refusal of an administration route and declares the error bodies.

    The application's exception handlers still decide the status, ``detail``, headers and any
    existing fields; this only adds a ``code`` where the answer has none, so the two cannot
    drift apart.
    """

    def __init__(self, path: str, endpoint: Callable[..., Any], **kwargs: Any) -> None:
        kwargs["responses"] = {
            **{
                status: {"model": AdminRefusal, "description": description}
                for status, description in _DESCRIPTIONS.items()
            },
            **(kwargs.get("responses") or {}),
        }
        super().__init__(path, endpoint, **kwargs)

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def coded(request: Request) -> Response:
            try:
                return await handler(request)
            except (HTTPException, RequestValidationError, StoreError) as error:
                answer = await _application_answer(request, error)
                if answer is None:
                    raise
                code = refusal_code(error, answer.status_code)
                if code is None or not isinstance(answer, JSONResponse):
                    return answer
                content = json.loads(answer.body)
                if not isinstance(content, dict) or "code" in content:
                    return answer
                headers = {
                    name: value
                    for name, value in answer.headers.items()
                    if name not in {"content-length", "content-type"}
                }
                return JSONResponse(
                    {**content, "code": code}, status_code=answer.status_code, headers=headers
                )

        return coded


# The project routes and the deployment-wide provider trust routes share one router so the
# application includes a single object.
router = APIRouter()
project_router = APIRouter(prefix="/admin/projects/{project_id}", route_class=AdminErrorRoute)
trust_router = APIRouter(prefix="/admin/provider-trust", route_class=AdminErrorRoute)


def admin(request: Request) -> AdminStore:
    return request.app.state.admin


Administration = Annotated[AdminStore, Depends(admin)]


@project_router.get("/records/{ident}/enrollment", response_model=AdminRecord)
def enrollment(
    project_id: Identifier, ident: Identifier, actor: Actor, store: Administration, request: Request
):
    """Metadata handoff only; consuming it requires the native helper's same database.

    An endpoint being loopback is NOT proof of co-location (SSH tunnels exist).
    No HTTP value import/read route exists, including on loopback.
    """
    if request.app.state.deployment.profile != "local-loopback-v1":
        raise Forbidden(REMOTE_ENROLLMENT_UNAVAILABLE)
    return ProtectedSecretStore(store.database_path.parent).inspect(actor, project_id, ident)


@project_router.get("/records/{ident}/salad-setup", response_model=SaladSetupView)
def salad_setup(project_id: Identifier, ident: Identifier, actor: Actor, store: Administration):
    return store.salad_setup(actor, project_id, ident)


@project_router.get("/records", response_model=AdminWorkspace)
def workspace(
    project_id: Identifier,
    actor: Actor,
    store: Administration,
    offset: int = Query(default=0, ge=0, le=200),
    limit: int = Query(default=50, ge=1, le=100),
):
    return store.workspace(actor, project_id, offset, limit)


@project_router.post("/records", response_model=AdminRecord)
def create(
    project_id: Identifier, body: AdminCreate, actor: Actor, key: Key, store: Administration
):
    return result(store.create(actor, project_id, key, body.model_dump(mode="json")))


@project_router.post("/records/{ident}/commands", response_model=AdminRecord)
def command(
    project_id: Identifier,
    ident: Identifier,
    body: AdminCommand,
    actor: Actor,
    key: Key,
    store: Administration,
):
    return result(store.command(actor, project_id, ident, key, body.model_dump(mode="json")))


@project_router.get("/audit")
def audit(
    project_id: Identifier,
    actor: Actor,
    store: Administration,
    after: int = Query(default=0, ge=0, le=2**63 - 1),
    limit: int = Query(default=50, ge=1, le=100),
):
    return store.audit(actor, project_id, after, limit)


def provider_trust_store(request: Request) -> ProviderTrustStore:
    state = request.app.state
    store = getattr(state, "provider_trust", None)
    if store is None:
        store = ProviderTrustStore(
            state.admin.database_path.parent, path=getattr(state, "provider_trust_path", None)
        )
        state.provider_trust = store
    return store


TrustStore = Annotated[ProviderTrustStore, Depends(provider_trust_store)]


@trust_router.get("")
def read_provider_trust(actor: ExternalActor, store: TrustStore):
    """The setting, its digest and load time: a human, or an agent with provider_trust:read."""
    return store.read(actor)


@trust_router.post(
    "/reload",
    responses={409: {"model": ProviderTrustReloadRefusal, "description": _DESCRIPTIONS[409]}},
)
def reload_provider_trust(actor: Actor, key: Key, store: TrustStore):
    """Human only: re-read the configured file; there is no write route."""
    status, body = store.reload(actor, key)
    if status == 409:
        # Added here, not in the stored command response, so replays of older refusals have it.
        body = {
            **body,
            "detail": "The provider trust file was refused; the last good setting is kept.",
            "code": PROVIDER_TRUST_REFUSED,
        }
    return result((status, body))


declare_routes(
    project_router,
    {
        "GET /admin/projects/{project_id}/records/{ident}/enrollment": "owner",
        "GET /admin/projects/{project_id}/records/{ident}/salad-setup": "read",
        "GET /admin/projects/{project_id}/records": "read",
        "POST /admin/projects/{project_id}/records": "propose",
        "POST /admin/projects/{project_id}/records/{ident}/commands": "propose",
        "GET /admin/projects/{project_id}/audit": "owner",
    },
)
declare_routes(
    trust_router,
    {
        "GET /admin/provider-trust": "read",
        "POST /admin/provider-trust/reload": "owner",
    },
)

router.include_router(project_router)
router.include_router(trust_router)
