"""MCP surface: two read-only tool descriptors and their dispatcher.

Plain data, with no MCP library. ``call_tool`` answers in the ``tools/call`` result shape. The
default gate reads this process's module registry, which is empty in a separate MCP server; such
a server must pass a gate.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from typing import Any

from ._errors import ViewRefused
from .gate import Gate, require_enabled
from .source import (
    REPORT_DIGEST_PATTERN,
    ROLLOUT_ID_MAX_LENGTH,
    ROLLOUT_ID_PATTERN,
    EvidenceSource,
    comparison_from,
    rollout_from,
)

COMPARE_TOOL = "tessera_worldsim_compare"
ROLLOUT_TOOL = "tessera_worldsim_rollout"


def _descriptor(name: str, title: str, description: str, argument: str, schema: dict) -> dict:
    return {
        "name": name,
        "title": title,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {argument: schema},
            "required": [argument],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    }


MCP_TOOLS: tuple[dict[str, Any], ...] = (
    _descriptor(
        COMPARE_TOOL,
        "Compare world simulation reports",
        "Compare evaluation reports side by side; the first is the baseline. Visual results, "
        "physical accuracy and downstream value stay separate. Visual quality is not physical "
        "truth.",
        "report_digests",
        {
            "type": "array",
            "items": {"type": "string", "pattern": REPORT_DIGEST_PATTERN},
            "minItems": 2,
            "uniqueItems": True,
        },
    ),
    _descriptor(
        ROLLOUT_TOOL,
        "Show world simulation rollout evidence",
        "Show one rollout's replay contract, scene validation, parameter provenance, source "
        "capture group and evaluation. A rejected scene is never a policy failure.",
        "rollout_id",
        {
            "type": "string",
            "minLength": 1,
            "maxLength": ROLLOUT_ID_MAX_LENGTH,
            "pattern": ROLLOUT_ID_PATTERN,
        },
    ),
)


def list_tools() -> list[dict[str, Any]]:
    """The descriptors, as copies."""
    return copy.deepcopy(list(MCP_TOOLS))


def _dispatch(name: str, arguments: Mapping[str, Any], source: EvidenceSource) -> dict[str, Any]:
    if name == COMPARE_TOOL and set(arguments) == {"report_digests"}:
        digests = arguments["report_digests"]
        if isinstance(digests, list) and all(isinstance(item, str) for item in digests):
            return comparison_from(source, digests)
    elif name == ROLLOUT_TOOL and set(arguments) == {"rollout_id"}:
        if isinstance(arguments["rollout_id"], str):
            return rollout_from(source, arguments["rollout_id"])
    elif name not in (COMPARE_TOOL, ROLLOUT_TOOL):
        raise ViewRefused("tool_unknown", "there is no such tool")
    raise ViewRefused("arguments_invalid", "the arguments do not fit the tool's input schema")


def call_tool(
    name: str,
    arguments: Mapping[str, Any] | None = None,
    *,
    source: EvidenceSource,
    gate: Gate | None = None,
) -> dict[str, Any]:
    """Run one tool. A refusal is a result with ``isError`` true and a ``code``."""
    try:
        require_enabled(gate)
        payload, failed = _dispatch(name, arguments or {}, source), False
    except ViewRefused as refused:
        payload, failed = refused.payload() | {"read_only": True}, True
    text = json.dumps(payload, sort_keys=True, allow_nan=False)
    return {
        "isError": failed,
        "structuredContent": payload,
        "content": [{"type": "text", "text": text}],
    }
