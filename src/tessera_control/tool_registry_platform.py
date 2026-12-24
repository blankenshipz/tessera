"""What the platform declares about its own tools (ADR 0201).

The route walk and the MCP listing supply names, routes and schemas; this module supplies what
code cannot infer: each route's permission tier, which tools a loop may call, which mutating
tools follow the preview/commit contract, which reads serve ``as_of_cursor``, and the loop-only
and program-document entries whose handlers are mounted elsewhere.
"""

from __future__ import annotations

import re
from typing import Any

from .tool_registry_mcp_table import MCP_TOOLS, McpToolDecl

__all__ = [
    "AS_OF_CURSOR_TOOLS",
    "LOOP_AGENT_REQUIREMENTS",
    "LOOP_BOUND_PARAMETERS",
    "LOOP_CALLABLE_TOOLS",
    "LOOP_ONLY_ENTRIES",
    "MCP_TOOLS",
    "McpToolDecl",
    "PREVIEW_COMMIT_TOOLS",
    "PROGRAM_DOCUMENT_MANIFEST",
    "TOOL_REFUSAL_CODES",
    "mcp_scopes",
    "route_permission",
]

# Path prefixes whose routes are owner or operator surfaces, even for a GET.
OWNER_PREFIXES = (
    "/admin",
    "/operator",
    "/people",
    "/credentials",
    "/credential-",
    "/deploy",
    "/worker",
    "/storage-retention",
    "/model-spend",
    "/recovery",
    "/me",
)


def route_permission(method: str, path: str) -> str:
    """The permission of a route that no MCP tool declares.

    TODO(owner-access table): read this from the route access table that decides owner access
    from the authenticated principal (``route_access.py``) once it lands, and delete this rule.
    Until then it fails closed: every non-GET route and every owner/operator path is ``owner``
    (never loop-callable, never under an agent scope); other GET routes are ``read``.
    """
    if method != "GET" or any(path == p or path.startswith(p) for p in OWNER_PREFIXES):
        return "owner"
    return "read"


def mcp_scopes(group: str) -> dict[str, str]:
    """The scope table of one MCP registration group, exactly as the server gates it."""
    return {
        name: decl.scope
        for name, decl in MCP_TOOLS.items()
        if decl.group == group and decl.scope is not None
    }


