"""Read-only REST, MCP and CLI views for the World Simulation module.

The view builders are pure functions of the evidence they are given. The surfaces add the
enablement gate: each refuses with ``worldsim_module_disabled`` unless ``tessera.worldsim`` is
enabled on the instance. Nothing here writes state, registers a module or starts a run.
"""

from __future__ import annotations

from ._errors import ViewRefused
from .comparison import COMPARISON_FORMAT, build_comparison_view
from .gate import (
    MODULE_DISABLED,
    Gate,
    WorldSimModuleDisabled,
    connection_gate,
    registry_gate,
    require_enabled,
    state_dir_gate,
)
from .mcp import MCP_TOOLS, call_tool
from .rest import RestResponse, build_fastapi_router, get_comparison, get_rollout
from .rollout import ROLLOUT_FORMAT, RolloutEvidence, build_rollout_evidence_view
from .source import EvidenceSource, MappingSource

__all__ = [
    "COMPARISON_FORMAT",
    "MCP_TOOLS",
    "MODULE_DISABLED",
    "ROLLOUT_FORMAT",
    "EvidenceSource",
    "Gate",
    "MappingSource",
    "RestResponse",
    "RolloutEvidence",
    "ViewRefused",
    "WorldSimModuleDisabled",
    "build_comparison_view",
    "build_fastapi_router",
    "build_rollout_evidence_view",
    "call_tool",
    "connection_gate",
    "get_comparison",
    "get_rollout",
    "registry_gate",
    "require_enabled",
    "state_dir_gate",
]
