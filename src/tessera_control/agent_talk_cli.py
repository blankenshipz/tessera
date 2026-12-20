"""``tessera agent``: the owner talks to the live agents over the control API (ADR 0256).

Every command is a thin client of an owner-only route (``agent_talk``), sent with the owner's
own header file; an agent credential is refused ``owner_route_denied`` by the control API.

* ``list`` / ``status AGENT``: state, current run, spend today, open proposals, waiting questions.
* ``say AGENT TEXT``: a message to the agent (data, never a grant); it wakes the agent.
* ``answer RUN_ID QUESTION_ID TEXT``: the ordinary owner answer to an agent's question.
* ``questions``: the open questions.
* ``log AGENT [--run ID] [--follow]``: the agent's reported run log, one line per step.
* ``proposals [--agent A] [--state S] [--export md|jsonl]`` / ``proposal show ID``.
* ``approve PROPOSAL_ID --expected-spec-digest D [--review-delegation-id ID |
  --no-review-delegation]``: the ordinary owner approval of the proposal's campaign
  (``POST /campaigns/{id}/approve``), nothing else.
* ``pause|resume|stop AGENT [--reason R]``: the per-agent pause flag; stop ends its open runs.
* ``host AGENT (--principal-id ID | --release) [--reason R]``: bind the agent's name to one
  agent-host principal (reassigning it), or release it.
* ``renew-host AGENT [--hours H]``: renew, in place, the agent credential of the principal bound
  to the name (ADR 0337): same principal, credential and token, at most 24 hours from now. It
  prints ids and the new expiry only; no token is read, sent or printed.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from urllib.parse import quote, urlencode

from tessera_agent.agent_proposals import STATES as PROPOSAL_STATES

READS = frozenset({"list", "status", "questions", "log", "proposals", "proposal"})


def add_parser(subcommands) -> None:
    command = subcommands.add_parser(
        "agent", help="talk to the live agents: status, say, answer, log, proposals, pause, stop"
    )
    actions = command.add_subparsers(dest="agent_action", required=True)

    def common(sub, *, mutating=False):
        sub.add_argument("--owner-header", type=str, required=True)
        sub.add_argument("--control-url", default="http://127.0.0.1:8765")
        sub.add_argument("--project-id", required=True)
        if mutating:
            sub.add_argument("--idempotency-key", help="default: a fresh random key")
            sub.add_argument("--automation-label", help="marks automation; never authority")
            sub.add_argument("--delegation-ref", help="a label, never authority")
        return sub

    common(actions.add_parser("list", help="every agent and its latest status"))
    common(actions.add_parser("status", help="one agent's latest status")).add_argument("agent")
    say = common(actions.add_parser("say", help="a message to the agent (data)"), mutating=True)
    say.add_argument("agent")
    say.add_argument("text")
    answer = common(actions.add_parser("answer", help="answer an agent's question"), mutating=True)
    answer.add_argument("run_id")
    answer.add_argument("question_id")
    answer.add_argument("text")
    common(actions.add_parser("questions", help="open questions from the agents"))
    log = common(actions.add_parser("log", help="the agent's reported run log"))
    log.add_argument("agent")
    log.add_argument("--run", dest="run_id")
    log.add_argument("--follow", action="store_true", help="keep printing new lines")
    log.add_argument("--json", action="store_true", help="one JSON object per line")
    log.add_argument("--poll-seconds", type=float, default=5.0)
    proposals = common(actions.add_parser("proposals", help="the agents' proposal log"))
    proposals.add_argument("--agent")
    proposals.add_argument("--state", choices=PROPOSAL_STATES)
    proposals.add_argument("--export", choices=("md", "jsonl"))
    proposal = actions.add_parser("proposal", help="one proposal")
    verbs = proposal.add_subparsers(dest="proposal_action", required=True)
    show = common(verbs.add_parser("show"))
    show.add_argument("proposal_id")
    approve = common(
        actions.add_parser("approve", help="ordinary owner approval of a proposal's campaign"),
        mutating=True,
    )
    approve.add_argument("proposal_id")
    approve.add_argument(
        "--expected-spec-digest",
        required=True,
        help="the campaign's spec digest you reviewed (tessera campaign get)",
    )
    approve.add_argument(
        "--review-delegation-id",
        help="one of your own owner-signed delegations with a review rule: the platform then "
        "resolves this approval's per-run Salad reviews under it (ADR 0150)",
    )
    approve.add_argument(
        "--no-review-delegation",
        action="store_true",
        help="approve for a deliberate manual review even though you hold a review "
        "delegation that covers this campaign (ADR 0302)",
    )
    for verb, help_text in (
        ("pause", "no new run and no resume until resumed"),
        ("resume", "lift the pause"),
        ("stop", "stop the agent's open runs"),
    ):
        control = common(actions.add_parser(verb, help=help_text), mutating=True)
        control.add_argument("agent")
        control.add_argument("--reason", default=f"owner {verb}")
    host = common(
        actions.add_parser("host", help="bind the agent's name to one host principal, or release"),
        mutating=True,
    )
    host.add_argument("agent")
    which = host.add_mutually_exclusive_group(required=True)
    which.add_argument("--principal-id", help="the agent-host principal that holds the name")
    which.add_argument("--release", action="store_true", help="free the name")
    host.add_argument("--reason", default="owner host binding")
    renew = common(
        actions.add_parser(
            "renew-host",
            help="renew the bound host's agent credential in place (<=24 h, ADR 0337)",
        ),
        mutating=True,
    )
    renew.add_argument("agent")
    renew.add_argument(
        "--hours", type=float, default=24.0, help="new expiry from now, 0 < H <= 24 (default 24)"
    )


def _line(entry: dict) -> str:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(entry.get("at") or 0))
    return f"{stamp}Z {entry.get('run_id')} #{entry.get('seq')} {entry.get('line')}"


def _status_text(found: dict) -> str:
    flags = [f for f in ("paused", "killed") if found.get(f)]
    lines = [
        f"{found['agent']}: {found.get('state') or 'unknown'}"
        + (f" [{', '.join(flags)}]" if flags else ""),
        f"  current run: {found.get('current_run') or '-'}",
        f"  spend today: model {found.get('model_cents_today')}c, "
        f"compute {found.get('compute_cents_today')}c",
        f"  open proposals: {found.get('open_proposals')}",
        f"  messages not yet read: {found.get('messages_not_yet_read')}",
    ]
    for question in found.get("waiting_questions") or ():
        lines.append(
            f"  waiting: run {question.get('run_id')} question {question.get('question_id')}: "
            f"{question.get('question')}"
        )
    if found.get("last_reply"):
        lines.append(f"  last reply: {found['last_reply']}")
    actions = found.get("actions") or ()
    if actions:
        # ADR 0281: what the agent did to its own campaigns, in plain words (refusals too).
        lines.append("  actions I took:")
        lines.extend(f"    - {line}" for line in actions if isinstance(line, str))
    lines.append(f"  reported at: {found.get('reported_at')}")
    return "\n".join(lines)


def run(arguments: argparse.Namespace, transport_factory=None, out=print, sleep=time.sleep) -> int:
    from .agent_research_review import (
        LocalTransport,
        ReviewError,
        control_origin,
        error_payload,
        read_owner_header,
        transport_error,
        transport_timeout,
    )
    from .owner_identity import IdentityError, resolve_identity

    action = arguments.agent_action
    try:
        identity = None if action in READS else resolve_identity(arguments, f"agent-{action}")
    except IdentityError as error:
        print(json.dumps({"error": str(error)}, sort_keys=True), file=sys.stderr)
        return 2

    class Transport(LocalTransport):
        def __call__(self, method, path, body=None, key=None):
            import urllib.error
            import urllib.request

            request = urllib.request.Request(
                self.origin + path,
                data=json.dumps(body).encode() if body is not None else None,
                headers=self.request_headers(key),
                method=method,
            )
            timeout = transport_timeout(method)
            try:
                with self.opener.open(request, timeout=timeout) as response:
                    return response.status, json.loads(response.read(8 * 1024 * 1024))
            except urllib.error.HTTPError as error:
                try:
                    return error.code, json.loads(error.read(65536))
                except ValueError:
                    return error.code, None
            except Exception as error:
                raise transport_error(
                    error, timeout=timeout, mutating=method != "GET", key=key
                ) from None

    def fail(status, body) -> int:
        print(json.dumps({"status": status, "body": body}, sort_keys=True), file=sys.stderr)
        return 1

    try:
        if transport_factory is not None:
            transport = transport_factory(identity)
        else:
            transport = Transport(
                control_origin(arguments.control_url), read_owner_header(arguments.owner_header)
            )
            transport.identity = identity
        base = f"/projects/{quote(arguments.project_id, safe='')}"
        key = getattr(arguments, "idempotency_key", None) or f"agent-{action}-{uuid.uuid4().hex}"
        agent = quote(getattr(arguments, "agent", None) or "", safe="")
        if action == "log":
            return _log(arguments, transport, base, agent, out, sleep)
        if action == "approve":
            return _approve(arguments, transport, base, key, out)
        if action == "renew-host":
            return _renew_host(arguments, transport, base, agent, key, out)
        if action == "list":
            call = ("GET", f"{base}/agents", None, None)
        elif action == "status":
            call = ("GET", f"{base}/agents/{agent}", None, None)
        elif action == "say":
            call = ("POST", f"{base}/agents/{agent}/messages", {"text": arguments.text}, key)
        elif action == "answer":
            run_id = quote(arguments.run_id, safe="")
            question = quote(arguments.question_id, safe="")
            path = f"{base}/agent-runs/{run_id}/questions/{question}/answer"
            call = ("POST", path, {"answer": arguments.text}, key)
        elif action == "questions":
            call = ("GET", f"{base}/agent-questions", None, None)
        elif action == "proposals":
            query = {k: v for k, v in (("agent", arguments.agent), ("state", arguments.state)) if v}
            suffix = f"?{urlencode(query)}" if query else ""
            call = ("GET", f"{base}/agent-experiment-proposals{suffix}", None, None)
        elif action == "proposal":
            pid = quote(arguments.proposal_id, safe="")
            call = ("GET", f"{base}/agent-experiment-proposals/{pid}", None, None)
        elif action == "host":
            body = {"host_principal_id": arguments.principal_id, "reason": arguments.reason}
            call = ("POST", f"{base}/agents/{agent}/host", body, key)
        else:  # pause | resume | stop
            call = ("POST", f"{base}/agents/{agent}/{action}", {"reason": arguments.reason}, key)
        status, body = transport(*call)
    except ReviewError as error:
        print(json.dumps(error_payload(error), sort_keys=True), file=sys.stderr)
        return 1
    if not 200 <= status < 300:
        return fail(status, body)
    if action == "status":
        out(_status_text(body))
    elif action == "list":
        out("\n".join(_status_text(found) for found in body["agents"]) or "no agents")
    elif action == "proposals" and arguments.export:
        from tessera_agent.agent_proposals import export

        out(export(body["proposals"], arguments.export).rstrip("\n"))
    else:
        out(json.dumps(body, sort_keys=True))
    return 0


def _log(arguments, transport, base, agent, out, sleep) -> int:
    after = 0
    while True:
        query = {"after": after}
        if arguments.run_id:
            query["run_id"] = arguments.run_id
        status, body = transport("GET", f"{base}/agents/{agent}/log?{urlencode(query)}", None, None)
        if not 200 <= status < 300:
            print(json.dumps({"status": status, "body": body}, sort_keys=True), file=sys.stderr)
            return 1
        for entry in body["entries"]:
            out(json.dumps(entry, sort_keys=True) if arguments.json else _line(entry))
        after = body["next_after"]
        if not arguments.follow:
            return 0
        sleep(arguments.poll_seconds)


def _approve(arguments, transport, base, key, out) -> int:
    """The ordinary owner approval of the campaign a proposal submitted, at its current revision
    and only for the spec digest the owner names."""
    pid = quote(arguments.proposal_id, safe="")
    status, proposal = transport("GET", f"{base}/agent-experiment-proposals/{pid}", None, None)
    if not 200 <= status < 300:
        print(json.dumps({"status": status, "body": proposal}, sort_keys=True), file=sys.stderr)
        return 1
    campaign_id = proposal.get("campaign_id")
    if not isinstance(campaign_id, str):
        print(json.dumps({"error": "The proposal has no campaign to approve."}), file=sys.stderr)
        return 1
    path = f"/campaigns/{quote(campaign_id, safe='')}"
    status, campaign = transport("GET", path, None, None)
    if not 200 <= status < 300 or not isinstance(campaign, dict):
        print(json.dumps({"status": status, "body": campaign}, sort_keys=True), file=sys.stderr)
        return 1
    if campaign.get("project_id") not in (None, arguments.project_id):
        print(json.dumps({"error": "The campaign is in another project."}), file=sys.stderr)
        return 1
    from .campaign_models import ApproveCampaign, approve_payload

    body = approve_payload(
        ApproveCampaign(
            expected_revision=campaign["revision"],
            expected_spec_digest=arguments.expected_spec_digest,
            review_delegation_id=getattr(arguments, "review_delegation_id", None),
            no_review_delegation=getattr(arguments, "no_review_delegation", False),
        )
    )
    status, answer = transport("POST", f"{path}/approve", body, key)
    if not 200 <= status < 300:
        print(json.dumps({"status": status, "body": answer}, sort_keys=True), file=sys.stderr)
        return 1
    out(json.dumps({"proposal_id": arguments.proposal_id, "approval": answer}, sort_keys=True))
    return 0


def _renew_host(arguments, transport, base, agent, key, out) -> int:
    """Renew the bound host's own agent credential in place (ADR 0337). The control plane
    re-checks the binding, revocation, expiry, the 24-hour cap and the seven-day bound."""
    from datetime import UTC, datetime, timedelta

    def refuse(payload) -> int:
        print(json.dumps(payload, sort_keys=True), file=sys.stderr)
        return 1

    if not 0 < arguments.hours <= 24:
        return refuse({"error": "--hours must be above 0 and at most 24."})
    status, found = transport("GET", f"{base}/agents/{agent}", None, None)
    if not 200 <= status < 300 or not isinstance(found, dict):
        return refuse({"status": status, "body": found})
    principal_id = found.get("bound_host_principal_id")
    if not isinstance(principal_id, str):
        return refuse({"error": "The agent's name is not bound to a host principal."})
    credential = None
    offset = 0
    while credential is None:
        status, listed = transport("GET", f"/credentials?offset={offset}&limit=200", None, None)
        page = listed.get("credentials") if isinstance(listed, dict) else None
        if not 200 <= status < 300 or not isinstance(page, list):
            return refuse({"status": status, "body": listed})
        credential = next(
            (
                item
                for item in page
                if item.get("principal_id") == principal_id
                and item.get("kind") == "agent"
                and item.get("revoked_at") is None
            ),
            None,
        )
        if len(page) < 200:
            break
        offset += len(page)
    if credential is None:
        return refuse({"error": "No unrevoked agent credential for the bound host principal."})
    expires_at = datetime.now(UTC) + timedelta(hours=arguments.hours)
    path = f"/credentials/{quote(credential['credential_id'], safe='')}/renew"
    body = {"expires_at": expires_at.isoformat()}
    status, renewed = transport("POST", path, body, key)
    if not 200 <= status < 300 or not isinstance(renewed, dict):
        return refuse({"status": status, "body": renewed})
    out(
        json.dumps(
            {
                "agent": arguments.agent,
                "principal_id": principal_id,
                "credential_id": credential["credential_id"],
                "expires_at": renewed.get("expires_at"),
            },
            sort_keys=True,
        )
    )
    return 0
