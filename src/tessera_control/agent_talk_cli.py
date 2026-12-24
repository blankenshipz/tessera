"""``tessera agent``: the owner talks to the live agents over the control API (ADR 0256).

Every command is a thin client of an owner-only route (``agent_talk``), sent with the owner's
own header file; an agent credential is refused ``owner_route_denied`` by the control API.

* ``list`` / ``status AGENT``: state, current run, spend today, open proposals, waiting questions,
  the last run's outcome, how old the report is and what to do next (``--format text|json``).
* ``say AGENT TEXT``: a message to the agent (data, never a grant); it wakes the agent.
* ``answer RUN_ID QUESTION_ID TEXT``: the ordinary owner answer to an agent's question.
* ``questions``: the open questions.
* ``log AGENT [--run ID] [--tail N] [--follow]``: the agent's whole reported run log, one line
  per step. ``--follow`` rides out a short control outage and ends with exit code 130 on Ctrl-C.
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
* ``doctor``: read-only health and onboarding checks (``agent_doctor``); the header is optional.

A failed call prints one JSON object on stderr; its ``hint`` says what to do about it.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
import uuid
from collections import deque
from urllib.parse import quote, urlencode

from tessera_agent.agent_proposals import STATES as PROPOSAL_STATES

from . import agent_doctor
from .agent_research_review import ReviewError, error_payload
from .agent_talk_render import error_hint, list_text, log_line, sanitize_values, status_text
from .cli_ux import add_examples, error_line, interactive_hint, print_message, review_hint

READS = frozenset({"list", "status", "questions", "log", "proposals", "proposal"})
FOLLOW_RETRIES = 5
RETRY_STATUSES = frozenset({502, 503, 504})
RETRY_KINDS = frozenset({"timeout", "refused", "unreachable"})
INTERRUPTED = 130


def add_parser(subcommands) -> None:
    command = subcommands.add_parser(
        "agent", help="talk to the live agents: status, say, answer, log, proposals, pause, stop"
    )
    add_examples(
        command,
        "tessera agent list --project-id PROJECT --owner-header STATE_DIR/owner.header",
        "tessera agent say AGENT 'please summarise the last run' --project-id PROJECT \\",
        "    --owner-header STATE_DIR/owner.header",
        "tessera agent log AGENT --follow --project-id PROJECT \\",
        "    --owner-header STATE_DIR/owner.header",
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

    listing = common(actions.add_parser("list", help="every agent and its latest status"))
    status = common(actions.add_parser("status", help="one agent's latest status"))
    status.add_argument("agent")
    for sub in (listing, status):
        sub.add_argument("--format", choices=("text", "json"), default="text")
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
    log.add_argument("--tail", type=int, metavar="N", help="only the last N lines (N >= 1)")
    log.add_argument("--json", action="store_true", help="one JSON object per line")
    log.add_argument("--poll-seconds", type=float, default=5.0, help="above 0")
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
    doctor = actions.add_parser(
        "doctor", help="read-only checks: control plane, owner header, agent files, stale agents"
    )
    agent_doctor.add_arguments(doctor)


def _refuse(payload: dict, code: int = 1) -> int:
    print_message(json.dumps(payload, sort_keys=True))
    return code


def _http_failure(status, body) -> int:
    return _refuse({"status": status, "body": body, "hint": error_hint(status, body)})


def _call_failure(error: ReviewError) -> int:
    # A transport failure, else a refused header file or URL.
    hint = error_hint(None, None, exc=error) if error.kind else review_hint(error)
    print_message(error_line(error_payload(error), hint))
    return 1


def _log_options_error(arguments) -> str | None:
    if arguments.tail is not None and arguments.tail < 1:
        return "--tail must be at least 1."
    if not (math.isfinite(arguments.poll_seconds) and arguments.poll_seconds > 0):
        return "--poll-seconds must be a number above 0."
    return None


def run(arguments: argparse.Namespace, transport_factory=None, out=print, sleep=time.sleep) -> int:
    if arguments.agent_action == "doctor":  # the owner header is optional here
        return agent_doctor.run(arguments, out=out)

    from .agent_research_review import (
        LocalTransport,
        control_origin,
        read_owner_header,
        transport_error,
        transport_timeout,
    )
    from .owner_identity import IdentityError, resolve_identity

    action = arguments.agent_action
    if action == "log" and (invalid := _log_options_error(arguments)):
        return _refuse({"error": invalid}, 2)
    try:
        identity = None if action in READS else resolve_identity(arguments, f"agent-{action}")
    except IdentityError as error:
        return _refuse({"error": str(error)}, 2)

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
        return _call_failure(error)
    if not 200 <= status < 300:
        return _http_failure(status, body)
    if action == "status" and arguments.format == "text":
        out(status_text(body))
    elif action == "list" and arguments.format == "text":
        out(list_text(body["agents"]))
    elif action == "proposals" and arguments.export:
        from tessera_agent.agent_proposals import export

        # ``md`` is read in a terminal; ``jsonl`` keeps the text as reported, JSON-escaped.
        markdown = arguments.export == "md"
        found = sanitize_values(body["proposals"]) if markdown else body["proposals"]
        out(export(found, arguments.export).rstrip("\n"))
    else:
        out(json.dumps(body, sort_keys=True))
    if action == "list" and body.get("agents") == []:
        interactive_hint("an agent appears here after its host first reports in")
    elif action == "proposals" and body.get("proposals") == []:
        interactive_hint("no proposals match; drop --agent/--state to see every one")
    elif action == "questions" and body.get("questions") == []:
        interactive_hint("no agent is waiting for an answer")
    return 0


def _log(arguments, transport, base, agent, out, sleep) -> int:
    def show(entry):
        out(json.dumps(entry, sort_keys=True) if arguments.json else log_line(entry))
        if arguments.follow:
            sys.stdout.flush()  # a pipe is block-buffered: a followed line would wait unseen

    def fetch(after):
        query = {"after": after}
        if arguments.run_id:
            query["run_id"] = arguments.run_id
        path = f"{base}/agents/{agent}/log?{urlencode(query)}"
        if arguments.follow:
            return _read_with_retries(transport, path, arguments.poll_seconds, sleep)
        return transport("GET", path, None, None)

    try:
        return _print_log(arguments, fetch, show, sleep)
    except KeyboardInterrupt:
        if not arguments.follow:
            raise
        return INTERRUPTED


def _print_log(arguments, fetch, show, sleep) -> int:
    """Print every page up to the head, then stop or, with ``--follow``, poll for more.

    ``--tail`` holds the backlog's last entries back until the head is reached. A page that has
    entries but does not move the cursor would repeat for ever, so it is printed once."""
    after = 0
    held = deque(maxlen=arguments.tail) if arguments.tail else None
    stalled = None
    empty = True
    while True:
        status, body = fetch(after)
        if not 200 <= status < 300:
            return _http_failure(status, body)
        entries, head = body["entries"], body["next_after"]
        advanced = head > after
        empty = empty and not entries
        if advanced or entries != stalled:
            for entry in entries:
                show(entry) if held is None else held.append(entry)
        if advanced:
            after, stalled = head, None
            continue
        if entries and entries != stalled:
            print_message(
                "tessera agent log: the log cursor did not advance; later entries may be missing",
            )
            stalled = entries
        for entry in held or ():
            show(entry)
        held = None
        if not arguments.follow:
            if empty:  # the last page always is; this is the whole log
                interactive_hint(
                    "no log lines"
                    + (" for this --run" if arguments.run_id else " yet")
                    + "; add --follow to wait for new ones, or see `tessera agent status`"
                )
            return 0
        sleep(arguments.poll_seconds)


def _read_with_retries(transport, path, poll_seconds, sleep):
    """One read that survives up to ``FOLLOW_RETRIES`` consecutive transient failures. The next
    failure, and any other refusal at once, is the caller's to report."""
    for attempt in range(1, FOLLOW_RETRIES + 1):
        try:
            status, body = transport("GET", path, None, None)
        except ReviewError as error:
            if error.kind not in RETRY_KINDS:
                raise
            reason = error.kind
        else:
            if status not in RETRY_STATUSES:
                return status, body
            reason = f"HTTP {status}"
        print_message(
            f"tessera agent log: control plane unavailable ({reason}); "
            f"retry {attempt}/{FOLLOW_RETRIES} in {poll_seconds:g} s",
        )
        sleep(poll_seconds)
    return transport("GET", path, None, None)


