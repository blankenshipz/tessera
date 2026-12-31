"""MCP tools for the security master: agents read and propose; nothing here decides.

``register_secmaster_tools(server, client, actions)`` is exposed through the
``tessera.trading.mcp_tools`` entry point (core does not call it by itself). It registers
nothing outside the trading platform scope. Owner actions (run a build, approve a policy,
resolve an item, reject) have no tool. Read tools take ``as_of_cursor`` and echo ``cursor``.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from tessera_control.tool_registry_mcp_table import McpToolDecl

from ._scope import trading_scope_problem
from .api import PREFIX

SECMASTER_TOOL_SCOPES = {
    "tessera_trading_secmaster_status": "data:read",
    "tessera_trading_secmaster_universe": "data:read",
    "tessera_trading_secmaster_resolve": "data:read",
    "tessera_trading_secmaster_security": "data:read",
    "tessera_trading_secmaster_final_return": "data:read",
    "tessera_trading_secmaster_audit": "data:read",
    "tessera_trading_secmaster_review": "data:read",
    "tessera_trading_secmaster_policies": "data:read",
    "tessera_trading_secmaster_proposals": "data:read",
    "tessera_trading_secmaster_propose_build": "data:propose",
    "tessera_trading_secmaster_propose_resolution": "data:propose",
    "tessera_trading_secmaster_propose_policy": "data:propose",
    "tessera_trading_secmaster_withdraw": "data:propose",
}


# The route each tool reaches (under ``PREFIX``), for the tool registry declarations below.
_TOOL_ROUTES = {
    "tessera_trading_secmaster_status": ("GET", "/status"),
    "tessera_trading_secmaster_universe": ("GET", "/universe"),
    "tessera_trading_secmaster_resolve": ("GET", "/resolve"),
    "tessera_trading_secmaster_security": ("GET", "/securities/{security_id}"),
    "tessera_trading_secmaster_final_return": ("GET", "/securities/{security_id}/final-return"),
    "tessera_trading_secmaster_audit": ("GET", "/audit"),
    "tessera_trading_secmaster_review": ("GET", "/review"),
    "tessera_trading_secmaster_policies": ("GET", "/policies"),
    "tessera_trading_secmaster_proposals": ("GET", "/proposals"),
    "tessera_trading_secmaster_propose_build": ("POST", "/builds"),
    "tessera_trading_secmaster_propose_resolution": ("POST", "/review/{item_id}/proposals"),
    "tessera_trading_secmaster_propose_policy": ("POST", "/policies"),
    "tessera_trading_secmaster_withdraw": ("POST", "/proposals/{proposal_id}/withdraw"),
}
# Tool registry declarations (ADR 0201) for core's fail-closed MCP registry check: the scope each
# tool is gated by, and its route's class in the route access table (``read`` or ``propose``).
SECMASTER_TOOL_DECLS = {
    name: McpToolDecl(
        "trading_data_tools",
        scope,
        _TOOL_ROUTES[name][0],
        PREFIX + _TOOL_ROUTES[name][1],
        "read" if scope == "data:read" else "propose",
    )
    for name, scope in SECMASTER_TOOL_SCOPES.items()
}


def _seg(value: str) -> str:
    return quote(str(value), safe="")


def register_secmaster_tools(server, client, actions: frozenset[str] | None = None) -> list[str]:
    """Register the tools whose scope is held; returns their names (empty off-scope)."""
    if trading_scope_problem() is not None:
        return []
    from mcp.types import ToolAnnotations

    held = actions if actions is not None else frozenset(SECMASTER_TOOL_SCOPES.values())
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
    names: list[str] = []

    def has(name: str) -> bool:
        ok = SECMASTER_TOOL_SCOPES[name] in held
        if ok:
            names.append(name)
        return ok

    async def get(path: str, as_of_cursor: str | None, **query: Any) -> dict[str, Any]:
        return await client.research_get(PREFIX + path, as_of_cursor, query)

    async def post(path: str, body: dict[str, Any], key: str) -> dict[str, Any]:
        return await client.research_post(PREFIX + path, body, key)

    if has("tessera_trading_secmaster_status"):

        @server.tool(annotations=read)
        async def tessera_trading_secmaster_status(as_of_cursor: str | None = None) -> dict:
            """Security master status: log heads, current final-return policy, coverage."""
            return await get("/status", as_of_cursor)

    if has("tessera_trading_secmaster_universe"):

        @server.tool(annotations=read)
        async def tessera_trading_secmaster_universe(
            on: str, as_of: str | None = None, as_of_cursor: str | None = None
        ) -> dict:
            """Securities listed on day ``on`` (YYYY-MM-DD), dead ones included, using facts
            known at ``as_of`` (UTC ...Z; default: everything recorded)."""
            return await get("/universe", as_of_cursor, on=on, as_of=as_of)

    if has("tessera_trading_secmaster_resolve"):

        @server.tool(annotations=read)
        async def tessera_trading_secmaster_resolve(
            ticker: str, on: str, as_of: str | None = None, as_of_cursor: str | None = None
        ) -> dict:
            """Which security held ``ticker`` on day ``on``. Joins to filings or news must go
            through this, never the raw ticker (tickers are recycled)."""
            return await get("/resolve", as_of_cursor, ticker=ticker, on=on, as_of=as_of)

    if has("tessera_trading_secmaster_security"):

        @server.tool(annotations=read)
        async def tessera_trading_secmaster_security(
            security_id: str, as_of: str | None = None, as_of_cursor: str | None = None
        ) -> dict:
            """One security's ticker intervals, CIK link, listing and dated events."""
            return await get(f"/securities/{_seg(security_id)}", as_of_cursor, as_of=as_of)

    if has("tessera_trading_secmaster_final_return"):

        @server.tool(annotations=read)
        async def tessera_trading_secmaster_final_return(
            security_id: str,
            as_of: str | None = None,
            policy_ref: str | None = None,
            accept_assumed: bool | None = None,
            plan_pin_digest: str | None = None,
            as_of_cursor: str | None = None,
        ) -> dict:
            """Final return of an ended security, using only facts known at ``as_of``. With a
            locked Trading plan the plan's pinned policy and ``accept_assumed`` apply and a
            differing request value is refused; without one, ``policy_ref`` or
            ``plan_pin_digest`` is required and the result is diagnostic only."""
            query: dict = {"as_of": as_of, "policy_ref": policy_ref}
            if plan_pin_digest is not None:
                query["plan_pin_digest"] = plan_pin_digest
            if accept_assumed is not None:
                query["accept_assumed"] = accept_assumed
            return await get(f"/securities/{_seg(security_id)}/final-return", as_of_cursor, **query)

    if has("tessera_trading_secmaster_audit"):

        @server.tool(annotations=read)
        async def tessera_trading_secmaster_audit(
            as_of: str | None = None, as_of_cursor: str | None = None
        ) -> dict:
            """Coverage audit: classified delistings, mergers with terms, unmatched names."""
            return await get("/audit", as_of_cursor, as_of=as_of)

    if has("tessera_trading_secmaster_review"):

        @server.tool(annotations=read)
        async def tessera_trading_secmaster_review(
            as_of: str | None = None, as_of_cursor: str | None = None
        ) -> dict:
            """The needs_review queue, each item with the item_id a resolution names."""
            return await get("/review", as_of_cursor, as_of=as_of)

    if has("tessera_trading_secmaster_policies"):

        @server.tool(annotations=read)
        async def tessera_trading_secmaster_policies(as_of_cursor: str | None = None) -> dict:
            """Built-in, approved and proposed final-return policies and their refs."""
            return await get("/policies", as_of_cursor)

    if has("tessera_trading_secmaster_proposals"):

        @server.tool(annotations=read)
        async def tessera_trading_secmaster_proposals(
            kind: str | None = None, as_of_cursor: str | None = None
        ) -> dict:
            """Build, resolution and policy proposals with their status and digest."""
            return await get("/proposals", as_of_cursor, kind=kind)

    if has("tessera_trading_secmaster_propose_build"):

        @server.tool(annotations=write)
        async def tessera_trading_secmaster_propose_build(
            idempotency_key: str,
            vendor: dict[str, Any] | None = None,
            edgar: dict[str, Any] | None = None,
            max_bytes: int | None = None,
            rationale: str | None = None,
        ) -> dict:
            """Propose a rebuild from the vendor library and/or EDGAR CIKs. The owner runs it,
            or a delegation the owner signed does; that needs ``max_bytes``, the most the build
            may download."""
            body = {
                k: v
                for k, v in (
                    ("vendor", vendor),
                    ("edgar", edgar),
                    ("max_bytes", max_bytes),
                    ("rationale", rationale),
                )
                if v is not None
            }
            return await post("/builds", body, idempotency_key)

    if has("tessera_trading_secmaster_propose_resolution"):

        @server.tool(annotations=write)
        async def tessera_trading_secmaster_propose_resolution(
            item_id: str,
            values: dict[str, Any],
            idempotency_key: str,
            rationale: str | None = None,
        ) -> dict:
            """Propose a resolution for a needs_review item (reason, consideration,
            cash_per_share, exchange_ratio, acquirer_security, final_price, accepted)."""
            body = {"values": values} | ({"rationale": rationale} if rationale else {})
            return await post(f"/review/{_seg(item_id)}/proposals", body, idempotency_key)

    if has("tessera_trading_secmaster_propose_policy"):

        @server.tool(annotations=write)
        async def tessera_trading_secmaster_propose_policy(
            policy: dict[str, Any], idempotency_key: str, rationale: str | None = None
        ) -> dict:
            """Propose a final-return policy version. Only the owner approves one."""
            body = {"policy": policy} | ({"rationale": rationale} if rationale else {})
            return await post("/policies", body, idempotency_key)

    if has("tessera_trading_secmaster_withdraw"):

        @server.tool(annotations=write)
        async def tessera_trading_secmaster_withdraw(
            proposal_id: str, expected_digest: str, idempotency_key: str
        ) -> dict:
            """Withdraw your own pending proposal."""
            return await post(
                f"/proposals/{_seg(proposal_id)}/withdraw",
                {"expected_digest": expected_digest},
                idempotency_key,
            )

    return names


register_secmaster_tools.mcp_tool_declarations = SECMASTER_TOOL_DECLS
