"""MCP tools for the unified Experiments surface (ADR 0194).

Agents can list and read experiments and propose a plan or gate experiment or a new
version of one. Existing tools such as ``tessera_experiment_results`` are unchanged.
Locking and rejecting are the instance owner's, except the two-step lock: a
read-only lock preview and a propose-level lock commit under the preview's digest.
"""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from tessera_mcp.client import ControlClient

EXPERIMENT_TOOL_SCOPES = {
    "tessera_experiments_list": "experiments:read",
    "tessera_experiment_status": "experiments:read",
    "tessera_experiment_propose": "experiments:propose",
    "tessera_experiment_propose_version": "experiments:propose",
    "tessera_experiment_version_get": "experiments:read",
    "tessera_experiment_version_withdraw": "experiments:propose",
    "tessera_experiment_judge": "experiments:read",
    "tessera_experiment_binding_check": "experiments:read",
    "tessera_experiment_delegated_decision": "experiments:decide_delegated",
    "tessera_experiment_lock_preview": "experiments:read",
    "tessera_experiment_lock_commit": "experiments:propose",
}


def register_experiment_tools(
    server: FastMCP, client: ControlClient, actions: frozenset[str] | None = None
) -> None:
    """Register experiment tools whose enrolled scope is present in ``actions`` (all when None)."""
    held = actions if actions is not None else frozenset(EXPERIMENT_TOOL_SCOPES.values())
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)

    if EXPERIMENT_TOOL_SCOPES["tessera_experiments_list"] in held:

        @server.tool(annotations=read)
        async def tessera_experiments_list(
            type: str | None = None,
            kind: str | None = None,
            project_id: str | None = None,
            as_of_cursor: str | None = None,
            offset: int | None = None,
            limit: int | None = None,
        ) -> dict[str, Any]:
            """List experiments in one read. ``type`` is ``all`` (default), ``run``, ``plan``
            or ``gate``.

            ``all`` returns one typed list: runs of the current project (``type: run``), then
            every plan and gate the caller can see. ``kind`` is an alias of ``type`` for plan
            and gate. ``offset`` and ``limit`` (1-200, default 100) page the runs; plans and
            gates are always all returned. The answer has ``cursor``; pass it back as
            ``as_of_cursor`` to pin a later read to the same state (409 ``cursor_moved`` once
            it changed). An enrolled agent cannot read runs: with no ``type``, ``kind`` or
            ``project_id`` it gets plans and gates only, and ``project_id`` in the answer is
            null. This tool changes nothing. ``tessera_experiment_results`` is the
            separate, unchanged tool for a run's recorded results.
            """
            return await client.list_experiments(
                type=type or kind,
                project_id=project_id,
                as_of_cursor=as_of_cursor,
                offset=offset,
                limit=limit,
            )

    if EXPERIMENT_TOOL_SCOPES["tessera_experiment_status"] in held:

        @server.tool(annotations=read)
        async def tessera_experiment_status(
            experiment_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """Read one experiment by id.

            A plan or gate id returns every version (append-only), the current locked
            digest and ``cursor`` (send it back as ``as_of_cursor`` to pin the read). A run id
            returns that run's existing export. This tool changes nothing.
            """
            return await client.experiment_status(experiment_id, as_of_cursor)

    if EXPERIMENT_TOOL_SCOPES["tessera_experiment_propose"] in held:

        @server.tool(annotations=write)
        async def tessera_experiment_propose(
            content: dict[str, Any], idempotency_key: str
        ) -> dict[str, Any]:
            """Propose a new plan or gate experiment. Its first version is a draft until
            the instance owner locks it. This tool does not lock. Persist idempotency_key
            and reuse identical arguments on reconnect. Run experiments are not created
            with this tool.
            """
            return await client.propose_experiment(content, idempotency_key)

    if EXPERIMENT_TOOL_SCOPES["tessera_experiment_propose_version"] in held:

        @server.tool(annotations=write)
        async def tessera_experiment_propose_version(
            experiment_id: str,
            content: dict[str, Any],
            idempotency_key: str,
            reason: str | None = None,
            expected_current_version: int | None = None,
        ) -> dict[str, Any]:
            """Propose a new version of a plan or gate experiment. Changing a locked
            experiment needs a reason, and each locked version counts as an attempt.
            This tool does not lock."""
            return await client.propose_experiment_version(
                experiment_id, content, reason, expected_current_version, idempotency_key
            )

    if EXPERIMENT_TOOL_SCOPES["tessera_experiment_version_get"] in held:

        @server.tool(annotations=read)
        async def tessera_experiment_version_get(
            version_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """Read one plan or gate version by id (``rexver_...``), with ``cursor``; pass it
            as ``as_of_cursor`` to pin the read. This tool changes nothing."""
            return await client.experiment_version(version_id, as_of_cursor)

    if EXPERIMENT_TOOL_SCOPES["tessera_experiment_judge"] in held:

        @server.tool(annotations=read)
        async def tessera_experiment_judge(
            experiment_id: str, metrics: dict[str, Any], version: int | None = None
        ) -> dict[str, Any]:
            """Evaluate a locked gate's ``criteria`` or a locked plan's ``kill_conditions``
            against observed metrics (``{"metric": 0.4}`` or ``{"stage:metric": {"value": 0.4,
            "samples": 120}}``). Defaults to the current locked version. The answer names the
            version and content digest judged against; record them with your result. Outcomes:
            pass, fail, killed, continue, incomplete, not_machine_readable. Changes nothing."""
            return await client.judge_experiment(experiment_id, metrics, version)

    if EXPERIMENT_TOOL_SCOPES["tessera_experiment_binding_check"] in held:

        @server.tool(annotations=read)
        async def tessera_experiment_binding_check(
            experiments: list[dict[str, Any]],
        ) -> dict[str, Any]:
            """Dry-run campaign-spec ``experiments`` bindings
            (``[{experiment_id, content_digest, role, stage_keys?, on_superseded?}]``) before
            you submit a campaign. Each result says what admission would say (``ok`` or a code
            such as experiment_not_locked, experiment_superseded) and whether a delegated
            approval would escalate to the owner (a superseded version bound with
            ``on_superseded: allow``). Changes nothing."""
            return await client.check_experiment_bindings(experiments)

    if EXPERIMENT_TOOL_SCOPES["tessera_experiment_delegated_decision"] in held:

        @server.tool(annotations=write)
        async def tessera_experiment_delegated_decision(
            version_id: str,
            delegation_id: str,
            decision: str,
            expected_content_digest: str,
            idempotency_key: str,
            rationale: str | None = None,
        ) -> dict[str, Any]:
            """Ask for a delegated decision (``locked`` or ``rejected``) on a pending plan or
            gate version under an owner-signed delegation's ``experiment_rule``. It decides only
            inside the rule (kinds, amendments, experiment ids, namespaces), never on your own
            proposal, never a lock that would stop running campaigns, and never an amendment of
            a plan a campaign is bound to; otherwise nothing is decided and the owner gets an
            escalation (409 with ``reasons``). Persist idempotency_key."""
            return await client.experiment_delegated_decision(
                version_id,
                delegation_id,
                decision,
                expected_content_digest,
                rationale,
                idempotency_key,
            )

    if EXPERIMENT_TOOL_SCOPES["tessera_experiment_lock_preview"] in held:

        @server.tool(annotations=read)
        async def tessera_experiment_lock_preview(version_id: str) -> dict[str, Any]:
            """Preview locking a pending plan or gate version. Changes nothing.

            Lists the attempt-ledger entries the lock would append, the running campaigns and
            standing approvals it would stop, ``blockers`` that would refuse it, ``escalations``
            that would send it to the owner, ``self_approval``, the permission the commit needs
            (``requires``: ``propose`` or ``decide_delegated``) and ``preview_digest`` for
            ``tessera_experiment_lock_commit``."""
            return await client.experiment_lock_preview(version_id)

    if EXPERIMENT_TOOL_SCOPES["tessera_experiment_lock_commit"] in held:

        @server.tool(annotations=write)
        async def tessera_experiment_lock_commit(
            version_id: str,
            preview_digest: str,
            expected_content_digest: str,
            idempotency_key: str,
            delegation_id: str | None = None,
            rationale: str | None = None,
        ) -> dict[str, Any]:
            """Lock a pending version under the ``preview_digest`` you just read. Refused with
            ``preview_stale`` when anything in the preview changed (preview again). A lock that
            stops campaigns needs ``experiments:decide_delegated`` and ``delegation_id`` and is
            escalated to the owner under the delegation rules; amending a plan admitted
            campaigns rely on, or locking your own version, escalates (``lock_escalated``).
            Persist idempotency_key and reuse identical arguments on reconnect."""
            return await client.experiment_lock_commit(
                version_id,
                preview_digest,
                expected_content_digest,
                delegation_id,
                rationale,
                idempotency_key,
            )

    if EXPERIMENT_TOOL_SCOPES["tessera_experiment_version_withdraw"] in held:

        @server.tool(annotations=write)
        async def tessera_experiment_version_withdraw(
            version_id: str,
            expected_content_digest: str,
            idempotency_key: str,
            reason: str | None = None,
        ) -> dict[str, Any]:
            """Withdraw a pending version you proposed, so a corrected one can follow. It
            closes unlocked; this tool never locks. Persist idempotency_key."""
            return await client.withdraw_experiment_version(
                version_id, expected_content_digest, reason, idempotency_key
            )