def _approve(arguments, transport, base, key, out) -> int:
    """The ordinary owner approval of the campaign a proposal submitted, at its current revision
    and only for the spec digest the owner names."""
    pid = quote(arguments.proposal_id, safe="")
    status, proposal = transport("GET", f"{base}/agent-experiment-proposals/{pid}", None, None)
    if not 200 <= status < 300:
        return _http_failure(status, proposal)
    campaign_id = proposal.get("campaign_id")
    if not isinstance(campaign_id, str):
        return _refuse({"error": "The proposal has no campaign to approve."})
    path = f"/campaigns/{quote(campaign_id, safe='')}"
    status, campaign = transport("GET", path, None, None)
    if not 200 <= status < 300 or not isinstance(campaign, dict):
        return _http_failure(status, campaign)
    if campaign.get("project_id") not in (None, arguments.project_id):
        return _refuse({"error": "The campaign is in another project."})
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
        return _http_failure(status, answer)
    out(json.dumps({"proposal_id": arguments.proposal_id, "approval": answer}, sort_keys=True))
    return 0


def _renew_host(arguments, transport, base, agent, key, out) -> int:
    """Renew the bound host's own agent credential in place (ADR 0337). The control plane
    re-checks the binding, revocation, expiry, the 24-hour cap and the seven-day bound."""
    from datetime import UTC, datetime, timedelta

    if not 0 < arguments.hours <= 24:
        return _refuse({"error": "--hours must be above 0 and at most 24."})
    status, found = transport("GET", f"{base}/agents/{agent}", None, None)
    if not 200 <= status < 300 or not isinstance(found, dict):
        return _http_failure(status, found)
    principal_id = found.get("bound_host_principal_id")
    if not isinstance(principal_id, str):
        return _refuse({"error": "The agent's name is not bound to a host principal."})
    credential = None
    offset = 0
    while credential is None:
        status, listed = transport("GET", f"/credentials?offset={offset}&limit=200", None, None)
        page = listed.get("credentials") if isinstance(listed, dict) else None
        if not 200 <= status < 300 or not isinstance(page, list):
            return _http_failure(status, listed)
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
        return _refuse({"error": "No unrevoked agent credential for the bound host principal."})
    expires_at = datetime.now(UTC) + timedelta(hours=arguments.hours)
    path = f"/credentials/{quote(credential['credential_id'], safe='')}/renew"
    body = {"expires_at": expires_at.isoformat()}
    status, renewed = transport("POST", path, body, key)
    if not 200 <= status < 300 or not isinstance(renewed, dict):
        return _http_failure(status, renewed)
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
