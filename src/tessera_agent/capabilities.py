"""What ``describe_capabilities`` tells a run about itself.

The answer is built from what this process already holds: the run's pinned toolset, the registry,
the run's limits and the agent's policy. It asks nobody, changes nothing and grants nothing; the
control plane still checks every call. A tool the run cannot use is listed with the code a call to
it would be refused with and the fixed advice for that code (``tool_refusals``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from tessera_control.involvement import HANDS_ON, LEVELS
from tessera_control.tool_refusals import refusal_payload
from tessera_control.tool_registry import RunToolset, ToolRegistry

from .agent_policy import (
    AGENT_CAP_COMPUTE_DAY,
    AGENT_CAP_COMPUTE_WEEK,
    AGENT_CAP_CONCURRENCY,
    AGENT_POLICY_UNAVAILABLE,
)

BOUNDARY = (
    "A description of this run. It grants nothing: the control plane checks every call again, and "
    "your credential also needs the tool's required_scope."
)
REPORTED = "The level that applies to this run, as the control plane last reported it."
NOT_REPORTED = (
    "The control plane has not reported a level to this run, so the strictest one is shown: the "
    "owner decides everything that needs a decision."
)
_REASONS = {
    "owner_only": "Only the owner may use these.",
    "tool_not_allowed": "These exist, but this run was not given them.",
    "not_for_agents": "No hosted agent is given these.",
    "tool_unavailable": "This host has no route or handler for these.",
    "tool_unknown": "No tool has this name.",
    "subtask": "A subtask cannot start subtasks.",
    AGENT_CAP_COMPUTE_DAY: "Your compute cap for today is used up.",
    AGENT_CAP_COMPUTE_WEEK: "Your compute cap for this week is used up.",
    AGENT_CAP_CONCURRENCY: "You already have as many live campaigns as you may.",
}
# Submitting work is the one action the agent's own caps can close for a while.
_CAPPED_TOOL = "tessera_submit_campaign"


def _group(names: Iterable[str], code: str, reason: str | None = None) -> dict[str, Any]:
    return {
        "tools": sorted(names),
        "reason": _REASONS[reason or code],
        **refusal_payload(code),
    }


def _why_not(name: str, registry: ToolRegistry, toolset: RunToolset) -> tuple[str, str] | None:
    """The refusal code of a call to ``name`` and which reason explains it; None if it is held."""
    if name in toolset.names:
        return None
    if name not in registry.names():
        return "tool_unknown", "tool_unknown"
    entry = registry.spec(name).entry
    if entry.permission == "owner":
        return "owner_only", "owner_only"
    if not entry.loop_callable:
        return "tool_not_allowed", "not_for_agents"
    if not entry.available:
        return "tool_unavailable", "tool_unavailable"
    return "tool_not_allowed", "tool_not_allowed"


def _spent_cap(caps: Mapping[str, Any]) -> str | None:
    if caps["compute_cents_remaining_today"] <= 0:
        return AGENT_CAP_COMPUTE_DAY
    if caps["compute_cents_remaining_this_week"] <= 0:
        return AGENT_CAP_COMPUTE_WEEK
    if caps["live_campaigns"] >= caps["effective_max_live_campaigns"]:
        return AGENT_CAP_CONCURRENCY
    return None


def describe_capabilities(
    *,
    registry: ToolRegistry,
    toolset: RunToolset,
    run_id: str,
    project_id: str,
    agent: str,
    limits: Mapping[str, Any],
    budget: Any,
    involvement_level: str | None,
    tool: str | None = None,
) -> dict[str, Any]:
    """The run's tools, limits, caps and involvement level, and why other tools are unavailable.
    With ``tool``, the two tool lists speak of that one alone."""
    caps, caps_error = None, None
    if budget is not None:
        try:
            caps = budget.view()
        except Exception:  # noqa: BLE001 - the rest of the answer still holds
            caps_error = refusal_payload(AGENT_POLICY_UNAVAILABLE)

    held = [
        {
            "name": name,
            "permission": spec.entry.permission,
            "mutates": spec.entry.mutates,
            "required_scope": spec.entry.mcp_scope,
        }
        for name, spec in sorted(toolset.specs.items())
        if tool in (None, name)
    ]
    # The routes that are no tool of anyone (``api.*``) are asked about by name only.
    asked = [tool] if tool else [n for n in registry.names() if not n.startswith("api.")]
    groups: dict[tuple[str, str], list[str]] = {}
    for name in asked:
        found = _why_not(name, registry, toolset)
        if found is not None:
            groups.setdefault(found, []).append(name)
    unavailable = [_group(names, *why) for why, names in sorted(groups.items())]
    if not limits["subtasks_allowed"] and any(t["name"] == "spawn_subtask" for t in held):
        unavailable.append(_group(["spawn_subtask"], "tool_not_allowed", "subtask"))
    spent = _spent_cap(caps) if caps is not None else None
    if spent is not None and any(t["name"] == _CAPPED_TOOL for t in held):
        unavailable.append(_group([_CAPPED_TOOL], spent))

    known = involvement_level in LEVELS
    return {
        "agent": agent or None,
        "project_id": project_id,
        "run_id": run_id,
        "tools": held,
        "limits": dict(limits),
        "caps": caps,
        **({"caps_unavailable": caps_error} if caps_error else {}),
        "involvement": {
            "effective_level": involvement_level if known else HANDS_ON,
            "reported": known,
            "note": REPORTED if known else NOT_REPORTED,
        },
        "unavailable": unavailable,
        "boundary": BOUNDARY,
    }


__all__ = ["describe_capabilities"]
