"""What may run without a person: two read-only views over existing records (ADR 0353).

``pending_campaigns`` is the delegated approver's work list. An approver is a separate principal,
so the campaign reads (audit O-05: an agent reads only what it submitted) show it nothing. A
credential enrolled with ``campaign:decide_delegated`` may list, for one delegation it can already
decide under, the campaigns still waiting for a first approval: the ids and digests that the
approval request must name, the cap, and whether the campaign is a re-run or was routed to this
delegation by its own agent host. Never the name, the spec, the submitter or anything about a
campaign that is not waiting.

``unattended_authority`` is the owner's one read of what the agents of a project may do unattended:
the active delegations with what is left of them, the live agents and their reported caps, the
approver's health, recent delegated decisions, and what still needs a person. An agent with
``campaign:read`` gets the same shape with other principals' facts withheld.

Nothing here decides, writes or grants. The delegated decision re-evaluates every rule under its
own write lock (``delegated_decisions``); a value shown here may be stale by then. Agent and
approver states are what their hosts reported, not proof that anything ran.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from .agent_talk import HOST_EVENT, REPORT_BOUNDARY, REPORT_EVENT, AgentTalkStore
from .approval_delegations import _agent_summary, _check_page, _launch_plan_usage, _summary
from .campaign_read_scope import own_decision_clause, reads_every_campaign
from .campaign_rerun import lineage_of
from .delegated_decisions import DECIDE_SCOPE, DelegatedDecisionStore
from .delegation_rules import (
    _creator_reasons,
    approval_count,
    committed_cents,
    involvement_reasons,
    parse_terms,
)
from .mcp_effects import ALWAYS_HUMAN_ADDITIONS
from .store import Forbidden, _connect, _parse_utc, _utc_string, canonical_digest, utc_now

# A report whose status says this is an approver's, not a research agent's.
APPROVER_KIND = "delegated_approver"
ROUTE_THIS = "this_delegation"
ROUTE_OTHER = "other_delegation"
ROUTE_OWNER = "owner"
ROUTE_UNREPORTED = "unreported"
MAX_LISTED = 200
RECENT_DECISIONS = 20
RECENT_WINDOW = timedelta(hours=24)
# The heartbeat is the reporter's own claim: capped, so a dead approver is stale in 15 minutes.
MIN_HEARTBEAT, MAX_HEARTBEAT = 10, 300
# An approver is healthy while its last report is at most this many heartbeats old.
STALE_HEARTBEATS = 3
WITHHELD = {"withheld": "only a person reads what other principals reported"}

BOUNDARY = (
    "A read of recorded state; it grants nothing. Every delegated approval is decided again from "
    "the delegation's written terms when it is requested. " + REPORT_BOUNDARY
)
# What a delegation never covers (ADR 0122), whatever the terms or the approver's settings, and
# what no grant or involvement level automates for MCP connectors (ADR 0355).
ALWAYS_HUMAN = (
    ("outside_delegation", "Any campaign outside every delegation listed as unattended."),
    ("spec_or_cap_change", "Changing a spec, raising a cap or adding budget."),
    ("unlock_or_preapproval", "An unlock requirement or a review the delegation has no rule for."),
    ("delegation_change", "Creating, renewing, replacing or revoking a delegation."),
    ("involvement_change", "Setting an involvement level, up or down."),
    ("own_campaign", "Approval by the principal or run tree that submitted the campaign."),
    *ALWAYS_HUMAN_ADDITIONS,
)


# -- the approver's work list -----------------------------------------------------------------


def _reported_routes(
    connection: sqlite3.Connection, org_id: str, project_id: str, rows: Iterable[Mapping[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Campaign id -> the approval route its own agent host last reported for it. Only a report
    by the principal that submitted the campaign counts: no other agent can route it."""
    submitters = {row["id"]: row["submitted_by_principal_id"] for row in rows}
    if not submitters:
        return {}
    oldest = min(row["created_at"] for row in rows)
    found: dict[str, dict[str, Any]] = {}
    for event in connection.execute(
        "SELECT actor_principal_id, payload_json FROM events WHERE org_id=? AND project_id=? "
        "AND event_type=? AND created_at>=? AND json_extract(payload_json,'$.has_proposals')=1 "
        "ORDER BY cursor",
        (org_id, project_id, REPORT_EVENT, oldest),
    ):
        for proposal in json.loads(event["payload_json"]).get("proposals") or ():
            campaign = proposal.get("campaign_id") if isinstance(proposal, dict) else None
            if not isinstance(campaign, str) or submitters.get(campaign) is None:
                continue
            approval = proposal.get("approval")
            if event["actor_principal_id"] == submitters[campaign] and isinstance(approval, dict):
                found[campaign] = approval  # the latest report wins
    return found


