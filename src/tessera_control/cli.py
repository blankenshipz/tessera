"""Command-line entry point for local Tessera control-plane state and serving."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import sys
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import uvicorn

from . import exit_codes, maintenance_lock
from .api import create_app
from .cli_ux import (
    TesseraParser,
    add_examples,
    describe_error,
    error_line,
    guard,
    interactive_hint,
    print_failure,
    print_hint,
    print_message,
    review_hint,
    state_hint,
    status_hint,
)
from .deployment import serving_config
from .recovery import backup_state, restore_state
from .store import StoreError, initialize_state, migrate_state, require_sqlite_runtime
from .workspace import WorkspaceError
from .workspace_cli import add_workspace_commands, run_workspace


def _add_minikube_provisioning_command(subcommands: argparse._SubParsersAction) -> None:
    command = subcommands.add_parser(
        "minikube-provision", help="operator: plan, apply or inspect the local minikube profile"
    )
    mode = command.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="mutate only after human approval")
    mode.add_argument("--status", action="store_true", help="read explicit tessera-dev status")
    mode.add_argument(
        "--teardown", action="store_true", help="report retained-only teardown policy"
    )
    command.add_argument("--approved-plan", help="exact digest explicitly approved by a human")
    command.add_argument("--journal", type=Path, help="local path for sanitized operation result")


def _add_astra_setup_command(subcommands: argparse._SubParsersAction) -> None:
    """Register the deliberately separate Astra operator setup command family."""
    command = subcommands.add_parser("astra-setup", help="operator-only retained Kubernetes setup")
    actions = command.add_subparsers(dest="astra_setup_action", required=True)
    actions.add_parser("profiles", help="list setup profiles without host access")
    for name in ("validate", "discover", "plan"):
        action = actions.add_parser(name)
        action.add_argument("--target", required=True, choices=["docker-desktop-kubernetes-v1"])
        action.add_argument("--kubeconfig", required=True, type=Path)
        action.add_argument("--context", required=True, choices=["docker-desktop"])
        action.add_argument("--namespace", required=True)
        action.add_argument("--image", required=True)
        action.add_argument("--runtime-identity", required=True)
        if name in ("discover", "plan"):
            action.add_argument("--output", required=True, type=Path)
    apply = actions.add_parser("apply", help="apply only an exact approved setup plan")
    apply.add_argument("--plan", required=True, type=Path)
    apply.add_argument("--approved-plan", required=True)
    apply.add_argument("--journal", required=True, type=Path)
    status = actions.add_parser("status", help="read selected setup resource status")
    status.add_argument("--plan", required=True, type=Path)
    status.add_argument("--journal", type=Path)
    attach = actions.add_parser(
        "attach", help="report that execution attachment remains unavailable"
    )
    attach.add_argument("--plan", required=True, type=Path)
    export = actions.add_parser(
        "export-live-v2", help="export provider-v2 prerequisites; never run them"
    )
    export.add_argument("--plan", required=True, type=Path)
    export.add_argument("--output", required=True, type=Path)


def _add_astra_installation_command(subcommands: argparse._SubParsersAction) -> None:
    """Register a pure, offline Astra installation plan renderer."""
    command = subcommands.add_parser(
        "astra-installation", help="render an offline, non-applying Astra installation plan"
    )
    actions = command.add_subparsers(dest="astra_installation_action", required=True)
    plan = actions.add_parser("plan", help="render a deterministic offline plan")
    plan.add_argument("--mode", required=True, choices=["create", "observe", "adopt", "adapt"])
    plan.add_argument("--installation-name", required=True)
    plan.add_argument("--profile", required=True)
    plan.add_argument("--kubeconfig-reference-sha256", required=True)
    plan.add_argument("--context", required=True)
    plan.add_argument("--server", required=True)
    plan.add_argument("--ca-sha256", required=True)
    plan.add_argument("--cluster-uid", required=True)
    plan.add_argument("--namespace", required=True)
    plan.add_argument("--namespace-uid", required=True)
    plan.add_argument("--desired-spec-sha256")
    plan.add_argument("--approval-expires-at", required=True)
    plan.add_argument(
        "--credential-reference",
        action="append",
        default=[],
        metavar="KIND:REFERENCE",
        help="sanitized credential-lease or external-reference handle; never a value",
    )
    plan.add_argument(
        "--inspection-snapshot",
        type=Path,
        help="bounded offline-unverified inspection JSON; never queried or treated as live",
    )
    plan.add_argument("--observed-uid")
    plan.add_argument("--observed-spec-sha256")
    plan.add_argument("--observed-at")
    inspect = actions.add_parser("inspect-live", help="run bounded read-only live inspection")
    inspect.add_argument("--kubeconfig", required=True, type=Path)
    inspect.add_argument("--context", required=True)
    inspect.add_argument("--installation-name", required=True)
    inspect.add_argument("--profile", required=True)
    inspect.add_argument("--namespace", required=True)
    inspect.add_argument("--installation-resource", required=True)
    inspect.add_argument("--resource", action="append", default=[])
    revalidate = actions.add_parser(
        "revalidate-live", help="re-read and fence a plan; never applies or enables mutation"
    )
    revalidate.add_argument("--plan", required=True, type=Path)
    revalidate.add_argument("--kubeconfig", required=True, type=Path)
    revalidate.add_argument("--context", required=True)
    revalidate.add_argument("--installation-resource", required=True)
    revalidate.add_argument("--resource", action="append", default=[])


def _add_astra_namespace_command(subcommands: argparse._SubParsersAction) -> None:
    """Namespace-only operator path; it never installs a control plane."""
    command = subcommands.add_parser(
        "astra-namespace",
        help="inspect/use or explicitly create one dedicated Namespace; never install Astra",
        description="Namespace-only operator path; never install Astra or a control plane here.",
    )
    actions = command.add_subparsers(dest="astra_namespace_action", required=True)
    inspect = actions.add_parser("inspect-existing", help="read one existing namespace; no writes")
    inspect.add_argument("--kubeconfig", required=True, type=Path)
    inspect.add_argument("--context", required=True)
    inspect.add_argument("--namespace", required=True)
    for name in ("plan-use-existing", "plan-create"):
        action = actions.add_parser(name)
        action.add_argument("--kubeconfig", required=True, type=Path)
        action.add_argument("--context", required=True)
        action.add_argument("--namespace", required=True)
        action.add_argument("--approval-expires-at", required=True)
        if name == "plan-create":
            action.add_argument("--installation", required=True)
            action.add_argument("--operation", required=True)
    for name in ("create", "status", "reconcile"):
        action = actions.add_parser(name)
        action.add_argument("--plan", required=True, type=Path)
        action.add_argument("--kubeconfig", required=True, type=Path)
        action.add_argument("--context", required=True)
        action.add_argument("--receipt", type=Path)
        if name == "create":
            action.add_argument(
                "--approved-plan", required=True, help="exact human-approved plan digest"
            )
            action.add_argument(
                "--receipt-output",
                type=Path,
                help="new private file for the UID/resourceVersion creation receipt",
            )


def _add_campaign_commands(subcommands: argparse._SubParsersAction) -> None:
    """Campaign client commands (ADR 0038): JSON out; approval stays a human, labelled act."""
    command = subcommands.add_parser(
        "campaign", help="submit, approve, read or cancel campaigns over the control API"
    )
    add_examples(
        command,
        "tessera campaign list --project-id PROJECT --owner-header STATE_DIR/owner.header",
        "tessera campaign submit --project-id PROJECT --spec spec.json \\",
        "    --idempotency-key submit-1 --owner-header STATE_DIR/owner.header",
        "tessera campaign report --campaign-id CAMPAIGN --owner-header STATE_DIR/owner.header",
    )
    actions = command.add_subparsers(dest="campaign_action", required=True)

    def common(
        sub: argparse.ArgumentParser,
        *,
        mutating: bool,
        label: bool = False,
        optional_key: bool = False,
    ) -> None:
        sub.add_argument("--owner-header", type=Path, required=True)
        sub.add_argument("--control-url", default="http://127.0.0.1:8765")
        if mutating:
            sub.add_argument(
                "--idempotency-key",
                required=not optional_key,
                help="reuse only to retry the identical request; a batch must use one per call"
                + (" (default: a fresh random key)" if optional_key else ""),
            )
        if label:
            sub.add_argument(
                "--automation-label",
                help="marks this decision as automation (X-Tessera-Automation); never authority "
                "(default: $TESSERA_AUTOMATION_LABEL or tessera-cli:campaign-<action>)",
            )
        sub.add_argument(
            "--delegation-ref",
            help="the owner delegation this runs under (X-Tessera-Delegation; default: "
            "$TESSERA_DELEGATION_REF); a label, never authority",
        )

    submit = actions.add_parser("submit", help="submit a campaign spec; grants nothing")
    submit.add_argument("--project-id", required=True)
    submit.add_argument("--spec", type=Path, required=True, help="campaign spec JSON file")
    common(submit, mutating=True)
    approve = actions.add_parser("approve", help="human approval of one exact spec digest")
    approve.add_argument("--campaign-id", required=True)
    approve.add_argument(
        "--expected-revision",
        type=int,
        help="default: the campaign's current revision, read just before approving",
    )
    approve.add_argument("--expected-spec-digest", required=True)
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
    common(approve, mutating=True, label=True, optional_key=True)
    launch = actions.add_parser(
        "launch",
        help="submit with one agent credential and ask a delegated approval with another; "
        "refuses the owner credential (ADR 0272)",
    )
    launch.add_argument("--project-id", required=True)
    launch.add_argument("--spec", type=Path, required=True, help="campaign spec JSON file")
    launch.add_argument("--delegation-id", required=True, help="the owner-signed delegation")
    launch.add_argument(
        "--submit-header", type=Path, required=True, help="the submitting agent's header file"
    )
    launch.add_argument(
        "--approve-header",
        type=Path,
        required=True,
        help="a different agent's header file, enrolled with campaign:decide_delegated",
    )
    launch.add_argument("--agent-destination", help="X-Agent-Destination for enrolled agents")
    launch.add_argument("--control-url", default="http://127.0.0.1:8765")
    launch.add_argument(
        "--idempotency-key", help="reuse only to retry the same launch (default: a fresh key)"
    )
    get = actions.add_parser("get", help="read one campaign: status, revision and spec digest")
    get.add_argument("--campaign-id", required=True)
    common(get, mutating=False)
    listing = actions.add_parser("list", help="list a project's campaigns, newest first")
    listing.add_argument("--project-id", required=True)
    listing.add_argument("--offset", type=int, default=0)
    listing.add_argument("--limit", type=int, default=50)
    common(listing, mutating=False)
    cancel = actions.add_parser("cancel", help="reduce-only: stop further spend and reconcile")
    cancel.add_argument("--campaign-id", required=True)
    cancel.add_argument("--expected-revision", type=int, required=True)
    cancel.add_argument("--reason", required=True)
    common(cancel, mutating=True)
    digests = actions.add_parser(
        "preapproval-digests",
        help="offline, read-only: the review digests an approve body would pre-approve",
    )
    digests.add_argument("--state-dir", required=True, type=Path)
    digests.add_argument("--salad-campaign-profiles", required=True, type=Path)
    digests.add_argument("--campaign-id", required=True)
    digests.add_argument("--stage-key")
    verify = actions.add_parser(
        "verify-metrics",
        help="offline, read-only: would succeeded stage attempts still succeed under ADR 0239",
    )
    verify.add_argument("--state-dir", required=True, type=Path)
    verify.add_argument("--campaign", action="append", help="limit to one campaign (repeatable)")
    verify.add_argument("--overlay", type=Path, help="in-memory metric overlay JSON; never stored")
    report = actions.add_parser(
        "report",
        help="plain-words report of one campaign or a time window (no internal ids unless asked)",
    )
    report.add_argument("--campaign-id", help="one campaign; or give --project-id with a window")
    report.add_argument("--project-id", help="every campaign created in --since .. --until")
    report.add_argument("--since", help="ISO-8601 UTC start (inclusive)")
    report.add_argument("--until", help="ISO-8601 UTC end (exclusive)")
    report.add_argument("--limit", type=int, default=100)
    report.add_argument("--detail", action="store_true", help="include ids and digests")
    report.add_argument("--format", choices=("text", "json"), default="text")
    common(report, mutating=False)
    receipt = actions.add_parser("receipt", help="terminal campaign receipt")
    receipt.add_argument("--campaign-id", required=True)
    common(receipt, mutating=False)
    limits = actions.add_parser(
        "limits",
        help="read-only: every concurrency layer, which one binds, what is in flight (ADR 0254)",
    )
    limits.add_argument("--campaign-id", required=True)
    common(limits, mutating=False)
    set_limit = actions.add_parser(
        "set-limit",
        help="raise or lower the campaign's concurrency limit (a person's limit: person only)",
    )
    set_limit.add_argument("--campaign-id", required=True)
    set_limit.add_argument("--max-concurrent-stages", type=int, required=True)
    set_limit.add_argument(
        "--expected-revision",
        type=int,
        help="default: the campaign's current revision, read just before the change",
    )
    set_limit.add_argument("--reason", required=True)
    common(set_limit, mutating=True, optional_key=True)
    recover = actions.add_parser(
        "reconcile-completion-cancels",
        help="recover Salad attempts a completion shutdown cancel failed (verified pass, "
        "custody digests re-hashed); idempotent and audited, never charges",
    )
    recover.add_argument(
        "--campaign-id",
        required=True,
        action="append",
        help="a finished campaign to recover; repeat for several (never a warehouse walk)",
    )
    recover.add_argument(
        "--reason",
        default="Salad completion shutdown cancel recorded as success",
        help="recorded on the audit event and the admitted attempt's resolution",
    )
    recover.add_argument(
        "--dry-run", action="store_true", help="list each attempt's verdict; change nothing"
    )
    common(recover, mutating=True, label=True, optional_key=True)
    rejudge = actions.add_parser(
        "rejudge-late-outputs",
        help="re-judge Salad outputs stored late only because the run's own completion stop "
        "fenced its grant (explicit rule; owner only); grants, leases and settles nothing",
    )
    rejudge.add_argument(
        "--campaign-id",
        required=True,
        action="append",
        help="a campaign with late outputs; repeat for several (never a warehouse walk)",
    )
    rejudge.add_argument(
        "--reason",
        default="Salad completion stop fenced the grant before the run's outputs were uploaded",
        help="recorded on the audit events",
    )
    rejudge.add_argument(
        "--dry-run", action="store_true", help="list each attempt's verdict; change nothing"
    )
    common(rejudge, mutating=True, label=True, optional_key=True)
    unclaimed = actions.add_parser(
        "reconcile-unclaimed-attempts",
        help="ask the runner to unwind unknown attempts that provably claimed no provider "
        "create (settled 0, hold released, stage retried under its own caps); audited, "
        "idempotent, never charges",
    )
    unclaimed.add_argument(
        "--campaign-id",
        required=True,
        action="append",
        help="a campaign with unknown attempts; repeat for several (never a warehouse walk)",
    )
    unclaimed.add_argument(
        "--reason",
        default="unknown attempt provably claimed no provider create",
        help="recorded on the audit event",
    )
    unclaimed.add_argument(
        "--dry-run", action="store_true", help="list each unknown attempt's verdict; change nothing"
    )
    common(unclaimed, mutating=True, label=True, optional_key=True)
    retryable = actions.add_parser(
        "reconcile-retryable",
        help="a person's reconcile of an unknown Salad attempt as retryable infrastructure: "
        "settled at the guardian's bound (never an amount you name), refused unless the "
        "guardian closed the frame and no output was kept; the stage retries within "
        "retry.infra_retries",
    )
    retryable.add_argument("--grant-id", required=True)
    retryable.add_argument("--expected-revision", type=int, required=True)
    retryable.add_argument(
        "--dry-run",
        action="store_true",
        help="ADR 0294: report whether the reconcile would apply, its amount and basis; "
        "change nothing",
    )
    common(retryable, mutating=True)
    group_state = actions.add_parser(
        "salad-group-state",
        help="read-only: the Salad provider's read of one attempt's container group (exists, "
        "stopped, absent or unreadable; instance count, provider status, read time, identity "
        "used), made by the guardian that holds it; changes nothing, receipted",
    )
    group_state.add_argument("--attempt-id", required=True, help="the campaign attempt id")
    common(group_state, mutating=True, optional_key=True)
    replay = actions.add_parser(
        "replay-bookkeeping",
        help="ADR 0237: one more try of a verified run's held bookkeeping step past its "
        "automatic replays; audited, grants nothing new, settles and frees nothing",
    )
    replay.add_argument("--campaign-id", required=True)
    replay.add_argument("--stage-key", required=True)
    replay.add_argument("--attempt", type=int, required=True)
    replay.add_argument("--reason", required=True)
    common(replay, mutating=True)
    end_hung = actions.add_parser(
        "end-hung-live-check",
        help="ADR 0281: end a fenced live check 30 minutes past its predicted clear time; the "
        "attempt becomes unknown and the existing reconcile settles it; confirms no stop, "
        "releases no money; audited, idempotent",
    )
    end_hung.add_argument("--campaign-id", required=True)
    end_hung.add_argument("--stage-key", required=True)
    end_hung.add_argument("--attempt", type=int, required=True)
    end_hung.add_argument("--reason", required=True)
    common(end_hung, mutating=True)
    remeasure = actions.add_parser(
        "re-measure",
        help="ADR 0253: re-derive a settled metrics_incomplete attempt from its already-stored "
        "metrics file; audited, idempotent, grants nothing new, spend unchanged",
    )
    remeasure.add_argument("--campaign-id", required=True)
    remeasure.add_argument("--stage-key", required=True)
    remeasure.add_argument("--attempt", type=int, required=True)
    remeasure.add_argument("--reason", required=True)
    remeasure.add_argument("--artifact-sha256", required=True)
    common(remeasure, mutating=True)
    _add_standing_commands(actions, common)
    from .campaign_failure_table import add_failure_table_parser

    add_failure_table_parser(actions, common)
    fetch_outputs = actions.add_parser(
        "fetch-outputs",
        help="read-only: copy released stage outputs to a directory, three-way hash checked",
    )
    fetch_outputs.add_argument("--campaign-id", required=True)
    fetch_outputs.add_argument("--out", type=Path, required=True, help="target directory")
    fetch_outputs.add_argument("--stage", help="only this stage key")
    common(fetch_outputs, mutating=False)
    preflight = actions.add_parser(
        "preflight-spec",
        help="read-only: the preflight campaign spec derived from a campaign's stored spec, and "
        "whether a succeeded preflight already binds to it",
    )
    preflight.add_argument("--campaign-id", required=True)
    preflight.add_argument(
        "--out", type=Path, help="write the derived spec here, ready for `campaign submit`"
    )
    common(preflight, mutating=False)
    from .campaign_rehearse import add_rehearse_parser

    add_rehearse_parser(actions)
    from .campaign_ops_cli import add_campaign_ops_parsers

    add_campaign_ops_parsers(actions, common)


def _add_standing_commands(actions, common) -> None:
    """`campaign standing ...` (ADR 0042): human-created, capped, revocable templates."""
    standing = actions.add_parser("standing", help="standing approvals for scheduled starts")
    verbs = standing.add_subparsers(dest="standing_action", required=True)
    create = verbs.add_parser("create", help="create a standing approval (human decision)")
    create.add_argument("--project-id", required=True)
    create.add_argument("--spec", type=Path, required=True)
    create.add_argument("--expected-spec-digest", required=True)
    create.add_argument("--per-start-budget-cents", type=int, required=True)
    create.add_argument("--max-starts", type=int, required=True)
    create.add_argument("--max-total-budget-cents", type=int, required=True)
    create.add_argument("--not-after", required=True)
    create.add_argument("--not-before")
    create.add_argument("--min-interval-seconds", type=int)
    create.add_argument("--max-concurrent", type=int, default=1)
    create.add_argument("--trigger", choices=("schedule", "follow_on"), default="schedule")
    create.add_argument("--follow-on")
    create.add_argument("--retry-max", type=int, default=0)
    create.add_argument("--retry-on", choices=("failed", "failed_or_stopped"), default="failed")
    common(create, mutating=True, label=True)
    for verb in ("list", "show"):
        sub = verbs.add_parser(verb)
        sub.add_argument("--project-id", required=True)
        if verb == "show":
            sub.add_argument("--id", required=True)
        else:
            sub.add_argument("--offset", type=int, default=0)
            sub.add_argument("--limit", type=int, default=50)
        common(sub, mutating=False)
    revoke = verbs.add_parser("revoke", help="stop all new starts from a standing approval")
    revoke.add_argument("--project-id", required=True)
    revoke.add_argument("--id", required=True)
    revoke.add_argument("--expected-revision", type=int, required=True)
    revoke.add_argument("--reason", required=True)
    revoke.add_argument("--cancel-running", action="store_true")
    revoke.add_argument("--automation-label", help="X-Tessera-Automation label (owner credential)")
    common(revoke, mutating=True)


_READ_ONLY_CAMPAIGN_ACTIONS = frozenset(
    {
        "get",
        "list",
        "report",
        "receipt",
        "limits",
        "failure-table",
        "preflight-spec",
        "fetch-outputs",
    }
)
_READ_ONLY_STANDING_ACTIONS = frozenset({"list", "show"})


def _standing_call(arguments, project: str, key):
    """Build the (method, path, body, key) call for a `campaign standing` verb."""
    from urllib.parse import quote

    from .agent_research_review import ReviewError
    from .campaign_standing import CreateStandingApproval, RevokeStandingApproval

    action = arguments.standing_action
    base = f"/projects/{project}/standing-approvals"
    if action == "create":
        try:
            spec = json.loads(arguments.spec.read_text(encoding="utf-8"))
            body = CreateStandingApproval(
                spec=spec,
                expected_spec_digest=arguments.expected_spec_digest,
                per_start_budget_cap_cents=arguments.per_start_budget_cents,
                max_starts=arguments.max_starts,
                max_total_budget_cents=arguments.max_total_budget_cents,
                min_interval_seconds=arguments.min_interval_seconds,
                max_concurrent=arguments.max_concurrent,
                not_before=arguments.not_before,
                not_after=arguments.not_after,
                trigger=arguments.trigger,
                follow_on_standing_approval_id=arguments.follow_on,
                retry_max=arguments.retry_max,
                retry_on=arguments.retry_on,
            ).model_dump(mode="json")
        except (OSError, ValueError) as error:
            raise ReviewError(f"Invalid standing approval: {type(error).__name__}") from None
        return ("POST", base, body, key)
    if action == "list":
        query = f"?offset={int(arguments.offset)}&limit={int(arguments.limit)}"
        return ("GET", base + query, None, None)
    standing = quote(arguments.id, safe="")
    if action == "show":
        return ("GET", f"{base}/{standing}", None, None)
    body = RevokeStandingApproval(
        expected_revision=arguments.expected_revision, reason=arguments.reason
    ).model_dump(mode="json")
    return ("POST", f"{base}/{standing}/revoke", body, key)


def _cancel_running(transport, response: dict, key: str) -> list[dict]:
    """Ordinary, separate cancels for the campaigns a revoke listed."""
    from urllib.parse import quote

    outcomes = []
    for campaign_id in response.get("running_campaign_ids", []):
        path = f"/campaigns/{quote(campaign_id, safe='')}"
        status, current = transport("GET", path, None, None)
        if not 200 <= status < 300 or not isinstance(current, dict):
            outcomes.append({"campaign_id": campaign_id, "cancel_status": status})
            continue
        body = {"expected_revision": current["revision"], "reason": "standing approval revoked"}
        status, _ = transport("POST", path + "/cancel", body, f"{key}-cancel-{campaign_id}"[:200])
        outcomes.append({"campaign_id": campaign_id, "cancel_status": status})
    return outcomes


def _reconcile_completion_cancels(
    arguments: argparse.Namespace,
    transport,
    key,
    *,
    listing: str = "/completion-cancels",
    action: str = "/reconcile-completion-cancels",
    prefix: str = "completion-cancels-",
) -> int:
    """One call per named campaign: the dry-run read, or the idempotent recovery POST (also
    ``reconcile-unclaimed-attempts``, which has the same shape)."""
    from urllib.parse import quote

    if not arguments.dry_run and not key:
        key = prefix + uuid.uuid4().hex
        print(f"idempotency-key: {key}", file=sys.stderr)
    results, ok = [], True
    for campaign_id in dict.fromkeys(arguments.campaign_id):
        path = f"/campaigns/{quote(campaign_id, safe='')}"
        if arguments.dry_run:
            status, response = transport("GET", path + listing, None, None)
        else:
            body = {"reason": arguments.reason, "dry_run": False}
            call_key = f"{key}-{campaign_id}"[:200]
            status, response = transport("POST", path + action, body, call_key)
        ok = ok and 200 <= status < 300
        results.append({"campaign_id": campaign_id, "status": status, "body": response})
    print(json.dumps({"results": results}, sort_keys=True))
    return 0 if ok else 1


def run_campaign(arguments: argparse.Namespace, transport_factory=None) -> int:
    from urllib.parse import quote

    from .agent_research_review import (
        LocalTransport,
        ReviewError,
        control_origin,
        error_payload,
        read_owner_header,
        transport_error,
        transport_timeout,
    )
    from .campaign_models import (
        ApproveCampaign,
        CancelCampaign,
        SubmitCampaign,
        approve_payload,
    )
    from .campaign_salad_retry_default import request_payload

    if arguments.campaign_action == "rehearse":
        from .campaign_rehearse import run as run_rehearse

        return run_rehearse(arguments)
    if arguments.campaign_action == "launch":
        # Never the owner credential and never an owner label: its own client (ADR 0272).
        from .delegated_launch import run_launch

        return run_launch(arguments)
    if arguments.campaign_action == "verify-metrics":
        from .campaign_metric_backfill import run_verify_metrics

        return run_verify_metrics(arguments)
    if arguments.campaign_action == "preapproval-digests":
        from .campaign_preapproval import preview_for_campaign

        try:
            found = preview_for_campaign(
                arguments.state_dir,
                arguments.salad_campaign_profiles,
                arguments.campaign_id,
                arguments.stage_key,
            )
        except (OSError, ValueError) as error:
            print(json.dumps({"error": str(error)[:200]}))
            print_hint(state_hint(arguments.state_dir))
            return 1
        print(json.dumps({"preapprovals": found}, indent=2, sort_keys=True))
        return 0

    from .campaign_ops_cli import CAMPAIGN_OPS, READ_ONLY_CAMPAIGN_OPS, campaign_ops_call
    from .owner_identity import IdentityError, resolve_identity

    # Only decision requests carry (and validate) the identity; a read grants nothing, so a bad
    # label in the environment must not block `get`, `list`, `report`, `receipt` or standing reads.
    read_only = (
        arguments.campaign_action in _READ_ONLY_CAMPAIGN_ACTIONS | READ_ONLY_CAMPAIGN_OPS
        or (
            arguments.campaign_action == "standing"
            and arguments.standing_action in _READ_ONLY_STANDING_ACTIONS
        )
    )
    try:
        identity = (
            None
            if read_only
            else resolve_identity(arguments, "campaign-" + str(arguments.campaign_action))
        )
    except IdentityError as error:
        print(json.dumps({"error": str(error)}, sort_keys=True), file=sys.stderr)
        return 2

    class CampaignTransport(LocalTransport):
        """Like the proposal transport, but relays control denial bodies; carries the identity."""

        def __call__(self, method, path, body=None, key=None):
            import urllib.error
            import urllib.request

            headers = self.request_headers(key)
            data = json.dumps(body).encode() if body is not None else None
            request = urllib.request.Request(
                self.origin + path, data=data, headers=headers, method=method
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

        def fetch_bytes(self, path, limit=1 << 30):
            """GET raw bytes: (status, X-Tessera-Artifact-Sha256 or None, bytes or None)."""
            import urllib.error
            import urllib.request

            request = urllib.request.Request(
                self.origin + path, headers=self.request_headers(None), method="GET"
            )
            timeout = 300
            try:
                with self.opener.open(request, timeout=timeout) as response:
                    content = response.read(limit + 1)
                    if len(content) > limit:
                        return response.status, None, None
                    return (
                        response.status,
                        response.headers.get("X-Tessera-Artifact-Sha256"),
                        (content),
                    )
            except urllib.error.HTTPError as error:
                return error.code, None, None
            except Exception as error:
                raise transport_error(error, timeout=timeout, mutating=False) from None

    try:
        origin = control_origin(arguments.control_url)
        transport = (transport_factory or CampaignTransport)(
            origin, read_owner_header(arguments.owner_header)
        )
        if isinstance(transport, LocalTransport):
            transport.identity = identity
        action = arguments.campaign_action
        key = getattr(arguments, "idempotency_key", None)
        if action == "failure-table":
            from .campaign_failure_table import run_failure_table

            return run_failure_table(arguments, transport)
        if action == "fetch-outputs":
            from .campaign_fetch_outputs import run_fetch_outputs

            return run_fetch_outputs(arguments, transport)
        if action == "reconcile-completion-cancels":
            # Its --campaign-id is a repeatable list; it quotes each id itself.
            return _reconcile_completion_cancels(arguments, transport, key)
        if action == "rejudge-late-outputs":
            return _reconcile_completion_cancels(
                arguments,
                transport,
                key,
                listing="/late-outputs",
                action="/rejudge-late-outputs",
                prefix="rejudge-late-outputs-",
            )
        if action == "reconcile-unclaimed-attempts":
            return _reconcile_completion_cancels(
                arguments,
                transport,
                key,
                listing="/unclaimed-attempts",
                action="/reconcile-unclaimed-attempts",
                prefix="unclaimed-attempts-",
            )
        project = quote(getattr(arguments, "project_id", "") or "", safe="")
        campaign = quote(getattr(arguments, "campaign_id", "") or "", safe="")
        if action == "standing":
            call = _standing_call(arguments, project, key)
        elif action in CAMPAIGN_OPS:
            call = campaign_ops_call(arguments, transport, key)
        elif action == "submit":
            try:
                spec = json.loads(arguments.spec.read_text(encoding="utf-8"))
                body = request_payload(SubmitCampaign(spec=spec))
            except (OSError, ValueError) as error:
                raise ReviewError(
                    f"Invalid campaign spec: {type(error).__name__} ({describe_error(error)})"
                ) from None
            call = ("POST", f"/projects/{project}/campaigns", body, key)
        elif action == "approve":
            if not key:
                # A fresh key per call, so a batch can never replay one campaign's approval.
                key = "approve-" + uuid.uuid4().hex
                print(f"idempotency-key: {key}", file=sys.stderr)
            revision = arguments.expected_revision
            if revision is None:
                read_status, current = transport("GET", f"/campaigns/{campaign}", None, None)
                if not (200 <= read_status < 300 and isinstance(current, dict)):
                    raise ReviewError("Could not read the campaign's current revision")
                revision = current["revision"]
            body = ApproveCampaign(
                expected_revision=revision,
                expected_spec_digest=arguments.expected_spec_digest,
                review_delegation_id=arguments.review_delegation_id,
                no_review_delegation=getattr(arguments, "no_review_delegation", False),
            )
            body = approve_payload(body)
            call = ("POST", f"/campaigns/{campaign}/approve", body, key)
        elif action == "reconcile-retryable":
            grant = quote(arguments.grant_id, safe="")
            body = {"expected_revision": arguments.expected_revision}
            if arguments.dry_run:
                body["dry_run"] = True
            call = ("POST", f"/execution-grants/{grant}/reconcile-retryable-salad", body, key)
        elif action == "salad-group-state":
            if not key:
                # A fresh key per call: every call is a fresh guardian read (and receipt).
                key = "salad-group-state-" + uuid.uuid4().hex
            attempt = quote(arguments.attempt_id, safe="")
            call = ("POST", f"/campaign-attempts/{attempt}/salad-group-state", {}, key)
        elif action == "replay-bookkeeping":
            body = {
                "stage_key": arguments.stage_key,
                "attempt": arguments.attempt,
                "reason": arguments.reason,
            }
            call = ("POST", f"/campaigns/{campaign}/replay-bookkeeping", body, key)
        elif action == "end-hung-live-check":
            body = {"attempt": arguments.attempt, "reason": arguments.reason}
            stage = quote(arguments.stage_key, safe="")
            call = ("POST", f"/campaigns/{campaign}/stages/{stage}/end-hung-live-check", body, key)
        elif action == "re-measure":
            body = {
                "stage_key": arguments.stage_key,
                "attempt": arguments.attempt,
                "reason": arguments.reason,
                "artifact_sha256": arguments.artifact_sha256,
            }
            call = ("POST", f"/campaigns/{campaign}/re-measure", body, key)
        elif action == "cancel":
            body = CancelCampaign(
                expected_revision=arguments.expected_revision, reason=arguments.reason
            ).model_dump(mode="json")
            call = ("POST", f"/campaigns/{campaign}/cancel", body, key)
        elif action == "get":
            call = ("GET", f"/campaigns/{campaign}", None, None)
        elif action == "receipt":
            call = ("GET", f"/campaigns/{campaign}/receipt", None, None)
        elif action == "limits":
            call = ("GET", f"/campaigns/{campaign}/concurrency-limits", None, None)
        elif action == "set-limit":
            if not key:
                key = "concurrency-limit-" + uuid.uuid4().hex
                print(f"idempotency-key: {key}", file=sys.stderr)
            revision = arguments.expected_revision
            if revision is None:
                read_status, current = transport("GET", f"/campaigns/{campaign}", None, None)
                if not (200 <= read_status < 300 and isinstance(current, dict)):
                    raise ReviewError("Could not read the campaign's current revision")
                revision = current["revision"]
            body = {
                "expected_revision": revision,
                "max_concurrent_stages": arguments.max_concurrent_stages,
                "reason": arguments.reason,
            }
            call = ("POST", f"/campaigns/{campaign}/concurrency-limit", body, key)
        elif action == "preflight-spec":
            call = ("GET", f"/campaigns/{campaign}/preflight", None, None)
        elif action == "report":
            flag = "true" if arguments.detail else "false"
            if arguments.campaign_id and not (arguments.since or arguments.until):
                call = ("GET", f"/campaigns/{campaign}/report?detail={flag}", None, None)
            elif arguments.project_id and arguments.since and arguments.until and not campaign:
                since = quote(arguments.since, safe="")
                until = quote(arguments.until, safe="")
                query = f"since={since}&until={until}&limit={int(arguments.limit)}&detail={flag}"
                call = ("GET", f"/projects/{project}/campaign-report?{query}", None, None)
            else:
                raise ValueError("report needs --campaign-id, or --project-id with --since/--until")
        else:
            query = f"?offset={int(arguments.offset)}&limit={int(arguments.limit)}"
            call = ("GET", f"/projects/{project}/campaigns{query}", None, None)
        status, response = transport(*call)
        if (
            action == "standing"
            and arguments.standing_action == "revoke"
            and arguments.cancel_running
            and 200 <= status < 300
            and isinstance(response, dict)
        ):
            response = {**response, "cancelled": _cancel_running(transport, response, key)}
    except ReviewError as error:
        print_message(error_line(error_payload(error), review_hint(error)))
        return 1
    except ValueError as error:
        print_message(
            error_line(
                {"error": f"Invalid arguments: {type(error).__name__}"}, describe_error(error)
            )
        )
        return 2
    ok = 200 <= status < 300
    if ok and action == "preflight-spec" and arguments.out and isinstance(response, dict):
        try:
            arguments.out.write_text(
                json.dumps(response["spec"], indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
        except (OSError, KeyError) as error:
            print(json.dumps({"error": f"Could not write spec: {type(error).__name__}"}))
            return 1
        response = {key: value for key, value in response.items() if key != "spec"}
        response["spec_written_to"] = str(arguments.out)
    if ok and action == "report" and arguments.format == "text" and isinstance(response, dict):
        print(response.get("text", ""))
        return 0
    print(json.dumps(response if ok else {"status": status, "body": response}, sort_keys=True))
    if not ok:
        print_hint(status_hint(status))
    elif action == "list" and isinstance(response, dict) and response.get("campaigns") == []:
        interactive_hint(
            "no campaigns here; submit one with `tessera campaign submit --help`"
            if not arguments.offset
            else "no campaigns at this --offset; use a smaller one"
        )
    return 0 if ok else 1


def _port(value: str) -> int:
    # A type, not ``choices``: argparse would list all 65,535 of them in the error.
    if value.isascii() and value.isdigit() and 1 <= int(value) <= 65_535:
        return int(value)
    raise argparse.ArgumentTypeError("must be a port number from 1 to 65535")


def parser() -> argparse.ArgumentParser:
    from .agent_sandbox_cli import add_agent_sandbox_commands
    from .connection_tunnel import add_connection_tunnel_command

    command = TesseraParser(
        prog="tessera",
        description="Tessera control service, campaigns and operator tools.",
    )
    add_examples(
        command,
        "tessera init --state-dir STATE_DIR",
        "tessera serve --state-dir STATE_DIR --port 8765",
        "tessera status --project-id PROJECT --owner-header STATE_DIR/owner.header",
        "tessera campaign --help",
        "tessera deploy-check --state-dir STATE_DIR",
    )
    subcommands = command.add_subparsers(dest="command", required=True)
    add_agent_sandbox_commands(subcommands)
    add_connection_tunnel_command(subcommands)
    from .agent_research_review import add_agent_proposal_commands

    add_agent_proposal_commands(subcommands)
    _add_campaign_commands(subcommands)
    from .salad_trueup_cli import add_commands as _add_salad_trueup_commands

    _add_salad_trueup_commands(subcommands)
    from .status_cli import add_status_command

    add_status_command(subcommands)
    from .research_owner_cli import add_research_owner_commands

    add_research_owner_commands(subcommands)
    from .approval_delegations_cli import add_delegations_commands

    add_delegations_commands(subcommands)
    from .owner_ops_cli import add_owner_commands

    add_owner_commands(subcommands)
    from .fidelity_cascade_cli import add_fidelity_cascade_commands

    add_fidelity_cascade_commands(subcommands)
    from .adaptive_series_cli import add_adaptive_series_commands

    add_adaptive_series_commands(subcommands)
    from .trading_plugins import add_trading_cli

    add_trading_cli(subcommands)
    from .module_plugins import add_module_cli

    add_module_cli(subcommands)
    from .authority_cli import add_authority_commands

    add_authority_commands(subcommands)
    from .provider_registration_cli import add_parser as add_providers_command

    add_providers_command(subcommands)
    from .deploy_check_cli import add_parser as add_deploy_check_command

    add_deploy_check_command(subcommands)
    from .deploy_request_cli import add_parser as add_deploy_request_command

    add_deploy_request_command(subcommands)
    from tessera_agent.agent_run_cli import add_parser as add_agent_run_command
    from tessera_agent.reasoning_install_cli import add_parser as add_reasoning_command

    add_reasoning_command(subcommands)
    add_agent_run_command(subcommands)
    from .agent_talk_cli import add_parser as add_agent_talk_command

    add_agent_talk_command(subcommands)
    from .deploy_upgrade_cli import add_parser as add_deploy_upgrade_command

    add_deploy_upgrade_command(subcommands)
    from .deploy_upgrade_cli import add_rollback_parser

    add_rollback_parser(subcommands)
    from .focused_tests_cli import add_dev_commands

    add_dev_commands(subcommands)
    from .provider_trust_cli import add_provider_trust_commands

    add_provider_trust_commands(subcommands)
    from .smoke_credentials_cli import add_dev_commands

    add_dev_commands(subcommands)
    from .tool_manifest_cli import add_parser as add_mcp_command

    add_mcp_command(subcommands)
    from .mcp_connectors_cli import add_parser as add_mcp_connectors_command

    add_mcp_connectors_command(subcommands)
    from .live_check_cli import add_api_parser

    add_api_parser(subcommands)
    from .db_cli import add_db_commands

    add_db_commands(subcommands)
    from .credential_reenroll import add_parser as add_credentials_command

    add_credentials_command(subcommands)
    from .storage_cli import add_parser as add_storage_command

    add_storage_command(subcommands)
    add_workspace_commands(subcommands)
    _add_minikube_provisioning_command(subcommands)
    _add_astra_setup_command(subcommands)
    _add_astra_installation_command(subcommands)
    _add_astra_namespace_command(subcommands)
    initialize = subcommands.add_parser(
        "init", help="create a new control state directory with its database and owner header"
    )
    add_examples(initialize, "tessera init --state-dir STATE_DIR")
    initialize.add_argument(
        "--state-dir", required=True, type=Path, help="directory to create; must not exist yet"
    )
    migrate = subcommands.add_parser(
        "migrate", help="bring a stopped control database to this release's schema"
    )
    add_examples(
        migrate,
        "tessera backup --state-dir STATE_DIR --output BACKUP_DIR",
        "tessera migrate --state-dir STATE_DIR",
    )
    migrate.add_argument("--state-dir", required=True, type=Path)
    backup = subcommands.add_parser(
        "backup", help="write a verified backup of the control state to a new directory"
    )
    add_examples(backup, "tessera backup --state-dir STATE_DIR --output BACKUP_DIR")
    backup.add_argument("--state-dir", required=True, type=Path)
    backup.add_argument(
        "--output",
        required=True,
        type=Path,
        help="new backup directory; its parent must already exist",
    )
    restore = subcommands.add_parser(
        "restore", help="restore a backup into a new control state directory"
    )
    add_examples(restore, "tessera restore --backup BACKUP_DIR --state-dir NEW_STATE_DIR")
    restore.add_argument(
        "--backup", required=True, type=Path, help="directory written by `tessera backup`"
    )
    restore.add_argument(
        "--state-dir", required=True, type=Path, help="directory to create; must not exist yet"
    )
    for recovery_command in (backup, restore):
        recovery_command.add_argument(
            "--max-backup-bytes",
            type=int,
            default=None,
            help="operator size bound for the backup (default 1 GiB, at most 64 GiB); "
            "a restore needs a bound that covers the backup",
        )
    retention = subcommands.add_parser(
        "retention", help="storage retention: list (dry run) or apply the policy"
    )
    add_examples(
        retention,
        "tessera retention plan --state-dir STATE_DIR",
        "tessera retention apply --state-dir STATE_DIR --plan-digest DIGEST",
    )
    retention.add_argument(
        "action",
        choices=["plan", "apply", "verify", "scheduled"],
        help="plan: dry run; apply: do it; verify: re-check backups; scheduled: one timer pass",
    )
    retention.add_argument("--state-dir", required=True, type=Path)
    retention.add_argument(
        "--plan-digest",
        help="apply only the plan with this digest (as printed by `retention plan`)",
    )
    retention.add_argument(
        "--backups-only",
        action="store_true",
        help="plan or apply backups alone, without walking artifacts or test scratch "
        "(apply needs the same option as the plan it was listed from)",
    )
    retention.add_argument(
        "--remove-unrestorable",
        action="store_true",
        help="also list for removal control database backups restore definitely rejects "
        "(refused unless at least two restorable ones remain) and, first, unfinished backup "
        "directories that never got a manifest "
        "(apply needs the same option as the plan it was listed from)",
    )
    retention.add_argument(
        "--full",
        action="store_true",
        help="verify only: re-hash every backup, ignoring remembered verifications",
    )
    retention.add_argument(
        "--apply",
        action="store_true",
        help="scheduled only: really run the pass (without it, report what it would do)",
    )
    retention.add_argument(
        "--force",
        action="store_true",
        help="scheduled only: back up even when the newest verified backup is up to date",
    )
    serve = subcommands.add_parser(
        "serve", help="run the control service on a loopback port (stop it with Ctrl-C)"
    )
    add_examples(
        serve,
        "tessera serve --state-dir STATE_DIR --port 8765",
        "tessera serve --state-dir STATE_DIR --port 8765 --check-config",
    )
    serve.add_argument("--state-dir", required=True, type=Path)
    serve.add_argument(
        "--check-config",
        action="store_true",
        help=(
            "run the startup validation of the operator's files and arguments, print one JSON "
            "line and exit (0 ok, 2 refused, 1 check failed); binds nothing and writes no state"
        ),
    )
    serve.add_argument(
        "--port",
        required=True,
        type=_port,
        metavar="PORT",
        help="port to listen on, 1-65535 (clients default to 8765)",
    )
    serve.add_argument(
        "--bind-host", default="127.0.0.1", help="address to listen on (default: %(default)s)"
    )
    serve.add_argument(
        "--trusted-host", action="append", help="extra Host header value to accept; repeatable"
    )
    serve.add_argument("--public-origin", help="origin browsers use to reach this service")
    serve.add_argument(
        "--runtime-owner-config", type=Path, help="runtime owner config file (needs its sha256)"
    )
    serve.add_argument("--runtime-owner-sha256", help="approved digest of that file")
    serve.add_argument(
        "--agent-sandbox-config", type=Path, help="agent sandbox config file (needs its sha256)"
    )
    serve.add_argument("--agent-sandbox-sha256", help="approved digest of that file")
    serve.add_argument(
        "--campaign-tick-seconds",
        type=float,
        default=2.0,
        help="campaign runner tick interval, 0.2-60 (ADR 0038)",
    )
    serve.add_argument(
        "--campaign-stuck-scan-seconds",
        type=float,
        default=300.0,
        help="how often to scan campaigns for stuck conditions, 0 disables (default 300)",
    )
    serve.add_argument(
        "--campaign-stuck-act",
        choices=("off", "dry-run", "on"),
        default="off",
        help=(
            "after each stuck scan, act on unclaimed unknown attempts through "
            "reconcile-unclaimed-attempts, marked automatic (a closed frame is only recorded "
            "for a person): off (default; the kill switch), dry-run (record what it would do), "
            "on (ADR 0295)"
        ),
    )
    serve.add_argument(
        "--campaign-stuck-act-limit",
        type=int,
        choices=range(1, 11),
        default=2,
        metavar="1-10",
        help="most findings the stuck acting step acts on per scan pass (default 2)",
    )
    serve.add_argument(
        "--campaign-unclaimed-autoreconcile-limit",
        type=int,
        choices=range(0, 11),
        default=2,
        metavar="0-10",
        help=(
            "automatic zero reconciles per stage of unknown attempts whose provider proves "
            "no create was claimed; a campaign may apply this times its stage count, 0 "
            "disables (default 2; ADR 0157, ADR 0216)"
        ),
    )
    serve.add_argument(
        "--salad-credential-directory",
        type=Path,
        help=(
            "absolute path of the Salad credential store (the private directory the guardian "
            "resolves management credentials from). It is read for expiry metadata only, never "
            "a value, so the health route and campaign admission can report an expired or "
            "revoked credential up front; without it that state reads as unknown"
        ),
    )
    serve.add_argument(
        "--salad-campaign-profiles",
        type=Path,
        help=(
            "alias: owner-only Salad campaign profile file, registered as the salad "
            "provider's profiles; without it Salad stages are refused"
        ),
    )
    serve.add_argument(
        "--salad-executor-config",
        type=Path,
        help=(
            "the Salad executor's config file. Its profiles file is the executor's copy of "
            "the profiles; a launch is refused when it differs from the profile control "
            "holds, or when this file or the other served operator files changed since "
            "start (ADR 0081)"
        ),
    )
    serve.add_argument(
        "--salad-guardian-read",
        type=Path,
        help=(
            "owner-only config (tessera.salad.guardian-read.v1) naming the guardian's pinned "
            "status endpoint: control reads each Salad frame's guardian record itself before "
            "a bounded-hold settlement (ADR 0041); without it no Salad stage settles on the "
            "guardian's verdict and the hold waits for a human charge"
        ),
    )
    serve.add_argument(
        "--campaign-providers",
        type=Path,
        help=(
            "owner-only campaign provider file (tessera.campaign-providers.v1): local-docker "
            "and self-hosted worker principals and Salad profiles (ADR 0040)"
        ),
    )
    serve.add_argument(
        "--provider-trust",
        type=Path,
        help=(
            "owner-only provider data-class trust file (tessera.provider-trust.v1); without "
            "it every provider receives public data only (ADR 0040)"
        ),
    )
    serve.add_argument(
        "--program-budget",
        type=Path,
        help=(
            "owner-only program budget file (tessera.program-budget.v1): caps on the money "
            "committed across campaigns, counted at every admission and start (ADR 0045)"
        ),
    )
    serve.add_argument(
        "--salad-settlement-policy",
        type=Path,
        help=(
            "owner-only Salad settlement policy file (tessera.salad-settlement-policy.v1): "
            "mode off, record or release for evidence beside full-hold Salad settlements "
            "(default: off; an unusable file is also off, with a warning)"
        ),
    )
    serve.add_argument(
        "--agent-submissions",
        action="store_true",
        help=(
            "let a credential with campaign:submit_cleared consume a human's approved "
            "campaign submission (default: off; needs --agent-submission-kill-switch) (ADR 0143)"
        ),
    )
    serve.add_argument(
        "--agent-submission-kill-switch",
        type=Path,
        help=(
            "marker file: while it exists (or its state is ambiguous) every approved-submission "
            "consume is refused"
        ),
    )
    serve.add_argument(
        "--accept-automation-gate-go",
        action="store_true",
        help=(
            "count a gate `go` recorded by the owner credential under a self-declared "
            "automation label as the go of an unlock (default: only a person's session); "
            "the decision keeps its class on the receipt (ADR 0051)"
        ),
    )
    serve.add_argument(
        "--no-campaign-runner",
        action="store_true",
        help="serve the campaign routes without the in-process runner",
    )
    serve.add_argument(
        "--no-campaign-scheduler",
        action="store_true",
        help="run the campaign runner without starting campaigns from standing approvals",
    )
    serve.add_argument(
        "--review-single-owner",
        action="store_true",
        help=(
            "single-owner deployment: let one person resolve review findings of jobs they "
            "submitted through another credential (recorded as single_owner_opt_in)"
        ),
    )
    serve.add_argument(
        "--review-tiers",
        type=Path,
        help=(
            "JSON file of review-job tiers: ordered tier names, the tier from which a per-job "
            "approval and a bound grant are required, optional model ids per tier (env "
            "fallback TESSERA_REVIEW_TIERS); default: the built-in four tiers"
        ),
    )
    serve.add_argument(
        "--code-review-git-remotes",
        type=Path,
        help=(
            "JSON file mapping repository names to local bare repositories for code review "
            "submit (env fallback TESSERA_CODE_REVIEW_GIT_REMOTES); default off"
        ),
    )
    serve.add_argument(
        "--mcp-broker-socket",
        type=Path,
        help=(
            "Unix socket of the MCP broker (python -m tessera_mcp_broker serve); without it MCP "
            "connectors can be recorded, but not tested or signed in to"
        ),
    )
    serve.add_argument(
        "--mcp-destination-data-classes",
        type=Path,
        metavar="FILE",
        help=(
            "owner-only JSON file that maps each enrolled agent destination to the data classes "
            "(public, private_derived, private) it may receive from external MCP tools; without "
            "it, or for a destination it does not name, every such call is refused"
        ),
    )
    serve.add_argument(
        "--mcp-oauth-origin",
        help=(
            "origin at which browsers reach /mcp-oauth/callback, here or on the web interface "
            "(default: --public-origin, else this port on 127.0.0.1)"
        ),
    )
    serve.add_argument(
        "--monitor-enrollments",
        type=Path,
        help=(
            "owner-only execution-monitor enrollment file (tessera.monitor-enrollments.v1): "
            "opt in to the pinned mutual-TLS monitor receiver listener; without it no "
            "listener starts (ADR 0127)"
        ),
    )
    serve.add_argument(
        "--review-destinations",
        type=Path,
        help=(
            "owner-held review destination policy file (tessera.review-destinations.v1; env "
            "fallback TESSERA_REVIEW_DESTINATIONS): registered model destinations and the data "
            "classes, tiers and budget each may receive; without it every review job submit "
            "is refused (ADR 0084)"
        ),
    )
    return command


def _run_minikube_provisioning(arguments: argparse.Namespace) -> int:
    # Import here so every other control CLI path remains independent of Minikube.
    from tessera_provisioner.minikube import (
        MinikubePlan,
        MinikubeProvisioner,
        MinikubeProvisioningError,
        prepare_result_journal,
        record_result,
        render_plan,
    )

    plan = MinikubePlan.default()
    if not arguments.apply and not arguments.status and not arguments.teardown:
        print(render_plan(plan))
        return 0
    if arguments.teardown:
        result: dict[str, object] = {
            "state": "retained",
            "plan_digest": plan.digest,
            "message": (
                "Teardown is not authorized or implemented; tessera-dev resources were retained."
            ),
        }
        if arguments.journal is not None:
            record_result(arguments.journal, result)
        print(json.dumps(result, sort_keys=True))
        return 0
    if arguments.apply and (arguments.approved_plan != plan.digest or arguments.journal is None):
        print(
            "--apply requires a human-approved exact --approved-plan digest and --journal.",
            file=sys.stderr,
        )
        return 2
    journal = None
    try:
        # Custody is a precondition for --apply: never mutate infrastructure if
        # the mandatory operation record cannot be safely published afterward.
        if arguments.journal is not None:
            journal = prepare_result_journal(arguments.journal)
        provisioner = MinikubeProvisioner()
        if arguments.status:
            result = provisioner.status(plan)
        else:
            result = provisioner.apply(plan, arguments.approved_plan)
        if journal is not None:
            record_result(journal, result)
    except MinikubeProvisioningError as error:
        result = {"state": "failed", "plan_digest": plan.digest, "message": str(error)}
        if journal is not None:
            try:
                record_result(journal, result)
            except MinikubeProvisioningError:
                pass
        print(json.dumps(result, sort_keys=True), file=sys.stderr)
        return 1
    finally:
        if journal is not None:
            journal.close()
    print(json.dumps(result, sort_keys=True))
    return 0


def _write_operator_json(path: Path, value: object) -> None:
    """Publish a non-secret plan/discovery only once, never following a symlink."""
    if not path.is_absolute() or path.exists() or path.is_symlink():
        raise ValueError("operator output must be a new absolute non-symlink path")
    parent_stat = path.parent.stat(follow_symlinks=False)
    if (
        stat.S_ISLNK(parent_stat.st_mode)
        or not stat.S_ISDIR(parent_stat.st_mode)
        or parent_stat.st_uid != os.getuid()
        or parent_stat.st_mode & 0o077
    ):
        raise ValueError("operator output parent must be an existing private directory")
    with path.open("x", encoding="utf-8") as output:
        output.write(json.dumps(value, sort_keys=True, separators=(",", ":")))
        output.write("\n")
    path.chmod(0o600)


def _run_astra_setup(arguments: argparse.Namespace) -> int:
    # This isolated import ensures ordinary local control paths never need kubectl.
    from tessera_provisioner.astra_setup import (
        AstraDockerDesktopSetup,
        AstraSetupError,
        SetupJournal,
        SetupPlan,
        SetupProfile,
        plan_from_json,
        plan_json,
        profile_catalog,
    )

    try:
        if arguments.astra_setup_action == "profiles":
            print(json.dumps({"profiles": profile_catalog()}, sort_keys=True))
            return 0
        if arguments.astra_setup_action in {"validate", "discover", "plan"}:
            profile = SetupProfile.docker_desktop(
                arguments.namespace, arguments.image, arguments.runtime_identity
            )
            operator = AstraDockerDesktopSetup(arguments.kubeconfig, arguments.context)
            if arguments.astra_setup_action == "validate":
                print(json.dumps(operator.validate(profile), sort_keys=True))
                return 0
            discovery = operator.discover(profile)
            if arguments.astra_setup_action == "discover":
                _write_operator_json(arguments.output, discovery.payload())
                print(
                    json.dumps(
                        {"state": "discovered", "output": str(arguments.output)}, sort_keys=True
                    )
                )
                return 0
            plan = SetupPlan.create(profile, discovery)
            _write_operator_json(arguments.output, json.loads(plan_json(plan)))
            print(
                json.dumps(
                    {
                        "state": "planned",
                        "plan_digest": plan.digest,
                        "output": str(arguments.output),
                    },
                    sort_keys=True,
                )
            )
            return 0
        plan = plan_from_json(arguments.plan)
        operator = AstraDockerDesktopSetup(Path(plan.discovery.kubeconfig), plan.discovery.context)
        if arguments.astra_setup_action == "apply":
            result = operator.apply(plan, arguments.approved_plan, SetupJournal(arguments.journal))
            print(json.dumps(result, sort_keys=True))
            return 0
        if arguments.astra_setup_action == "status":
            journal = SetupJournal(arguments.journal) if arguments.journal is not None else None
            result = operator.status(plan, journal)
            if arguments.journal is not None:
                journal.record({"event": "status", **result})
            print(json.dumps(result, sort_keys=True))
            return 0
        if arguments.astra_setup_action == "attach":
            print(
                json.dumps(
                    {
                        "state": "not_attached",
                        "plan_digest": plan.digest,
                        "message": (
                            "Setup does not attach an execution target, enroll a worker, "
                            "grant authority, or dispatch work."
                        ),
                    },
                    sort_keys=True,
                )
            )
            return 0
        if arguments.astra_setup_action == "export-live-v2":
            export = {
                "version": "astra-live-v2-export-v1",
                "setup_plan_digest": plan.digest,
                "target": {
                    "context": plan.discovery.context,
                    "server": plan.discovery.server,
                    "ca_sha256": plan.discovery.ca_sha256,
                    "cluster_uid": plan.discovery.cluster_uid,
                    "namespace": plan.profile.namespace,
                },
                "image": plan.profile.image,
                "runtime_identity": plan.profile.runtime_identity,
                "state": "provider_effects_not_authorized",
                "required_confirmation": (
                    "external v2 runner preflight and one-use provider confirmation"
                ),
                "limitations": [
                    (
                        "export does not create a Secret, deployment, grant, worker, Job, "
                        "provider call, or OAuth effect"
                    ),
                    "the existing external v2 runner owns provider preflight and confirmation",
                ],
            }
            _write_operator_json(arguments.output, export)
            print(
                json.dumps({"state": "exported", "output": str(arguments.output)}, sort_keys=True)
            )
            return 0
        raise AssertionError("unreachable Astra setup action")
    except (AstraSetupError, ValueError, OSError) as error:
        print(
            json.dumps({"state": "failed", "message": str(error)}, sort_keys=True), file=sys.stderr
        )
        return 1


def _credential_reference(value: str):
    from tessera_provisioner.astra_installation import AstraInstallationError, CredentialReference

    kind, separator, reference = value.partition(":")
    if not separator or ":" in reference:
        raise AstraInstallationError("credential references must use KIND:REFERENCE.")
    return CredentialReference(kind, reference)  # type: ignore[arg-type]


def _run_astra_installation(arguments: argparse.Namespace) -> int:
    """Render only caller-supplied offline facts; no host or Kubernetes access occurs."""
    from tessera_provisioner.astra_installation import (
        AstraInstallationError,
        InstallationIdentity,
        InstallationInspection,
        InstallationPlan,
        ObservedInstallation,
        TargetIdentity,
        inspection_from_json,
        plan_json,
    )

    try:
        if arguments.astra_installation_action in {"inspect-live", "revalidate-live"}:
            from datetime import UTC, datetime

            from tessera_provisioner.astra_live_inspection import (
                LiveAstraInspector,
                revalidate_plan,
            )

            if arguments.astra_installation_action == "revalidate-live":
                from tessera_provisioner.astra_installation import plan_from_json

                plan = plan_from_json(arguments.plan)
                identity, namespace = plan.inspection.installation, plan.inspection.target.namespace
            else:
                identity = InstallationIdentity(arguments.installation_name, arguments.profile)
                namespace = arguments.namespace
                plan = None
            evidence = LiveAstraInspector(arguments.kubeconfig, arguments.context).inspect(
                identity, namespace, arguments.installation_resource, arguments.resource
            )
            if plan is not None:
                revalidate_plan(plan, evidence, datetime.now(UTC))
                evidence = {
                    **evidence,
                    "plan_digest": plan.digest,
                    "state": "live_inspection_revalidated_not_apply_ready",
                }
            print(json.dumps(evidence, sort_keys=True, separators=(",", ":")))
            return 0
        identity = InstallationIdentity(arguments.installation_name, arguments.profile)
        target = TargetIdentity(
            kubeconfig_reference_sha256=arguments.kubeconfig_reference_sha256,
            context=arguments.context,
            server=arguments.server,
            ca_sha256=arguments.ca_sha256,
            cluster_uid=arguments.cluster_uid,
            namespace=arguments.namespace,
            namespace_uid=arguments.namespace_uid,
        )
        observation_inputs = (
            arguments.observed_uid,
            arguments.observed_spec_sha256,
            arguments.observed_at,
        )
        if arguments.inspection_snapshot is not None:
            if any(value is not None for value in observation_inputs):
                raise AstraInstallationError(
                    "an offline inspection snapshot cannot be merged with observed inputs."
                )
            inspection = inspection_from_json(arguments.inspection_snapshot)
            if inspection.installation != identity or inspection.target != target:
                raise AstraInstallationError(
                    "offline inspection snapshot target or installation identity does not match "
                    "explicit inputs."
                )
            inspection = replace(inspection, source="offline-snapshot")
        else:
            if any(value is not None for value in observation_inputs) and not all(
                value is not None for value in observation_inputs
            ):
                raise AstraInstallationError(
                    "observed UID, spec digest, and timestamp must be supplied together."
                )
            observation = (
                ObservedInstallation(
                    identity,
                    target,
                    arguments.observed_uid,
                    arguments.observed_spec_sha256,
                    arguments.observed_at,
                )
                if all(value is not None for value in observation_inputs)
                else None
            )
            inspection = InstallationInspection(identity, target, observation)
        references = tuple(_credential_reference(value) for value in arguments.credential_reference)
        plan = InstallationPlan.create(
            mode=arguments.mode,
            inspection=inspection,
            desired_spec_sha256=arguments.desired_spec_sha256,
            credential_references=references,
            approval_expires_at=arguments.approval_expires_at,
        )
        print(plan_json(plan))
        return 0
    except (AstraInstallationError, OSError, ValueError, RuntimeError) as error:
        print(
            json.dumps(
                {
                    "state": "failed",
                    "message": str(error),
                    "verification": (
                        "live_inspection_not_apply_readiness"
                        if arguments.astra_installation_action
                        in {"inspect-live", "revalidate-live"}
                        else "offline_unverified"
                    ),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 1


def _run_astra_namespace(arguments: argparse.Namespace) -> int:
    """Run the small explicit Namespace lifecycle without any installer behavior."""
    from datetime import UTC, datetime

    from tessera_provisioner.astra_live_inspection import LiveInspectionError
    from tessera_provisioner.astra_namespace import (
        NamespaceLifecycleError,
        NamespaceOperator,
        NamespacePlan,
        plan_from_json,
        receipt_from_json,
    )

    try:
        if arguments.astra_namespace_action in {
            "inspect-existing",
            "plan-use-existing",
            "plan-create",
        }:
            operator = NamespaceOperator(arguments.kubeconfig, arguments.context)
            inspection = operator.inspect(arguments.namespace)
            if arguments.astra_namespace_action == "inspect-existing":
                print(json.dumps(inspection.payload(), sort_keys=True, separators=(",", ":")))
                return 0
            mode = (
                "use-existing"
                if arguments.astra_namespace_action == "plan-use-existing"
                else "create-dedicated"
            )
            plan = NamespacePlan.create(
                mode=mode,
                inspection=inspection,
                approval_expires_at=arguments.approval_expires_at,
                installation=getattr(arguments, "installation", None),
                operation=getattr(arguments, "operation", None),
            )
            print(
                json.dumps(
                    {**plan.payload(), "digest": plan.digest}, sort_keys=True, separators=(",", ":")
                )
            )
            return 0
        plan = plan_from_json(arguments.plan)
        operator = NamespaceOperator(arguments.kubeconfig, arguments.context)
        receipt = receipt_from_json(arguments.receipt) if arguments.receipt is not None else None
        if arguments.astra_namespace_action == "create":
            result = operator.create(plan, arguments.approved_plan, datetime.now(UTC))
            payload = result.payload() if hasattr(result, "payload") else result
            if arguments.receipt_output is not None:
                if not hasattr(result, "payload"):
                    raise NamespaceLifecycleError(
                        "no receipt can be recorded until reconciliation resolves "
                        "the create response"
                    )
                _write_operator_json(arguments.receipt_output, payload)
        else:
            # Reconcile is intentionally status-only.  It never retries a lost create
            # response or adopts a same-named object without the original receipt.
            payload = operator.status(plan, receipt)
        print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
        return 0
    except (NamespaceLifecycleError, LiveInspectionError, OSError, ValueError) as error:
        print(
            json.dumps({"state": "failed", "message": str(error)}, sort_keys=True), file=sys.stderr
        )
        return 1


class _ServeStop(Exception):
    """Startup validation ended the serve command: print already done, exit with ``code``."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class _ServeSetup:
    deployment: Any
    remotes_file: Path | None
    review_tiers: Any
    review_destinations: Any
    runner_interval: float | None
    trust_policy: Any
    sandbox_backend: Any
    monitor_service: Any
    owner: Any
    adapter: Any
    notes: list[str]
    mcp_destination_data_classes: Any = None


