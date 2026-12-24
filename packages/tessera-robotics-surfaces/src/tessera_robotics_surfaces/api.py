"""The routes: ``GET /robotics/surfaces/<name>`` for each entry of ``SURFACES``.

``build_router()`` is the router entry point. Every route first refuses with 409
``robotics_module_disabled`` until the module is enabled. When ``tessera_control`` decides that
(no ``enabled_fn``), its authentication and ``data:read`` check apply too. If that authentication
cannot be loaded, every request is refused. A caller that passes
``enabled_fn`` is standalone and must add its own authentication. No route writes.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from tessera_robotics_surfaces import (
    DISABLED_DETAIL,
    DISABLED_ERROR_CODE,
    PREFIX,
    SURFACES,
    EnabledFn,
    RoboticsSurfaceRefused,
    require_enabled,
)
from tessera_robotics_surfaces.views import RoboticsEvidenceStore, build_view

READ_UNAVAILABLE = "robotics_read_authorization_unavailable"
AUTHENTICATION_UNAVAILABLE = "robotics_authentication_unavailable"
_STATUS = {DISABLED_ERROR_CODE: 409, READ_UNAVAILABLE: 403, AUTHENTICATION_UNAVAILABLE: 503}

Id = Annotated[str | None, Query(min_length=1, max_length=200)]
Level = Annotated[int | None, Query(ge=0, le=4)]


class _CodedRoute(APIRoute):
    """Answers a refusal with ``{"code", "detail"}``, whatever handlers the host app has."""

    def get_route_handler(self) -> Callable[[Request], Any]:
        handler = super().get_route_handler()

        async def coded(request: Request) -> Any:
            try:
                return await handler(request)
            except RoboticsSurfaceRefused as error:
                return JSONResponse(
                    {"code": error.code, "detail": error.detail},
                    status_code=_STATUS.get(error.code, 422),
                )

        return coded


def _refuse_unauthenticated() -> None:
    raise RoboticsSurfaceRefused(
        AUTHENTICATION_UNAVAILABLE, "this instance's authentication could not be loaded"
    )


def _core_authorization() -> list[Any]:
    """Core's credential check and data-read scope, or a refusal of every request.

    Never empty. ``tessera_robotics`` needs core, so a failed import means that this core differs
    from the one these packages know, not that there is nothing to protect.
    """
    try:
        from tessera_control.external_agent_api import external_actor
    except ImportError:
        return [Depends(_refuse_unauthenticated)]

    authenticated = Depends(external_actor)

    def authorize(request: Request, actor: Any = authenticated) -> None:
        data = getattr(request.app.state, "research_data", None)
        if data is None:
            raise RoboticsSurfaceRefused(READ_UNAVAILABLE, "this instance cannot check data:read")
        data.authorize(actor, "read")

    return [Depends(authorize)]


def _declare_read_access(router: APIRouter) -> None:
    """Classify the routes as reads where core keeps a route access table. This grants access, so
    going without it is safe: core limits an unclassified route to owners."""
    try:
        from tessera_control.route_access import declare_routes
    except ModuleNotFoundError as error:
        if error.name != "tessera_control.route_access":
            raise
        return
    declare_routes(router, {f"GET {surface.path}": "read" for surface in SURFACES})


def build_router(
    *, store: RoboticsEvidenceStore | None = None, enabled_fn: EnabledFn | None = None
) -> APIRouter:
    evidence = store if store is not None else RoboticsEvidenceStore()

    def gate() -> None:
        require_enabled(enabled_fn)

    # Router dependencies, so a route added later cannot forget them.
    router = APIRouter(
        prefix=PREFIX,
        route_class=_CodedRoute,
        tags=["robotics-surfaces", "experimental"],
        dependencies=[Depends(gate), *([] if enabled_fn else _core_authorization())],
        responses={409: {"description": f"`{DISABLED_ERROR_CODE}`: {DISABLED_DETAIL}"}},
    )

    def view(name: str, **query: Any) -> dict[str, Any]:
        return build_view(name, evidence, query, enabled_fn)

    @router.get("/module-status")
    def module_status() -> dict[str, Any]:
        """The module manifest, metric vocabulary, enabled state and ``package_checks``. Core
        verifies none of those checks (``verified_by_core`` is false)."""
        return view("module-status")

    @router.get("/episode-review")
    def episode_review(episode_id: Id = None, task_id: Id = None) -> dict[str, Any]:
        """Episode manifests with their sync report and split group keys. Order and jitter
        cover listed timestamps only: see ``timestamps_checked`` and ``timestamps_complete``."""
        return view("episode-review", episode_id=episode_id, task_id=task_id)

    @router.get("/eval-summary")
    def eval_summary(policy_digest: Id = None, level: Level = None) -> dict[str, Any]:
        """Separate outcome, latency and recovery metrics for each policy and level."""
        return view("eval-summary", policy_digest=policy_digest, level=level)

    @router.get("/paired-comparisons")
    def paired_comparisons(protocol_id: Id = None) -> dict[str, Any]:
        """Paired A/B comparisons: policy B minus policy A, with clustered intervals."""
        return view("paired-comparisons", protocol_id=protocol_id)

    @router.get("/rl-campaigns")
    def rl_campaigns(campaign_id: Id = None) -> dict[str, Any]:
        """Campaign rounds, label lineage and practice-session import audits."""
        return view("rl-campaigns", campaign_id=campaign_id)

    @router.get("/safety-incidents")
    def safety_incidents(site_id: Id = None, cell_id: Id = None) -> dict[str, Any]:
        """Human interventions and safety stops, in order of their declared timestamps."""
        return view("safety-incidents", site_id=site_id, cell_id=cell_id)

    _declare_read_access(router)
    return router
