"""Owner CLI for research modules, plan/gate experiments (review 2, H-6; maintainer, D-7) and
research data (ADR 0199: run an ingest, execute a cut, reject a data request).

For the headless server: list and read modules, module proposals and experiments, and make the
owner's decisions (approve or reject a module proposal, lock or reject an experiment version)
over the local control API with the instance owner header (mode 0600). Decisions carry the
``tessera-cli:`` automation label, which the control plane accepts for these owner decisions
next to the desktop's label; it is recorded as owner automation, never as a human session.

Every decision names the exact digest it decides (read it with ``show``), and a decision that
would stop pinned campaigns needs ``--accept-impact`` after reading the impact.

``data backup``, ``data restore-check`` and ``data reindex`` are different: they work on this
host's files, make no HTTP call and take no owner header. Run them as the user that owns the
data root.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from .cli_ux import (
    add_examples,
    describe_error,
    error_line,
    interactive_hint,
    print_hint,
    print_message,
    review_hint,
    status_hint,
)
from .input_limits import operator_input_limits

# Shown to a person at a terminal when a list comes back empty.
_EMPTY = {
    ("modules", "list"): "no research modules are installed or proposed",
    ("modules", "proposals"): "no module proposals match; drop --status to see every one",
    ("experiments", "list"): "no experiments of this type; try the other --type (plan or gate), "
    "or check a draft with `tessera experiments validate FILE`",
    ("data", "requests"): "no data requests match; drop --kind/--status, or propose one with "
    "`tessera data propose-ingest`",
    ("data", "connectors"): "no data connectors are configured on this control service",
    ("data", "licence-policies"): "no licence policies match; drop --licence-label to see all",
    ("ledger", "programs"): "no attempt programs are recorded yet",
    ("ledger", "attempts"): "this program has no recorded attempts yet",
    ("ledger", "scores"): "this program has no recorded scores yet",
    ("ledger", "holdout-claims"): "no holdout claims match in this project",
}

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
# Verbs that work on this host's files and never reach the control API.
_LOCAL = {("data", "backup"), ("data", "restore-check"), ("data", "reindex")}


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
    add_examples(
        modules,
        "tessera modules list --owner-header STATE_DIR/owner.header",
        "tessera modules proposal PROPOSAL --owner-header STATE_DIR/owner.header",
    )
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
    add_examples(
        experiments,
        "tessera experiments list --type plan --owner-header STATE_DIR/owner.header",
        "tessera experiments validate plan.json --owner-header STATE_DIR/owner.header",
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
    add_examples(
        data,
        "tessera data connectors --owner-header STATE_DIR/owner.header",
        "tessera data requests --status proposed --owner-header STATE_DIR/owner.header",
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
    _add_local_data_commands(verbs)


def _add_local_data_commands(verbs: argparse._SubParsersAction) -> None:
    root_help = (
        "the data root (default: data_root of research-data.json, found beside --control-db or "
        "in $TESSERA_CONTROL_STATE_DIR)"
    )
    make = verbs.add_parser("backup", help="local: copy the data root into a new directory")
    make.add_argument("--out", type=Path, required=True, help="a new directory")
    make.add_argument("--data-root", type=Path, help=root_help)
    make.add_argument("--control-db", type=Path, help="record this database's schema version")
    check = verbs.add_parser(
        "restore-check", help="local: verify a data backup and its segments; exit 1 if it fails"
    )
    check.add_argument("directory", type=Path)
    check.add_argument(
        "--control-db",
        type=Path,
        help="the paired control database: every segment its snapshots need must be in the backup",
    )
    reindex = verbs.add_parser(
        "reindex", help="local: verify dated-row logs and rebuild their derived indexes"
    )
    reindex.add_argument("connectors", nargs="*", metavar="CONNECTOR", help="default: every log")
    reindex.add_argument(
        "--data-root",
        type=Path,
        help="the data root (default: data_root of research-data.json in "
        "$TESSERA_CONTROL_STATE_DIR)",
    )


def _request_json(arguments: argparse.Namespace) -> dict:
    try:
        request = json.loads(arguments.request_json)
    except ValueError as error:
        raise ValueError(f"--request-json is {describe_error(error)}") from None
    if not isinstance(request, dict):
        raise ValueError("--request-json must be a JSON object")
    return request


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
        request = _request_json(arguments)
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
        request = _request_json(arguments)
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
        request = _request_json(arguments)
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
    add_examples(
        ledger,
        "tessera ledger programs --owner-header STATE_DIR/owner.header",
        "tessera ledger budget PROGRAM --owner-header STATE_DIR/owner.header",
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


# -- local data verbs ---------------------------------------------------------------------------


def _data_root(arguments: argparse.Namespace) -> Path:
    """``--data-root``, else the operator config's; ``ValueError`` when there is not exactly one."""
    from .research_data_config import DataConfigError, load_data_config
    from .state_dir_resolution import ENV_VAR

    if arguments.data_root is not None:
        return arguments.data_root
    control_db = getattr(arguments, "control_db", None)
    places = [] if control_db is None else [control_db.absolute().parent]
    if os.environ.get(ENV_VAR):
        places.append(Path(os.environ[ENV_VAR]))
    try:
        configs = [load_data_config(place) for place in places]
    except DataConfigError as error:
        raise ValueError(f"{error}; pass --data-root") from None
    except OSError:
        raise ValueError("research-data.json is not readable; pass --data-root") from None
    roots = {Path(config.data_root) for config in configs if config is not None}
    if not roots:
        raise ValueError("no research data config was found; pass --data-root")
    if len(roots) > 1:
        raise ValueError("the research data configs name different data roots; pass --data-root")
    return roots.pop()