def _check_agent_sandbox_config(config_reference: Path | None, approved_sha256: str | None) -> None:
    """The pure part of ``load_agent_sandbox_backend``: both inputs, the digest and the schema.

    The token reference and the authenticated witness (a network call) are not touched."""
    import hashlib

    from .agent_sandbox_configuration import SandboxOperatorConfig, private_bytes

    try:
        if not config_reference or not approved_sha256:
            raise ValueError("config and its approval digest are both required")
        encoded = private_bytes(config_reference, 128 * 1024)
        if hashlib.sha256(encoded).hexdigest() != approved_sha256:
            raise ValueError("operator config digest mismatch")
        SandboxOperatorConfig.model_validate_json(encoded)
    except Exception:
        raise ValueError(
            "Sandbox operator configuration or authenticated witness rejected"
        ) from None


def _serve_startup(arguments: argparse.Namespace, *, check_only: bool) -> _ServeSetup:
    """The serve startup validation, in order; real start and ``--check-config`` share it.

    Prints the refusal and raises ``_ServeStop(code)`` when startup must not go on. With
    ``check_only`` the steps that act on the world (the runtime owner, the monitor service,
    the sandbox witness) are not run; everything that only reads and validates is."""
    notes: list[str] = []
    try:
        require_sqlite_runtime()
    except StoreError as error:
        print(f"serve failed: {error}", file=sys.stderr)
        raise _ServeStop(exit_codes.RUNTIME_FAILURE) from None
    owner = None
    monitor_service = None
    if not 0.2 <= arguments.campaign_tick_seconds <= 60:
        print("serve configuration error: --campaign-tick-seconds is 0.2-60", file=sys.stderr)
        raise _ServeStop(exit_codes.CONFIG_REFUSED)
    if arguments.mcp_oauth_origin is not None:
        from .mcp_connector_hub import redirect_uri

        try:
            redirect_uri(arguments.mcp_oauth_origin)
        except ValueError:
            print(
                "serve configuration error: --mcp-oauth-origin must be an HTTPS origin without "
                "a path, or HTTP on loopback",
                file=sys.stderr,
            )
            raise _ServeStop(exit_codes.CONFIG_REFUSED) from None
    remotes_file = arguments.code_review_git_remotes
    if remotes_file is None and os.environ.get("TESSERA_CODE_REVIEW_GIT_REMOTES"):
        remotes_file = Path(os.environ["TESSERA_CODE_REVIEW_GIT_REMOTES"])
    if remotes_file is not None:
        from .code_review_git import load_git_remotes

        try:
            load_git_remotes(remotes_file)
        except (ValueError, OSError):
            print(
                "serve configuration error: code review git remotes file is unreadable "
                "or malformed",
                file=sys.stderr,
            )
            raise _ServeStop(exit_codes.CONFIG_REFUSED) from None
    tiers_file = arguments.review_tiers
    if tiers_file is None and os.environ.get("TESSERA_REVIEW_TIERS"):
        tiers_file = Path(os.environ["TESSERA_REVIEW_TIERS"])
    review_tiers = None
    if tiers_file is not None:
        from .review_tiers import load_review_tiers

        try:
            review_tiers = load_review_tiers(tiers_file)
        except (ValueError, OSError):
            print(
                "serve configuration error: review tiers file is unreadable or malformed",
                file=sys.stderr,
            )
            raise _ServeStop(exit_codes.CONFIG_REFUSED) from None
    runner_interval = None if arguments.no_campaign_runner else arguments.campaign_tick_seconds
    if arguments.agent_submissions and arguments.agent_submission_kill_switch is None:
        print(
            "serve configuration error: --agent-submissions needs --agent-submission-kill-switch",
            file=sys.stderr,
        )
        raise _ServeStop(exit_codes.CONFIG_REFUSED)
    try:
        deployment = serving_config(
            arguments.bind_host, arguments.trusted_host, arguments.public_origin
        )
        from .review_destination_policy import (
            ENVIRONMENT_VARIABLE,
            load_review_destination_policy,
        )

        # Like the trust file below: a refused file is a ValueError, so serve exits 2.
        review_destinations_file = arguments.review_destinations
        if review_destinations_file is None and os.environ.get(ENVIRONMENT_VARIABLE):
            review_destinations_file = Path(os.environ[ENVIRONMENT_VARIABLE])
        review_destinations = (
            load_review_destination_policy(review_destinations_file)
            if review_destinations_file is not None
            else None
        )
        from . import operator_config_freshness

        if arguments.salad_executor_config is not None and (
            not arguments.salad_executor_config.is_absolute()
        ):
            raise ValueError("--salad-executor-config must be an absolute path")
        # Fingerprint before loading: a file edited after this point is loaded as the
        # new bytes but compared with the old digest, so a later launch holds or refuses.
        # A launch holds or refuses when any of these files changes before the next start,
        # including the executor profiles file the executor config names (ADR 0313).
        # (In memory only: digests of the files, nothing is written.)
        operator_config_freshness.record(
            [
                arguments.campaign_providers,
                arguments.salad_campaign_profiles,
                arguments.provider_trust,
            ],
            executor_config=arguments.salad_executor_config,
            validators=_operator_config_validators(arguments),
            kinds={
                arguments.campaign_providers: "campaign_providers",
                arguments.salad_campaign_profiles: "salad_campaign_profiles",
                arguments.provider_trust: "provider_trust",
            },
        )
        from .provider_trust import builtin_policy, load_policy_file

        # A symlink, foreign owner, group/world-writable or malformed file is a
        # TrustPolicyRefused (a ValueError): serve exits 2 below.
        trust_policy = (
            load_policy_file(arguments.provider_trust)
            if arguments.provider_trust is not None
            else builtin_policy()
        )
        from .mcp_destination_classes import load_file as load_mcp_destination_classes

        mcp_destination_data_classes = (
            load_mcp_destination_classes(arguments.mcp_destination_data_classes)
            if arguments.mcp_destination_data_classes is not None
            else None
        )
        from .campaign_providers import configure_providers, load_providers_file

        provider_config = (
            load_providers_file(arguments.campaign_providers)
            if arguments.campaign_providers is not None
            else {}
        )
        if arguments.salad_campaign_profiles is not None:
            if provider_config.get("salad_profiles") is not None:
                raise ValueError(
                    "salad profiles come from either --campaign-providers or "
                    "--salad-campaign-profiles, not both"
                )
            from .salad_campaign_profiles import load_profiles

            provider_config["salad_profiles"] = load_profiles(
                arguments.salad_campaign_profiles
            ).model_dump(mode="json", by_alias=True)
        if arguments.salad_guardian_read is not None:
            if provider_config.get("salad_guardian_read") is not None:
                raise ValueError(
                    "the guardian read config comes from either --campaign-providers or "
                    "--salad-guardian-read, not both"
                )
            if not arguments.salad_guardian_read.is_absolute():
                raise ValueError("--salad-guardian-read must be an absolute path")
            provider_config["salad_guardian_read"] = str(arguments.salad_guardian_read)
        if arguments.salad_credential_directory is not None:
            if provider_config.get("salad_credential_directory") is not None:
                raise ValueError(
                    "the salad credential directory comes from either --campaign-providers "
                    "or --salad-credential-directory, not both"
                )
            if not arguments.salad_credential_directory.is_absolute():
                raise ValueError("--salad-credential-directory must be an absolute path")
            provider_config["salad_credential_directory"] = str(
                arguments.salad_credential_directory
            )
        configure_providers(provider_config or None)
        from .campaign_salad_slots import width_below_control_refusal

        # ADR 0241: control never grants more Salad routes than the executor's own limit.
        refusal = width_below_control_refusal(arguments.state_dir)
        if refusal is not None:
            raise ValueError(refusal)
        from . import program_budget
        from .campaign_gates import configure_go_authority
        from .research_modules import configure_modules
        from .store import _database_path

        configure_modules(database_path=_database_path(arguments.state_dir))

        configure_go_authority(accept_automation_labelled=bool(arguments.accept_automation_gate_go))
        program_budget.configure(
            program_budget.load_program_budget_file(arguments.program_budget)
            if arguments.program_budget is not None
            else None
        )
        from . import salad_settlement_policy

        # No file is off; an unusable file is also off (the fail-closed mode) with a warning.
        salad_settlement_policy.configure_from_file(
            getattr(arguments, "salad_settlement_policy", None)
        )
        if salad_settlement_policy.warning() is not None:
            print(
                "warning: --salad-settlement-policy could not be used; the Salad settlement "
                f"policy is off ({salad_settlement_policy.warning()})",
                file=sys.stderr,
            )
        sandbox_backend = None
        if arguments.agent_sandbox_config is not None or arguments.agent_sandbox_sha256:
            if check_only:
                _check_agent_sandbox_config(
                    arguments.agent_sandbox_config, arguments.agent_sandbox_sha256
                )
                notes.append("agent sandbox witness not exercised")
            else:
                from .agent_sandbox_configuration import load_agent_sandbox_backend

                sandbox_backend = load_agent_sandbox_backend(
                    arguments.agent_sandbox_config, arguments.agent_sandbox_sha256
                )
        if arguments.monitor_enrollments is not None:
            from .monitor_service import MonitorService, load_enrollments

            # Refuse a malformed file before any effect; start() re-validates it.
            load_enrollments(arguments.monitor_enrollments)
            if check_only:
                notes.append("monitor listener not constructed")
            else:
                monitor_service = MonitorService(arguments.monitor_enrollments, arguments.state_dir)
        adapter = None
        if arguments.runtime_owner_config is not None or arguments.runtime_owner_sha256:
            if check_only:
                # Opening the owner executes its adapter and takes its resources.
                notes.append("runtime owner config not exercised")
            else:
                from .runtime_composition import load_runtime_owner

                owner = load_runtime_owner(
                    arguments.runtime_owner_config,
                    arguments.runtime_owner_sha256,
                    state_dir=arguments.state_dir,
                )
                adapter = owner.control_adapter()
    except ValueError as error:
        print(f"serve configuration error: {error}", file=sys.stderr)
        raise _ServeStop(exit_codes.CONFIG_REFUSED) from None
    except Exception:
        if owner is not None:
            try:
                owner.close()
            except Exception:
                pass
        if check_only:
            print("serve configuration check failed", file=sys.stderr)
            raise _ServeStop(exit_codes.RUNTIME_FAILURE) from None
        print("serve runtime owner configuration blocked", file=sys.stderr)
        raise _ServeStop(78) from None
    return _ServeSetup(
        deployment,
        remotes_file,
        review_tiers,
        review_destinations,
        runner_interval,
        trust_policy,
        sandbox_backend,
        monitor_service,
        owner,
        adapter,
        notes,
        mcp_destination_data_classes,
    )