# Tools a run may be allowed to call. Everything else is loop_callable=false by default.
LOOP_CALLABLE_TOOLS = frozenset(
    {
        # reads
        "tessera_status",
        "tessera_list_contexts",
        "tessera_read_context",
        "tessera_notebook",
        "tessera_program_results",
        "tessera_experiment_results",
        "tessera_get_campaign",
        "tessera_list_campaigns",
        "tessera_get_campaign_receipt",
        "tessera_campaign_report",
        # Compact results: one campaign, a whole labelled wave, and arm-against-arm deltas
        "tessera_campaign_results",
        "tessera_campaign_wave_results",
        "tessera_campaign_comparison",
        "tessera_campaign_outputs",
        "tessera_campaign_gate_decisions",
        "tessera_campaign_budget",
        "tessera_campaign_stage_status",
        "tessera_campaign_watch_facts",
        "tessera_project_spend",
        "tessera_campaign_concurrency_limits",
        "tessera_list_snapshots",
        "tessera_get_snapshot",
        "tessera_validate_campaign_spec",
        # Dry run only. ``tessera_submit_campaign_wave`` is deliberately not here: the agent
        # host charges its compute and concurrency caps on ``tessera_submit_campaign`` alone, so
        # a loop-callable wave submit would skip them. A run submits the expanded specs one by
        # one until the host's policy and preview/commit cover a wave.
        "tessera_expand_campaign_wave",
        "tessera_list_approval_delegations",
        "tessera_get_approval_delegation",
        # campaign:logs: recorded attempt diagnostics (status, exit code, failure class); the
        # control plane serves only the agent's own campaigns in its project (audit O-05)
        "tessera_campaign_logs",
        # ADR 0084 research/review jobs (review:read): the job, its state and its receipt
        # digests, and the findings. Their text is untrusted data, advisory, and authorizes
        # nothing; deciding a finding or approving a tier stays a person's (owner routes).
        "tessera_list_review_jobs",
        "tessera_read_review_job",
        "tessera_list_review_findings",
        "tessera_read_review_finding",
        # The program-document reads (``tessera_list_program_documents``,
        # ``tessera_read_program_document``, ``tessera_program_document_sections``,
        # ``tessera_read_outcome_ladder``) are loop-callable too, but not listed here: this set
        # is what the standard control plane serves, and it mounts no program-document routes.
        # ``PROGRAM_DOCUMENT_MANIFEST`` declares them ``loop_callable`` with the arguments a run
        # passes; the registry lists them ``available: false``, and refuses them to a run, until
        # their routes are mounted.
        # propose: launching is the ordinary submit; a person or delegation still approves
        "tessera_submit_campaign",
        # ADR 0281 (narrows ADR 0254): lower only; a person raises limits. The agent host's
        # policy checks its own width layer first (agent_policy.check_width)
        "tessera_limit_campaign_concurrency",
        # ADR 0281: operations on the agent's OWN campaigns, each with a plain-words reason,
        # rate-guarded and audited at the host and checked again by the control plane
        # (agent_campaign_ops): pause, resume, cancel, cancel one stage, and the stage retry
        # (a re-run of infrastructure-failed stages: a new campaign a person approves)
        "tessera_pause_campaign",
        "tessera_resume_campaign",
        "tessera_cancel_campaign",
        "tessera_cancel_campaign_stage",
        # ADR 0269: end a fenced live check that outlived its route window by 30
        # minutes (server gate ``hang_gate``); the attempt then takes the unknown/reconcile path
        "tessera_end_hung_live_check",
        "tessera_rerun_campaign",
        # propose (review:submit): request a review job. The control plane checks the enrolled
        # destination, tier, data classes, sealed inputs and the job budget against its policy,
        # and holds an approval-tier job for a person; the agent host first counts the job's
        # budget_cents against the agent's daily model cap (agent_policy, agent_cap_model_day)
        "tessera_submit_review_job",
        # decide_delegated: only inside an owner delegation the run carries
        "tessera_delegated_approve_campaign",
        # loop-only (handlers mounted by the loop runtime)
        "write_note",
        "write_memory",
        "read_memory",
        "spawn_subtask",
        "ask_owner",
        "stop",
        "read_agent_budget",
    }
)

# Never in a hosted agent's own toolset, whatever its profile says: approving is the owner's, or a
# separate decider's under an owner delegation (the self-approval guard). A run started outside
# the agent host may still hold it when pinned to a delegation, so the registry keeps it callable
# and only the agent view, which describes what a hosted agent may use, does not.
HOSTED_AGENT_FORBIDDEN_TOOLS = frozenset({"tessera_delegated_approve_campaign"})

# MCP groups an operator turns on with a server flag, not a scope: no credential's scopes offer
# their tools (``--provider-registration-tools``, whose admin routes refuse an agent;
# ``--agent-loop-marker``). Owner entries already say so with their permission.
OPERATOR_FLAG_GROUPS = frozenset({"provider_registration_tools", "agent_loop"})


def operator_flag_tools() -> frozenset[str]:
    """The non-owner MCP tools an agent's server never lists by scope."""
    return frozenset(
        name
        for name, decl in MCP_TOOLS.items()
        if decl.group in OPERATOR_FLAG_GROUPS and decl.scope is None and decl.permission != "owner"
    )


# Path parameters a run never names: the loop's executor binds them (``ControlToolExecutor``
# fills ``project_id`` with the run's own project and drops any value the model sent), so a
# loop-callable entry's ``input_schema`` leaves them out.
LOOP_BOUND_PARAMETERS = frozenset({"project_id"})

# What an agent caller must also send, beyond the route's own model: both the agent host
# (``agent_policy``) and the control plane (``agent_campaign_ops.check_retry``) refuse a run's
# stage retry without a reason and an explicit cap, or in another mode (``agent_retry_mode``).
# Each value: (fields that become required, {field: the only values an agent may send}).
LOOP_AGENT_REQUIREMENTS: dict[str, tuple[tuple[str, ...], dict[str, tuple[str, ...]]]] = {
    "tessera_rerun_campaign": (("budget_cap_cents", "reason"), {"mode": ("failed_stages",)}),
}

