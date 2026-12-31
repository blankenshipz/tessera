"""`tessera delegations`: owner-signed approval delegations (ADR 0122) over the control API.

Creating, renewing and revoking are a person's decisions; the control plane checks that,
the terms and the expiry. ``pending`` and ``unattended-authority`` are the read-only views of
ADR 0353; ``escalations`` and ``decisions`` are read-only too. Requests, output and exit codes are
those of ``owner_ops_cli.run_control_call``, except for ``explain``: it is local, sends nothing and
needs no owner header.
"""

from __future__ import annotations

import argparse
import json
import sys
from urllib.parse import urlencode

from .delegation_guidance import explain_reasons, known_codes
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
        "delegations", help="owner-signed approval delegations: create, read, renew, revoke"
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

    renew = verbs.add_parser(
        "renew", help="sign a new delegation with the same terms as an existing one"
    )
    renew.add_argument("delegation_id")
    renew.add_argument("--expected-revision", type=int, required=True)
    renew.add_argument("--expires-at", required=True, help="ISO-8601 expiry with an offset")
    connection_options(renew, write=True)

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

    escalations = verbs.add_parser(
        "escalations", help="what the owner was asked to decide: requests outside a delegation"
    )
    escalations.add_argument("--project-id", required=True)
    escalations.add_argument(
        "--explain", action="store_true", help="add what each reason means and the next step"
    )
    page_options(escalations)
    connection_options(escalations)

    decisions = verbs.add_parser("decisions", help="every decision recorded under a delegation")
    decisions.add_argument("delegation_id")
    page_options(decisions)
    connection_options(decisions)

    explain = verbs.add_parser(
        "explain", help="what a refusal's reason codes mean and what to do next (local)"
    )
    explain.add_argument("codes", nargs="*", metavar="CODE")
    explain.add_argument("--list", action="store_true", help="list every code with guidance")


def delegations_call(arguments: argparse.Namespace) -> Call:
    """The request of one parsed ``tessera delegations`` command."""
    action = arguments.delegations_action
    if action in ("create", "list", "unattended-authority", "escalations"):
        project = f"/projects/{segment(arguments.project_id)}"
        if action == "unattended-authority":
            return Call("GET", project + "/unattended-authority")
        if action == "escalations":
            query = present(
                offset=arguments.offset,
                limit=arguments.limit,
                explain="true" if arguments.explain else None,
            )
            return Call("GET", f"{project}/delegation-escalations?{urlencode(query)}")
        if action == "create":
            body = {"terms": json_object(arguments.terms), "expires_at": arguments.expires_at}
            return Call("POST", project + "/approval-delegations", body, True)
        query = present(status=arguments.status, offset=arguments.offset, limit=arguments.limit)
        return Call("GET", f"{project}/approval-delegations?{urlencode(query)}")
    path = f"/approval-delegations/{segment(arguments.delegation_id)}"
    if action == "show":
        return Call("GET", path)
    if action in ("pending", "decisions"):
        query = urlencode({"offset": arguments.offset, "limit": arguments.limit})
        view = "pending-campaigns" if action == "pending" else "decisions"
        return Call("GET", f"{path}/{view}?{query}")
    if action == "renew":
        body = {
            "expected_revision": arguments.expected_revision,
            "expires_at": arguments.expires_at,
        }
        return Call("POST", path + "/renew", body, True)
    return Call("POST", path + "/revoke", {"expected_revision": arguments.expected_revision}, True)


def _explain(arguments: argparse.Namespace) -> int:
    """Exit 0 when every code is known, 1 when one is not, 2 when none was named."""
    if arguments.list:
        print(json.dumps({"codes": list(known_codes())}, sort_keys=True))
        return 0
    if not arguments.codes:
        error = "name at least one reason code, or use --list"
        print(json.dumps({"error": error}, sort_keys=True), file=sys.stderr)
        return 2
    guidance = explain_reasons(arguments.codes)
    print(json.dumps({"guidance": guidance}, sort_keys=True))
    return 0 if all(item["known"] for item in guidance) else 1


def run_delegations(arguments: argparse.Namespace, transport_factory=None) -> int:
    if arguments.delegations_action == "explain":
        return _explain(arguments)
    command = f"delegations-{arguments.delegations_action}"
    return run_control_call(arguments, command, delegations_call, transport_factory)