def _route(approval: Mapping[str, Any] | None, delegation_id: str) -> str:
    if approval is None:
        return ROUTE_UNREPORTED
    if approval.get("route") != "delegation":
        return ROUTE_OWNER
    return ROUTE_THIS if approval.get("delegation_id") == delegation_id else ROUTE_OTHER


def pending_campaigns(
    store: DelegatedDecisionStore, principal, delegation_id: str, offset: int = 0, limit: int = 50
) -> dict[str, Any]:
    """Campaigns of the delegation's project waiting for their first approval, oldest first.
    Empty unless the delegation is active: an ended one decides nothing."""
    _check_page(offset, limit)
    connection = _connect(store.database_path)
    try:
        connection.execute("BEGIN")
        actor = store._actor(connection, principal)
        if actor.get("kind") == "worker":
            raise Forbidden("Workers cannot make delegated decisions.")
        if actor["role"] != "human" or store._external_scope(connection, actor):
            store._scope(connection, actor, DECIDE_SCOPE)
        delegation = store._visible(connection, actor, delegation_id)
        state = _summary(delegation)["state"]
        rows = (
            connection.execute(
                """SELECT c.id, c.revision, c.spec_digest, c.budget_cap_cents, c.created_at,
                c.submitted_by_principal_id FROM campaigns c WHERE c.project_id=? AND c.org_id=?
                AND c.status='submitted' AND NOT EXISTS (SELECT 1 FROM campaign_approvals a
                WHERE a.campaign_id=c.id) ORDER BY c.created_at, c.id LIMIT ? OFFSET ?""",
                (delegation["project_id"], delegation["org_id"], limit, offset),
            ).fetchall()
            if state == "active"
            else []
        )
        routes = _reported_routes(connection, delegation["org_id"], delegation["project_id"], rows)
        return {
            "delegation_id": delegation["id"],
            "project_id": delegation["project_id"],
            "state": state,
            # Changes when the delegation, or what it has committed, changes: a request refused
            # only for the ceiling is worth asking again. Opaque; it carries no amount.
            "state_token": canonical_digest(
                [
                    delegation["id"],
                    delegation["revision"],
                    state,
                    committed_cents(connection, delegation["id"]),
                    approval_count(connection, delegation["id"]),
                ]
            ),
            "campaigns": [
                {
                    "campaign_id": row["id"],
                    "revision": row["revision"],
                    "spec_digest": row["spec_digest"],
                    "budget_cap_cents": row["budget_cap_cents"],
                    "submitted_at": row["created_at"],
                    "is_rerun": lineage_of(connection, row["id"], delegation["project_id"])
                    is not None,
                    "route": _route(routes.get(row["id"]), delegation["id"]),
                }
                for row in rows
            ],
        }
    finally:
        connection.close()


# -- the authority view -----------------------------------------------------------------------