def _salad_route_width() -> int | None:
    """The route width control's registered Salad provider will use (None: unbounded)."""
    from .campaign_provider_salad import PROVIDER_ID
    from .campaign_providers import get_provider

    try:
        width = get_provider(PROVIDER_ID).route_width  # type: ignore[attr-defined]
    except (KeyError, AttributeError):
        return None
    return width


def _salad_program_budget() -> dict[str, Any]:
    """The program budget governing the Salad profiles' projects, for deploy-check.

    ``state`` keeps three cases apart: ``none`` (no program budget configured), ``uncovered``
    (configured, but no program covers those projects), ``cap`` (``salad_cap_cents`` is the
    smallest covering cap) and ``error`` (it could not be computed; deploy-check fails closed
    on it when several guardians are compared)."""
    try:
        from . import program_budget
        from .campaign_provider_salad import PROVIDER_ID
        from .campaign_providers import get_provider

        config = program_budget.current()
        if config is None:
            return {"state": "none", "salad_cap_cents": None}
        profiles = getattr(get_provider(PROVIDER_ID), "profiles", None)
        projects = (
            {p.project_id for p in profiles.profiles}
            if profiles is not None and profiles.profiles
            else None
        )
        cap = program_budget.covering_cap_cents(config, projects)
        if cap is None:
            return {"state": "uncovered", "salad_cap_cents": None}
        return {"state": "cap", "salad_cap_cents": cap}
    except Exception as error:  # noqa: BLE001 - reported as an error, never as "no budget"
        # The exception class only: a short reason that never carries a value or a path.
        return {"state": "error", "salad_cap_cents": None, "reason": type(error).__name__[:64]}


