"""`tessera owner`: owner decisions and reads that had only an HTTP route.

Each verb is one existing route with that route's own fields. The control plane decides from the
credential who may do what and checks every value; nothing is granted or checked here. Reads of
the same records that existed before stay where they are (``tessera ledger``, ``tessera data``).

The attempt ledger admits the root owner credential only under the desktop's label, so every
``ledger`` verb (``refusals`` too) needs a person's session in ``--owner-header``; with the root
owner header the control plane answers 403. This command never claims the desktop's label itself.

``run_control_call`` is the client of several other command groups too. Output is one JSON
document. The exit code is 0 for a 2xx answer, 1 for a refusal (``status`` and ``body`` on
stdout) or a transport failure (stderr), and 2 for bad arguments (nothing is sent).
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode


class InputError(ValueError):
    """An unusable argument whose text is safe to print: it repeats no submitted value."""


@dataclass(frozen=True)
class Call:
    """One request. A write carries an idempotency key and the automation identity."""

    method: str
    path: str
    body: dict[str, Any] | None = None
    write: bool = False


def segment(value: str) -> str:
    return quote(value, safe="")


def present(**fields: Any) -> dict[str, Any]:
    """The fields that were given; an omitted option leaves the route's own default."""
    return {name: value for name, value in fields.items() if value is not None}


def json_object(path: str) -> dict[str, Any]:
    """A JSON object from a file, or from stdin for ``-``."""
    text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("the document must be a JSON object")
    return value


def connection_options(sub: argparse.ArgumentParser, *, write: bool = False) -> None:
    sub.add_argument("--owner-header", type=Path, required=True)
    sub.add_argument("--control-url", default="http://127.0.0.1:8765")
    if not write:
        return
    sub.add_argument(
        "--idempotency-key",
        help="reuse only to retry the identical request (default: a fresh random key)",
    )
    sub.add_argument(
        "--automation-label",
        help="marks this act as automation (X-Tessera-Automation); never authority "
        "(default: $TESSERA_AUTOMATION_LABEL or tessera-cli:<command>)",
    )
    sub.add_argument(
        "--delegation-ref",
        help="the owner delegation this runs under (X-Tessera-Delegation; default: "
        "$TESSERA_DELEGATION_REF); a label, never authority",
    )