def _delegations(connection, actor, project_id, now) -> list[dict[str, Any]]:
    everything = reads_every_campaign(actor)
    found = []
    for row in connection.execute(
        """SELECT * FROM approval_delegations WHERE project_id=? AND org_id=? AND status='active'
        ORDER BY created_at DESC, id LIMIT ?""",
        (project_id, actor["org_id"], MAX_LISTED),
    ).fetchall():
        summary = _summary(row, now)
        if summary["state"] != "active":
            continue
        terms = parse_terms(row)
        blocked = _creator_reasons(connection, row, None)
        if terms is None:
            blocked.append("delegation_terms_invalid")
        # The project's own level; a campaign's or agent's can still be lower.
        blocked += [
            code for code in involvement_reasons(connection, row, now) if code not in blocked
        ]
        usage: dict[str, Any] = {"withheld": "usage sums campaigns other principals submitted"}
        if terms is not None:
            committed = committed_cents(connection, row["id"])
            approvals = approval_count(connection, row["id"])
            remaining = max(terms.budget_ceiling_cents - committed, 0)
            left = None if terms.max_approvals is None else max(terms.max_approvals - approvals, 0)
            if remaining == 0:
                blocked.append("ceiling_reached")
            if left == 0:
                blocked.append("max_approvals_reached")
            if everything:
                usage = {
                    "committed_cents": committed,
                    "remaining_cents": remaining,
                    "approvals": approvals,
                    "approvals_remaining": left,
                    "next_campaign_max_cents": min(remaining, terms.per_run_cap_cents),
                    **_launch_plan_usage(connection, row),
                }
        found.append(
            {
                **(summary if everything else _agent_summary(summary)),
                "usage": usage,
                "effective": not blocked,
                "blocked_by": blocked,
            }
        )
    return found


def _holds_decide_scope(connection, principal_id: str, project_id: str, now: datetime) -> bool:
    """Whether the reporting principal has a live credential that may decide in this project: an
    ordinary agent that calls itself an approver is not one."""
    for row in connection.execute(
        """SELECT e.actions_json, c.expires_at FROM external_agent_scopes e
        JOIN credentials c ON c.id=e.credential_id JOIN principals p ON p.id=c.principal_id
        WHERE c.principal_id=? AND c.project_id=? AND c.revoked_at IS NULL
        AND p.revoked_at IS NULL""",
        (principal_id, project_id),
    ):
        live = row["expires_at"] is None or _parse_utc(row["expires_at"]) > now
        if live and DECIDE_SCOPE in json.loads(row["actions_json"]):
            return True
    return False


def _serving(status: Mapping[str, Any]) -> dict[str, str]:
    """Delegation id -> ``ok`` (the approver asks for its campaigns) or a code for why not.

    An approver keeps serving its other delegations when one has ended, and its other campaigns
    when one was refused ``self_approval``: it then reports ``degraded`` with ``serving`` telling
    them apart. In any state but those two it asks for nothing. A report without the field says
    only ``state``, so there anything but ``ok`` counts as serving nothing."""
    state, reported = status.get("state"), status.get("serving")
    if isinstance(reported, dict):
        asking = state in ("ok", "degraded")
        return {
            d: code if asking or code != "ok" else "reported_not_ok"
            for d, code in reported.items()
            if isinstance(code, str)
        }
    named = status.get("delegations")
    return {
        d: "ok" if state == "ok" else "reported_not_ok"
        for d in (named if isinstance(named, list) else ())
        if isinstance(d, str)
    }


def _approver(connection, project_id, summary, report, now) -> dict[str, Any]:
    status = report["status"]
    beat = status.get("heartbeat_seconds")
    beat = min(max(beat, MIN_HEARTBEAT), MAX_HEARTBEAT) if type(beat) is int else MIN_HEARTBEAT
    age = max((now - _parse_utc(report["reported_at"])).total_seconds(), 0.0)
    problems = []
    if not _holds_decide_scope(connection, report["host_principal_id"], project_id, now):
        problems.append("reporter_cannot_decide")
    if age > beat * STALE_HEARTBEATS:
        problems.append("report_stale")
    if summary["killed"]:
        problems.append("project_killed")
    if summary["paused"]:
        problems.append("paused")
    serving = _serving(status)
    if status.get("state") != "ok" and "ok" not in serving.values():
        problems.append("reported_not_ok")
    counts, served = status.get("counts"), status.get("delegations")
    return {
        "approver": summary["agent"],
        "principal_id": report["host_principal_id"],
        "bound_principal_id": summary["bound_host_principal_id"],
        "healthy": not problems,
        "problems": problems,
        "reported_state": status.get("state"),
        "reported_code": status.get("code"),
        "last_report_at": report["reported_at"],
        "last_report_age_seconds": int(age),
        "heartbeat_seconds": beat,
        "delegations": [d for d in served if isinstance(d, str)]
        if isinstance(served, list)
        else [],
        "serving": serving,
        "approve_reruns": status.get("approve_reruns") is True,
        "approve_unrouted": status.get("approve_unrouted") is True,
        "counts": counts if isinstance(counts, dict) else {},
    }


