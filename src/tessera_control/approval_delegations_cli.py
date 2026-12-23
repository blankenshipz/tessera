"""`tessera delegations`: owner-signed approval delegations (ADR 0122) over the control API.

Creating and revoking are a person's decisions; the control plane checks that, the terms and the
expiry. ``pending`` and ``unattended-authority`` are the read-only views of ADR 0353. Requests,
output and exit codes are those of ``owner_ops_cli.run_control_call``.
"""

from __future__ import annotations

import argparse
from urllib.parse import urlencode

from .owner_ops_cli import (
    Call,
    connection_options,
    json_object,
    page_options,
    present,
    run_control_call,
    segment,
)


def add_delegations_commands(subcommands: argparse._SubParsersAction) -> None:
    command = subcommands.add_parser(
        "delegations", help="owner-signed approval delegations: create, read, revoke"
    )
    verbs = command.add_subparsers(dest="delegations_action", required=True)

    create = verbs.add_parser("create", help="sign a delegation (human decision)")
    create.add_argument("--project-id", required=True)
    create.add_argument(
        "--terms",
        required=True,
        help="terms JSON file, or - for stdin: budget_ceiling_cents, per_run_cap_cents, "
        "allowed_providers and the optional rules",
    )
    create.add_argument("--expires-at", required=True, help="ISO-8601 expiry with an offset")
    connection_options(create, write=True)

    listing = verbs.add_parser("list", help="a project's delegations")
    listing.add_argument("--project-id", required=True)
    listing.add_argument("--status", choices=("active", "revoked"))
    page_options(listing)
    connection_options(listing)

    show = verbs.add_parser("show", help="one delegation, its terms and what it has committed")
    show.add_argument("delegation_id")
    connection_options(show)

    revoke = verbs.add_parser("revoke", help="end a delegation; it decides nothing afterwards")
    revoke.add_argument("delegation_id")
    revoke.add_argument("--expected-revision", type=int, required=True)
    connection_options(revoke, write=True)

    pending = verbs.add_parser(
        "pending", help="campaigns waiting for a first approval, as the delegation's approver sees"
    )
    pending.add_argument("delegation_id")
    page_options(pending)
    connection_options(pending)

    authority = verbs.add_parser(
        "unattended-authority", help="what a project's agents may do without a person"
    )
    authority.add_argument("--project-id", required=True)
    connection_options(authority)


def delegations_call(arguments: argparse.Namespace) -> Call:
    """The request of one parsed ``tessera delegations`` command."""
    action = arguments.delegations_action
    if action in ("create", "list", "unattended-authority"):
        project = f"/projects/{segment(arguments.project_id)}"
        if action == "unattended-authority":
            return Call("GET", project + "/unattended-authority")
        if action == "create":
            body = {"terms": json_object(arguments.terms), "expires_at": arguments.expires_at}
            return Call("POST", project + "/approval-delegations", body, True)
        query = present(status=arguments.status, offset=arguments.offset, limit=arguments.limit)
        return Call("GET", f"{project}/approval-delegations?{urlencode(query)}")
    path = f"/approval-delegations/{segment(arguments.delegation_id)}"
    if action == "show":
        return Call("GET", path)
    if action == "pending":
        query = urlencode({"offset": arguments.offset, "limit": arguments.limit})
        return Call("GET", f"{path}/pending-campaigns?{query}")
    return Call("POST", path + "/revoke", {"expected_revision": arguments.expected_revision}, True)


def run_delegations(arguments: argparse.Namespace, transport_factory=None) -> int:
    command = f"delegations-{arguments.delegations_action}"
    return run_control_call(arguments, command, delegations_call, transport_factory)
