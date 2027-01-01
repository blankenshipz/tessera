"""``tessera mcp-connectors``: third-party MCP connectors over the control API.

Every command is one route of ``mcp_connectors_api`` with that route's own fields. The control
plane decides who may do what; nothing is granted or checked here. Digests and revisions are the
ones you read, never looked up for you. No command takes a token: static tokens are sealed on the
broker's host with ``python -m tessera_control.mcp_secret_cli``.

Requests, output (one JSON document) and exit codes are those of
``owner_ops_cli.run_control_call``: 0 for success, 1 for a refusal, 2 for bad arguments.
"""

from __future__ import annotations

import argparse
from typing import Any
from urllib.parse import urlencode

from .cli_ux import add_examples
from .owner_ops_cli import (
    Call,
    connection_options,
    page_options,
    present,
    run_control_call,
    segment,
)

EFFECTS = ("read_only", "write_idempotent", "write_external", "destructive_or_financial")
RULES = ("default", "relaxed")
KINDS = ("service_account", "user_delegated")
OUTCOMES = ("intent", "succeeded", "failed_definite", "outcome_unknown", "refused")
STATUSES = ("pending", "approved", "denied", "expired", "consumed")


def _host(value: str) -> dict[str, Any]:
    host, _, port = value.partition(":")
    if not host or port not in ("", "443"):
        raise argparse.ArgumentTypeError("use HOST or HOST:443")
    return {"host": host, "port": 443}


def _tool(value: str) -> dict[str, str]:
    name, _, terms = value.rpartition("=")
    effect, _, rule = terms.partition(",")
    if not name or effect not in EFFECTS or (rule or "default") not in RULES:
        raise argparse.ArgumentTypeError(
            f"use NAME=EFFECT[,RULE] with EFFECT one of {', '.join(EFFECTS)} and RULE one of "
            f"{', '.join(RULES)}"
        )
    return {"upstream_name": name, "effect_class": effect, "approval_rule": rule or "default"}