def _hosts(connection, talk: AgentTalkStore, actor, project_id, now):
    """(agents, approvers) of the project, from their hosts' reports."""
    agents, approvers = [], []
    names = [
        row[0]
        for row in connection.execute(
            "SELECT DISTINCT json_extract(payload_json,'$.agent') FROM events WHERE org_id=? AND "
            "project_id=? AND event_type IN (?,?) ORDER BY 1 LIMIT ?",
            (actor["org_id"], project_id, REPORT_EVENT, HOST_EVENT, MAX_LISTED),
        )
        if isinstance(row[0], str)
    ]
    references: dict[str, set[str]] = {}
    if names:
        for proposal in talk._proposals(connection, actor, project_id).values():
            approval = proposal.get("approval")
            if isinstance(approval, dict) and isinstance(approval.get("delegation_id"), str):
                references.setdefault(proposal.get("agent"), set()).add(approval["delegation_id"])
    # One walk over the project's events for all of its agents.
    known = talk._project_events(connection, actor, project_id) if names else {}
    for name in names:
        summary = talk._summary(connection, actor, project_id, name, known)
        report = talk._latest_report(connection, actor, project_id, name)
        status = report["status"] if report else {}
        if status.get("kind") == APPROVER_KIND:
            approvers.append(_approver(connection, project_id, summary, report, now))
            continue
        caps = status.get("caps")
        agents.append(
            {
                "agent": name,
                "principal_id": summary["host_principal_id"],
                "bound_principal_id": summary["bound_host_principal_id"],
                "reported_state": summary["state"],
                "last_report_at": summary["reported_at"],
                "paused": summary["paused"],
                "killed": summary["killed"],
                "caps": caps if isinstance(caps, dict) else None,
                "policy_sha256": status.get("policy_sha256"),
                "model_cents_today": summary["model_cents_today"],
                "compute_cents_today": summary["compute_cents_today"],
                "open_proposals": summary["open_proposals"],
                # The delegations this agent's own proposals were routed to so far.
                "delegation_references": sorted(references.get(name, ())),
            }
        )
    return agents, approvers


def _activity(connection, actor, project_id, now) -> dict[str, Any]:
    """Recent delegated campaign approvals and escalations (an agent sees its own only)."""
    clause, args = own_decision_clause(actor, "d.campaign_id", "d.actor_principal_id")
    base = (
        "FROM delegated_decisions d WHERE d.project_id=? AND d.org_id=? AND d.kind='approval'"
        + clause
    )
    scope = (project_id, actor["org_id"], *args)
    last = {
        row["outcome"]: row["at"]
        for row in connection.execute(
            f"SELECT d.outcome, MAX(d.created_at) AS at {base} GROUP BY d.outcome", scope
        )
    }
    since = _utc_string(now - RECENT_WINDOW)
    recent = {
        row["outcome"]: row["n"]
        for row in connection.execute(
            f"SELECT d.outcome, COUNT(*) AS n {base} AND d.created_at>=? GROUP BY d.outcome",
            (*scope, since),
        )
    }
    keys = ("delegation_id", "campaign_id", "outcome", "actor_principal_id", "created_at")
    latest = []
    for row in connection.execute(
        f"SELECT d.* {base} ORDER BY d.created_at DESC, d.rowid DESC LIMIT ?",
        (*scope, RECENT_DECISIONS),
    ):
        item = {key: row[key] for key in keys}
        item["reasons"] = (row["reason"] or "").split(",") if row["reason"] else []
        if not reads_every_campaign(actor) and item["actor_principal_id"] != actor["id"]:
            del item["actor_principal_id"]
        latest.append(item)
    return {
        "last_decision_at": max(last.values(), default=None),
        "last_approved_at": last.get("approved"),
        "last_escalated_at": last.get("escalated"),
        "last_24h": {
            "approved": recent.get("approved", 0),
            "escalated": recent.get("escalated", 0),
        },
        "latest": latest,
    }


