"""MCP tools for research-module discovery and proposals (ADR 0192).

Agents can list modules and proposals, propose enable, disable, or configure, and withdraw
their own pending proposal. There is no tool that approves a module change directly. An
agent enrolled with ``modules:decide_delegated`` can ask for a delegated decision, which the
control plane makes only inside an owner-signed ``module_rule`` (otherwise it escalates to
the owner).
"""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from tessera_mcp.client import ControlClient

MODULE_TOOL_SCOPES = {
    "tessera_modules_list": "modules:read",
    "tessera_module_status": "modules:read",
    "tessera_module_propose_enable": "modules:propose",
    "tessera_module_propose_configure": "modules:propose",
    "tessera_module_propose_disable": "modules:propose",
    "tessera_module_proposals_list": "modules:read",
    "tessera_module_proposal_get": "modules:read",
    "tessera_module_proposal_withdraw": "modules:propose",
    "tessera_module_delegated_decision": "modules:decide_delegated",
}


def register_module_tools(
    server: FastMCP, client: ControlClient, actions: frozenset[str] | None = None
) -> None:
    """Register module tools whose enrolled scope is present in ``actions``.

    When ``actions`` is None, every tool is registered (tests). At serve time
    the live credential scopes are passed so a tool never appears only to fail.
    """
    held = actions if actions is not None else frozenset(MODULE_TOOL_SCOPES.values())
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)

    if MODULE_TOOL_SCOPES["tessera_modules_list"] in held:

        @server.tool(annotations=read)
        async def tessera_modules_list() -> dict[str, Any]:
            """List installed research modules, their enablement, schemas, and pending proposals.

            Installing a package only makes a module discoverable. A module is active
            only after an approved enable proposal. This tool changes nothing; there is
            no tool that approves a change.
            """
            return await client.list_modules()

    if MODULE_TOOL_SCOPES["tessera_module_status"] in held:

        @server.tool(annotations=read)
        async def tessera_module_status(module_id: str) -> dict[str, Any]:
            """Read one installed module's enablement, config schema, and pending proposals.

            This tool changes nothing. Approval of a proposal is a human or delegated
            decision through the existing approval paths, not an agent tool.
            """
            return await client.module_status(module_id)

    if MODULE_TOOL_SCOPES["tessera_module_propose_enable"] in held:

        @server.tool(annotations=write)
        async def tessera_module_propose_enable(
            module_id: str,
            idempotency_key: str,
            config: dict[str, Any] | None = None,
            expected_revision: int | None = None,
        ) -> dict[str, Any]:
            """Propose enabling an installed research module for this instance.

            The proposal needs owner approval, or coverage under an owner-signed
            delegation that includes a module_rule for this action and module.
            This tool does not approve the change. Persist idempotency_key and
            reuse identical arguments on reconnect.
            """
            return await client.propose_module_enable(
                module_id, config, expected_revision, idempotency_key
            )

    if MODULE_TOOL_SCOPES["tessera_module_propose_configure"] in held:

        @server.tool(annotations=write)
        async def tessera_module_propose_configure(
            module_id: str,
            config: dict[str, Any],
            idempotency_key: str,
            expected_revision: int | None = None,
        ) -> dict[str, Any]:
            """Propose a new validated config for an already-enabled (or stored) module.

            Secrets must be refs only, never raw values. The proposal needs owner
            approval or a covering module_rule. This tool does not approve the change.
            """
            return await client.propose_module_configure(
                module_id, config, expected_revision, idempotency_key
            )

    if MODULE_TOOL_SCOPES["tessera_module_propose_disable"] in held:

        @server.tool(annotations=write)
        async def tessera_module_propose_disable(
            module_id: str,
            idempotency_key: str,
            expected_revision: int | None = None,
        ) -> dict[str, Any]:
            """Propose disabling an enabled research module for this instance.

            The proposal needs owner approval or a covering module_rule. This tool
            does not approve the change. Persist idempotency_key and reuse identical
            arguments on reconnect.
            """
            return await client.propose_module_disable(
                module_id, expected_revision, idempotency_key
            )

    if MODULE_TOOL_SCOPES["tessera_module_proposals_list"] in held:

        @server.tool(annotations=read)
        async def tessera_module_proposals_list(status: str | None = None) -> dict[str, Any]:
            """List module proposals, optionally by status (proposed, approved, rejected).

            A rejected row whose approval_class is ``withdrawn`` or ``superseded`` was closed
            without a decision. This tool changes nothing.
            """
            return await client.list_module_proposals(status)

    if MODULE_TOOL_SCOPES["tessera_module_proposal_get"] in held:

        @server.tool(annotations=read)
        async def tessera_module_proposal_get(proposal_id: str) -> dict[str, Any]:
            """Read one module proposal: its config, digests, delegated decisions, and, while
            pending, its impact (how many pinned campaigns approving it would stop). This tool
            changes nothing."""
            return await client.get_module_proposal(proposal_id)

    if MODULE_TOOL_SCOPES["tessera_module_proposal_withdraw"] in held:

        @server.tool(annotations=write)
        async def tessera_module_proposal_withdraw(
            proposal_id: str,
            expected_proposal_digest: str,
            idempotency_key: str,
            reason: str | None = None,
        ) -> dict[str, Any]:
            """Withdraw a pending module proposal you made. It closes unapproved; nothing
            changes. Persist idempotency_key and reuse identical arguments on reconnect."""
            return await client.withdraw_module_proposal(
                proposal_id, expected_proposal_digest, reason, idempotency_key
            )

    if MODULE_TOOL_SCOPES["tessera_module_delegated_decision"] in held:

        @server.tool(annotations=write)
        async def tessera_module_delegated_decision(
            proposal_id: str,
            delegation_id: str,
            decision: str,
            expected_proposal_digest: str,
            idempotency_key: str,
            rationale: str | None = None,
        ) -> dict[str, Any]:
            """Ask for a delegated decision (``approved`` or ``rejected``) on a module proposal
            under an owner-signed delegation.

            The control plane decides only if the delegation's module_rule covers the action,
            module and config, the proposal is not yours, the shared approval cap is not used
            up, and approving would stop no pinned campaign. Otherwise nothing is decided and
            the owner is asked (the response lists the reasons). Persist idempotency_key.
            """
            return await client.module_delegated_decision(
                proposal_id,
                delegation_id,
                decision,
                expected_proposal_digest,
                rationale,
                idempotency_key,
            )
