"""Read-only MCP tools for gate state an agent cannot otherwise see (plan seals, split
locks and attempt split bindings) and for checking a plan before proposing it (dry-run
validation and the experiment schema).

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
    "tessera_split_lock": "experiments:read",
    "tessera_attempt_split_binding": "experiments:read",
    "tessera_experiment_validate": "experiments:read",
    "tessera_experiment_schema": "experiments:read",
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
            read, which is when submit, approval and input release refuse. A locked plan
            that pins no sealed snapshot (such as a waived holdout) seals nothing and is
            not listed. Changes nothing.
            """
            return await client.plan_seals()

    if GATE_READ_TOOL_SCOPES["tessera_split_lock"] in held:

        @server.tool(annotations=read)
        async def tessera_split_lock(lock_id: str) -> dict[str, Any]:
            """Read one split lock in this project: its partitions, membership digest,
            member count, dataset snapshot and every leakage audit naming it.

            ``scientific_validity`` is always ``not_assessed``. A lock in another project
            is ``not_found``. Only the instance owner gets ``created_by_principal_id`` and
            each audit's ``overlap_sample``; any other reader, including an enrolled agent,
            gets the lock without them. Changes nothing.
            """
            return await client.split_lock(lock_id)

    if GATE_READ_TOOL_SCOPES["tessera_attempt_split_binding"] in held:

        @server.tool(annotations=read)
        async def tessera_attempt_split_binding(attempt_id: str) -> dict[str, Any]:
            """Read the split lock (or lock set), seed and declared metrics an admitted
            attempt is bound to. ``not_found`` when the attempt has no binding or is not in
            this project. Changes nothing.
            """
            return await client.attempt_split_binding(attempt_id)

    if GATE_READ_TOOL_SCOPES["tessera_experiment_validate"] in held:

        @server.tool(annotations=read)
        async def tessera_experiment_validate(content: dict[str, Any]) -> dict[str, Any]:
            """Dry-run a plan or gate document (the experiment content with its module
            ``extensions``) against the experiment and module extension models.

            Returns ``valid``, ``errors`` (each with the dotted field ``path`` and a
            ``message``) and, only when valid, the content ``digest`` the plan would have.
            ``valid`` means the fields validate, not that the plan will lock or activate:
            locking and module activation run further checks this dry run does not. A
            module failure is an error entry, not a server error. Stores nothing: no
            experiment, version or event. Changes nothing.
            """
            return await client.validate_experiment_plan(content)

    if GATE_READ_TOOL_SCOPES["tessera_experiment_schema"] in held:

        @server.tool(annotations=read)
        async def tessera_experiment_schema(namespace: str | None = None) -> dict[str, Any]:
            """Read the experiment's JSON Schema and each module's extension schema (from a
            registered or installed module), optionally for one extension ``namespace``.
            An unknown namespace is ``not_found``. Changes nothing.
            """
            return await client.experiment_schema(namespace)
