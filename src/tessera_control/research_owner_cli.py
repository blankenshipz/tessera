"""Owner CLI for research modules, plan/gate experiments (review 2, H-6; maintainer, D-7) and
research data (ADR 0199: run an ingest, execute a cut, reject a data request).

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
from urllib.parse import quote, urlencode

from .input_limits import operator_input_limits

_READS = {
    ("modules", "list"),
    ("modules", "show"),
    ("modules", "proposals"),
    ("modules", "proposal"),
    ("experiments", "list"),
    ("experiments", "show"),
    ("experiments", "version"),
    ("experiments", "plan-seals"),
    ("experiments", "split-lock"),
    ("experiments", "split-binding"),
    ("experiments", "validate"),
    ("experiments", "schema"),
    ("data", "connectors"),
    ("data", "requests"),
    ("data", "request"),
    ("data", "journal"),
    ("data", "verify"),
    ("data", "export"),
    ("data", "availability"),
    ("data", "plan-fold-cuts"),
    ("data", "fold-cuts"),
    ("data", "sealed-windows"),
    ("data", "licence-policies"),
    ("data", "licence-policy"),
    ("ledger", "programs"),
    ("ledger", "program"),
    ("ledger", "budget"),
    ("ledger", "attempts"),
    ("ledger", "scores"),
    ("ledger", "score"),
    ("ledger", "score-computes"),
    ("ledger", "holdout-claims"),
    ("ledger", "campaign-holdout"),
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
    _add_ledger_reads(subcommands)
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
    seals = verbs.add_parser(
        "plan-seals", help="snapshots locked plans pin as sealed inputs in a project (read only)"
    )
    seals.add_argument("--project-id", required=True)
    _common(seals)
    split_lock = verbs.add_parser(
        "split-lock", help="one split lock with its leakage audits (read only)"
    )
    split_lock.add_argument("lock_id")
    _common(split_lock)
    binding = verbs.add_parser(
        "split-binding", help="the split lock an admitted attempt is bound to (read only)"
    )
    binding.add_argument("attempt_id")
    _common(binding)
    validate = verbs.add_parser(
        "validate",
        help="dry-run a plan or gate document from a JSON file or - for stdin (stores nothing)",
    )
    validate.add_argument("plan_file", help="JSON experiment content, or - to read stdin")
    _common(validate)
    schema = verbs.add_parser(
        "schema", help="the experiment JSON Schema and module extension schemas (read only)"
    )
    schema.add_argument("--namespace")
    _common(schema)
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

    _add_data_commands(subcommands)


def _add_data_commands(subcommands: argparse._SubParsersAction) -> None:
    data = subcommands.add_parser(
        "data", help="owner: research data connectors, ingests and dated-row cuts"
    )
    verbs = data.add_subparsers(dest="research_action", required=True)
    _common(verbs.add_parser("connectors", help="connectors, limits and secret names"))
    _common(
        verbs.add_parser(
            "sealed-windows", help="connectors and days locked plans seal by date (ADR 0345)"
        )
    )
    requests = verbs.add_parser("requests", help="ingest and cut requests")
    requests.add_argument("--kind", choices=["ingest", "cut"])
    requests.add_argument(
        "--status", choices=["proposed", "running", "succeeded", "failed", "rejected"]
    )
    _common(requests)
    for name, target, text in (
        ("request", "request_id", "one request"),
        ("journal", "connector_id", "a connector's ingest journal"),
        ("verify", "connector_id", "re-verify a connector's log chain"),
        ("export", "request_id", "an executed cut's files"),
        ("availability", "request_id", "an executed cut's derived available_at"),
    ):
        read = verbs.add_parser(name, help=text)
        read.add_argument(target)
        _common(read)
    ingest = verbs.add_parser("propose-ingest", help="propose an ingest (then `run` it)")
    ingest.add_argument("connector_id")
    ingest.add_argument("--request-json", required=True, help="the connector's public request")
    ingest.add_argument("--start", required=True, help="window start, YYYY-MM-DD")
    ingest.add_argument("--end", required=True, help="window end, YYYY-MM-DD")
    _common(ingest, decision=True)
    cut = verbs.add_parser("propose-cut", help="propose a dated-row cut (then `execute` it)")
    cut.add_argument("connector_id")
    cut.add_argument("--as-of", help="as_of instant (omit with --log-export)")
    cut.add_argument("--mode", choices=["latest", "vintages"])
    cut.add_argument("--log-export", action="store_true", help="every release, no as_of")
    cut.add_argument("--event-bound", help="drop rows dated after this UTC day or ...Z instant")
    cut.add_argument(
        "--event-floor", help="drop rows dated before this UTC day or instant (needs a bound)"
    )
    _common(cut, decision=True)
    # The fold-cut builder (ADR 0342): derive every cut of a walk-forward plan.
    fold = verbs.add_parser(
        "propose-fold-cuts", help="propose every cut of a walk-forward plan (then `execute`)"
    )
    fold.add_argument("--request-json", required=True, help="the POST /data/fold-cuts body")
    _common(fold, decision=True)
    plan = verbs.add_parser("plan-fold-cuts", help="dry run of propose-fold-cuts; stores nothing")
    plan.add_argument("--request-json", required=True, help="the POST /data/fold-cuts body")
    _common(plan)
    fold_read = verbs.add_parser("fold-cuts", help="a proposed fold-cut set and its checks")
    fold_read.add_argument("plan_digest")
    _common(fold_read)
    for name, text in (
        ("run", "run a proposed ingest"),
        ("execute", "execute a proposed cut"),
        ("reject", "reject a proposed ingest or cut"),
    ):
        decide = verbs.add_parser(name, help=text)
        decide.add_argument("request_id")
        decide.add_argument("--expected-request-digest", required=True)
        _common(decide, decision=True)
    validate = verbs.add_parser(
        "validate", help="fetch and check an ingest; writes no row and spends no daily run"
    )
    validate.add_argument("connector_id")
    validate.add_argument("--request-json", required=True, help="the connector's public request")
    validate.add_argument("--start", required=True, help="window start, YYYY-MM-DD")
    validate.add_argument("--end", required=True, help="window end, YYYY-MM-DD")
    validate.add_argument("--full-file", action="store_true", help="the request covers every row")
    _common(validate, decision=True)
    replay = verbs.add_parser(
        "replay", help="write an earlier download's rows from custody, with no vendor request"
    )
    replay.add_argument("connector_id")
    replay.add_argument("--ingest-id", help="from the journal (default: the newest download)")
    _common(replay, decision=True)
    stale = verbs.add_parser("clear-stale", help="close requests a dead process left running")
    stale.add_argument("--request-id", help="one request, whatever its age")
    stale.add_argument("--connector-id", help="only this connector's requests")
    stale.add_argument(
        "--max-age-seconds", type=int, help="at least this long running (default 3600)"
    )
    _common(stale, decision=True)
    resync = verbs.add_parser(
        "resync", help="copy a connector's local log and custody, or one cut, to the storage again"
    )
    resync.add_argument("connector_id")
    resync.add_argument("--cut", metavar="CUT_ID", help="publish this executed cut's files instead")
    resync.add_argument(
        "--automation-label",
        help="X-Tessera-Automation label; must start with tessera-cli: (default: "
        "$TESSERA_AUTOMATION_LABEL or tessera-cli:data-resync)",
    )
    _common(resync)
    # Licence policies for licensed-data placement: read them, and revoke an approved one
    # (owner only) when a licence ends; licensed placements under the label stop at once.
    policies = verbs.add_parser("licence-policies", help="licence policies, every version")
    policies.add_argument("--licence-label")
    _common(policies)
    policy = verbs.add_parser("licence-policy", help="one licence policy and its digest")
    policy.add_argument("policy_id")
    _common(policy)
    revoke = verbs.add_parser(
        "revoke-licence-policy", help="owner: revoke an approved licence policy"
    )
    revoke.add_argument("policy_id")
    revoke.add_argument("--expected-policy-digest", required=True)
    _common(revoke, decision=True)


def _data_call(arguments: argparse.Namespace) -> tuple[str, str, dict | None, bool]:
    action = arguments.research_action
    if action == "connectors":
        return "GET", "/data/connectors", None, False
    if action == "sealed-windows":
        return "GET", "/data/sealed-windows", None, False
    if action == "requests":
        query = "&".join(
            f"{name}={value}"
            for name, value in (("kind", arguments.kind), ("status", arguments.status))
            if value
        )
        return "GET", "/data/requests" + (f"?{query}" if query else ""), None, False
    reads = {
        "request": ("/data/requests/{}", "request_id"),
        "journal": ("/data/journal/{}", "connector_id"),
        "verify": ("/data/logs/{}/verify", "connector_id"),
        "export": ("/data/cuts/{}/export", "request_id"),
        "availability": ("/data/cuts/{}/availability", "request_id"),
    }
    if action == "licence-policies":
        query = f"?licence_label={quote(arguments.licence_label, safe='')}"
        return (
            "GET",
            "/data/licence-policies" + (query if arguments.licence_label else ""),
            None,
            False,
        )
    if action == "licence-policy":
        return "GET", "/data/licence-policies/" + quote(arguments.policy_id, safe=""), None, False
    if action == "revoke-licence-policy":
        body = {"expected_policy_digest": arguments.expected_policy_digest}
        if arguments.rationale:
            body["rationale"] = arguments.rationale
        path = f"/data/licence-policies/{quote(arguments.policy_id, safe='')}/revoke"
        return "POST", path, body, True
    if action == "resync":
        path = f"/data/connectors/{quote(arguments.connector_id, safe='')}/resync"
        return "POST", path, {"cut_id": arguments.cut} if arguments.cut else None, True
    if action == "validate":
        request = json.loads(arguments.request_json)
        if not isinstance(request, dict):
            raise ValueError("request must be a JSON object")
        body = {
            "request": request,
            "window": {"start": arguments.start, "end": arguments.end},
            "full_file": arguments.full_file,
        }
        path = f"/data/connectors/{quote(arguments.connector_id, safe='')}/validate"
        return "POST", path, body, True
    if action == "replay":
        body = {"ingest_id": arguments.ingest_id, "rationale": arguments.rationale}
        path = f"/data/connectors/{quote(arguments.connector_id, safe='')}/replay"
        return "POST", path, {k: v for k, v in body.items() if v}, True
    if action == "clear-stale":
        body = {
            "request_id": arguments.request_id,
            "connector_id": arguments.connector_id,
            "max_age_seconds": arguments.max_age_seconds,
        }
        body = {k: v for k, v in body.items() if v is not None}
        return "POST", "/data/requests/clear-stale", body, True
    if action in reads:
        template, target = reads[action]
        return "GET", template.format(quote(getattr(arguments, target), safe="")), None, False
    if action == "propose-ingest":
        request = json.loads(arguments.request_json)
        if not isinstance(request, dict):
            raise ValueError("request must be a JSON object")
        body = {
            "connector_id": arguments.connector_id,
            "request": request,
            "window": {"start": arguments.start, "end": arguments.end},
        }
        return "POST", "/data/ingests", body, True
    if action == "propose-cut":
        body = {"connector_id": arguments.connector_id}
        if arguments.log_export:
            body["kind"] = "log_export"
        if arguments.as_of:
            body["as_of"] = arguments.as_of
        if arguments.mode:
            body["mode"] = arguments.mode
        if arguments.event_bound:
            body["event_bound"] = arguments.event_bound
        if arguments.event_floor:
            body["event_floor"] = arguments.event_floor
        return "POST", "/data/cuts", body, True
    if action in ("propose-fold-cuts", "plan-fold-cuts"):
        request = json.loads(arguments.request_json)
        if not isinstance(request, dict):
            raise ValueError("request must be a JSON object")
        if action == "plan-fold-cuts":
            return "POST", "/data/fold-cuts/plan", request, False
        return "POST", "/data/fold-cuts", request, True
    if action == "fold-cuts":
        return "GET", "/data/fold-cuts/" + quote(arguments.plan_digest, safe=""), None, False
    body = {"expected_request_digest": arguments.expected_request_digest}
    if arguments.rationale:
        body["rationale"] = arguments.rationale
    request_id = quote(arguments.request_id, safe="")
    paths = {
        "run": f"/data/ingests/{request_id}/run",
        "execute": f"/data/cuts/{request_id}/execute",
        "reject": f"/data/requests/{request_id}/reject",
    }
    return "POST", paths[action], body, True


def _add_ledger_reads(subcommands: argparse._SubParsersAction) -> None:
    """Read-only verbs over the existing attempt-ledger and holdout-claim GET routes."""
    ledger = subcommands.add_parser(
        "ledger", help="owner: attempt ledger, budget and N, scores, holdout claims (read only)"
    )
    verbs = ledger.add_subparsers(dest="research_action", required=True)

    def pinned(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--as-of-cursor", help="read as of an earlier ledger cursor")
        _common(sub)

    pinned(verbs.add_parser("programs", help="attempt programs and their budget status"))
    for name, text in (
        ("program", "one attempt program"),
        ("budget", "spent and remaining ErrorBudget slices and the attempt count N"),
        ("attempts", "the program's attempt ledger entries"),
        ("scores", "the program's recorded scores"),
        ("score-computes", "the program's recorded gate computes (ADR 0344)"),
    ):
        sub = verbs.add_parser(name, help=text)
        sub.add_argument("program_id")
        pinned(sub)
    score = verbs.add_parser("score", help="one recorded score")
    score.add_argument("program_id")
    score.add_argument("score_id")
    pinned(score)
    claims = verbs.add_parser("holdout-claims", help="holdout claims in a project")
    claims.add_argument("--project-id", required=True)
    claims.add_argument("--partition-digest")
    _common(claims)
    holdout = verbs.add_parser("campaign-holdout", help="one campaign's holdout claim state")
    holdout.add_argument("campaign_id")
    _common(holdout)


def _ledger_call(arguments: argparse.Namespace) -> tuple[str, str, dict | None, bool]:
    """GET-only paths for the ``ledger`` group; nothing is written."""
    action = arguments.research_action
    if action == "holdout-claims":
        path = f"/projects/{quote(arguments.project_id, safe='')}/holdout-claims"
        if arguments.partition_digest is not None:
            path += "?" + urlencode({"partition_digest": arguments.partition_digest})
        return "GET", path, None, False
    if action == "campaign-holdout":
        return "GET", f"/campaigns/{quote(arguments.campaign_id, safe='')}/holdout", None, False
    path = "/attempt-programs"
    if action != "programs":
        path += "/" + quote(arguments.program_id, safe="")
    if action in {"budget", "attempts", "scores", "score-computes"}:
        path += "/" + action
    if action == "score":
        path += "/scores/" + quote(arguments.score_id, safe="")
    if arguments.as_of_cursor is not None:
        path += "?" + urlencode({"as_of_cursor": arguments.as_of_cursor})
    return "GET", path, None, False


def _plan(arguments: argparse.Namespace) -> dict:
    """The plan document from the named JSON file, or stdin for ``-``."""
    if arguments.plan_file == "-":
        text = sys.stdin.read()
    else:
        text = Path(arguments.plan_file).read_text(encoding="utf-8")
    content = json.loads(text)
    if not isinstance(content, dict):
        raise ValueError("the plan document must be a JSON object")
    return content


def _call(arguments: argparse.Namespace) -> tuple[str, str, dict | None, bool]:
    """(method, path, body, decision) for the parsed command."""
    group, action = arguments.command, arguments.research_action
    if group == "data":
        return _data_call(arguments)
    if group == "ledger":
        return _ledger_call(arguments)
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
    if action == "plan-seals":
        path = f"/projects/{quote(arguments.project_id, safe='')}/plan-seals"
        return "GET", path, None, False
    if action == "split-lock":
        return "GET", "/gate-evidence/split-locks/" + quote(arguments.lock_id, safe=""), None, False
    if action == "split-binding":
        path = (
            "/gate-evidence/experiment-attempts/"
            f"{quote(arguments.attempt_id, safe='')}/split-binding"
        )
        return "GET", path, None, False
    if action == "validate":
        return "POST", "/experiment-definitions/validate", {"content": _plan(arguments)}, False
    if action == "schema":
        query = (
            ""
            if arguments.namespace is None
            else "?" + urlencode({"namespace": arguments.namespace})
        )
        return "GET", "/experiment-schema" + query, None, False
    body = {"expected_content_digest": arguments.expected_content_digest}
    if arguments.rationale:
        body["rationale"] = arguments.rationale
    if action == "lock" and arguments.accept_impact:
        body["accept_impact"] = True
    path = f"/experiments/versions/{quote(arguments.version_id, safe='')}/{action}"
    return "POST", path, body, True


def _response_bounds(method: str, path: str) -> tuple[int, int]:
    """(timeout in seconds, most bytes read) of one reply. A cut export carries the cut's files
    as JSON strings, at most twice their size, after control has re-checked every row."""
    if method == "GET" and path.startswith("/data/cuts/") and path.endswith("/export"):
        return 300, 2 * operator_input_limits().max_cut_export_bytes + 1024 * 1024
    return 30, 8 * 1024 * 1024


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
    except (AttributeError, ValueError, OSError):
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
                timeout, limit = _response_bounds(method, path)
                with self.opener.open(request, timeout=timeout) as response:
                    return response.status, json.loads(response.read(limit))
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
