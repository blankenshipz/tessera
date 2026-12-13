"""Read-only MCP tools for gate state an agent cannot otherwise see (plan seals).

Every tool here changes nothing. They reuse ``experiments:read`` (no new scope) and are
registered only when the credential's live scopes include it.
"""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from tessera_mcp.client import ControlClient

GATE_READ_TOOL_SCOPES = {
    "tessera_plan_seals": "experiments:read",
}


def register_gate_read_tools(
    server: FastMCP, client: ControlClient, actions: frozenset[str] | None = None
) -> None:
    """Register the gate read tools whose enrolled scope is present in ``actions``."""
    held = actions if actions is not None else frozenset(GATE_READ_TOOL_SCOPES.values())
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

    if GATE_READ_TOOL_SCOPES["tessera_plan_seals"] in held:

        @server.tool(annotations=read)
        async def tessera_plan_seals() -> dict[str, Any]:
            """List the snapshots locked plans pin as sealed inputs in this project.

            Each seal gives the sealed input's name, snapshot id, digest, the pinning
            experiment and locked version, and the module. Seals in other projects are only
            counted. ``state`` is ``unreadable`` (with the refusal) when the seals cannot be
            read, which is when submit, approval and input release refuse. Changes nothing.
            """
            return await client.plan_seals()
