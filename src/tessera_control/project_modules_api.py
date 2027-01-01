"""The domain modules of a project (``project_modules``): read, activate and remove."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from .execution_api import Actor, Key
from .models import StrictRequest
from .project_modules import (
    activate_project_module,
    deactivate_project_module,
    list_project_modules,
)
from .research_api_errors import CodedErrorRoute, RefusalOut
from .research_module_api import ModuleConfig
from .research_modules import ModuleId
from .route_access import declare_routes

router = APIRouter(route_class=CodedErrorRoute)

_CONFLICT = {"model": RefusalOut, "description": "The idempotency key named another request."}


class ActivateProjectModule(StrictRequest):
    """``config`` is checked against the module's config schema and recorded for the project.
    Nothing applies it yet: the module runs with the server's config."""

    config: ModuleConfig | None = None


class ProjectModuleOut(BaseModel):
    """A module chosen for a project. ``enabled`` false: chosen, not enabled on this server."""

    model_config = ConfigDict(extra="forbid")

    project_id: str
    module_id: str
    revision: int
    activated_at: str
    # Null when the upgrade activated it because the project's campaigns already used it.
    activated_by: str | None
    config_json: str | None
    # Present, and true, only when owner-only config was left out of ``config_json``.
    config_withheld: bool = False
    installed: bool
    enabled: bool


class ProjectModuleListOut(BaseModel):
    modules: list[ProjectModuleOut]


class ProjectModuleRemovedOut(BaseModel):
    project_id: str
    module_id: str
    activated: bool


@router.get(
    "/projects/{project_id}/modules",
    response_model=ProjectModuleListOut,
    response_model_exclude_unset=True,  # no ``config_withheld`` when nothing was
)
def get_project_modules(project_id: str, request: Request, actor: Actor) -> dict[str, Any]:
    """The project's modules, and whether this server has each one installed and enabled."""
    return {"modules": list_project_modules(request.app.state.store, actor, project_id)}


@router.post(
    "/projects/{project_id}/modules/{module_id}/activate",
    status_code=201,
    response_model=ProjectModuleOut,
    responses={
        200: {"model": ProjectModuleOut, "description": "Already active."},
        409: _CONFLICT,
    },
)
def activate_module(
    project_id: str,
    module_id: ModuleId,
    request: Request,
    actor: Actor,
    key: Key,
    body: ActivateProjectModule | None = None,
) -> JSONResponse:
    """Choose an installed module for the project. It need not be enabled on the server yet."""
    status, response = activate_project_module(
        request.app.state.store,
        actor,
        project_id,
        module_id,
        key,
        None if body is None else body.config,
    )
    return JSONResponse(status_code=status, content=response)


@router.delete(
    "/projects/{project_id}/modules/{module_id}",
    response_model=ProjectModuleRemovedOut,
    responses={
        409: {
            "model": RefusalOut,
            "description": "`module_in_use_by_active_campaigns`: unfinished campaigns of the "
            "project pin the module.",
        }
    },
)
def deactivate_module(
    project_id: str, module_id: ModuleId, request: Request, actor: Actor, key: Key
) -> JSONResponse:
    """Remove the module from the project. Its campaigns, studies and results are kept."""
    status, response = deactivate_project_module(
        request.app.state.store, actor, project_id, module_id, key
    )
    return JSONResponse(status_code=status, content=response)


declare_routes(
    router,
    {
        "GET /projects/{project_id}/modules": "read",
        "POST /projects/{project_id}/modules/{module_id}/activate": "owner",
        "DELETE /projects/{project_id}/modules/{module_id}": "owner",
    },
)