def _cut_segments(root: Path, problems: list[dict[str, str]]) -> dict[str, str]:
    """Each segment digest the backup's segmented cuts list, and the first manifest naming it.
    A manifest that cannot be read or does not hold together is a problem, never "no segments"."""
    from .cut_manifest_reader import CUT_MANIFEST_PATH, MAX_CUT_MANIFEST_BYTES
    from .dated_rows import CUT_VERSION, CUT_VERSION_V2
    from .dated_rows_segments import _checked_manifest
    from .research_data_backup import DataBackupError, _open_regular

    needed: dict[str, str] = {}
    try:
        cuts = sorted(os.listdir(root / "cuts"))
    except FileNotFoundError:
        return needed
    except OSError as error:
        problems.append({"path": "cuts", "problem": f"unreadable ({type(error).__name__})"})
        return needed
    for cut in cuts:
        name = f"cuts/{cut}/{CUT_MANIFEST_PATH}"
        try:
            with os.fdopen(_open_regular(root / name), "rb") as handle:
                data = handle.read(MAX_CUT_MANIFEST_BYTES + 1)
            if len(data) > MAX_CUT_MANIFEST_BYTES:
                raise ValueError("over 4 MiB")
            manifest = json.loads(data)
            version = manifest.get("version") if isinstance(manifest, dict) else None
            if version == CUT_VERSION_V2:
                for entry in _checked_manifest(data)["segments"]:
                    needed.setdefault(entry["sha256"], name)
            elif version != CUT_VERSION:
                raise ValueError("unknown version")
        except (FileNotFoundError, NotADirectoryError):
            # The manifest is written last: without one this is an unfinished cut. One the
            # backup did hold is already reported as ``file_missing``.
            continue
        except (OSError, ValueError, RecursionError, DataBackupError) as error:
            text = f"cut_manifest_unreadable ({type(error).__name__})"
            problems.append({"path": name, "problem": text})
    return needed


def _snapshot_segments(control_db: Path, problems: list[dict[str, str]]) -> set[str]:
    """Each segment digest the snapshots of a control database (read-only) keep their bytes in."""
    from .research_data_backup import DataBackupError, control_schema_version

    try:
        if control_schema_version(control_db) < 103:  # the table came with schema 103
            return set()
        uri = control_db.absolute().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            rows = connection.execute("SELECT DISTINCT file_sha256 FROM snapshot_external_files")
            return {str(row[0]) for row in rows}
        finally:
            connection.close()
    except (sqlite3.Error, DataBackupError) as error:
        text = f"control_db_unreadable ({type(error).__name__})"
        problems.append({"path": "control_db", "problem": text})
        return set()


def _restore_check(directory: Path, control_db: Path | None) -> dict[str, Any]:
    """``research_data_backup.restore_check``, then every segment a cut in the backup or a
    snapshot in the paired control database refers to: present, with the bytes its name says."""
    from .research_data_backup import restore_check
    from .segment_store import SegmentStore, SegmentStoreError

    result = restore_check(directory)
    problems = result["problems"]
    before = len(problems)
    needed = _cut_segments(directory, problems)
    if control_db is not None:
        for sha256 in _snapshot_segments(control_db, problems):
            needed.setdefault(sha256, "control_db")
    store, verified = SegmentStore(directory), 0
    for sha256, referrer in sorted(needed.items()):
        problem = None
        try:
            with store.open(sha256) as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != sha256:
                    problem = "segment_altered"
        except SegmentStoreError:
            problem = "segment_missing"
        except OSError as error:
            problem = f"segment_unreadable ({type(error).__name__})"
        if problem is None:
            verified += 1
            continue
        path = f"segments/{sha256[:2]}/{sha256}"
        problems.append({"path": path, "problem": problem, "referenced_by": referrer})
    result["segments"] = {"referenced": len(needed), "verified": verified}
    result["ok"] = result["ok"] and len(problems) == before
    return result


