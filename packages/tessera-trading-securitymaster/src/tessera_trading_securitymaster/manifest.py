"""Agent tool manifest entries (v2 style) for the security master routes.

The platform's generator (``tessera_mcp.tool_manifest``) is not a dependency of this package, so the
package ships a static ``manifest.json`` built by :func:`build_manifest`; a test keeps the
two identical and checks every route and MCP tool is listed with its permission.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .api import CONFLICT_CODES, build_router
from .mcp_tools import SECMASTER_TOOL_SCOPES

MANIFEST_PATH = Path(__file__).with_name("manifest.json")
PERMISSIONS = {
    "status": "read",
    "universe": "read",
    "resolve": "read",
    "security": "read",
    "final_return": "read",
    "audit": "read",
    "review": "read",
    "policies": "read",
    "proposals": "read",
    "proposal": "read",
    "propose_build": "propose",
    "propose_resolution": "propose",
    "propose_policy": "propose",
    "withdraw": "propose",
    "delegated_decision": "decide_delegated",
    "reconcile_delegated": "owner",
    "run_build": "owner",
    "approve_policy": "owner",
    "resolve_item": "owner",
    "approve_resolution": "owner",
    "reject": "owner",
}
MCP_TOOLS = {
    "status": "tessera_trading_secmaster_status",
    "universe": "tessera_trading_secmaster_universe",
    "resolve": "tessera_trading_secmaster_resolve",
    "security": "tessera_trading_secmaster_security",
    "final_return": "tessera_trading_secmaster_final_return",
    "audit": "tessera_trading_secmaster_audit",
    "review": "tessera_trading_secmaster_review",
    "policies": "tessera_trading_secmaster_policies",
    "proposals": "tessera_trading_secmaster_proposals",
    "propose_build": "tessera_trading_secmaster_propose_build",
    "propose_resolution": "tessera_trading_secmaster_propose_resolution",
    "propose_policy": "tessera_trading_secmaster_propose_policy",
    "withdraw": "tessera_trading_secmaster_withdraw",
}


SIDE_EFFECTS = {
    "propose": "records a proposal",
    "decide_delegated": "runs a build the signed rule covers: appends dated rows; else none",
    "owner": "owner decision: appends dated rows (review/master logs)",
}
RUNS_BUILDS = ("run_build", "delegated_decision", "reconcile_delegated")


def _openapi() -> dict[str, Any]:
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(build_router())
    return app.openapi()


NOT_FOUND_CODES = {
    "{security_id}": "security_unknown",
    "{proposal_id}": "proposal_unknown",
    "{item_id}": "review_item_unknown",
}


def _codes(path: str, operation: dict[str, Any]) -> list[str]:
    text = operation.get("responses", {}).get("409", {}).get("description", "")
    found = {code for code in CONFLICT_CODES if f"`{code}`" in text}
    found |= {code for part, code in NOT_FOUND_CODES.items() if part in path}
    return sorted(found | {"forbidden", "invalid", "invalid_request", "not_found"})


def _input_schema(operation: dict[str, Any], components: dict[str, Any]) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    required: list[str] = []
    for parameter in operation.get("parameters", []):
        if parameter["in"] == "header":
            continue
        properties[parameter["name"]] = parameter["schema"]
        if parameter.get("required"):
            required.append(parameter["name"])
    body = operation.get("requestBody", {}).get("content", {}).get("application/json", {})
    ref = body.get("schema", {}).get("$ref")
    if ref:
        properties["body"] = {"$ref": "#/$defs/" + ref.rsplit("/", 1)[-1]}
        required.append("body")
    return {"type": "object", "properties": properties, "required": sorted(required)}


def build_manifest() -> dict[str, Any]:
    spec = _openapi()
    components = spec.get("components", {}).get("schemas", {})
    tools = []
    for path, methods in sorted(spec["paths"].items()):
        for method, operation in sorted(methods.items()):
            route = max(
                (r for r in PERMISSIONS if operation["operationId"].startswith(r + "_")), key=len
            )
            permission = PERMISSIONS[route]
            mutates = method != "get"
            mcp = MCP_TOOLS.get(route)
            tools.append(
                {
                    "name": f"tessera_trading_secmaster_{route}",
                    "method": method.upper(),
                    "path": path,
                    "aliases": [],
                    "permission": permission,
                    "loop_callable": permission != "owner",
                    "mcp_tool": mcp,
                    "mcp_scope": SECMASTER_TOOL_SCOPES.get(mcp) if mcp else None,
                    "input_schema": _input_schema(operation, components),
                    "mutates": mutates,
                    "idempotent": not mutates,
                    "idempotency_key_required": any(
                        parameter["name"].lower() == "idempotency-key"
                        for parameter in operation.get("parameters", [])
                    ),
                    "refusal_codes": _codes(path, operation),
                    "side_effects": SIDE_EFFECTS[permission] if mutates else None,
                    "preview_commit": False,
                    "as_of_cursor": "accepts_and_echoes" if not mutates else "none",
                    "cost_class": "network_public" if route in RUNS_BUILDS else "free",
                    "data_class_out": "private_derived",
                    "subtask_inheritable": permission == "read",
                }
            )
    used = {t["input_schema"]["properties"].get("body", {}).get("$ref", "") for t in tools}
    defs = {name: components[name] for name in sorted(components) if f"#/$defs/{name}" in used}
    return {
        "manifest_version": 2,
        "module": "trading.secmaster",
        "module_version": "0.1.0",
        "refusal_shape": {"detail": "string", "code": "string"},
        "permissions": {
            "read": "changes nothing",
            "propose": "records a proposal or computed result; never decides",
            "decide_delegated": "agent decision inside an owner-granted delegation",
            "owner": "owner only; not loop-callable",
        },
        "tools": sorted(tools, key=lambda t: t["name"]),
        "$defs": json.loads(json.dumps(defs).replace("#/components/schemas/", "#/$defs/")),
        "meta": {"sources": {"generator": "tessera_trading_securitymaster.manifest"}},
    }


def write_manifest() -> None:  # pragma: no cover - run by hand after a route change
    MANIFEST_PATH.write_text(json.dumps(build_manifest(), indent=1, sort_keys=True) + "\n")


if __name__ == "__main__":  # pragma: no cover
    write_manifest()
