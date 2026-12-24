"""The routes: ``GET /materials/surfaces/<name>`` for each entry of ``SURFACES``.

``build_router()`` is declared as the ``tessera.module.routers`` entry point. Credentials are
checked first (401/403), then every route refuses with 409 ``materials_module_disabled`` until
the Materials module is enabled, then the caller needs ``data:read`` (or to be a human of the
instance). Nothing here writes.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from tessera_control.external_agent_api import Actor, external_actor
from tessera_control.research_api_errors import CodedErrorRoute, RefusalOut
from tessera_control.route_access import declare_routes

from . import DISABLED_CODE, PREFIX, SURFACES, Surface, reads
from .evidence import EVIDENCE_UNREADABLE, EvidenceSource, InstanceEvidence

CONFLICT_CODES = {
    DISABLED_CODE: "the Materials module is not enabled on this instance",
    "data_not_configured": "the operator has not configured research data",
    "data_config_invalid": "research-data.json is unsafe or invalid",
    EVIDENCE_UNREADABLE: "a folder of published records cannot be listed",
    "plan_unreadable": "the module's locked plan cannot be read",
}
_CONFLICTS = {
    409: {
        "model": RefusalOut,
        "description": "Conflict. Codes: "
        + "; ".join(f"`{code}`: {text}" for code, text in CONFLICT_CODES.items()),
    }
}


class SurfaceOut(BaseModel):
    """Common to every surface. The rest depends on the surface."""

    model_config = ConfigDict(extra="allow")

    surface: str
    records: list[dict[str, Any]]
    truncated: bool


def _instance(request: Request) -> EvidenceSource:
    return InstanceEvidence(request.app.state.research_data)


def _may_read(request: Request, actor: Actor) -> None:
    request.app.state.research_data.authorize(actor, "read")


def build_router(
    *,
    source: Callable[[Request], EvidenceSource] = _instance,
    enabled: reads.Gate = reads.materials_enabled,
) -> APIRouter:
    """``source`` and ``enabled`` replace the instance's own evidence and module registry."""

    def gate() -> None:
        reads.require_enabled(enabled)

    # Router dependencies, so a route added later cannot forget one.
    router = APIRouter(
        prefix=PREFIX,
        route_class=CodedErrorRoute,
        tags=["materials-surfaces", "experimental"],
        dependencies=[Depends(external_actor), Depends(gate), Depends(_may_read)],
    )

    def add(surface: Surface) -> None:
        def endpoint(request: Request) -> dict[str, Any]:
            return reads.read(surface.name, source(request), enabled=enabled)

        router.add_api_route(
            f"/{surface.name}",
            endpoint,
            methods=["GET"],
            name=surface.tool,
            summary=surface.name,
            description=f"Read-only: {surface.help}.",
            response_model=SurfaceOut,
            responses=_CONFLICTS,
        )

    for surface in SURFACES:
        add(surface)
    declare_routes(router, {f"GET {surface.path}": "read" for surface in SURFACES})
    return router
