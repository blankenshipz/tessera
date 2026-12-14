"""v2 agent-tool manifest entries for licence policies (platform storage).

The manifest generator is not part of this change; until it lands, these entries are static,
in the v2 shape, and checked by ``tests/test_licensed_admission.py`` against the routes, the
MCP tools and their scopes. ``docs/licence-policy-tools.manifest-v2.json`` is this list
rendered; the test refuses a stale file. Approve, reject and revoke are ``owner`` entries with
``loop_callable: false`` and no agent MCP tool: an agent cannot reach them. (Revoke also has
an owner-only MCP tool on a separate operator server, ``--licence-policy-revoke-tool``,
which is not part of the agent surface this manifest describes.)
"""

from __future__ import annotations

import json
from typing import Any

from .licensed_admission import POLICY_CONFLICT_CODES

_POLICY_ID = {"type": "string", "pattern": "^lpol_[0-9a-f]{32}$", "title": "Policy Id"}
_GENERIC = ["forbidden", "invalid", "invalid_request", "not_found"]
_DECIDE = sorted(["licence_policy_digest_stale", "licence_policy_not_pending", *_GENERIC])
_REVOKE = sorted(["licence_policy_digest_stale", "licence_policy_not_active", *_GENERIC])


def _entry(name: str, method: str, path: str, permission: str, **fields: Any) -> dict[str, Any]:
    mutates = method == "POST"
    base = {
        "name": name,
        "method": method,
        "path": path,
        "aliases": [],
        "permission": permission,
        "loop_callable": permission in {"read", "propose"},
        "mcp_tool": None,
        "mcp_scope": None,
        "mcp_input_schema": None,
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "output_schema": {"$ref": "#/$defs/LicencePolicyOut"},
        "mutates": mutates,
        "idempotent": True,
        "idempotency_key_required": mutates,
        "refusal_codes": sorted(_GENERIC),
        "side_effects": None,
        "preview_commit": False,
        "as_of_cursor": "none",
        "cost_class": "free",
        "data_class_out": "private_derived",
        "subtask_inheritable": permission in {"read", "propose"},
    }
    base.update(fields)
    return base


def _with_id(body: str | None = None) -> dict[str, Any]:
    properties: dict[str, Any] = {"policy_id": _POLICY_ID}
    required = ["policy_id"]
    if body:
        properties["body"] = {"$ref": f"#/$defs/{body}"}
        required.append("body")
    return {"type": "object", "properties": properties, "required": required}


def manifest_entries() -> list[dict[str, Any]]:
    label = {"type": "string", "maxLength": 32, "title": "Licence Label"}
    return [
        _entry(
            "tessera_data_licence_policies",
            "GET",
            "/data/licence-policies",
            "read",
            mcp_tool="tessera_data_licence_policies",
            mcp_scope="data:read",
            input_schema={"type": "object", "properties": {"licence_label": label}},
            output_schema={"$ref": "#/$defs/LicencePolicyListOut"},
        ),
        _entry(
            "tessera_data_licence_policy",
            "GET",
            "/data/licence-policies/{policy_id}",
            "read",
            mcp_tool="tessera_data_licence_policy",
            mcp_scope="data:read",
            input_schema=_with_id(),
        ),
        _entry(
            "tessera_data_propose_licence_policy",
            "POST",
            "/data/licence-policies",
            "propose",
            mcp_tool="tessera_data_propose_licence_policy",
            mcp_scope="data:propose",
            input_schema={
                "type": "object",
                "properties": {"body": {"$ref": "#/$defs/LicencePolicy"}},
                "required": ["body"],
            },
            refusal_codes=sorted(["licence_policy_label_reserved", *_GENERIC]),
        ),
        _entry(
            "tessera_data_withdraw_licence_policy",
            "POST",
            "/data/licence-policies/{policy_id}/withdraw",
            "propose",
            mcp_tool="tessera_data_withdraw_licence_policy",
            mcp_scope="data:propose",
            input_schema=_with_id("DecideLicencePolicy"),
            refusal_codes=_DECIDE,
        ),
        _entry(
            "api_approve_licence_policy",
            "POST",
            "/data/licence-policies/{policy_id}/approve",
            "owner",
            input_schema=_with_id("DecideLicencePolicy"),
            refusal_codes=_DECIDE,
            side_effects="admits dated_licensed placements under this policy",
        ),
        _entry(
            "api_reject_licence_policy",
            "POST",
            "/data/licence-policies/{policy_id}/reject",
            "owner",
            input_schema=_with_id("DecideLicencePolicy"),
            refusal_codes=_DECIDE,
        ),
        _entry(
            "api_revoke_licence_policy",
            "POST",
            "/data/licence-policies/{policy_id}/revoke",
            "owner",
            input_schema=_with_id("DecideLicencePolicy"),
            refusal_codes=_REVOKE,
            side_effects="refuses every licensed placement under the label; on_cancel binds "
            "the reconcile job",
        ),
    ]


def known_refusal_codes() -> set[str]:
    return set(POLICY_CONFLICT_CODES) | set(_GENERIC)


def render() -> str:
    return json.dumps({"manifest_version": 2, "tools": manifest_entries()}, indent=2) + "\n"