def _serve_check_config(arguments: argparse.Namespace) -> int:
    try:
        setup = _serve_startup(arguments, check_only=True)
        width = _salad_route_width()
    except _ServeStop as stop:
        return stop.code
    except Exception:
        print("serve configuration check failed", file=sys.stderr)
        return exit_codes.RUNTIME_FAILURE
    print(
        json.dumps(
            {
                "schema": exit_codes.CONFIG_CHECK_SCHEMA,
                "program": "serve",
                "status": "ok",
                "widths": {"salad_max_concurrent_routes": width},
                "program_budget": _salad_program_budget(),
                "notes": setup.notes,
            }
        )
    )
    return exit_codes.OK


def _operator_config_validators(arguments: argparse.Namespace) -> dict:
    """Each served operator file's own loader, run on a file edited after start. Either way the
    stage is held, never failed, and nothing is sent until restart (ADR 0304); a present file
    its loader refuses is also named in the hold's ``invalid`` list."""

    def providers(path: Path) -> object:
        from .campaign_providers import load_providers_file

        return load_providers_file(path)

    def profiles(path: Path) -> object:
        from .salad_campaign_profiles import load_profiles

        return load_profiles(path)

    def trust(path: Path) -> object:
        from .provider_trust import load_policy_file

        return load_policy_file(path)

    def executor(path: Path) -> object:
        from .deploy_state import _config_names
        from .salad_campaign_profiles import load_profiles

        profiles_file, _names = _config_names(path)
        return load_profiles(profiles_file)

    return {
        arguments.campaign_providers: providers,
        arguments.salad_campaign_profiles: profiles,
        arguments.provider_trust: trust,
        arguments.salad_executor_config: executor,
    }