def page_options(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--offset", type=int, default=0)
    sub.add_argument("--limit", type=int, default=50, help="1-200")


def add_owner_commands(subcommands: argparse._SubParsersAction) -> None:
    owner = subcommands.add_parser(
        "owner", help="owner decisions and reads over the control API (a person's act)"
    )
    groups = owner.add_subparsers(dest="owner_group", required=True)

    def group(name: str, text: str) -> argparse._SubParsersAction:
        parser = groups.add_parser(name, help=text)
        return parser.add_subparsers(dest="owner_action", required=True)

    policies = group("licence-policy", "decide a proposed licence policy (read: `tessera data`)")
    for name in ("approve", "reject"):
        decide = policies.add_parser(name, help=f"{name} a proposed licence policy")
        decide.add_argument("policy_id")
        decide.add_argument("--expected-policy-digest", required=True)
        decide.add_argument("--rationale")
        connection_options(decide, write=True)

    _add_ledger(
        group(
            "ledger",
            "attempt-ledger decisions; needs a person's session in --owner-header, the root owner "
            "header is refused (read: `tessera ledger`)",
        )
    )

    approvals = group("submission-approval", "approved submissions an agent may consume")
    create = approvals.add_parser(
        "create", help="approve one exact campaign submission or re-run in advance"
    )
    create.add_argument("--project-id", required=True)
    create.add_argument("--kind", choices=("submit", "rerun"), required=True)
    create.add_argument("--spec", help="submit: campaign spec JSON file, or - for stdin")
    create.add_argument("--expected-spec-digest", help="submit: the digest you approve")
    create.add_argument("--source-campaign-id", help="rerun: the finished campaign")
    create.add_argument("--mode", choices=("failed_stages", "identical"), help="rerun only")
    create.add_argument("--stage-key", action="append", help="rerun only; repeat for several")
    create.add_argument("--per-run-budget-cap-cents", type=int, required=True)
    create.add_argument("--not-after", required=True, help="ISO-8601 expiry with an offset")
    connection_options(create, write=True)

    spend = group("model-spend", "model-call budget of a project")
    show = spend.add_parser("show", help="limits, today's totals, history and open reservations")
    show.add_argument("--project-id", required=True)
    show.add_argument("--days", type=int, default=7, help="days of history, 1-90")
    connection_options(show)
    limits = spend.add_parser("set", help="set the per-call and daily caps of one provider")
    limits.add_argument("--project-id", required=True)
    limits.add_argument("--provider", required=True, help="provider id, or '*' for the default")
    limits.add_argument("--per-call-cents", type=float, required=True)
    limits.add_argument("--daily-cents", type=float, required=True)
    connection_options(limits, write=True)

    loop = group("agent-loop", "the project-wide stop of agent runs")
    for name, text in (
        ("kill", "stop every agent run of a project until it is cleared"),
        ("clear", "clear the stop, so agent runs may start again"),
    ):
        stop = loop.add_parser(name, help=text)
        stop.add_argument("--project-id", required=True)
        stop.add_argument("--reason", required=True)
        connection_options(stop, write=True)

    admissions = group("reasoning-admissions", "recorded reasoning admissions (read only)")
    for name in ("list", "show"):
        read = admissions.add_parser(name)
        read.add_argument("--project-id", required=True)
        if name == "show":
            read.add_argument("admission_id")
        connection_options(read)

    audit = groups.add_parser("audit", help="operator audit events, oldest first (read only)")
    audit.add_argument("--after", type=int, default=0, help="only events after this cursor")
    audit.add_argument("--limit", type=int, default=100, help="1-200")
    connection_options(audit)


def _add_ledger(verbs: argparse._SubParsersAction) -> None:
    create = verbs.add_parser("create-program", help="create an attempt program and its budget")
    create.add_argument("--name", required=True)
    create.add_argument("--module-id")
    create.add_argument("--family")
    connection_options(create, write=True)
    enroll = verbs.add_parser("enroll", help="enroll an experiment permanently")
    enroll.add_argument("program_id")
    enroll.add_argument("--experiment-id", required=True)
    connection_options(enroll, write=True)
    decide = verbs.add_parser("decide", help="approve or reject a pending enrollment proposal")
    decide.add_argument("program_id")
    decide.add_argument("proposal_id")
    decide.add_argument("--decision", choices=("approved", "rejected"), required=True)
    connection_options(decide, write=True)
    spend = verbs.add_parser("spend", help="spend the next reserved test slice; not reversible")
    spend.add_argument("program_id")
    spend.add_argument("--experiment-id")
    spend.add_argument("--campaign-id")
    spend.add_argument("--reason")
    connection_options(spend, write=True)
    exclude = verbs.add_parser("exclude", help="exclude a counted entry or lock, with a reason")
    exclude.add_argument("program_id")
    exclude.add_argument("--entry-id", help="the ledger entry")
    exclude.add_argument("--version-id", help="the locked experiment version")
    exclude.add_argument("--reason", required=True)
    connection_options(exclude, write=True)
    connection_options(
        verbs.add_parser("refusals", help="campaign completions the ledger refused (read only)")
    )
    repair = verbs.add_parser("repair", help="run a refused completion again")
    repair.add_argument("campaign_id")
    connection_options(repair, write=True)
    ack = verbs.add_parser("ack", help="close a refusal without counting the attempt")
    ack.add_argument("campaign_id")
    ack.add_argument("--note", required=True)
    connection_options(ack, write=True)


def _ledger_call(arguments: argparse.Namespace) -> Call:
    action = arguments.owner_action
    refusals = "/operator/attempt-ledger-refusals"
    if action == "refusals":
        return Call("GET", refusals)
    if action == "repair":
        path = f"{refusals}/{segment(arguments.campaign_id)}/repair"
        return Call("POST", path, write=True)
    if action == "ack":
        path = f"{refusals}/{segment(arguments.campaign_id)}/acknowledge"
        return Call("POST", path, {"note": arguments.note}, True)
    if action == "create-program":
        body = present(name=arguments.name, module_id=arguments.module_id, family=arguments.family)
        return Call("POST", "/attempt-programs", body, True)
    program = f"/attempt-programs/{segment(arguments.program_id)}"
    if action == "enroll":
        body = {"experiment_id": arguments.experiment_id}
        return Call("POST", program + "/experiments", body, True)
    if action == "decide":
        path = f"{program}/enrollment-proposals/{segment(arguments.proposal_id)}/decide"
        return Call("POST", path, {"decision": arguments.decision}, True)
    if action == "spend":
        body = present(
            experiment_id=arguments.experiment_id,
            campaign_id=arguments.campaign_id,
            reason=arguments.reason,
        )
        return Call("POST", program + "/spend", body, True)
    body = present(
        reason=arguments.reason, entry_id=arguments.entry_id, version_id=arguments.version_id
    )
    return Call("POST", program + "/exclusions", body, True)


def owner_call(arguments: argparse.Namespace) -> Call:
    """The request of one parsed ``tessera owner`` command."""
    group = arguments.owner_group
    if group == "audit":
        query = urlencode({"after": arguments.after, "limit": arguments.limit})
        return Call("GET", f"/operator/audit?{query}")
    action = arguments.owner_action
    if group == "ledger":
        return _ledger_call(arguments)
    if group == "licence-policy":
        body = present(
            expected_policy_digest=arguments.expected_policy_digest, rationale=arguments.rationale
        )
        path = f"/data/licence-policies/{segment(arguments.policy_id)}/{action}"
        return Call("POST", path, body, True)
    if group == "model-spend":
        if action == "show":
            query = urlencode({"project_id": arguments.project_id, "days": arguments.days})
            return Call("GET", f"/model-spend?{query}")
        body = {
            "project_id": arguments.project_id,
            "provider_id": arguments.provider,
            "per_call_cents": arguments.per_call_cents,
            "daily_cents": arguments.daily_cents,
        }
        return Call("PUT", "/model-spend/limits", body, True)
    project = f"/projects/{segment(arguments.project_id)}"
    if group == "agent-loop":
        path = project + "/agent-loop/kill" + ("/clear" if action == "clear" else "")
        return Call("POST", path, {"reason": arguments.reason}, True)
    if group == "reasoning-admissions":
        path = project + "/reasoning-admissions"
        if action == "show":
            path += "/" + segment(arguments.admission_id)
        return Call("GET", path)
    body = present(
        kind=arguments.kind,
        spec=None if arguments.spec is None else json_object(arguments.spec),
        expected_spec_digest=arguments.expected_spec_digest,
        source_campaign_id=arguments.source_campaign_id,
        mode=arguments.mode,
        stage_keys=arguments.stage_key,
        per_run_budget_cap_cents=arguments.per_run_budget_cap_cents,
        not_after=arguments.not_after,
    )
    return Call("POST", project + "/submission-approvals", body, True)


def transport_class(answer_bytes: int = 8 * 1024 * 1024, refusal_bytes: int = 65536):
    """The control client; a body longer than its limit is not read in full and is unusable."""
    from .agent_research_review import LocalTransport, transport_error, transport_timeout

    class ControlTransport(LocalTransport):
        """Relays the control plane's refusal body: its code and text are the point."""

        def __call__(self, method, path, body=None, key=None):
            import urllib.error
            import urllib.request

            request = urllib.request.Request(
                self.origin + path,
                data=None if body is None else json.dumps(body).encode(),
                headers=self.request_headers(key),
                method=method,
            )
            timeout = transport_timeout(method)
            try:
                with self.opener.open(request, timeout=timeout) as response:
                    return response.status, json.loads(response.read(answer_bytes))
            except urllib.error.HTTPError as error:
                try:
                    return error.code, json.loads(error.read(refusal_bytes))
                except ValueError:
                    return error.code, None
            except Exception as error:
                # Only a write carries a key; a POST without one is a check and is safe to repeat.
                raise transport_error(
                    error, timeout=timeout, mutating=key is not None, key=key
                ) from None

    return ControlTransport


def run_control_call(
    arguments: argparse.Namespace,
    command: str,
    build,
    transport_factory=None,
    judge: Callable[[Call, int, Any], bool] | None = None,
) -> int:
    """Build and send the request of ``arguments``, print the answer, return the exit code.

    ``command`` names the verb in the default automation label and idempotency key. ``judge`` sees
    the printed answer and says whether the command succeeded (default: a 2xx status)."""
    from .agent_research_review import (
        LocalTransport,
        ReviewError,
        control_origin,
        error_payload,
        read_owner_header,
    )
    from .owner_identity import IdentityError, resolve_identity

    identity = key = None
    try:
        call = build(arguments)
        if call.write:
            identity = resolve_identity(arguments, command)
    except IdentityError as error:
        print(json.dumps({"error": str(error)}, sort_keys=True), file=sys.stderr)
        return 2
    except InputError as error:
        print(json.dumps({"error": f"Invalid arguments: {error}"}), file=sys.stderr)
        return 2
    except (OSError, ValueError, RecursionError) as error:
        # The kind of failure only: the text may repeat a submitted value.
        print(json.dumps({"error": f"Invalid arguments: {type(error).__name__}"}), file=sys.stderr)
        return 2
    try:
        transport = (transport_factory or transport_class())(
            control_origin(arguments.control_url), read_owner_header(arguments.owner_header)
        )
        if isinstance(transport, LocalTransport):
            transport.identity = identity
        if call.write:
            key = arguments.idempotency_key
            if not key:
                key = f"{command}-{uuid.uuid4().hex}"
                print(f"idempotency-key: {key}", file=sys.stderr)
        status, response = transport(call.method, call.path, call.body, key)
    except ReviewError as error:
        print(json.dumps(error_payload(error), sort_keys=True), file=sys.stderr)
        return 1
    ok = 200 <= status < 300
    print(json.dumps(response if ok else {"status": status, "body": response}, sort_keys=True))
    if judge is not None:
        ok = judge(call, status, response)
    return 0 if ok else 1


def run_owner(arguments: argparse.Namespace, transport_factory=None) -> int:
    verb = [arguments.owner_group, getattr(arguments, "owner_action", None)]
    command = "-".join(["owner", *(part for part in verb if part)])
    return run_control_call(arguments, command, owner_call, transport_factory)