def _journal_head(journal: Path) -> str | None:
    """The log head the newest readable ingest journal entry with one reports."""
    head = None
    try:
        with journal.open("rb") as handle:
            for line in handle:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue  # damaged lines stay in a journal; recovery skips them too
                if isinstance(entry, dict) and isinstance(entry.get("log_head"), str):
                    head = entry["log_head"]
    except FileNotFoundError:
        return None
    return head


def _reindex_log(root: Path, connector: str) -> dict[str, Any]:
    """Rebuild one log's index, but only once the log itself has proved whole.

    ``rebuild_index`` resets the index before it reads the log, so a tampered log is refused
    first and its old index is left as it was. A log cut back to an earlier line still chains;
    the ingest journal shows that. It is read before the log, so a running ingest cannot look
    like a loss."""
    from .connector_kit import INGEST_JOURNAL
    from .dated_rows import GENESIS, DatedRowError
    from .dated_rows_index import Tail, _lines, rebuild_index

    path = root / "logs" / connector / "rows.jsonl"
    try:
        if not path.is_file():
            return {"ok": False, "problems": ["log_missing"]}
        expected = _journal_head(root / "custody" / connector / INGEST_JOURNAL)
        met = expected in (None, GENESIS)
        with path.open("rb") as handle:
            for line in _lines(handle, Tail(), seq=0, prev=GENESIS, offset=0):
                met = met or line.digest == expected
        if not met:
            return {"ok": False, "problems": ["log_lacks_the_ingest_journal_head"]}
        done = rebuild_index(path)
    except DatedRowError as error:
        return {"ok": False, "problems": [f"log_invalid: {error}"]}
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {"ok": False, "problems": [f"unreadable ({type(error).__name__})"]}
    return {
        "ok": True,
        "problems": [],
        "head_digest": done.log_head,
        "entry_count": done.log_entries,
        "torn_tail_bytes": done.torn_tail_bytes,
    }


def _reindex(root: Path, connectors: list[str]) -> dict[str, Any]:
    from .research_data_backup import DataBackupError

    if not root.is_dir():
        raise DataBackupError("the data root is not a directory")
    if not connectors and (root / "logs").is_dir():
        found = (root / "logs").iterdir()
        connectors = [p.name for p in found if (p / "rows.jsonl").exists()]
    results = {name: _reindex_log(root, name) for name in sorted(set(connectors))}
    return {"ok": all(r["ok"] for r in results.values()), "connectors": results}


def _run_local(arguments: argparse.Namespace) -> int:
    """Exit 0 when ok, 1 when the work or the check failed, 2 on arguments that cannot be used."""
    from .research_data_backup import _CONNECTOR, DataBackupError, backup

    action = arguments.research_action
    try:
        root = None if action == "restore-check" else _data_root(arguments)
        if action == "reindex" and not all(map(_CONNECTOR.fullmatch, arguments.connectors)):
            raise ValueError("a connector is a dotted lowercase id")
    except ValueError as error:
        print(json.dumps({"error": str(error)}, sort_keys=True), file=sys.stderr)
        return 2
    try:
        if action == "backup":
            result = backup(root, arguments.out, control_db=arguments.control_db)
        elif action == "reindex":
            result = _reindex(root, arguments.connectors)
        else:
            result = _restore_check(arguments.directory, arguments.control_db)
    except (DataBackupError, OSError) as error:
        text = str(error) if isinstance(error, DataBackupError) else type(error).__name__
        result = {"ok": False, "error": text}
    print(json.dumps(result, sort_keys=True, indent=1))
    return 0 if result["ok"] else 1


def run_research_owner(arguments: argparse.Namespace, transport_factory=None) -> int:
    if (arguments.command, arguments.research_action) in _LOCAL:
        return _run_local(arguments)
    from .agent_research_review import (
        LocalTransport,
        ReviewError,
        control_origin,
        error_payload,
        read_owner_header,
        transport_error,
    )
    from .owner_identity import IdentityError, resolve_identity

    try:
        method, path, body, decision = _call(arguments)
    except (AttributeError, ValueError, OSError) as error:
        print_message(
            error_line(
                {"error": f"Invalid arguments: {describe_error(error)}"},
                f"run `tessera {arguments.command} {arguments.research_action} --help`",
            )
        )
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
            timeout, limit = _response_bounds(method, path)
            try:
                with self.opener.open(request, timeout=timeout) as response:
                    return response.status, json.loads(response.read(limit))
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
        print_message(error_line(error_payload(error), review_hint(error)))
        return 1
    ok = 200 <= status < 300
    print(json.dumps(response if ok else {"status": status, "body": response}, sort_keys=True))
    if not ok:
        print_hint(status_hint(status))
    elif isinstance(response, dict):
        lists = [value for value in response.values() if isinstance(value, list)]
        if lists and not any(lists):
            interactive_hint(_EMPTY.get((arguments.command, arguments.research_action)))
    return 0 if ok else 1
