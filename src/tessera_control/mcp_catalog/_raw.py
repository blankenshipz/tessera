"""Short forms for writing catalog data. They validate nothing; ``model.load_entry`` does."""

from __future__ import annotations

from typing import Any

READ = "read_only"
IDEMPOTENT = "write_idempotent"
EXTERNAL = "write_external"
DESTRUCTIVE = "destructive_or_financial"


def tool(
    name: str,
    summary: str,
    *effects: str,
    cost: str,
    data: str = "private",
    floor: str | None = None,
    generic: bool = False,
    probe: dict[str, str] | None = None,
    alias: str | None = None,
) -> dict[str, Any]:
    """One tool that can have ``effects``. It is ``none`` unless it has a probe: no server in the
    catalog is recorded as accepting an idempotency key. Without ``floor`` a tool has one effect,
    which is also its floor."""
    return {
        "upstream_name": name,
        "alias": alias,
        "summary": summary,
        "possible_effects": effects,
        "catalog_floor": floor or effects[-1],
        "generic": generic,
        "idempotency_mode": "marker_reconcile" if probe else "none",
        "data_class_out": data,
        "cost_class": cost,
        "reconcile_probe": probe,
    }


def probe(upstream_tool: str, marker_field: str, found: str, absent: str) -> dict[str, str]:
    return {
        "upstream_tool": upstream_tool,
        "marker_field": marker_field,
        "found_when": found,
        "absent_when": absent,
    }


def oauth_connector(key: str, display_name: str, tools: tuple[dict[str, Any], ...]) -> dict:
    """An entry that offers a static token or OAuth, on reserved example hosts."""
    endpoint, auth = f"mcp.{key}.example", f"auth.{key}.example"
    return {
        "catalog_key": key,
        "slug": key,
        "display_name": display_name,
        "transport": "streamable_http",
        "endpoint_url": f"https://{endpoint}/mcp",
        "egress_hosts": ((endpoint, 443), (auth, 443)),
        "auth_modes": ("static_token", "oauth_pkce"),
        "oauth": {
            "metadata_url": f"https://{auth}/.well-known/oauth-authorization-server",
            "authorization_url": f"https://{auth}/authorize",
            "token_url": f"https://{auth}/token",
            "revocation_url": f"https://{auth}/revoke",
        },
        "tools": tools,
    }
