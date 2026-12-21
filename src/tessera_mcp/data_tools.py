"""MCP tools for research data (ADR 0199).

Agents can list connectors, read the ingest journal, verify a log's chain, read a cut's
export and its availability, dry-run a campaign spec's availability, and *propose* an
ingest or a cut. Running an ingest, executing a cut and rejecting a request are the
instance owner's (the owner CLI); there is no tool that runs, executes or rejects. Vendor
keys are never an argument or a result: the operator config names them.

Read tools take ``as_of_cursor`` and echo ``cursor``: the same cursor gives the
same answer, or ``cursor_moved`` once the data state has changed.
"""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from tessera_mcp.client import ControlClient

DATA_TOOL_SCOPES = {
    "tessera_data_connectors": "data:read",
    "tessera_data_storage": "data:read",
    "tessera_data_requests": "data:read",
    "tessera_data_request": "data:read",
    "tessera_data_journal": "data:read",
    "tessera_data_verify_log": "data:read",
    "tessera_data_cut_export": "data:read",
    "tessera_data_cut_availability": "data:read",
    "tessera_data_snapshot_availability": "data:read",
    "tessera_data_availability_check": "data:read",
    "tessera_data_propose_ingest": "data:propose",
    "tessera_data_propose_cut": "data:propose",
    "tessera_data_withdraw": "data:propose",
    # The fold-cut builder (ADR 0342). The control API also requires experiments:read.
    "tessera_data_propose_fold_cuts": "data:propose",
    "tessera_data_plan_fold_cuts": "data:read",
    "tessera_data_fold_cuts": "data:read",
    # Sealed windows by date (ADR 0345).
    "tessera_data_sealed_windows": "data:read",
    # Licence policies. Read and propose only; there is no approve tool.
    "tessera_data_licence_policies": "data:read",
    "tessera_data_licence_policy": "data:read",
    "tessera_data_propose_licence_policy": "data:propose",
    "tessera_data_withdraw_licence_policy": "data:propose",
}


