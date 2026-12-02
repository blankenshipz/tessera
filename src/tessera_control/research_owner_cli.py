"""Owner CLI for research modules and plan/gate experiments (review 2, H-6; maintainer, D-7).

For the headless server: list and read modules, module proposals and experiments, and make the
owner's decisions (approve or reject a module proposal, lock or reject an experiment version)
over the local control API with the instance owner header (mode 0600). Decisions carry the
``tessera-cli:`` automation label, which the control plane accepts for these owner decisions
next to the desktop's label; it is recorded as owner automation, never as a human session.

Every decision names the exact digest it decides (read it with ``show``), and a decision that
would stop pinned campaigns needs ``--accept-impact`` after reading the impact.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path
from urllib.parse import quote

_READS = {
    ("modules", "list"),
    ("modules", "show"),
    ("modules", "proposals"),
    ("modules", "proposal"),
    ("experiments", "list"),
    ("experiments", "show"),
    ("experiments", "version"),
}


def _common(sub: argparse.ArgumentParser, *, decision: bool = False) -> None:
    sub.add_argument("--owner-header", type=Path, required=True)
    sub.add_argument("--control-url", default="http://127.0.0.1:8765")
    if decision:
        sub.add_argument("--rationale")
        sub.add_argument(
            "--idempotency-key", help="reuse only to retry the identical request (default: new)"
        )
        sub.add_argument(
            "--automation-label",
            help="X-Tessera-Automation label (default: $TESSERA_AUTOMATION_LABEL or "
            "tessera-cli:<command>); must start with tessera-cli: for an owner decision",
        )


def add_research_owner_commands(subcommands: argparse._SubParsersAction) -> None:
    modules = subcommands.add_parser("modules", help="owner: research modules and proposals")
    verbs = modules.add_subparsers(dest="research_action", required=True)
    _common(verbs.add_parser("list", help="installed/enabled modules and pending proposals"))
    show = verbs.add_parser("show", help="one module")
    show.add_argument("module_id")
    _common(show)
    proposals = verbs.add_parser("proposals", help="module proposals")
    proposals.add_argument("--status", choices=["proposed", "approved", "rejected"])
    _common(proposals)
    proposal = verbs.add_parser("proposal", help="one proposal with its impact")
    proposal.add_argument("proposal_id")
    _common(proposal)
    for name in ("approve", "reject"):
        decide = verbs.add_parser(name, help=f"{name} a pending module proposal")
        decide.add_argument("proposal_id")
        decide.add_argument("--expected-proposal-digest", required=True)
        if name == "approve":
            decide.add_argument(
                "--accept-impact",
                action="store_true",
                help="approve even though it stops the pinned campaigns `proposal` lists",
            )
        _common(decide, decision=True)

    experiments = subcommands.add_parser(
        "experiments", help="owner: plan and gate experiments (lock or reject versions)"
    )
    verbs = experiments.add_subparsers(dest="research_action", required=True)
    listing = verbs.add_parser("list", help="plan and gate experiments")
    listing.add_argument("--type", choices=["plan", "gate"], default="plan")
    _common(listing)
    show = verbs.add_parser("show", help="one experiment with every version")
    show.add_argument("experiment_id")
    _common(show)
    version = verbs.add_parser("version", help="one version")
    version.add_argument("version_id")
    _common(version)
    for name in ("lock", "reject"):
        decide = verbs.add_parser(name, help=f"{name} a pending version")
        decide.add_argument("version_id")
        decide.add_argument("--expected-content-digest", required=True)
        if name == "lock":
            decide.add_argument(
                "--accept-impact",
                action="store_true",
                help="lock even though it supersedes a module's plan (see `show` module_refs)",
            )
        _common(decide, decision=True)


def _call(arguments: argparse.Namespace) -> tuple[str, str, dict | None, bool]:
    """(method, path, body, decision) for the parsed command."""
    group, action = arguments.command, arguments.research_action
    if group == "modules":
        if action == "list":
            return "GET", "/modules", None, False
        if action == "show":
            return "GET", "/modules/" + quote(arguments.module_id, safe=""), None, False
        if action == "proposals":
            query = f"?status={arguments.status}" if arguments.status else ""
            return "GET", "/modules/proposals" + query, None, False
        if action == "proposal":
            return "GET", "/modules/proposals/" + quote(arguments.proposal_id, safe=""), None, False
        body: dict = {"expected_proposal_digest": arguments.expected_proposal_digest}
        if arguments.rationale:
            body["rationale"] = arguments.rationale
        if action == "approve" and arguments.accept_impact:
            body["accept_impact"] = True
        path = f"/modules/proposals/{quote(arguments.proposal_id, safe='')}/{action}"
        return "POST", path, body, True
    if action == "list":
        return "GET", f"/experiments?type={arguments.type}", None, False
    if action == "show":
        return "GET", "/experiments/" + quote(arguments.experiment_id, safe=""), None, False
    if action == "version":
        return "GET", "/experiments/versions/" + quote(arguments.version_id, safe=""), None, False
    body = {"expected_content_digest": arguments.expected_content_digest}
    if arguments.rationale:
        body["rationale"] = arguments.rationale
    if action == "lock" and arguments.accept_impact:
        body["accept_impact"] = True
    path = f"/experiments/versions/{quote(arguments.version_id, safe='')}/{action}"
    return "POST", path, body, True


def run_research_owner(arguments: argparse.Namespace, transport_factory=None) -> int:
    from .agent_research_review import (
        LocalTransport,
        ReviewError,
        control_origin,
        read_owner_header,
    )
    from .owner_identity import IdentityError, resolve_identity

    try:
        method, path, body, decision = _call(arguments)
    except (AttributeError, ValueError):
        print(json.dumps({"error": "Invalid arguments"}), file=sys.stderr)
        return 2
    identity = None
    if decision:
        try:
            identity = resolve_identity(
                arguments, f"{arguments.command}-{arguments.research_action}"
            )
        except IdentityError as error:
            print(json.dumps({"error": str(error)}, sort_keys=True), file=sys.stderr)
            return 2

    class Transport(LocalTransport):
        """Relays the control plane's JSON body on errors (the 409 code is the point)."""

        def __call__(self, method, path, body=None, key=None):
            import urllib.error
            import urllib.request

            data = json.dumps(body).encode() if body is not None else None
            request = urllib.request.Request(
                self.origin + path, data=data, headers=self.request_headers(key), method=method
            )
            try:
                with self.opener.open(request, timeout=30) as response:
                    return response.status, json.loads(response.read(8 * 1024 * 1024))
            except urllib.error.HTTPError as error:
                try:
                    return error.code, json.loads(error.read(65536))
                except ValueError:
                    return error.code, None
            except Exception:
                raise ReviewError("Control service unreachable or refused") from None

    try:
        transport = (transport_factory or Transport)(
            control_origin(arguments.control_url), read_owner_header(arguments.owner_header)
        )
        if isinstance(transport, LocalTransport):
            transport.identity = identity
        key = None
        if decision:
            key = getattr(arguments, "idempotency_key", None) or (
                f"{arguments.research_action}-" + uuid.uuid4().hex
            )
        status, response = transport(method, path, body, key)
    except ReviewError as error:
        print(json.dumps({"error": str(error)}, sort_keys=True), file=sys.stderr)
        return 1
    ok = 200 <= status < 300
    print(json.dumps(response if ok else {"status": status, "body": response}, sort_keys=True))
    return 0 if ok else 1
