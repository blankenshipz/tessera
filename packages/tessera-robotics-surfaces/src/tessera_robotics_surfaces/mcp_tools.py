"""One read-only MCP tool per surface, each calling its GET route through ``client``.

``register(server, client, actions)`` is the MCP entry point. It registers nothing while the
module is disabled, or for a credential without ``data:read``.
"""

from __future__ import annotations

from collections.abc import Set
from dataclasses import dataclass
from typing import Any

from tessera_robotics_surfaces import READ_SCOPE, SURFACES, EnabledFn, robotics_enabled


@dataclass(frozen=True)
class McpToolAnnotations:
    """The MCP behaviour hints every tool here carries."""

    readOnlyHint: bool = True  # noqa: N815 - MCP field names
    destructiveHint: bool = False  # noqa: N815
    openWorldHint: bool = False  # noqa: N815


@dataclass(frozen=True)
class McpToolSpec:
    name: str
    description: str
    path: str
    query: tuple[str, ...]
    method: str = "GET"
    scope: str = READ_SCOPE
    permission: str = "read"
    annotations: McpToolAnnotations = McpToolAnnotations()


def tool_declarations() -> tuple[McpToolSpec, ...]:
    return tuple(
        McpToolSpec(
            name=surface.tool,
            description=surface.help,
            path=surface.path,
            query=tuple(name for name, _required in surface.query),
        )
        for surface in SURFACES
    )


_PATHS = {spec.name: spec.path for spec in tool_declarations()}


def _annotations() -> Any:
    hints = McpToolAnnotations()
    try:
        from mcp.types import ToolAnnotations
    except ModuleNotFoundError:  # a host with its own server type and no MCP SDK
        return hints
    return ToolAnnotations(**vars(hints))


def register(
    server: Any,
    client: Any,
    actions: Set[str] | None = None,
    *,
    enabled_fn: EnabledFn | None = None,
) -> list[str]:
    """Register the tools and return their names. ``actions`` None means an unscoped host."""
    if not robotics_enabled(enabled_fn) or (actions is not None and READ_SCOPE not in actions):
        return []
    tool = server.tool(annotations=_annotations())

    async def get(name: str, **query: Any) -> dict[str, Any]:
        given = {key: value for key, value in query.items() if value is not None}
        return await client.research_get(_PATHS[name], None, given)

    @tool
    async def tessera_robotics_module_status() -> dict[str, Any]:
        """The robotics module's manifest, metric vocabulary and ``package_checks``. The
        packages define those checks and core verifies none of them (``verified_by_core`` is
        false). A listed check is not proof that it ran."""
        return await get("tessera_robotics_module_status")

    @tool
    async def tessera_robotics_episode_review(
        episode_id: str | None = None, task_id: str | None = None
    ) -> dict[str, Any]:
        """Episode manifests with their timestamp ``sync_report`` and split ``group_keys``.
        ``timestamps_checked`` false means order and jitter were not checked for some stream.
        ``timestamps_complete`` false means some stream lists only a sample of its timestamps, or
        none, so unlisted frames were not checked. Checks read the manifest, not the recording.
        Human videos are listed apart."""
        return await get("tessera_robotics_episode_review", episode_id=episode_id, task_id=task_id)

    @tool
    async def tessera_robotics_eval_summary(
        policy_digest: str | None = None, level: int | None = None
    ) -> dict[str, Any]:
        """Separate outcome, latency and recovery metrics per policy and evaluation level (0 to
        4). Autonomous and assisted completions are counted apart. ``claim_scope`` says what
        each level can support; level 0 has no outcome and no recovery."""
        return await get("tessera_robotics_eval_summary", policy_digest=policy_digest, level=level)

    @tool
    async def tessera_robotics_paired_comparisons(
        protocol_id: str | None = None,
    ) -> dict[str, Any]:
        """Paired interleaved A/B comparisons, policy B minus policy A, with clustered
        intervals. The interval ignores variation along ``single_cluster_axes``. Read
        ``schedule_complete`` and ``issues`` before using ``report``."""
        return await get("tessera_robotics_paired_comparisons", protocol_id=protocol_id)

    @tool
    async def tessera_robotics_rl_campaigns(campaign_id: str | None = None) -> dict[str, Any]:
        """Batch experience campaigns, value and advantage artifact lineage, and practice-session
        import audits. ``campaign_id`` filters campaigns only. The ``*_checked`` fields say
        which checks were made."""
        return await get("tessera_robotics_rl_campaigns", campaign_id=campaign_id)

    @tool
    async def tessera_robotics_safety_incidents(
        site_id: str | None = None, cell_id: str | None = None
    ) -> dict[str, Any]:
        """Human interventions and safety stops by declared timestamp. One event may appear once
        per source, so do not add ``counts_by_source``. An empty log means none only if
        ``evidence_supplied`` is true."""
        return await get("tessera_robotics_safety_incidents", site_id=site_id, cell_id=cell_id)

    return list(_PATHS)


def _core_declarations() -> dict[str, Any]:
    """Core's own declaration type, which its MCP registry check requires where it exists."""
    try:
        from tessera_control.tool_registry_mcp_table import McpToolDecl
    except ModuleNotFoundError as error:
        if (error.name or "").split(".")[0] != "tessera_control":
            raise
        return {}
    return {
        spec.name: McpToolDecl(
            "robotics_surfaces", spec.scope, spec.method, spec.path, spec.permission
        )
        for spec in tool_declarations()
    }


register.mcp_tool_declarations = _core_declarations()  # type: ignore[attr-defined]