def add_parser(subcommands: argparse._SubParsersAction) -> None:
    command = subcommands.add_parser(
        "mcp-connectors", help="third-party MCP connectors: register, connect, grant, decide, audit"
    )
    add_examples(
        command,
        "tessera mcp-connectors list --owner-header STATE_DIR/owner.header",
        "tessera mcp-connectors register --catalog-key slack --owner-header STATE_DIR/owner.header",
        "tessera mcp-connectors approvals --project-id PROJECT --owner-header "
        "STATE_DIR/owner.header",
    )
    verbs = command.add_subparsers(dest="mcp_connectors_action", required=True)

    def add(name, text, *positional, write=False, project=False, pages=False):
        sub = verbs.add_parser(name, help=text)
        for argument in positional:
            sub.add_argument(argument)
        if project:
            sub.add_argument("--project-id", required=True)
        if pages:
            page_options(sub)
        connection_options(sub, write=write)
        return sub

    add("list", "every registered connector and its state")
    add("show", "one connector with its tools and policies", "connector_id")
    register = add("register", "register a connector as a draft", write=True)
    source = register.add_mutually_exclusive_group(required=True)
    source.add_argument("--catalog-key", help="a reviewed catalog entry; it fixes the rest")
    source.add_argument("--slug", help="a custom server: its short name")
    register.add_argument("--display-name", help="custom only")
    register.add_argument("--endpoint-url", help="custom only: https://HOST/PATH")
    register.add_argument("--auth-mode", choices=("none", "static_token"), help="custom only")
    register.add_argument(
        "--egress-host", action="append", type=_host, metavar="HOST",
        help="custom only: a host it may contact on port 443; repeat for several",
    )  # fmt: skip
    test = add("test", "handshake and tool list; calls no tool", "connector_id", write=True)
    test.add_argument("--connection-id", help="sign in with this connection")
    admit = add("admit", "admit exactly the record you read", "connector_id", write=True)
    admit.add_argument("--expected-revision", type=int, required=True)
    admit.add_argument("--expected-admission-digest", required=True)
    admit.add_argument(
        "--acknowledge-data-flow", action="store_true", required=True,
        help="I accept that every read sends its results to the agent's model provider",
    )  # fmt: skip
    revoke = add(
        "revoke", "end a connector for good, with its connections and grants", "connector_id",
        write=True,
    )  # fmt: skip
    revoke.add_argument("--expected-revision", type=int, required=True)
    revoke.add_argument("--reason", required=True)

    add("snapshots", "what the server declared, newest first", "connector_id")
    review = add("review", "decide a changed tool list", "connector_id", "snapshot_id", write=True)
    review.add_argument("--decision", choices=("approve", "reject"), required=True)
    review.add_argument("--expected-catalog-sha256", required=True)
    review.add_argument("--reason", required=True)
    policy = add("set-policy", "set how tools may be used", "connector_id", write=True)
    policy.add_argument("--expected-revision", type=int, required=True)
    policy.add_argument(
        "--tool", action="append", type=_tool, required=True, metavar="NAME=EFFECT[,RULE]",
        help="the server's tool name, its effect class and approval rule (default: default)",
    )  # fmt: skip
    policy.add_argument(
        "--confirm-loosening", action="store_true", help="accept a change that allows more"
    )

    connections = add("connections", "accounts that are connected", pages=True)
    connections.add_argument("--connector-id")
    connect = add(
        "connect", "record an account that needs no sign-in; it stays pending", "connector_id",
        write=True,
    )  # fmt: skip
    connect.add_argument("--principal-kind", choices=KINDS, required=True)
    connect.add_argument(
        "--account-label", required=True, help="the account, as you confirm it later"
    )
    connect.add_argument("--account-hash", help="SHA-256 of the account's id at the service")
    connect.add_argument(
        "--granted-scope", action="append", help="what the account may do there; repeat for several"
    )
    connect.add_argument("--secret-version", type=int, help="static_token only: the sealed version")
    connect.add_argument("--kek-id", help="static_token only: the key that sealed it")
    connect.add_argument("--secret-blob-sha256", help="static_token only: the sealed blob's digest")
    connect.add_argument("--secret-expires-at", help="static_token only: ISO-8601 with an offset")
    account = add(
        "confirm-connection", "confirm the account of a pending connection", "connection_id",
        write=True,
    )  # fmt: skip
    account.add_argument("--expected-account-label", required=True)
    end = add("revoke-connection", "end a connection and its grants", "connection_id", write=True)
    end.add_argument("--reason", required=True)
    sign_in = add("sign-in", "print the address to sign in at", "connector_id", write=True)
    sign_in.add_argument("--principal-kind", choices=KINDS, required=True)
    sign_in.add_argument("--connection-id", help="sign in again to this connection")
    confirm = add("confirm-sign-in", "confirm the account you reached", "flow_id", write=True)
    confirm.add_argument("--expected-account-label", required=True)

    grants = add("grants", "which agents may use which connection", project=True, pages=True)
    grants.add_argument("--connection-id")
    grants.add_argument("--status", choices=("active", "revoked"))
    grant = add("grant", "let one agent use one connection", project=True, write=True)
    grant.add_argument("--agent-principal-id", required=True)
    grant.add_argument("--connection-id", required=True)
    tools = grant.add_mutually_exclusive_group(required=True)
    tools.add_argument("--tool-name", action="append", help="an exact tool; repeat for several")
    tools.add_argument("--tool-class", choices=EFFECTS, help="every tool of this class")
    grant.add_argument("--max-effect-class", choices=EFFECTS, required=True)
    grant.add_argument("--allow-unattended", action="store_true", help="read-only grants only")
    grant.add_argument("--max-calls-per-day", type=int, required=True)
    grant.add_argument("--expires-at", required=True, help="ISO-8601 expiry with an offset")
    stop = add("revoke-grant", "end a grant", "grant_id", project=True, write=True)
    stop.add_argument("--reason", required=True)

    approvals = add("approvals", "tool calls that wait for a person", project=True, pages=True)
    approvals.add_argument("--status", choices=STATUSES, default="pending")
    decide = add(
        "decide", "approve or deny one exact call", "approval_id", project=True, write=True
    )
    decide.add_argument("--decision", choices=("approve", "deny"), required=True)
    decide.add_argument("--expected-args-sha256", required=True)
    decide.add_argument("--reason")
    calls = add("calls", "the audit of calls and refusals", project=True, pages=True)
    calls.add_argument("--agent-id")
    calls.add_argument("--person-id")
    calls.add_argument("--connector-id")
    calls.add_argument("--outcome", choices=OUTCOMES)


def _registration(arguments: argparse.Namespace) -> dict[str, Any]:
    custom = present(
        display_name=arguments.display_name, endpoint_url=arguments.endpoint_url,
        auth_mode=arguments.auth_mode, egress_destinations=arguments.egress_host,
    )  # fmt: skip
    if arguments.catalog_key is not None:
        if custom:
            raise ValueError("a catalog entry takes no other option")
        return {"kind": "catalog", "catalog_key": arguments.catalog_key}
    if len(custom) != 4:
        raise ValueError("a custom server needs every custom option")
    return {"kind": "custom", "slug": arguments.slug, **custom}


def _new_connection(arguments: argparse.Namespace) -> dict[str, Any]:
    secret = present(
        secret_version=arguments.secret_version, kek_id=arguments.kek_id,
        secret_blob_sha256=arguments.secret_blob_sha256,
        secret_expires_at=arguments.secret_expires_at,
    )  # fmt: skip
    if secret and len(secret.keys() - {"secret_expires_at"}) != 3:
        raise ValueError("a sealed secret needs its version, KEK and digest")
    return present(
        connector_id=arguments.connector_id, principal_kind=arguments.principal_kind,
        external_account_label=arguments.account_label,
        external_account_hash=arguments.account_hash,
        granted_scopes=arguments.granted_scope, secret=secret or None,
    )  # fmt: skip