def main(argv: list[str] | None = None) -> int:
    words = sys.argv[1:] if argv is None else argv
    if words[:1] == ["credentials"]:
        # The installed ``tessera`` calls main() with no argument; the guard must hold for it too.
        arguments, extra = parser().parse_known_args(words)
        if extra:  # an unknown argument may carry a credential: never echo it
            print(
                "Credential arguments invalid; use --help (no secret arguments).", file=sys.stderr
            )
            return 2
    else:
        arguments = parser().parse_args(argv)
    # A module command is decided by core's own marker before any command name is compared.
    if getattr(arguments, "plugin_module_id", None) is None and arguments.command == "serve":
        # A service: an unexpected failure keeps its traceback for the supervisor's log.
        return _dispatch(arguments)
    from .agent_research_review import ReviewError

    return guard(
        f"tessera {arguments.command}",
        lambda: _dispatch(arguments),
        expected=(StoreError, ReviewError),
    )


def _dispatch(arguments: argparse.Namespace) -> int:
    if getattr(arguments, "plugin_module_id", None) is not None:
        from .module_plugins import run_module_cli

        return run_module_cli(arguments)
    if arguments.command == "storage":
        from .storage_cli import run as run_storage

        return run_storage(arguments)
    if arguments.command == "credentials":
        from .credential_reenroll import run as run_credentials

        return run_credentials(arguments)
    if arguments.command == "agent-sandbox":
        from .agent_sandbox_cli import run_agent_sandbox

        return run_agent_sandbox(arguments)
    if arguments.command == "connection-tunnel":
        from .connection_tunnel import run_connection_tunnel

        return run_connection_tunnel(arguments)
    if arguments.command == "agent-proposal":
        from .agent_research_review import run_agent_proposal

        return run_agent_proposal(arguments)
    if arguments.command == "mcp":
        from .tool_manifest_cli import run as run_mcp

        return run_mcp(arguments)
    if arguments.command == "mcp-connectors":
        from .mcp_connectors_cli import run as run_mcp_connectors

        return run_mcp_connectors(arguments)
    if arguments.command == "api":
        from .live_check_cli import run as run_api_check

        return run_api_check(arguments)
    if arguments.command == "campaign":
        return run_campaign(arguments)
    if arguments.command == "salad-trueup":
        from .salad_trueup_cli import run as run_salad_trueup

        return run_salad_trueup(arguments)
    if arguments.command == "status":
        from .status_cli import run_status

        return run_status(arguments)
    if arguments.command == "trading":
        from .trading_plugins import run_trading_cli

        return run_trading_cli(arguments)
    if arguments.command in {"modules", "experiments", "data", "ledger"}:
        from .research_owner_cli import run_research_owner

        return run_research_owner(arguments)
    if arguments.command == "delegations":
        from .approval_delegations_cli import run_delegations

        return run_delegations(arguments)
    if arguments.command == "owner":
        from .owner_ops_cli import run_owner

        return run_owner(arguments)
    if arguments.command == "fidelity-cascade":
        from .fidelity_cascade_cli import run_fidelity_cascade

        return run_fidelity_cascade(arguments)
    if arguments.command in {"adaptive-series", "experience-batch", "compute-profile"}:
        from .adaptive_series_cli import run_adaptive_series

        return run_adaptive_series(arguments)
    if arguments.command == "authority":
        from .authority_cli import run_authority

        return run_authority(arguments)
    if arguments.command == "providers":
        from .provider_registration_cli import run as run_providers

        return run_providers(arguments)
    if arguments.command == "deploy-rollback":
        from .deploy_upgrade_cli import run_rollback
        from .plan_feature_floor import PlanFeatureFloorViolation, check_deploy_rollback

        try:
            check_deploy_rollback(arguments.plan, arguments.receipt)
        except PlanFeatureFloorViolation as error:
            print(f"deploy-rollback: {error}", file=sys.stderr)
            return 2
        except (OSError, AttributeError) as error:
            # Fail closed: without the check the rollback does not run. Exit 1 as run_rollback.
            print(f"deploy-rollback: floor check failed ({type(error).__name__})", file=sys.stderr)
            return 1
        return run_rollback(arguments)
    if arguments.command == "deploy-upgrade":
        from .deploy_upgrade_cli import run as run_deploy_upgrade

        return run_deploy_upgrade(arguments)
    if arguments.command == "agent":
        from .agent_talk_cli import run as run_agent_talk

        return run_agent_talk(arguments)
    if arguments.command == "agent-run":
        from tessera_agent.agent_run_cli import run as run_agent_run

        return run_agent_run(arguments)
    if arguments.command == "reasoning":
        from tessera_agent.reasoning_install_cli import run as run_reasoning

        return run_reasoning(arguments)
    if arguments.command == "dev":
        if arguments.dev_action == "smoke-credentials":
            from .smoke_credentials_cli import run as run_smoke_credentials

            return run_smoke_credentials(arguments)
        from .focused_tests_cli import run_dev

        return run_dev(arguments)
    if arguments.command == "deploy-check":
        from .deploy_check_cli import run as run_deploy_check

        return run_deploy_check(arguments)
    if arguments.command == "deploy-request":
        from .deploy_request_cli import run as run_deploy_request

        return run_deploy_request(arguments)
    if arguments.command == "admin":
        from .provider_trust_cli import run_provider_trust

        return run_provider_trust(arguments)
    if arguments.command == "minikube-provision":
        return _run_minikube_provisioning(arguments)
    if arguments.command == "astra-setup":
        return _run_astra_setup(arguments)
    if arguments.command == "astra-installation":
        return _run_astra_installation(arguments)
    if arguments.command == "astra-namespace":
        return _run_astra_namespace(arguments)
    if arguments.command == "workspace":
        try:
            return run_workspace(arguments)
        except (StoreError, WorkspaceError) as error:
            print(str(error), file=sys.stderr)
            return 1
        except (ValueError, OSError, sqlite3.Error) as error:
            return print_failure("workspace", error, getattr(arguments, "state_dir", None))
    if arguments.command == "init":
        try:
            database_path, header_path = initialize_state(arguments.state_dir)
        except (StoreError, ValueError) as error:
            print(f"init failed: {error}", file=sys.stderr)
            return 1
        except (OSError, sqlite3.Error) as error:
            # An unwritable parent, a path the filesystem rejects, a full disk or a database that
            # cannot be opened: a short message naming only the kind of failure, never the path
            # and never a traceback. initialize_state leaves a failed bootstrap in place for
            # diagnosis (it never deletes a path another process may have filled), so say so,
            # because a retry would otherwise only report that the directory already exists.
            reason = (
                error.strerror
                if isinstance(error, OSError) and error.strerror
                else type(error).__name__
            )
            message = f"init failed: the state directory could not be created ({reason})."
            try:
                left_behind = Path(arguments.state_dir).expanduser().exists()
            except OSError:  # the same path problem that made init fail
                left_behind = False
            if left_behind:
                message += (
                    " A partly created state directory was left in place;"
                    " remove it before retrying."
                )
            print(message, file=sys.stderr)
            return 1
        print(database_path)
        print(header_path)
        return 0
    if arguments.command == "migrate":
        try:
            print(migrate_state(arguments.state_dir))
        except (StoreError, ValueError, OSError, sqlite3.Error) as error:
            return print_failure("migrate", error, arguments.state_dir)
        from .plan_feature_floor import record_database_feature_floor

        try:
            record_database_feature_floor(arguments.state_dir)
        except (ValueError, OSError) as error:
            # The migration is committed, and deploy-rollback reads the database itself.
            detail = getattr(error, "code", type(error).__name__)
            print(f"warning: plan-feature floor not recorded ({detail})", file=sys.stderr)
        return 0
    if arguments.command == "db":
        from .db_cli import run_db

        return run_db(arguments)
    if arguments.command == "retention":
        from . import storage_retention

        if arguments.action == "verify" and (
            arguments.backups_only or arguments.remove_unrestorable
        ):
            print(
                "retention failed: verify takes neither --backups-only nor --remove-unrestorable",
                file=sys.stderr,
            )
            return 2
        if arguments.full and arguments.action != "verify":
            print("retention failed: --full applies to verify only", file=sys.stderr)
            return 2
        if (arguments.apply or arguments.force) and arguments.action != "scheduled":
            print("retention failed: --apply and --force apply to scheduled only", file=sys.stderr)
            return 2
        if arguments.action == "scheduled":
            if arguments.backups_only or arguments.remove_unrestorable or arguments.plan_digest:
                print(
                    "retention failed: scheduled takes only --apply and --force",
                    file=sys.stderr,
                )
                return 2
            from .backup_schedule import scheduled_pass

            result = scheduled_pass(
                arguments.state_dir, trigger="manual", apply=arguments.apply, force=arguments.force
            )
            print(json.dumps(result, sort_keys=True, indent=1))
            return 0 if result["status"] in {"complete", "skipped"} else 1
        options = {
            "backups_only": arguments.backups_only,
            "remove_unrestorable": arguments.remove_unrestorable,
        }
        try:
            if arguments.action == "verify":
                result = storage_retention.verify(arguments.state_dir, full=arguments.full)
            elif arguments.action == "plan":
                result = storage_retention.run(
                    arguments.state_dir, mode="dry_run", trigger="manual", **options
                )
            else:
                result = storage_retention.run(
                    arguments.state_dir,
                    mode="apply",
                    trigger="manual",
                    expect_plan_digest=arguments.plan_digest,
                    **options,
                )
        except (storage_retention.RetentionError, OSError) as error:
            print(f"retention failed: {error}", file=sys.stderr)
            print_hint(state_hint(arguments.state_dir))
            return 1
        print(json.dumps(result, sort_keys=True, indent=1))
        print_hint(state_hint(arguments.state_dir))
        return 0 if result["status"] == "complete" else 1
    if arguments.command == "backup":
        try:
            print(
                backup_state(
                    arguments.state_dir, arguments.output, max_bytes=arguments.max_backup_bytes
                )["backup_id"]
            )
        except (StoreError, sqlite3.Error, OSError) as error:
            print(f"backup failed: {error}", file=sys.stderr)
            print_hint(state_hint(arguments.state_dir))
            return 1
        return 0
    if arguments.command == "restore":
        try:
            database_path, header_path = restore_state(
                arguments.backup, arguments.state_dir, max_bytes=arguments.max_backup_bytes
            )
        except (StoreError, sqlite3.Error, OSError) as error:
            print(f"restore failed: {error}", file=sys.stderr)
            print_hint(
                "--backup is a directory `tessera backup` wrote; --state-dir must not exist yet"
            )
            return 1
        print(database_path)
        print(header_path)
        return 0
    if arguments.command == "serve":
        if arguments.check_config:
            return _serve_check_config(arguments)
        try:
            setup = _serve_startup(arguments, check_only=False)
        except _ServeStop as stop:
            return stop.code
        deployment = setup.deployment
        remotes_file = setup.remotes_file
        review_tiers = setup.review_tiers
        review_destinations = setup.review_destinations
        runner_interval = setup.runner_interval
        trust_policy = setup.trust_policy
        sandbox_backend = setup.sandbox_backend
        monitor_service = setup.monitor_service
        owner = setup.owner
        adapter = setup.adapter
        cleanup_failed = False

        def close_owner():
            nonlocal cleanup_failed
            if owner is not None:
                try:
                    owner.close()
                except Exception:
                    cleanup_failed = True
                    print("serve runtime owner shutdown blocked", file=sys.stderr)
            return not cleanup_failed

        try:
            from .campaign_stuck_act import ActSettings
            from .provider_trust import install_policy, record_at_start
            from .store import _database_path

            install_policy(trust_policy)
            from .mcp_broker_client import McpBrokerWire, unix_exchange

            broker_socket = arguments.mcp_broker_socket
            app = create_app(
                arguments.state_dir,
                deployment,
                mcp_broker=(
                    None if broker_socket is None else McpBrokerWire(unix_exchange(broker_socket))
                ),
                mcp_oauth_origin=(
                    arguments.mcp_oauth_origin
                    or deployment.public_origin
                    or f"http://127.0.0.1:{arguments.port}"
                ),
                mcp_destination_data_classes=setup.mcp_destination_data_classes,
                runtime_binding_adapter=adapter,
                agent_sandbox_backend=sandbox_backend,
                campaign_runner_interval=runner_interval,
                campaign_scheduler=not arguments.no_campaign_scheduler,
                campaign_stuck_scan_seconds=max(0.0, arguments.campaign_stuck_scan_seconds),
                campaign_unclaimed_autoreconcile_limit=(
                    arguments.campaign_unclaimed_autoreconcile_limit
                ),
                campaign_stuck_act_settings=ActSettings(
                    mode=arguments.campaign_stuck_act, limit=arguments.campaign_stuck_act_limit
                ),
                review_single_owner=arguments.review_single_owner,
                storage_retention=True,
                code_review_git_remotes=remotes_file,
                review_destinations=review_destinations,
            )
            # The state is initialized and current (create_app checked it): audit the load.
            record_at_start(_database_path(arguments.state_dir), trust_policy)
            app.state.provider_trust_path = arguments.provider_trust
            app.state.providers_required = True
            if review_tiers is not None:
                app.state.review_jobs.tiers = review_tiers
            from .campaign_submissions import AgentSubmissionConfig

            app.state.agent_submission = AgentSubmissionConfig(
                enabled=bool(arguments.agent_submissions),
                kill_switch_path=(
                    None
                    if arguments.agent_submission_kill_switch is None
                    else str(arguments.agent_submission_kill_switch)
                ),
            )
            app.state.campaign_providers_path = arguments.campaign_providers
            if owner is not None:
                previous_lifespan = app.router.lifespan_context

                @asynccontextmanager
                async def owner_lifespan(application):
                    # Uvicorn re-raises SIGTERM before run() returns: release the
                    # owner during ASGI shutdown, retaining the app's lifespan.
                    primary_failed = False
                    try:
                        async with previous_lifespan(application) as state:
                            yield state
                    except BaseException:
                        primary_failed = True
                        raise
                    finally:
                        if not close_owner() and not primary_failed:
                            raise RuntimeError("runtime owner shutdown failed") from None

                app.router.lifespan_context = owner_lifespan
            if monitor_service is not None:
                monitored_lifespan = app.router.lifespan_context

                @asynccontextmanager
                async def monitor_lifespan(application):
                    # The opt-in listener runs only while the app is serving.
                    async with monitored_lifespan(application) as state:
                        try:
                            monitor_service.start()
                        except Exception as error:
                            print(f"serve monitor listener blocked: {error}", file=sys.stderr)
                            raise
                        try:
                            yield state
                        finally:
                            monitor_service.stop()

                app.router.lifespan_context = monitor_lifespan
            try:
                service_lock = maintenance_lock.shared(arguments.state_dir)
                service_lock.__enter__()
            except (StoreError, OSError) as error:
                print(f"serve failed: {error}", file=sys.stderr)
                return 1
            try:
                uvicorn.run(
                    app,
                    host=arguments.bind_host,
                    port=arguments.port,
                )
            finally:
                service_lock.__exit__(None, None, None)
        except (ValueError, OSError) as error:
            # Only the common mistake, a directory without control state, is worth a short message.
            missing = state_hint(arguments.state_dir)
            if missing is None:
                raise
            print_message(f"serve failed: {describe_error(error)}")
            print_hint(missing)
            return 1
        finally:
            # Also cover app construction, startup/bind failures and runners that
            # never entered lifespan. RuntimeOwnerComposition.close is one-shot.
            if monitor_service is not None:
                monitor_service.stop()
            close_owner()
            # A clean stop leaves no WAL behind (a no-op in rollback-journal mode).
            from .db_journal import checkpoint_on_stop
            from .store import DATABASE_NAME

            checkpoint_on_stop(arguments.state_dir / DATABASE_NAME)
        return 78 if cleanup_failed else 0
    raise AssertionError("unreachable")


if __name__ == "__main__":
    raise SystemExit(main())
