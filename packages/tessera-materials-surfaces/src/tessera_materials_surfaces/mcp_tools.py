"""One read-only MCP tool per surface.

``register`` is declared as the ``tessera.module.mcp_tools`` entry point. It puts the tools that
``build_tools`` describes on the MCP server. With ``client`` (the server's control client) a tool
calls its route, so authorization and the module gate are the control service's own. Without one, it
reads ``source`` in this process behind the ``enabled`` gate. A refusal is an answer of the form
``{"error": {"code", "detail"}}``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from tessera_materials import MaterialsRefused

from tessera_control.tool_registry_mcp_table import McpToolDecl

from . import READ_SCOPE, SURFACES, Surface, reads
from .evidence import EVIDENCE_UNREADABLE, EvidenceSource, MaterialsSurfaceRefused

CONTROL_REFUSED = "control_refused"
TOOL_GROUP = "materials_surfaces"


def _annotations() -> dict[str, bool]:
    return {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }


def _no_arguments() -> dict[str, Any]:
    return {"type": "object", "properties": {}, "additionalProperties": False}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    path: str
    handler: Callable[[], Awaitable[dict[str, Any]]]
    scope: str = READ_SCOPE
    method: str = "GET"
    annotations: dict[str, bool] = field(default_factory=_annotations)
    input_schema: dict[str, Any] = field(default_factory=_no_arguments)


def _error(code: str, detail: str) -> dict[str, Any]:
    return {"error": {"code": code, "detail": detail.removeprefix(f"{code}: ")}}


def build_tools(
    client: Any = None,
    actions: frozenset[str] | None = None,
    *,
    source: EvidenceSource | None = None,
    enabled: reads.Gate | None = None,
) -> list[ToolSpec]:
    """``actions`` are the credential's scopes: without ``data:read`` there are no tools.

    ``enabled`` defaults to this process's module registry. With ``client`` it defaults to
    leaving the check to the route, because a separate MCP process has an empty registry.
    """
    if client is not None and source is not None:
        raise ValueError("give a client or a source, not both")
    if actions is not None and READ_SCOPE not in actions:
        return []
    if enabled is None and client is None:
        enabled = reads.materials_enabled

    async def answer(surface: Surface) -> dict[str, Any]:
        try:
            if enabled is not None:
                reads.require_enabled(enabled)
            if client is not None:
                return await client.research_get(surface.path)
            if source is None:
                raise MaterialsSurfaceRefused(EVIDENCE_UNREADABLE, "no evidence source is given")
            return reads.read(surface.name, source, enabled=enabled)
        except MaterialsRefused as error:
            return _error(error.code, error.detail)
        except Exception as error:
            # The control client's refusal of a 409 has ``reason``, and any other denial has
            # ``denied_status``. Everything else is a failure for the host to report.
            reason, status = getattr(error, "reason", None), getattr(error, "denied_status", None)
            if isinstance(reason, str):
                return _error(reason, "the control service refused the read")
            if status is not None:
                return _error(CONTROL_REFUSED, f"the control service answered HTTP {status}")
            raise

    def tool(surface: Surface) -> ToolSpec:
        async def handler() -> dict[str, Any]:
            return await answer(surface)

        return ToolSpec(
            name=surface.tool,
            description=f"Read-only: {surface.help}.",
            path=surface.path,
            handler=handler,
        )

    return [tool(surface) for surface in SURFACES]


def register(server: Any, client: Any, actions: frozenset[str] | None = None) -> list[str]:
    """Register the tools on ``server`` and return their names.

    The host calls this only for an enabled module. The registry of a separate MCP process is
    always empty, so it is not asked here; each route still refuses while the module is off.
    """
    from mcp.types import ToolAnnotations

    names = []
    for spec in build_tools(client, actions):
        server.tool(
            name=spec.name,
            description=spec.description,
            annotations=ToolAnnotations(**spec.annotations),
        )(spec.handler)
        names.append(spec.name)
    return names


# The host skips a tool set that registers a tool it does not declare here.
register.mcp_tool_declarations = {  # type: ignore[attr-defined]
    surface.tool: McpToolDecl(TOOL_GROUP, READ_SCOPE, "GET", surface.path, "read")
    for surface in SURFACES
}