def _listing(path: str, arguments: argparse.Namespace, *filters: str) -> Call:
    names = ("offset", "limit", *filters)
    return Call("GET", f"{path}?{urlencode(present(**{n: getattr(arguments, n) for n in names}))}")


def connectors_call(arguments: argparse.Namespace) -> Call:
    """The request of one parsed ``tessera mcp-connectors`` command."""
    action, root = arguments.mcp_connectors_action, "/mcp-connectors"
    if hasattr(arguments, "project_id"):
        return _project_call(action, arguments)
    if action == "list":
        return Call("GET", root)
    if action == "register":
        return Call("POST", root, _registration(arguments), True)
    if action == "connections":
        return _listing("/mcp-connections", arguments, "connector_id")
    if action == "connect":
        return Call("POST", "/mcp-connections", _new_connection(arguments), True)
    if action == "confirm-connection":
        path = f"/mcp-connections/{segment(arguments.connection_id)}/confirm"
        body = {"expected_account_label": arguments.expected_account_label}
        return Call("POST", path, body, True)
    if action == "revoke-connection":
        path = f"/mcp-connections/{segment(arguments.connection_id)}/revoke"
        return Call("POST", path, {"reason": arguments.reason}, True)
    if action == "confirm-sign-in":
        body = {"expected_account_label": arguments.expected_account_label}
        return Call("POST", f"/mcp-oauth-flows/{segment(arguments.flow_id)}/confirm", body, True)
    path = f"{root}/{segment(arguments.connector_id)}"
    if action == "show":
        return Call("GET", path)
    if action == "snapshots":
        return Call("GET", path + "/snapshots")
    if action == "test":
        return Call("POST", path + "/test", present(connection_id=arguments.connection_id), True)
    if action == "admit":
        body = {
            "expected_revision": arguments.expected_revision,
            "expected_admission_digest": arguments.expected_admission_digest,
            "acknowledge_data_flow": arguments.acknowledge_data_flow,
        }
        return Call("POST", path + "/admit", body, True)
    if action == "revoke":
        body = {"expected_revision": arguments.expected_revision, "reason": arguments.reason}
        return Call("POST", path + "/revoke", body, True)
    if action == "sign-in":
        body = present(
            principal_kind=arguments.principal_kind, connection_id=arguments.connection_id
        )
        return Call("POST", path + "/oauth/start", body, True)
    if action == "review":
        body = {
            "decision": arguments.decision,
            "expected_catalog_sha256": arguments.expected_catalog_sha256,
            "reason": arguments.reason,
        }
        path += f"/snapshots/{segment(arguments.snapshot_id)}/review"
        return Call("POST", path, body, True)
    body = present(
        expected_revision=arguments.expected_revision, tools=arguments.tool,
        confirm_loosening=arguments.confirm_loosening or None,
    )  # fmt: skip
    return Call("PUT", path + "/tool-policy", body, True)


def _project_call(action: str, arguments: argparse.Namespace) -> Call:
    project = f"/projects/{segment(arguments.project_id)}"
    grants, approvals = project + "/mcp-grants", project + "/agent-tool-approvals"
    if action == "grants":
        return _listing(grants, arguments, "connection_id", "status")
    if action == "approvals":
        return _listing(approvals, arguments, "status")
    if action == "calls":
        return _listing(
            project + "/mcp-calls", arguments, "agent_id", "person_id", "connector_id", "outcome"
        )
    if action == "revoke-grant":
        path = f"{grants}/{segment(arguments.grant_id)}/revoke"
        return Call("POST", path, {"reason": arguments.reason}, True)
    if action == "decide":
        body = present(
            decision=arguments.decision, reason=arguments.reason,
            expected_args_sha256=arguments.expected_args_sha256,
        )  # fmt: skip
        return Call("POST", f"{approvals}/{segment(arguments.approval_id)}/decide", body, True)
    body = present(
        agent_principal_id=arguments.agent_principal_id, connection_id=arguments.connection_id,
        tool_names=arguments.tool_name, tool_class=arguments.tool_class,
        max_effect_class=arguments.max_effect_class, allow_unattended=arguments.allow_unattended,
        max_calls_per_day=arguments.max_calls_per_day, expires_at=arguments.expires_at,
    )  # fmt: skip
    return Call("POST", grants, body, True)


def run(arguments: argparse.Namespace, transport_factory=None) -> int:
    command = f"mcp-connectors-{arguments.mcp_connectors_action}"
    return run_control_call(arguments, command, connectors_call, transport_factory)