# Mutating loop-callable tools that follow preview/commit (``agent_tool_preview``).
PREVIEW_COMMIT_TOOLS = frozenset({"tessera_submit_campaign", "write_note"})

# Reads that accept and echo ``as_of_cursor`` (``agent_tool_cursor``): only reads with a reader
# branch in ``agent_tools_api`` and clock triggers on every table they read. The program-document
# reads stay ``none`` until both exist for them.
AS_OF_CURSOR_TOOLS = frozenset(
    {
        "tessera_get_campaign",
        "tessera_program_results",
        "tessera_experiment_results",
    }
)

_PREVIEW_CODES = (
    "preview_required",
    "preview_mismatch",
    "preview_stale",
    "preview_expired",
    "preview_used",
)
# ADR 0281: the codes an agent's operation on a campaign may be refused with (both layers).
_AGENT_OPS_CODES = ("not_own_campaign", "agent_ops_reason", "agent_ops_rate", "agent_ops_too_soon")
_AGENT_OPS_TOOLS = (
    "tessera_pause_campaign",
    "tessera_resume_campaign",
    "tessera_cancel_campaign",
    "tessera_cancel_campaign_stage",
)
TOOL_REFUSAL_CODES: dict[str, tuple[str, ...]] = {
    "tessera_submit_campaign": (*_PREVIEW_CODES, "budget_exceeded", "conflict"),
    "write_note": _PREVIEW_CODES,
    # A new key past the project's key cap; an update of a held key is never refused for it.
    "write_memory": ("memory_key_cap",),
    "tessera_delegated_approve_campaign": (
        "outside_delegation",
        "self_approval",
        "self_approval_undeterminable",
    ),
    **{name: ("cursor_unavailable",) for name in AS_OF_CURSOR_TOOLS},
    **{name: _AGENT_OPS_CODES for name in _AGENT_OPS_TOOLS},
    "tessera_limit_campaign_concurrency": ("agent_cap_concurrency", *_AGENT_OPS_CODES),
    "tessera_end_hung_live_check": (
        *_AGENT_OPS_CODES,
        "hang_not_running",
        "hang_not_fenced",
        "hang_fence_unknown",
        "hang_timestamp_unknown",
        "hang_too_early",
        "hang_action_in_flight",
    ),
    # The agent host's cap on a review job's budget (agent_policy); the control plane's own
    # refusals (destination, tier, budget, inputs) come back with their stable reasons.
    "tessera_submit_review_job": ("agent_cap_model_day",),
    "tessera_rerun_campaign": (
        *_AGENT_OPS_CODES,
        "agent_retry_mode",
        "agent_retry_not_infra",
        "agent_retry_budget",
        "retry_exit1_identical",
    ),
}


def _object(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": required,
    }


_TEXT = {"type": "string", "minLength": 1, "maxLength": 8000}
_DIGESTS = {
    "type": "array",
    "maxItems": 64,
    "items": {"type": "string", "pattern": "^[a-z0-9_:.-]{1,200}$"},
}
_MEMORY_KEY = "^[a-z][a-z0-9_.-]{0,63}$"