def register_data_tools(
    server: FastMCP, client: ControlClient, actions: frozenset[str] | None = None
) -> None:
    """Register data tools whose enrolled scope is present in ``actions`` (all when None)."""
    held = actions if actions is not None else frozenset(DATA_TOOL_SCOPES.values())
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)

    def has(name: str) -> bool:
        return DATA_TOOL_SCOPES[name] in held

    if has("tessera_data_connectors"):

        @server.tool(annotations=read)
        async def tessera_data_connectors(as_of_cursor: str | None = None) -> dict[str, Any]:
            """List data connectors: id, version, licence label, known_at basis, the
            request schema an ingest must match, declared and operator limits, and the
            names (never the values) of the secrets the operator config supplies."""
            return await client.data_connectors(as_of_cursor=as_of_cursor)

    if has("tessera_data_storage"):

        @server.tool(annotations=read)
        async def tessera_data_storage(as_of_cursor: str | None = None) -> dict[str, Any]:
            """List storage providers for research data: built-in local files and any
            installed plugin, with version, config schema, secret names (never values),
            object-lock/immutability flags, capabilities and which one is active. Changes
            nothing; choosing a provider is the operator's config, not a tool."""
            return await client.data_storage(as_of_cursor=as_of_cursor)

    if has("tessera_data_sealed_windows"):

        @server.tool(annotations=read)
        async def tessera_data_sealed_windows(as_of_cursor: str | None = None) -> dict[str, Any]:
            """List the connectors and inclusive UTC days locked plans seal by date. No cut or
            export of a listed connector leaves unless it is an as_of_cut whose event_bound
            is before the window or whose event_floor is after it (sealed_window_refused);
            state "unreadable" means every cut is refused; installed false flags a connector
            id no available connector has (that window seals nothing yet). Changes nothing."""
            return await client.data_sealed_windows(as_of_cursor=as_of_cursor)

    if has("tessera_data_requests"):

        @server.tool(annotations=read)
        async def tessera_data_requests(
            kind: str | None = None,
            status: str | None = None,
            as_of_cursor: str | None = None,
        ) -> dict[str, Any]:
            """List ingest and cut requests. ``kind`` is ingest or cut; ``status`` is
            proposed, running, succeeded, failed or rejected. Changes nothing."""
            return await client.data_requests(kind, status, as_of_cursor=as_of_cursor)

    if has("tessera_data_request"):

        @server.tool(annotations=read)
        async def tessera_data_request(
            request_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """Read one request (``dreq_...``), its digest, status and result."""
            return await client.data_request(request_id, as_of_cursor=as_of_cursor)

    if has("tessera_data_journal"):

        @server.tool(annotations=read)
        async def tessera_data_journal(
            connector_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """Read a connector's ingest journal, including ingests that started and
            never finished. Changes nothing."""
            return await client.data_journal(connector_id, as_of_cursor=as_of_cursor)

    if has("tessera_data_verify_log"):

        @server.tool(annotations=read)
        async def tessera_data_verify_log(
            connector_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """Re-verify a connector's dated-row log hash chain end to end."""
            return await client.data_verify_log(connector_id, as_of_cursor=as_of_cursor)

    if has("tessera_data_cut_export"):

        @server.tool(annotations=read)
        async def tessera_data_cut_export(
            request_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """Read an executed cut's files (``dated-rows.json`` and ``.jsonl``) with
            their sha256, ready to register as a dataset snapshot."""
            return await client.data_cut_export(request_id, as_of_cursor=as_of_cursor)

    if has("tessera_data_cut_availability"):

        @server.tool(annotations=read)
        async def tessera_data_cut_availability(
            request_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """Show an executed cut's derived ``available_at`` and whether its log head
            is still in the current log, before you build a campaign on it."""
            return await client.data_cut_availability(request_id, as_of_cursor=as_of_cursor)

    if has("tessera_data_snapshot_availability"):

        @server.tool(annotations=read)
        async def tessera_data_snapshot_availability(
            snapshot_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """Show a registered snapshot's derived ``available_at`` (or why it is refused)."""
            return await client.data_snapshot_availability(snapshot_id, as_of_cursor=as_of_cursor)

    if has("tessera_data_availability_check"):

        @server.tool(annotations=read)
        async def tessera_data_availability_check(spec: dict[str, Any]) -> dict[str, Any]:
            """Dry-run the as-of availability admission for a campaign spec exactly as
            submit would. Nothing is stored or submitted."""
            return await client.data_availability_check(spec)

    if has("tessera_data_propose_ingest"):

        @server.tool(annotations=write)
        async def tessera_data_propose_ingest(
            connector_id: str,
            request: dict[str, Any],
            window_start: str,
            window_end: str,
            idempotency_key: str,
        ) -> dict[str, Any]:
            """Propose an ingest: the connector's public request and a day window
            (YYYY-MM-DD). Only the instance owner runs it, within the connector's limits.
            Never put a key in ``request``; the operator config holds vendor keys.
            Persist idempotency_key and reuse identical arguments on reconnect."""
            return await client.data_propose_ingest(
                connector_id, request, window_start, window_end, idempotency_key
            )

    if has("tessera_data_propose_cut"):

        @server.tool(annotations=write)
        async def tessera_data_propose_cut(
            connector_id: str,
            idempotency_key: str,
            as_of: str | None = None,
            kind: str = "as_of_cut",
            mode: str | None = None,
            fields: list[str] | None = None,
            entities: list[str] | None = None,
            event_bound: str | None = None,
            event_floor: str | None = None,
        ) -> dict[str, Any]:
            """Propose a dated-row cut: ``as_of_cut`` (the view knowable at ``as_of``,
            ``mode`` latest or vintages) or ``log_export``. ``event_bound`` (optional UTC
            day or ``...Z`` instant) also drops rows dated after it; ``event_floor``
            (optional, needs ``event_bound``) drops rows dated before it. Only the instance
            owner executes it. Persist idempotency_key."""
            body: dict[str, Any] = {"connector_id": connector_id, "kind": kind}
            for name, value in (
                ("as_of", as_of),
                ("mode", mode),
                ("fields", fields),
                ("entities", entities),
                ("event_bound", event_bound),
                ("event_floor", event_floor),
            ):
                if value is not None:
                    body[name] = value
            return await client.data_propose_cut(body, idempotency_key)

    if has("tessera_data_propose_fold_cuts"):

        @server.tool(annotations=write)
        async def tessera_data_propose_fold_cuts(
            connector_id: str,
            module_id: str,
            split_lock_ids: list[str],
            sessions: list[str],
            sessions_pin: str,
            idempotency_key: str,
            roles: list[str] | None = None,
            fields: dict[str, list[str]] | None = None,
            entities: list[str] | None = None,
            recorded_by: str | None = None,
            sealed_as_of: str | None = None,
            pre_test_last: str | None = None,
            require_last_key: bool = False,
            last_key_fields: list[str] | None = None,
        ) -> dict[str, Any]:
            """Propose every cut of a walk-forward plan: per fold lock a train and a test
            cut, plus pre_test and sealed when listed in ``roles`` (default train, test,
            sealed). ``as_of`` and ``event_bound`` are derived from the locked plan and the
            locks, never given. ``sessions`` are ascending days whose canonical bytes the
            plan pins as ``sessions_pin``. Only the instance owner executes each cut.
            Persist idempotency_key."""
            body = _fold_body(
                connector_id, module_id, split_lock_ids, sessions, sessions_pin, roles,
                fields, entities, recorded_by, sealed_as_of, pre_test_last,
                require_last_key, last_key_fields,
            )  # fmt: skip
            return await client.data_propose_fold_cuts(body, idempotency_key)

    if has("tessera_data_plan_fold_cuts"):

        @server.tool(annotations=read)
        async def tessera_data_plan_fold_cuts(
            connector_id: str,
            module_id: str,
            split_lock_ids: list[str],
            sessions: list[str],
            sessions_pin: str,
            roles: list[str] | None = None,
            fields: dict[str, list[str]] | None = None,
            entities: list[str] | None = None,
            recorded_by: str | None = None,
            sealed_as_of: str | None = None,
            pre_test_last: str | None = None,
            require_last_key: bool = False,
            last_key_fields: list[str] | None = None,
        ) -> dict[str, Any]:
            """Dry run of tessera_data_propose_fold_cuts: the derived cuts and their
            ``plan_digest``, or the refusal the proposal would get. Stores nothing."""
            body = _fold_body(
                connector_id, module_id, split_lock_ids, sessions, sessions_pin, roles,
                fields, entities, recorded_by, sealed_as_of, pre_test_last,
                require_last_key, last_key_fields,
            )  # fmt: skip
            return await client.data_plan_fold_cuts(body)

    if has("tessera_data_fold_cuts"):

        @server.tool(annotations=read)
        async def tessera_data_fold_cuts(
            plan_digest: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """Read a proposed fold-cut set by ``plan_digest``: each cut's request, status,
            ``available_at``, ``row_date_coverage``, ``last_key_covered`` and checks, and
            whether the whole set is ``complete``. Changes nothing."""
            return await client.data_fold_cuts(plan_digest, as_of_cursor=as_of_cursor)

    if has("tessera_data_withdraw"):

        @server.tool(annotations=write)
        async def tessera_data_withdraw(
            request_id: str,
            expected_request_digest: str,
            idempotency_key: str,
            rationale: str | None = None,
        ) -> dict[str, Any]:
            """Withdraw a proposed request you made. It never runs. Persist idempotency_key."""
            return await client.data_withdraw(
                request_id, expected_request_digest, rationale, idempotency_key
            )

    if has("tessera_data_licence_policies"):

        @server.tool(annotations=read)
        async def tessera_data_licence_policies(
            licence_label: str | None = None, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """List licence policies (every version and status) that gate licensed-data
            storage. Only an owner-approved policy admits a licensed placement. Changes
            nothing."""
            return await client.data_licence_policies(licence_label, as_of_cursor)

    if has("tessera_data_licence_policy"):

        @server.tool(annotations=read)
        async def tessera_data_licence_policy(
            policy_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """Read one licence policy (``lpol_...``), its digest and status."""
            return await client.data_licence_policy(policy_id, as_of_cursor)

    if has("tessera_data_propose_licence_policy"):

        @server.tool(annotations=write)
        async def tessera_data_propose_licence_policy(
            licence_label: str,
            allowed_providers: list[str],
            allowed_regions: list[str],
            max_cloud_copies: int,
            on_cancel: str,
            max_lock_days: int,
            idempotency_key: str,
            notes: str | None = None,
        ) -> dict[str, Any]:
            """Propose a licence policy: the providers and regions licensed bytes may be
            stored in, how many cloud copies, keep or delete on cancel, and the longest
            bucket lock the licence allows. Only the instance owner approves it; nothing is
            admitted before that. Persist idempotency_key."""
            policy: dict[str, Any] = {
                "licence_label": licence_label,
                "allowed_providers": allowed_providers,
                "allowed_regions": allowed_regions,
                "max_cloud_copies": max_cloud_copies,
                "on_cancel": on_cancel,
                "max_lock_days": max_lock_days,
            }
            if notes is not None:
                policy["notes"] = notes
            return await client.data_propose_licence_policy(policy, idempotency_key)

    if has("tessera_data_withdraw_licence_policy"):

        @server.tool(annotations=write)
        async def tessera_data_withdraw_licence_policy(
            policy_id: str,
            expected_policy_digest: str,
            idempotency_key: str,
            rationale: str | None = None,
        ) -> dict[str, Any]:
            """Withdraw a licence policy you proposed. Persist idempotency_key."""
            return await client.data_withdraw_licence_policy(
                policy_id, expected_policy_digest, rationale, idempotency_key
            )


def _fold_body(
    connector_id: str,
    module_id: str,
    split_lock_ids: list[str],
    sessions: list[str],
    sessions_pin: str,
    roles: list[str] | None,
    fields: dict[str, list[str]] | None,
    entities: list[str] | None,
    recorded_by: str | None,
    sealed_as_of: str | None,
    pre_test_last: str | None,
    require_last_key: bool,
    last_key_fields: list[str] | None,
) -> dict[str, Any]:
    """A fold-cut request body from the tool's non-null arguments."""
    body: dict[str, Any] = {
        "connector_id": connector_id,
        "module_id": module_id,
        "split_lock_ids": split_lock_ids,
        "sessions": sessions,
        "sessions_pin": sessions_pin,
    }
    for name, value in (
        ("roles", roles),
        ("fields", fields),
        ("entities", entities),
        ("recorded_by", recorded_by),
        ("sealed_as_of", sealed_as_of),
        ("pre_test_last", pre_test_last),
        ("last_key_fields", last_key_fields),
    ):
        if value is not None:
            body[name] = value
    if require_last_key:
        body["require_last_key"] = True
    return body


#: Owner-only tools: never in ``DATA_TOOL_SCOPES``, so an agent credential never gets them by
#: scope. Registered only by ``--licence-policy-revoke-tool`` on a separate operator server
#: run with the owner's own credential; the control API refuses any other caller.
OWNER_DATA_TOOLS = ("tessera_revoke_licence_policy",)


def register_licence_policy_revoke_tool(server: FastMCP, client: ControlClient) -> None:
    destructive = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

    @server.tool(annotations=destructive)
    async def tessera_revoke_licence_policy(
        policy_id: str,
        expected_policy_digest: str,
        idempotency_key: str,
        rationale: str | None = None,
    ) -> dict[str, Any]:
        """Owner only: revoke an approved licence policy (the licence ended). Every licensed
        placement under its label is refused from now on; the reply's ``on_cancel`` says
        whether existing objects are kept or deleted by the reconcile job. Name the exact
        policy digest (read it with tessera_data_licence_policy). Persist idempotency_key."""
        return await client.data_revoke_licence_policy(
            policy_id, expected_policy_digest, rationale, idempotency_key
        )