def _unattended(delegations, approvers, everything: bool):
    """(entries, reasons nothing or not everything runs without a person)."""
    entries, needs = [], []
    healthy = [a for a in approvers if a["healthy"]]
    for item in delegations:
        serving = [a for a in healthy if a["serving"].get(item["id"]) == "ok"]
        if not item["effective"] or not serving:
            continue
        terms = item["terms"]
        entry = {
            "delegation_id": item["id"],
            "expires_at": item["expires_at"],
            "per_campaign_cap_cents": terms["per_run_cap_cents"],
            "allowed_providers": terms["allowed_providers"],
            "exact_specs_only": terms.get("launch_plan") is not None,
            "paid_review_rule": terms.get("review_rule") is not None,
            "reruns": any(a["approve_reruns"] for a in serving),
            "unrouted_campaigns": any(a["approve_unrouted"] for a in serving),
        }
        if everything:
            entry["approvers"] = [a["approver"] for a in serving]
            entry["next_campaign_max_cents"] = item["usage"]["next_campaign_max_cents"]
            entry["remaining_cents"] = item["usage"]["remaining_cents"]
            entry["approvals_remaining"] = item["usage"]["approvals_remaining"]
        entries.append(entry)
    if not any(d["effective"] for d in delegations):
        needs.append(("no_effective_delegation", "No active delegation can approve anything now."))
    elif not healthy:
        needs.append(("no_healthy_approver", "No delegated approver is reporting healthy."))
    elif not entries:
        needs.append(("no_delegation_served", "No healthy approver serves an active delegation."))
    if not entries:
        needs.append(("every_campaign", "Every campaign waits for a person's approval."))
    else:
        needs.append(("routed_to_owner", "Campaigns whose agent policy routed them to the owner."))
        if not all(e["reruns"] for e in entries):
            needs.append(("rerun", "Re-runs, where the approver's re-run option is off."))
        if not all(e["unrouted_campaigns"] for e in entries):
            needs.append(
                ("not_routed", "Campaigns whose agent policy did not route them to the delegation.")
            )
        if not all(e["paid_review_rule"] for e in entries):
            needs.append(("paid_review", "Paid-route stages, where there is no review rule."))
    needs += ALWAYS_HUMAN
    return entries, [{"code": code, "detail": detail} for code, detail in needs]


def unattended_authority(
    store: DelegatedDecisionStore, talk: AgentTalkStore, principal, project_id: str
) -> dict[str, Any]:
    connection = _connect(store.database_path)
    try:
        connection.execute("BEGIN")  # one snapshot: the parts agree with each other
        actor = store._reader(connection, principal)
        store._project(connection, actor, project_id)
        now = _parse_utc(utc_now())
        everything = reads_every_campaign(actor)
        delegations = _delegations(connection, actor, project_id, now)
        agents, approvers = _hosts(connection, talk, actor, project_id, now)
        entries, needs = _unattended(delegations, approvers, everything)
        return {
            "project_id": project_id,
            "as_of": _utc_string(now),
            "delegations": delegations,
            "agents": agents if everything else dict(WITHHELD),
            "approvers": approvers if everything else dict(WITHHELD),
            "approver_healthy": any(a["healthy"] for a in approvers),
            "delegated_approvals": _activity(connection, actor, project_id, now),
            "may_run_unattended": entries,
            "requires_human": needs,
            "boundary": BOUNDARY,
        }
    finally:
        connection.close()


__all__ = ["APPROVER_KIND", "pending_campaigns", "unattended_authority"]