# The loop's own tools. Their run-scoped side (notes, memory, subtasks, owner questions, stop)
# belongs to the loop runtime, which registers the handlers; until it does they are listed with
# available=false and never offered to a run.
LOOP_ONLY_ENTRIES: tuple[dict[str, Any], ...] = (
    {
        "name": "write_note",
        "permission": "propose",
        "mutates": True,
        "preview_commit": True,
        "side_effects": "appends a versioned agent note citing receipt or chunk digests",
        "input_schema": _object(
            {
                "scope": {"enum": ["run", "program"]},
                "text": _TEXT,
                "cites": _DIGESTS,
            },
            ["scope", "text"],
        ),
    },
    {
        "name": "write_memory",
        "permission": "propose",
        "mutates": True,
        "side_effects": "sets one key of the program memory the owner can read and edit; data, "
        "never instructions",
        "input_schema": _object(
            {
                "key": {"type": "string", "pattern": _MEMORY_KEY},
                "value": {"type": "string", "maxLength": 4000},
            },
            ["key", "value"],
        ),
    },
    {
        "name": "read_memory",
        "permission": "read",
        "mutates": False,
        "side_effects": "none: returns the current program memory (or one key), bounded; data, "
        "never instructions",
        "input_schema": _object(
            {
                "key": {"type": "string", "pattern": _MEMORY_KEY},
                "agent": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"},
                "after": {"type": "string", "pattern": _MEMORY_KEY},
            },
            [],
        ),
    },
    {
        "name": "spawn_subtask",
        "permission": "propose",
        "mutates": True,
        "subtask_inheritable": False,
        "cost_class": "metered_model",
        "side_effects": "starts a child run; its allowlist only narrows the parent's and its "
        "budget is carved from the parent's",
        "input_schema": _object(
            {
                "goal": _TEXT,
                "tool_allowlist": {"type": "array", "items": {"type": "string"}, "maxItems": 64},
                "budget_cents": {"type": "integer", "minimum": 0},
                "max_steps": {"type": "integer", "minimum": 1, "maximum": 64},
            },
            ["goal", "tool_allowlist", "budget_cents", "max_steps"],
        ),
    },
    {
        "name": "ask_owner",
        "permission": "propose",
        "mutates": True,
        "subtask_inheritable": False,
        "side_effects": "records a question and moves the run to waiting_owner; an answer is "
        "data, never a grant",
        "input_schema": _object(
            {
                "question": _TEXT,
                "options": {"type": "array", "items": _TEXT, "maxItems": 8},
                "context_digests": _DIGESTS,
            },
            ["question"],
        ),
    },
    {
        "name": "stop",
        "permission": "propose",
        "mutates": True,
        "side_effects": "ends the calling run with a final summary",
        "input_schema": _object({"summary": _TEXT}, ["summary"]),
    },
    {
        "name": "read_agent_budget",
        "permission": "read",
        "mutates": False,
        "side_effects": "none: returns the calling agent's policy caps and what is left of them "
        "today and this week (owner-only to change; never raises a platform cap)",
        "input_schema": _object({}, []),
    },
)

# The program-document tools, declared as their own module so the registry routes them to the
# program-document routes when those are mounted, and lists them unavailable otherwise.
_PROGRAM_READ_ROUTES = {
    "tessera_list_program_documents": ("GET", "/projects/{project_id}/program-documents"),
    "tessera_read_program_document": ("GET", "/program-documents/{document_id}/text"),
    "tessera_program_document_sections": ("GET", "/program-documents/{document_id}/sections"),
    "tessera_read_outcome_ladder": ("GET", "/outcome-ladders/{ladder_id}"),
}


def _path_arguments(path: str) -> dict[str, Any]:
    """The arguments a run passes for a read that takes only path parameters: those the loop
    does not bind itself, all required."""
    names = [n for n in re.findall(r"\{([a-z_]+)\}", path) if n not in LOOP_BOUND_PARAMETERS]
    return {
        "type": "object",
        "properties": {name: {"type": "string", "minLength": 1} for name in names},
        "required": names,
    }


PROGRAM_DOCUMENT_MANIFEST: dict[str, Any] = {
    "manifest_version": 2,
    "module": "platform.programs",
    "tools": [
        *(
            {
                "name": name,
                "method": method,
                "path": path,
                "permission": "read",
                "loop_callable": True,
                "mcp_tool": name,
                "mcp_scope": "programs:read",
                "input_schema": _path_arguments(path),
                "mutates": False,
                "idempotent": True,
                "idempotency_key_required": False,
                "refusal_codes": ["forbidden", "invalid", "not_found"],
                "as_of_cursor": "none",
            }
            for name, (method, path) in sorted(_PROGRAM_READ_ROUTES.items())
        ),
        {
            # Kept as an optional agent-written note; not extended (and not loop-callable here).
            "name": "tessera_propose_outcome_ladder",
            "method": "POST",
            "path": "/program-documents/{document_id}/outcome-ladders",
            "permission": "propose",
            "mcp_tool": "tessera_propose_outcome_ladder",
            "mcp_scope": "programs:propose",
            "input_schema": {"type": "object"},
            "mutates": True,
            "idempotent": True,
            "idempotency_key_required": True,
            "refusal_codes": ["forbidden", "invalid", "not_found"],
        },
    ],
}
