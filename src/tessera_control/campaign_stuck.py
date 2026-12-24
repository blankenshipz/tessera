"""Stuck-campaign detector (platform, read-mostly): findings, receipts and acknowledgement.

The campaign runner drives campaigns, but nothing watched for one that stopped making progress.
This module scans a project's campaigns for seven conditions, records each as a finding with a
reason code and a suggested next action, and puts every state change on a receipt (an event whose
payload carries a digest of the evidence). It takes no action on a campaign: it never cancels,
resumes, resolves or retries anything. A person (or an agent holding the scope) acts through the
existing routes; acknowledging a finding only says it has been seen.

Reason codes and suggested actions:

* ``campaign_blocked``: the campaign is ``blocked`` (evidence names the stop reason).
* ``blocked_past_bound``: a campaign blocked because every stage that is left waits on an unknown
  outcome (ADR 0234: its ``campaign.blocked`` event names ``needs_operator``) has stayed blocked
  past that event's ``bound_seconds``; evidence names the holding stage and the bound.
* ``delegation_lapsed``: ``paused_delegation_lapsed``.
* ``attempt_outcome_unknown``: an attempt is ``unknown`` or a stage is ``blocked_unknown``. A
  Salad stage held because it may not move to another profile (ADR 0169) adds
  ``salad_profile_decision`` to the evidence: the closed outcome (``post_start_switch_refused``
  after a possible start, or ``profile_not_approved``), the attempt number and ``started``; the
  retry decision is a person's (or an approved delegation's).
* ``stale_execution_lease``: a live grant's latest lease expired more than the grace ago.
* ``runner_lease_stale``: the runner lease expired more than the grace ago while campaigns are
  active (one finding per affected campaign).
* ``salad_slot_mismatch`` (ADR 0241): an active campaign has Salad attempts on a worker whose
  fresh executor capacity report counts more routes in flight than control has ``executing``
  attempts for it, or the guardian reports more open frames than control's slot ledger holds.
  Evidence is the four counts only.
* ``no_progress``: an active campaign and all its stages and attempts unchanged for
  ``unchanged_seconds`` and not already explained by a code above. A verified run's bookkeeping
  step held past its automatic replays (ADR 0237) is reported at once under the same code (the
  findings code check is fixed), one finding per held step, with ``bookkeeping_held`` and the
  ``needs operator`` sentence in evidence and its own suggested action. A Salad stage held for a
  stale operator config or a credential version mismatch (ADR 0304) longer than 30 minutes is
  reported under the same code with ``operator_hold`` (the hold kind) and ``held_seconds`` in
  evidence and its own suggested action; record-only.
  The generic finding is not made for a campaign an agent or a person paused (ADR 0061): the pause
  explains the silence. A ``submitted`` campaign gets its own suggested action (approve or cancel).

Evidence is ids, statuses and ages in seconds only; no spec, input, output or log content.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime
from typing import Any

from . import campaign_heavy_guard_readout as heavy_readout
from . import campaign_hold
from .campaign_read_scope import own_clause
from .store import Store, _parse_utc, _utc_string

log = logging.getLogger(__name__)

CODES = {
    "campaign_blocked": "inspect_stop_reason_then_resume_or_cancel",
    # ADR 0234: a person reconciles the named stage's unknown attempt, or cancels the campaign
    # (a held stage is finished for the stage-cancel route, and a blocked campaign refuses it).
    "blocked_past_bound": "reconcile_the_named_unknown_attempt_or_cancel_the_campaign",
    "delegation_lapsed": "renew_delegation_by_reapproval",
    "attempt_outcome_unknown": "resolve_unknown_attempt",
    "stale_execution_lease": "reconcile_or_cancel_the_grant",
    "runner_lease_stale": "check_the_campaign_runner_service",
    "no_progress": "check_provider_capacity_or_cancel",
    # ADR 0241: the executor or guardian counts more routes than control's slot ledger holds.
    "salad_slot_mismatch": "reconcile_the_slot_ledger_with_executor_and_guardian",
    # ADR 0107: the heavy-stage placement guard.
    "heavy_stage_on_local": "check_salad_credential_or_profile",
    "heavy_stage_refused_local": "restore_remote_capacity_or_allow_local",
}
# ADR 0304 addendum: the suggested action for a stage held for its operator config or its
# credential version (reported under ``no_progress``; the step never acts on it).
HOLD_ACTIONS = {
    "operator_config_stale": "restore_or_apply_the_operator_config_then_restart_control",
    "credential_version_mismatch": "update_the_profile_credential_version_then_restart_control",
}
# The generic ``no_progress`` advice for a campaign that still waits for its approval: nothing runs
# before a person (or an approved delegation) decides, so provider capacity is not the question.
SUBMITTED_ACTION = "approve_or_cancel_the_submitted_campaign"
# Statuses a steering pause holds (``campaign_steering.STEERABLE``). A pause never holds a cancel,
# so a ``cancel_requested`` campaign that stops moving is still reported.
PAUSE_HOLDS = ("running", "stopping")
ACTIVE = ("submitted", "running", "stopping", "cancel_requested")
TERMINAL_CAMPAIGN = ("succeeded", "stopped", "failed", "cancelled")
HEAVY_LIVE_ATTEMPT = ("reserved", "granted", "admitted", "running")
LIVE_ATTEMPT = ("granted", "admitted", "running", "exited", "collected", "resolved", "measured")
STATUSES = ("open", "acknowledged", "resolved")
DEFAULT_UNCHANGED_SECONDS = 3600
DEFAULT_LEASE_GRACE_SECONDS = 300
UNCHANGED_RANGE = (60, 30 * 86400)
GRACE_RANGE = (0, 86400)
DETECTED = "campaign.stuck_detected"
ACKNOWLEDGED = "campaign.stuck_acknowledged"
RESOLVED = "campaign.stuck_resolved"
SETTINGS_SET = "campaign.stuck_settings_set"


def create_stuck_schema(connection: sqlite3.Connection) -> None:
    """Shared by the migration and fresh databases so both converge. Additive, idempotent."""
    for statement in (
        """CREATE TABLE IF NOT EXISTS campaign_stuck_settings (
        org_id TEXT NOT NULL REFERENCES organizations(id),
        project_id TEXT NOT NULL REFERENCES projects(id),
        unchanged_seconds INTEGER NOT NULL CHECK(unchanged_seconds BETWEEN 60 AND 2592000),
        lease_grace_seconds INTEGER NOT NULL CHECK(lease_grace_seconds BETWEEN 0 AND 86400),
        revision INTEGER NOT NULL CHECK(revision >= 1),
        updated_by_principal_id TEXT NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY(org_id, project_id))""",
        """CREATE TABLE IF NOT EXISTS campaign_stuck_findings (
        id TEXT PRIMARY KEY,
        org_id TEXT NOT NULL REFERENCES organizations(id),
        project_id TEXT NOT NULL REFERENCES projects(id),
        campaign_id TEXT NOT NULL REFERENCES campaigns(id),
        stage_key TEXT,
        code TEXT NOT NULL CHECK(code IN ('campaign_blocked','delegation_lapsed',
            'attempt_outcome_unknown','stale_execution_lease','runner_lease_stale',
            'no_progress','heavy_stage_on_local','heavy_stage_refused_local',
            'salad_slot_mismatch')),
        subject TEXT NOT NULL,
        suggested_action TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('open','acknowledged','resolved')),
        occurrences INTEGER NOT NULL CHECK(occurrences >= 1),
        first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, resolved_at TEXT,
        evidence_json TEXT NOT NULL, receipt_sha256 TEXT NOT NULL,
        acknowledged_by TEXT, acknowledged_at TEXT,
        note TEXT CHECK(note IS NULL OR length(note) <= 500))""",
        """CREATE INDEX IF NOT EXISTS campaign_stuck_findings_by_project
        ON campaign_stuck_findings(project_id, status, last_seen_at)""",
        """CREATE TRIGGER IF NOT EXISTS campaign_stuck_findings_no_delete
        BEFORE DELETE ON campaign_stuck_findings
        BEGIN SELECT RAISE(ABORT, 'stuck findings are permanent'); END""",
        """CREATE TRIGGER IF NOT EXISTS campaign_stuck_findings_identity
        BEFORE UPDATE ON campaign_stuck_findings WHEN
            NEW.id IS NOT OLD.id OR NEW.org_id IS NOT OLD.org_id
            OR NEW.project_id IS NOT OLD.project_id OR NEW.campaign_id IS NOT OLD.campaign_id
            OR NEW.code IS NOT OLD.code OR NEW.subject IS NOT OLD.subject
            OR NEW.first_seen_at IS NOT OLD.first_seen_at
        BEGIN SELECT RAISE(ABORT, 'a stuck finding keeps its identity'); END""",
    ):
        connection.execute(statement)


def finding_id(campaign_id: str, code: str, subject: str) -> str:
    raw = f"{campaign_id}|{code}|{subject}".encode()
    return "stuck_" + hashlib.sha256(raw).hexdigest()[:32]


def receipt_digest(fid: str, code: str, evidence: dict[str, Any], occurrence: int) -> str:
    body = {"finding_id": fid, "code": code, "evidence": evidence, "occurrence": occurrence}
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def get_settings(connection: sqlite3.Connection, org_id: str, project_id: str) -> dict[str, int]:
    row = connection.execute(
        "SELECT unchanged_seconds, lease_grace_seconds FROM campaign_stuck_settings "
        "WHERE org_id=? AND project_id=?",
        (org_id, project_id),
    ).fetchone()
    if row is None:
        return {
            "unchanged_seconds": DEFAULT_UNCHANGED_SECONDS,
            "lease_grace_seconds": DEFAULT_LEASE_GRACE_SECONDS,
        }
    return {k: int(row[k]) for k in ("unchanged_seconds", "lease_grace_seconds")}


def _age(now: datetime, stamp: str | None) -> int:
    return 0 if not stamp else max(0, int((now - _parse_utc(stamp)).total_seconds()))


def _stale_past_grace(now: datetime, expires_at: str | None, grace: int) -> bool:
    """A lease whose ``expires_at`` passed more than ``grace`` seconds before ``now``: the one
    test detection applies to the runner lease and to an execution lease, and the fingerprint
    digests the same boolean (not the timestamp, which every renewal rewrites)."""
    return bool(expires_at) and _age(now, expires_at) > grace and _parse_utc(expires_at) < now


def _finding(campaign_id, code, subject, stage_key, evidence) -> dict[str, Any]:
    return {
        "id": finding_id(campaign_id, code, subject),
        "campaign_id": campaign_id,
        "stage_key": stage_key,
        "code": code,
        "subject": subject,
        "suggested_action": CODES[code],
        "evidence": evidence,
    }


def _heavy_local_attempts(
    connection: sqlite3.Connection, project_id: str, campaign_id: str, now: datetime
) -> list[dict[str, Any]]:
    """Live heavy attempts that recorded a local-fallback warning for that same attempt, as
    evidence dicts (plus ``stage_key``). ``explained`` says whether the guard recorded an explicit
    fallback reason (campaign_heavy_guard.explained); ``detail`` is the recorded guard detail."""
    from .campaign_heavy_guard import explained

    warned = {
        (e.get("stage_key"), e.get("attempt")): e
        for e in heavy_readout._events(
            connection, project_id, campaign_id, heavy_readout.FALLBACK_EVENT
        )
        if (e.get("mode") or "warn") == "warn"
    }
    out = []
    for a in connection.execute(
        "SELECT id, stage_key, attempt, status FROM campaign_stage_attempts "
        f"WHERE campaign_id=? AND status IN ({','.join('?' * len(HEAVY_LIVE_ATTEMPT))}) "
        "ORDER BY stage_key, attempt",
        (campaign_id, *HEAVY_LIVE_ATTEMPT),
    ).fetchall():
        event = warned.get((a["stage_key"], a["attempt"]))
        if event is None:
            continue
        reasons = list(event.get("reasons") or [])
        detail = event.get("detail")
        out.append(
            {
                "stage_key": a["stage_key"],
                "attempt_id": a["id"],
                "attempt": a["attempt"],
                "attempt_status": a["status"],
                "provider_id": event.get("provider_id"),
                "reasons": reasons,
                "signals": list(event.get("signals") or []),
                "detail": detail,
                "explained": bool(explained(reasons, detail)),
                "age_seconds": _age(now, event["_at"]),
            }
        )
    return out


def heavy_local_audit(
    connection: sqlite3.Connection, org_id: str, project_id: str, now: datetime
) -> list[dict[str, Any]]:
    """Owner audit: every heavy stage running on a local provider now, in any non-terminal
    campaign of the project, with whether its fallback was explained. Unlike the stuck finding it
    includes ``no_remote_profile`` placements. Read-only; each item carries ``campaign_id``."""
    out = []
    for c in connection.execute(
        "SELECT id, status FROM campaigns WHERE org_id=? AND project_id=? ORDER BY id",
        (org_id, project_id),
    ).fetchall():
        if c["status"] in TERMINAL_CAMPAIGN:
            continue
        for item in _heavy_local_attempts(connection, project_id, c["id"], now):
            out.append({"campaign_id": c["id"], **item})
    return out


EVENT_CHUNK_ROWS = 5000
MAX_DETECT_RETRIES = 2


def _event_windows(
    connection: sqlite3.Connection, project_id: str, *, chunk: int | None = None
) -> Iterator[tuple[int, int]]:
    """Cursor windows ``(low, high)`` of at most ``chunk`` project events, newest window first.

    Every heavy event scan runs one short statement per window (``cursor BETWEEN low AND
    high`` on the project's cursor index), so no single statement, and no read transaction,
    spans the whole event log: the control database is not in WAL mode and a long reader
    would keep every writer from committing."""
    size = chunk or EVENT_CHUNK_ROWS
    top = connection.execute(
        "SELECT MAX(cursor) FROM events WHERE project_id=?", (project_id,)
    ).fetchone()[0]
    while top is not None:
        low, count = connection.execute(
            "SELECT MIN(cursor), COUNT(*) FROM (SELECT cursor FROM events "
            "WHERE project_id=? AND cursor<=? ORDER BY cursor DESC LIMIT ?)",
            (project_id, top, size),
        ).fetchone()
        if low is None:
            return
        yield low, top
        if count < size:
            return
        top = low - 1


def _latest_blocked(connection: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    """The newest ``campaign.blocked`` event row of each campaign of the project, read in
    cursor windows (what ``ORDER BY cursor DESC LIMIT 1`` per campaign returned)."""
    latest: dict[str, Any] = {}
    for low, high in _event_windows(connection, project_id):
        for row in connection.execute(
            """SELECT json_extract(payload_json,'$.campaign_id') AS campaign_id,
            payload_json, created_at FROM events WHERE project_id=?
            AND event_type='campaign.blocked' AND cursor BETWEEN ? AND ? ORDER BY cursor DESC""",
            (project_id, low, high),
        ):
            if row["campaign_id"] is not None:
                latest.setdefault(row["campaign_id"], row)
    return latest


def _needs_operator_past_bound(
    connection: sqlite3.Connection,
    project_id: str,
    campaign_id: str,
    now: datetime,
    latest: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The latest ``campaign.blocked`` event of a blocked campaign, when it names a
    needs-operator reason (ADR 0234) and its bound has passed; evidence only.

    ``latest`` is the project's per-campaign newest blocked event (``_latest_blocked``)."""
    if latest is None:
        latest = _latest_blocked(connection, project_id)
    row = latest.get(campaign_id)
    if row is None:
        return None
    payload = json.loads(row["payload_json"])
    reason = payload.get("needs_operator")
    bound = payload.get("bound_seconds")
    if not isinstance(reason, str) or not isinstance(bound, int):
        return None
    age = _age(now, row["created_at"])
    if age < bound:
        return None
    return {
        "needs_operator": reason[:120],
        "stage_key": str(payload.get("stage_key") or "")[:80] or None,
        "bound_seconds": bound,
        "blocked_seconds": age,
    }


def _unknown_needs_operator(
    connection: sqlite3.Connection, org_id: str, project_id: str, event_type: str
) -> list[dict[str, Any]]:
    """Unsettled attempts of the project held ``unknown`` that a ``event_type`` event names,
    one row per distinct (attempt, code): the attempts first (a small set), then the events in
    cursor windows, so the log is never joined in one statement."""
    candidates = connection.execute(
        """SELECT a.id, a.campaign_id, a.stage_key, a.attempt, a.updated_at, a.status
        FROM campaign_stage_attempts a
        JOIN campaigns c ON c.id=a.campaign_id AND c.org_id=? AND c.project_id=?
        WHERE a.settled_cents IS NULL
        AND (a.status='unknown' OR EXISTS (SELECT 1 FROM campaign_salad_attempts sa
            WHERE sa.attempt_id=a.id AND sa.phase='unknown')) ORDER BY a.id""",
        (org_id, project_id),
    ).fetchall()
    if not candidates:
        return []
    wanted = {a["id"] for a in candidates}
    codes: dict[str, list[Any]] = {}
    for low, high in _event_windows(connection, project_id):
        for e in connection.execute(
            """SELECT DISTINCT json_extract(payload_json,'$.attempt_id') AS attempt_id,
            json_extract(payload_json,'$.code') AS code FROM events
            WHERE project_id=? AND event_type=? AND cursor BETWEEN ? AND ?""",
            (project_id, event_type, low, high),
        ):
            if e["attempt_id"] in wanted and e["code"] not in codes.setdefault(e["attempt_id"], []):
                codes[e["attempt_id"]].append(e["code"])
    out = []
    for a in candidates:
        for code in sorted(codes.get(a["id"], []), key=lambda c: "" if c is None else str(c)):
            out.append({**dict(a), "code": code})
    return out


def detect(
    connection: sqlite3.Connection,
    org_id: str,
    project_id: str,
    settings: dict[str, int],
    now: datetime,
) -> list[dict[str, Any]]:
    """Every stuck condition now present in the project, as findings (nothing is written)."""
    found: list[dict[str, Any]] = []
    campaigns = connection.execute(
        "SELECT id, status, stop_reason, updated_at, spec_json FROM campaigns "
        "WHERE org_id=? AND project_id=?",
        (org_id, project_id),
    ).fetchall()
    explained: set[str] = set()
    blocked_latest: dict[str, Any] | None = None
    profile_stops: dict[tuple[Any, Any], str] | None = None
    for c in campaigns:
        if c["status"] == "blocked":
            found.append(
                _finding(
                    c["id"],
                    "campaign_blocked",
                    "",
                    None,
                    {
                        "status": "blocked",
                        "stop_reason": (c["stop_reason"] or "")[:120] or None,
                        "age_seconds": _age(now, c["updated_at"]),
                    },
                )
            )
            if blocked_latest is None:
                blocked_latest = _latest_blocked(connection, project_id)
            past = _needs_operator_past_bound(connection, project_id, c["id"], now, blocked_latest)
            if past is not None:
                found.append(_finding(c["id"], "blocked_past_bound", "", past["stage_key"], past))
        elif c["status"] == "paused_delegation_lapsed":
            found.append(
                _finding(
                    c["id"],
                    "delegation_lapsed",
                    "",
                    None,
                    {
                        "status": c["status"],
                        "stop_reason": (c["stop_reason"] or "")[:120] or None,
                        "age_seconds": _age(now, c["updated_at"]),
                    },
                )
            )
    open_ids = [c["id"] for c in campaigns if c["status"] not in TERMINAL_CAMPAIGN]
    # Unknown attempt outcomes (and stages blocked on one).
    for cid in open_ids:
        unknown_stages: set[str] = set()
        for a in connection.execute(
            "SELECT id, stage_key, attempt, updated_at FROM campaign_stage_attempts "
            "WHERE campaign_id=? AND status='unknown'",
            (cid,),
        ):
            unknown_stages.add(a["stage_key"])
            explained.add(cid)
            found.append(
                _finding(
                    cid,
                    "attempt_outcome_unknown",
                    a["id"],
                    a["stage_key"],
                    {
                        "attempt_id": a["id"],
                        "attempt": a["attempt"],
                        "attempt_status": "unknown",
                        "age_seconds": _age(now, a["updated_at"]),
                    },
                )
            )
        for s in connection.execute(
            "SELECT stage_key, updated_at FROM campaign_stages "
            "WHERE campaign_id=? AND status='blocked_unknown'",
            (cid,),
        ):
            if s["stage_key"] in unknown_stages:
                continue
            explained.add(cid)
            # ADR 0169: a stage held for an explicit retry decision says so (closed codes).
            if profile_stops is None:
                profile_stops = _latest_profile_stops(connection, org_id, project_id)
            decision = _profile_decision(
                connection, org_id, project_id, cid, s["stage_key"], profile_stops
            )
            found.append(
                _finding(
                    cid,
                    "attempt_outcome_unknown",
                    s["stage_key"],
                    s["stage_key"],
                    {
                        "stage_status": "blocked_unknown",
                        **({} if decision is None else {"salad_profile_decision": decision}),
                        "age_seconds": _age(now, s["updated_at"]),
                    },
                )
            )
    # ADR 0237: a verified run's bookkeeping step held past its automatic replays.
    from .campaign_bookkeeping_hold import SUGGESTED_ACTION, finding_evidence, held_intents

    for cid in open_ids:
        for entry in held_intents(connection, cid):
            if not entry["needs_operator"]:
                continue
            explained.add(cid)
            finding = _finding(
                cid,
                "no_progress",
                f"{entry['attempt_id']}:{entry['step']}:{entry['slot']}",
                entry["stage_key"],
                finding_evidence(entry, _age(now, entry["updated_at"])),
            )
            finding["suggested_action"] = SUGGESTED_ACTION
            found.append(finding)
    # ADR 0233: the runner named an unknown attempt as needing an operator. In a campaign of any
    # status (a cancelled or failed one too) it is an ``attempt_outcome_unknown`` finding whose
    # evidence carries the closed ``needs_operator`` code, while it is still unknown and unsettled
    # (or, its terminal status kept, still held in the ``unknown`` phase and unsettled).
    from .campaign_reconciled_unknown import NEEDS_OPERATOR_EVENT

    by_attempt = {
        f["subject"]: f for f in found if f["code"] == "attempt_outcome_unknown" and f["subject"]
    }
    for n in _unknown_needs_operator(connection, org_id, project_id, NEEDS_OPERATOR_EVENT):
        code = str(n["code"] or "")[:80]
        if n["id"] in by_attempt:
            by_attempt[n["id"]]["evidence"]["needs_operator"] = code
            continue
        explained.add(n["campaign_id"])
        found.append(
            _finding(
                n["campaign_id"],
                "attempt_outcome_unknown",
                n["id"],
                n["stage_key"],
                {
                    "attempt_id": n["id"],
                    "attempt": n["attempt"],
                    "attempt_status": n["status"],
                    "needs_operator": code,
                    "age_seconds": _age(now, n["updated_at"]),
                },
            )
        )
    # ADR 0304 addendum: a Salad stage held for a stale operator config or a credential version
    # mismatch past STUCK_AFTER_SECONDS. Same code (the findings code check is fixed), marked
    # in evidence, record-only (never acted on); evidence is the kind, stage and age only.
    from .campaign_operator_holds import STUCK_AFTER_SECONDS, open_holds

    for c in campaigns:
        if c["id"] not in open_ids:
            continue
        holds = open_holds(connection, {"id": c["id"], "project_id": project_id}, now)
        for hold in holds:
            age = hold["age_seconds"]
            if age is None or age <= STUCK_AFTER_SECONDS:
                continue
            explained.add(c["id"])
            finding = _finding(
                c["id"],
                "no_progress",
                f"operator_hold:{hold['stage_key']}:{hold['kind']}",
                hold["stage_key"],
                {
                    "operator_hold": hold["kind"],
                    "held_seconds": age,
                    "threshold_seconds": STUCK_AFTER_SECONDS,
                },
            )
            finding["suggested_action"] = HOLD_ACTIONS[hold["kind"]]
            found.append(finding)
    grace = settings["lease_grace_seconds"]
    # A live grant whose newest lease expired well past its time.
    for cid in open_ids:
        rows = connection.execute(
            f"""SELECT a.id AS attempt_id, a.stage_key, g.id AS grant_id, g.status AS grant_status,
            l.id AS lease_id, l.expires_at FROM campaign_stage_attempts a
            JOIN execution_grants g ON g.id = a.grant_id
            JOIN execution_leases l ON l.id = (SELECT id FROM execution_leases
                WHERE grant_id=g.id ORDER BY issued_at DESC, id DESC LIMIT 1)
            WHERE a.campaign_id=? AND g.status IN ('active','cancel_requested')
            AND a.status IN ({",".join("?" * len(LIVE_ATTEMPT))})""",
            (cid, *LIVE_ATTEMPT),
        ).fetchall()
        for r in rows:
            over = _age(now, r["expires_at"])
            if _stale_past_grace(now, r["expires_at"], grace):
                explained.add(cid)
                found.append(
                    _finding(
                        cid,
                        "stale_execution_lease",
                        r["lease_id"],
                        r["stage_key"],
                        {
                            "lease_id": r["lease_id"],
                            "grant_id": r["grant_id"],
                            "grant_status": r["grant_status"],
                            "attempt_id": r["attempt_id"],
                            "expired_seconds_ago": over,
                        },
                    )
                )
    # ADR 0107: a heavy stage placed on a local executor while a remote profile exists, and one
    # the operator's refuse mode keeps waiting past the grace. Ids, codes and ages only.
    for cid in open_ids:
        guards = heavy_readout.stage_guards(connection, project_id, cid)
        if not guards:
            continue
        for item in _heavy_local_attempts(connection, project_id, cid, now):
            evidence = {k: v for k, v in item.items() if k != "stage_key"}
            finding = _finding(
                cid, "heavy_stage_on_local", item["attempt_id"], item["stage_key"], evidence
            )
            if item["reasons"] == ["no_remote_profile"]:
                # Configuration gap: no Salad profile exists. Same code (the findings code check
                # is fixed), marked in evidence, with its own suggested action.
                evidence["config_gap"] = "no_remote_profile"
                finding["suggested_action"] = "configure_a_salad_profile"
            found.append(finding)
        for key, guard in guards.items():
            if guard["mode"] != "refuse" or not guard["waiting"]:
                continue
            waited = _age(now, guard["recorded_at"])
            if waited <= grace:
                continue
            found.append(
                _finding(
                    cid,
                    "heavy_stage_refused_local",
                    key,
                    key,
                    {
                        "stage_key": key,
                        "attempt": guard.get("attempt"),
                        "reasons": list(guard["reasons"]),
                        "waiting_seconds": waited,
                        "grace_seconds": grace,
                    },
                )
            )
    # The runner service itself has stopped renewing its lease.
    runner = connection.execute(
        "SELECT expires_at FROM campaign_runner_lease WHERE singleton=1"
    ).fetchone()
    if runner is not None and _stale_past_grace(now, runner["expires_at"], grace):
        over = _age(now, runner["expires_at"])
        for c in campaigns:
            if c["status"] in ACTIVE:
                explained.add(c["id"])
                found.append(
                    _finding(
                        c["id"],
                        "runner_lease_stale",
                        "",
                        None,
                        {"status": c["status"], "runner_lease_expired_seconds_ago": over},
                    )
                )
    # No change at all, on a campaign nothing above explains.
    limit = settings["unchanged_seconds"]
    # Pausing and resuming both rewrite the campaign row, so the fingerprint already covers this.
    paused = {
        r["campaign_id"]
        for r in connection.execute(
            "SELECT campaign_id FROM campaign_steering "
            "WHERE org_id=? AND project_id=? AND paused=1",
            (org_id, project_id),
        )
    }
    for c in campaigns:
        if c["status"] not in ACTIVE or c["id"] in explained:
            continue
        if c["id"] in paused and c["status"] in PAUSE_HOLDS:
            continue  # held by an agent's or a person's pause (ADR 0061): not stuck
        if campaign_hold.waiting(c["spec_json"], c["status"], now) is not None:
            continue  # approved and deliberately waiting for its not_before: not stuck
        stamps = [c["updated_at"]]
        stamps += [
            r[0]
            for r in connection.execute(
                "SELECT updated_at FROM campaign_stages WHERE campaign_id=?", (c["id"],)
            )
        ]
        stamps += [
            r[0]
            for r in connection.execute(
                "SELECT updated_at FROM campaign_stage_attempts WHERE campaign_id=?", (c["id"],)
            )
        ]
        newest = max(_parse_utc(s) for s in stamps if s)
        idle = max(0, int((now - newest).total_seconds()))
        if idle > limit:
            finding = _finding(
                c["id"],
                "no_progress",
                "",
                None,
                {
                    "status": c["status"],
                    "unchanged_seconds": idle,
                    "threshold_seconds": limit,
                },
            )
            if c["status"] == "submitted":
                finding["suggested_action"] = SUBMITTED_ACTION
            found.append(finding)
    found.extend(_slot_mismatches(connection, project_id, open_ids, now))
    return sorted(found, key=lambda f: f["id"])


def _slot_mismatches(
    connection: sqlite3.Connection, project_id: str, open_ids: list[str], now: datetime
) -> list[dict[str, Any]]:
    """``salad_slot_mismatch`` findings (ADR 0241), one per campaign and worker."""
    if not open_ids:
        return []
    from .campaign_providers import get_provider
    from .campaign_salad_slots import _held, _Reader, slot_mismatch, unknown_holders

    try:
        provider = get_provider("salad")
    except KeyError:
        return []
    # The unknown-route verdicts are one indexed latest-state lookup per unknown route and
    # do not depend on the campaign or worker: compute the held list once per detect
    # (lazily, so a project with no valid executor report never pays for it) and share it.
    cache: list[list[dict[str, Any]]] = []

    def held_once() -> list[dict[str, Any]]:
        if not cache:
            reader = _Reader(connection)
            cache.append(_held(reader, provider, unknown_holders(reader)))
        return cache[0]

    found = []
    for cid in open_ids:
        workers = [
            r[0]
            for r in connection.execute(
                """SELECT DISTINCT g.worker_principal_id FROM campaign_stage_attempts a
                LEFT JOIN campaign_salad_attempts sa ON sa.attempt_id=a.id
                JOIN execution_grants g ON g.id=a.grant_id WHERE a.campaign_id=?
                AND (a.provider_id='salad' OR sa.attempt_id IS NOT NULL)
                ORDER BY 1""",
                (cid,),
            )
        ]
        for worker in workers:
            evidence = slot_mismatch(
                connection,
                provider,
                now=now,
                project_id=project_id,
                worker=worker,
                held=held_once,
            )
            if evidence is not None:
                found.append(_finding(cid, "salad_slot_mismatch", worker, None, evidence))
    return found


def _latest_profile_stops(
    connection: sqlite3.Connection, org_id: str, project_id: str
) -> dict[tuple[Any, Any], str]:
    """The newest Salad profile stop event payload per (campaign, stage), read in cursor
    windows (what ``ORDER BY cursor DESC LIMIT 1`` per stage returned)."""
    from .campaign_salad_fallback import STOP_EVENT

    latest: dict[tuple[Any, Any], str] = {}
    for low, high in _event_windows(connection, project_id):
        for row in connection.execute(
            """SELECT json_extract(payload_json,'$.campaign_id') AS campaign_id,
            json_extract(payload_json,'$.stage_key') AS stage_key, payload_json FROM events
            WHERE event_type=? AND org_id=? AND project_id=? AND cursor BETWEEN ? AND ?
            ORDER BY cursor DESC""",
            (STOP_EVENT, org_id, project_id, low, high),
        ):
            if row["campaign_id"] is not None and row["stage_key"] is not None:
                latest.setdefault((row["campaign_id"], row["stage_key"]), row["payload_json"])
    return latest


def _profile_decision(
    connection: sqlite3.Connection,
    org_id: str,
    project_id: str,
    campaign_id: str,
    key: str,
    latest: dict[tuple[Any, Any], str] | None = None,
) -> dict[str, Any] | None:
    """The closed outcome and attempt of the stage's latest Salad profile stop, when it is one
    that holds the stage (ADR 0151, strict rule of ADR 0169); else None."""
    from .campaign_salad_fallback import HOLDING

    if latest is None:
        latest = _latest_profile_stops(connection, org_id, project_id)
    row = None if (campaign_id, key) not in latest else {"payload_json": latest[(campaign_id, key)]}
    if row is None:
        return None
    try:
        body = json.loads(row["payload_json"])
    except ValueError:
        return None
    if body.get("outcome") not in HOLDING:
        return None
    attempt = body.get("attempt")
    return {
        "outcome": body["outcome"],
        "attempt": attempt if isinstance(attempt, int) else None,
        "started": body.get("started") if isinstance(body.get("started"), bool) else None,
    }


def _row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "stage_key": row["stage_key"],
        "code": row["code"],
        "suggested_action": row["suggested_action"],
        "status": row["status"],
        "first_seen_at": row["first_seen_at"],
        "last_seen_at": row["last_seen_at"],
        "resolved_at": row["resolved_at"],
        "occurrences": row["occurrences"],
        "evidence": json.loads(row["evidence_json"]),
        "receipt_sha256": row["receipt_sha256"],
        "acknowledged_by": row["acknowledged_by"],
        "acknowledged_at": row["acknowledged_at"],
        "note": row["note"],
    }


def _event_payload(f: dict[str, Any], receipt: str) -> dict[str, Any]:
    return {
        "finding_id": f["id"],
        "campaign_id": f["campaign_id"],
        "stage_key": f["stage_key"],
        "code": f["code"],
        "suggested_action": f["suggested_action"],
        "evidence": f["evidence"],
        "receipt_sha256": receipt,
    }


def scan_project(
    connection: sqlite3.Connection,
    org_id: str,
    project_id: str,
    now: datetime,
    actor_for: Callable[[str], str],
    *,
    planned: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Detect, then record: new findings open, cleared ones resolve, every change a receipt.

    Runs inside the caller's transaction. Idempotent for the same state and clock. The evidence of
    an occurrence is frozen at detection (its receipt digest covers exactly it), so a finding that
    is still detected only has its last-seen time and its suggested action (advice, not evidence;
    outside the digest) updated, with no new event; a reappearance after resolution is a new
    occurrence with new evidence and a new digest.

    ``planned`` is a detection the caller already made in autocommit (``scan_all`` does, so
    the heavy read-only analysis never holds the write lock); the existing findings are always
    re-read here, inside the write transaction, so a changed finding is never applied twice."""
    stamp = _utc_string(now)
    if planned is None:
        planned = detect(
            connection, org_id, project_id, get_settings(connection, org_id, project_id), now
        )
    found = {f["id"]: f for f in planned}
    existing = {
        r["id"]: r
        for r in connection.execute(
            "SELECT * FROM campaign_stuck_findings WHERE org_id=? AND project_id=?",
            (org_id, project_id),
        )
    }
    opened: list[dict[str, Any]] = []
    resolved: list[str] = []

    def emit(event: str, campaign_id: str, payload: dict[str, Any]) -> None:
        Store._event(
            connection,
            {"id": actor_for(campaign_id), "org_id": org_id},
            project_id,
            None,
            event,
            1,
            payload,
        )

    for fid, f in found.items():
        evidence_json = json.dumps(f["evidence"], sort_keys=True, separators=(",", ":"))
        old = existing.get(fid)
        if old is None or old["status"] == "resolved":
            occurrence = 1 if old is None else old["occurrences"] + 1
            receipt = receipt_digest(fid, f["code"], f["evidence"], occurrence)
            if old is None:
                connection.execute(
                    """INSERT INTO campaign_stuck_findings (id, org_id, project_id, campaign_id,
                    stage_key, code, subject, suggested_action, status, occurrences, first_seen_at,
                    last_seen_at, evidence_json, receipt_sha256)
                    VALUES (?,?,?,?,?,?,?,?, 'open', ?, ?, ?, ?, ?)""",
                    (fid, org_id, project_id, f["campaign_id"], f["stage_key"], f["code"],
                     f["subject"], f["suggested_action"], occurrence, stamp, stamp, evidence_json,
                     receipt),
                )  # fmt: skip
            else:
                connection.execute(
                    """UPDATE campaign_stuck_findings SET status='open', occurrences=?,
                    suggested_action=?, last_seen_at=?, resolved_at=NULL, evidence_json=?,
                    receipt_sha256=?, acknowledged_by=NULL, acknowledged_at=NULL, note=NULL
                    WHERE id=?""",
                    (occurrence, f["suggested_action"], stamp, evidence_json, receipt, fid),
                )
            emit(DETECTED, f["campaign_id"], _event_payload(f, receipt))
            fresh = connection.execute(
                "SELECT * FROM campaign_stuck_findings WHERE id=?", (fid,)
            ).fetchone()
            opened.append(_row(fresh))
        else:
            connection.execute(
                "UPDATE campaign_stuck_findings SET last_seen_at=?, suggested_action=? WHERE id=?",
                (stamp, f["suggested_action"], fid),
            )
    for fid, old in existing.items():
        if fid in found or old["status"] == "resolved":
            continue
        connection.execute(
            "UPDATE campaign_stuck_findings SET status='resolved', resolved_at=? WHERE id=?",
            (stamp, fid),
        )
        emit(
            RESOLVED,
            old["campaign_id"],
            {
                "finding_id": fid,
                "campaign_id": old["campaign_id"],
                "stage_key": old["stage_key"],
                "code": old["code"],
                "suggested_action": old["suggested_action"],
                "evidence": json.loads(old["evidence_json"]),
                "receipt_sha256": old["receipt_sha256"],
            },
        )
        resolved.append(fid)
    open_count = connection.execute(
        "SELECT COUNT(*) FROM campaign_stuck_findings WHERE org_id=? AND project_id=? "
        "AND status IN ('open','acknowledged')",
        (org_id, project_id),
    ).fetchone()[0]
    return {"scanned_at": stamp, "opened": opened, "resolved": resolved, "open_count": open_count}


# Every event type ``detect`` (and the helpers it calls) reads. The fingerprint digests the newest
# project cursor of each, so a new needs-operator or blocked event moves it. A NEW EVENT READER
# IN DETECTION MUST ADD ITS TYPE HERE. Deliberately absent: ``execution.lease_renewed`` and
# observation/progress events (nothing reads them) and ``worker.heartbeat`` (only the
# slot-mismatch capacity figure reads it; a heartbeat every ~20 s would move the fingerprint
# under any slow detection, and the next pass corrects that figure).
DETECTION_EVENT_TYPES = (
    "campaign.blocked",  # _latest_blocked
    "campaign.unknown_needs_operator",  # _unknown_needs_operator (NEEDS_OPERATOR_EVENT)
    "campaign.salad_profile_fallback_stopped",  # _latest_profile_stops (STOP_EVENT)
    heavy_readout.FALLBACK_EVENT,  # heavy guard readout and _heavy_local_attempts
    heavy_readout.WAITING_EVENT,
    heavy_readout.PLACED_EVENT,
    heavy_readout.UNEXPLAINED_EVENT,
    "campaign.stage_waiting_operator_config_stale",  # open_holds (ADR 0304 addendum)
    "campaign.stage_operator_config_hold_cleared",
    "campaign.stage_waiting_credential_version_mismatch",
    "campaign.stage_credential_hold_cleared",
)


def _state_fingerprint(
    connection: sqlite3.Connection, org_id: str, project_id: str, now: datetime
) -> str:
    """A digest of exactly what ``detect`` uses, to tell whether anything moved between the read
    detection and the write transaction (any difference means: detect again under the lock).

    Derived forms, not raw rows, wherever a high-frequency writer rewrites a column detection
    only uses through a threshold: the runner lease (its ``expires_at`` is rewritten every tick)
    and each grant's latest execution lease (``renewed_at``/``expires_at`` on every renewal) are
    digested as holder/identity plus the stale-past-grace boolean at this pass's ``now`` and the
    project's grace (``_stale_past_grace``, the helper detection uses). Campaign and stage rows
    are whole; attempt rows only in the columns detection reads; the events term is the newest
    project cursor of each type in ``DETECTION_EVENT_TYPES`` (one indexed lookup per type).
    When in doubt it is cheaper to detect again under the lock than to write a stale plan.
    """
    scope = "SELECT id FROM campaigns WHERE org_id=? AND project_id=?"
    args = (org_id, project_id)
    settings = get_settings(connection, org_id, project_id)
    grace = settings["lease_grace_seconds"]
    attempt_ids = f"SELECT id FROM campaign_stage_attempts WHERE campaign_id IN ({scope})"
    parts: list[Any] = [settings]
    queries = (
        ("SELECT * FROM campaigns WHERE org_id=? AND project_id=? ORDER BY id", args),
        (
            f"SELECT * FROM campaign_stages WHERE campaign_id IN ({scope}) "
            "ORDER BY campaign_id, rowid",
            args,
        ),
        (
            "SELECT id, campaign_id, stage_key, attempt, status, updated_at, settled_cents, "
            f"grant_id, provider_id FROM campaign_stage_attempts WHERE campaign_id IN ({scope}) "
            "ORDER BY id",
            args,
        ),
        (
            f"SELECT attempt_id, phase FROM campaign_salad_attempts WHERE attempt_id IN "
            f"({attempt_ids}) ORDER BY attempt_id",
            args,
        ),
        (
            "SELECT campaign_id, stage_key, attempt, step, ordinal, error_class "
            f"FROM campaign_step_intents WHERE campaign_id IN ({scope}) AND status='pending' "
            "AND error_class LIKE 'held:%' ORDER BY id",
            args,
        ),
        (
            "SELECT id, status, worker_principal_id FROM execution_grants WHERE id IN "
            f"(SELECT grant_id FROM campaign_stage_attempts WHERE campaign_id IN ({scope}) "
            "AND grant_id IS NOT NULL) ORDER BY id",
            args,
        ),
        (
            "SELECT max_concurrency FROM execution_project_limits WHERE project_id=?",
            (project_id,),
        ),
        (
            "SELECT status, count(*) FROM execution_grants WHERE project_id=? AND "
            "status IN ('active','cancel_requested') GROUP BY 1 ORDER BY 1",
            (project_id,),
        ),
        (
            "SELECT g.worker_principal_id, count(*) FROM campaign_stage_attempts a "
            "JOIN campaign_salad_attempts sa ON sa.attempt_id=a.id "
            "JOIN execution_grants g ON g.id=a.grant_id WHERE sa.phase='executing' "
            "GROUP BY 1 ORDER BY 1",
            (),
        ),
    )
    for sql, params in queries:
        parts.append([tuple(row) for row in connection.execute(sql, params).fetchall()])
    # Each grant's latest lease as detection picks it (issued_at, id): its id and staleness.
    leases = connection.execute(
        "SELECT DISTINCT g.id AS grant_id, l.id AS lease_id, l.expires_at FROM "
        "campaign_stage_attempts a JOIN execution_grants g ON g.id=a.grant_id "
        "JOIN execution_leases l ON l.id = (SELECT id FROM execution_leases "
        "WHERE grant_id=g.id ORDER BY issued_at DESC, id DESC LIMIT 1) "
        f"WHERE a.campaign_id IN ({scope}) ORDER BY g.id",
        args,
    ).fetchall()
    parts.append(
        [
            (r["grant_id"], r["lease_id"], _stale_past_grace(now, r["expires_at"], grace))
            for r in leases
        ]
    )
    runner = connection.execute(
        "SELECT singleton, holder_id, expires_at FROM campaign_runner_lease"
    ).fetchall()
    parts.append(
        [
            (r["singleton"], r["holder_id"], _stale_past_grace(now, r["expires_at"], grace))
            for r in runner
        ]
    )
    parts.append(
        [
            connection.execute(
                "SELECT COALESCE((SELECT cursor FROM events WHERE event_type=? AND +project_id=? "
                "ORDER BY cursor DESC LIMIT 1), 0)",
                (event_type, project_id),
            ).fetchone()[0]
            for event_type in DETECTION_EVENT_TYPES
        ]
    )
    parts.append(_slot_ledger_inputs(connection))
    return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()


def _slot_ledger_inputs(connection: sqlite3.Connection) -> Any:
    """The provider-wide Salad slot holders ``slot_mismatch`` counts (every project shares the
    width), so a hold taken or freed in another project while the scan waits for the lock moves
    the fingerprint. Only the cheap indexed rows are read (live routes, the unknown-route rows
    and open-frame holders): never the per-route events scan that gives an unknown route its
    verdict, since this runs three times per try, once under the write lock. The accepted
    consequence: a route-end confirmation that arrives during a pass does not move the
    fingerprint and is picked up by the next pass. A read failure returns a value that never
    repeats, so the scan detects again under the lock."""
    import uuid

    try:
        from .campaign_providers import get_provider
        from .campaign_salad_slots import _Reader, held_unverified

        try:
            get_provider("salad")
        except KeyError:
            return "no-salad-provider"
        held = held_unverified(_Reader(connection))
    except Exception:  # noqa: BLE001 - in doubt, detect again under the lock
        return uuid.uuid4().hex
    return sorted(
        (str(h.get("attempt_id")), str(h.get("reason")), str(h.get("phase"))) for h in held
    )


def own_scan_view(
    connection: sqlite3.Connection,
    org_id: str,
    project_id: str,
    scanned: dict[str, Any],
    reader: Mapping[str, Any],
) -> dict[str, Any]:
    """A scan result cut down to the findings on campaigns ``reader`` may read (audit O-05):
    opened and resolved ids and the open count, so the scan never reveals other campaigns."""
    own, own_args = own_clause(reader, "f.campaign_id")
    visible = {
        row["id"]
        for row in connection.execute(
            f"SELECT f.id FROM campaign_stuck_findings f WHERE f.org_id=? AND f.project_id=?{own}",
            (org_id, project_id, *own_args),
        )
    }
    open_count = connection.execute(
        "SELECT COUNT(*) FROM campaign_stuck_findings f WHERE f.org_id=? AND f.project_id=? "
        f"AND f.status IN ('open','acknowledged'){own}",
        (org_id, project_id, *own_args),
    ).fetchone()[0]
    return {
        **scanned,
        "opened": [found for found in scanned["opened"] if found["id"] in visible],
        "resolved": [fid for fid in scanned["resolved"] if fid in visible],
        "open_count": open_count,
    }


def list_findings(
    connection: sqlite3.Connection,
    org_id: str,
    project_id: str,
    status: str = "open",
    limit: int = 50,
    *,
    reader: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """``reader`` (an agent, audit O-05) keeps only findings on campaigns it may read."""
    clause, args = "", [org_id, project_id]
    if status != "all":
        clause = " AND f.status=?"
        args.append(status)
    if reader is not None:
        own, own_args = own_clause(reader, "f.campaign_id")
        clause += own
        args.extend(own_args)
    rows = connection.execute(
        f"SELECT f.* FROM campaign_stuck_findings f WHERE f.org_id=? AND f.project_id=?{clause} "
        "ORDER BY f.last_seen_at DESC, f.id LIMIT ?",
        (*args, limit),
    ).fetchall()
    return [_row(r) for r in rows]


def acknowledge(
    connection: sqlite3.Connection,
    org_id: str,
    project_id: str,
    fid: str,
    actor_id: str,
    note: str | None,
    now: datetime,
    *,
    reader: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Mark an open finding seen. ``None`` when the id is unknown here, or (``reader``, an agent,
    audit O-05) it is on a campaign that reader may not read; a resolved finding is a conflict the
    caller reports. Acknowledging an acknowledged finding replays it unchanged."""
    own, own_args = ("", ()) if reader is None else own_clause(reader, "f.campaign_id")
    row = connection.execute(
        "SELECT f.* FROM campaign_stuck_findings f WHERE f.id=? AND f.org_id=? AND f.project_id=?"
        + own,
        (fid, org_id, project_id, *own_args),
    ).fetchone()
    if row is None:
        return None
    if row["status"] != "open":
        return _row(row)
    stamp = _utc_string(now)
    connection.execute(
        "UPDATE campaign_stuck_findings SET status='acknowledged', acknowledged_by=?, "
        "acknowledged_at=?, note=? WHERE id=?",
        (actor_id, stamp, note, fid),
    )
    row = connection.execute("SELECT * FROM campaign_stuck_findings WHERE id=?", (fid,)).fetchone()
    Store._event(
        connection,
        {"id": actor_id, "org_id": org_id},
        project_id,
        None,
        ACKNOWLEDGED,
        1,
        {
            "finding_id": fid,
            "campaign_id": row["campaign_id"],
            "stage_key": row["stage_key"],
            "code": row["code"],
            "suggested_action": row["suggested_action"],
            "evidence": json.loads(row["evidence_json"]),
            "receipt_sha256": row["receipt_sha256"],
            "note_present": note is not None,
        },
    )
    return _row(row)


STUCK_SCAN_FAILED = "campaign.stuck_scan_failed"
FAILURE_EVENT_EVERY = 10


class DetectContention(Exception):
    """The project's state moved during every detection try of a pass: skipped, never written."""

    error_class = "detect_contention"

    def __init__(self, attempts: int) -> None:
        super().__init__("state kept moving during detection")
        self.attempts = attempts


def _record_scan_failure(connection, project, error: Exception, count: int) -> None:
    """A sanitized receipt of a failing scan: the project, the exception CLASS and the count.

    Written in its own transaction, at the first failure and every 10th consecutive one, so a
    persistently failing project is visible without a row per pass."""
    from .grant_release import campaign_actor

    try:
        campaign = connection.execute(
            "SELECT id FROM campaigns WHERE org_id=? AND project_id=? ORDER BY id LIMIT 1",
            (project["org_id"], project["project_id"]),
        ).fetchone()
        connection.execute("BEGIN IMMEDIATE")
        Store._event(
            connection,
            {
                "id": (campaign_actor(connection, campaign["id"]) if campaign else "") or "",
                "org_id": project["org_id"],
            },
            project["project_id"],
            None,
            STUCK_SCAN_FAILED,
            1,
            {
                "project_id": project["project_id"],
                "error_class": getattr(error, "error_class", None) or type(error).__name__,
                "consecutive_failures": count,
                **({"attempts": error.attempts} if isinstance(error, DetectContention) else {}),
            },
        )
        connection.execute("COMMIT")
    except Exception:  # noqa: BLE001 - reporting a failure never raises
        if connection.in_transaction:
            connection.execute("ROLLBACK")


def _detect_bracketed(
    connection: sqlite3.Connection, org_id: str, project_id: str, now: datetime
) -> tuple[list[dict[str, Any]], str] | None:
    """One detection with no transaction open, bracketed by the state fingerprint.

    The fingerprint before and after must agree, else state moved while detection read it and
    the plan is discarded (``None``). A plan from inconsistent reads is never returned."""
    if connection.in_transaction:
        raise RuntimeError("stuck detection must run in autocommit")
    before = _state_fingerprint(connection, org_id, project_id, now)
    settings = get_settings(connection, org_id, project_id)
    planned = detect(connection, org_id, project_id, settings, now)
    if _state_fingerprint(connection, org_id, project_id, now) != before:
        return None
    return planned, before


def _scan_project_once(
    connection: sqlite3.Connection,
    org_id: str,
    project_id: str,
    now: datetime,
    actor_for: Callable[[str], str],
) -> bool:
    """Detect outside any transaction, then apply the plan in a short write transaction.

    Up to ``MAX_DETECT_RETRIES`` retries when state moves, either during detection or between
    detection and the write lock; the lock is released unwritten (ROLLBACK) on a mismatch and
    detection NEVER runs while it is held. False when the project was skipped this pass."""
    for _ in range(MAX_DETECT_RETRIES + 1):
        bracketed = _detect_bracketed(connection, org_id, project_id, now)
        if bracketed is None:
            continue
        planned, fingerprint = bracketed
        unresolved = connection.execute(
            "SELECT 1 FROM campaign_stuck_findings WHERE org_id=? AND project_id=? "
            "AND status != 'resolved' LIMIT 1",
            (org_id, project_id),
        ).fetchone()
        if not (planned or unresolved):
            return True
        connection.execute("BEGIN IMMEDIATE")
        if _state_fingerprint(connection, org_id, project_id, now) != fingerprint:
            connection.execute("ROLLBACK")  # moved while waiting for the lock: write nothing
            continue
        scan_project(connection, org_id, project_id, now, actor_for, planned=planned)
        connection.execute("COMMIT")
        return True
    return False


def scan_all(
    database_path,
    clock: Callable[[], datetime] | None = None,
    failures: dict[tuple[str, str], int] | None = None,
) -> int:
    """One pass over every project that has campaigns; the periodic scanner's unit of work.

    Each project is scanned in its own transaction, attributed to the campaign's approver (the
    principal the runner acts as). Returns the number of projects scanned. Raises nothing to the
    caller for a single project's failure; ``failures`` (kept by the caller across passes) counts
    consecutive failures per project and a failing project is recorded as a
    ``campaign.stuck_scan_failed`` event at the first failure and every 10th after."""
    from .grant_release import campaign_actor
    from .store import _connect

    now = (clock or (lambda: datetime.now(UTC)))()
    connection = _connect(database_path)
    scanned = 0
    failures = {} if failures is None else failures
    try:
        projects = connection.execute(
            "SELECT DISTINCT org_id, project_id FROM campaigns ORDER BY org_id, project_id"
        ).fetchall()
        for project in projects:
            try:
                org_id, project_id = project["org_id"], project["project_id"]
                # Detection runs as short autocommit statements: no transaction of any kind is
                # open between them. The control database is in rollback-journal mode, where
                # a read transaction holds a SHARED lock for its whole length and keeps every
                # writer from committing. The only transaction is the short BEGIN IMMEDIATE
                # per project that rechecks the fingerprint and applies the computed plan.
                if not _scan_project_once(
                    connection,
                    org_id,
                    project_id,
                    now,
                    lambda campaign_id: campaign_actor(connection, campaign_id) or "",
                ):
                    raise DetectContention(1 + MAX_DETECT_RETRIES)
                scanned += 1
                failures.pop((project["org_id"], project["project_id"]), None)
            except Exception as error:  # noqa: BLE001 - one project's failure never stops the pass
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                key = (project["org_id"], project["project_id"])
                failures[key] = failures.get(key, 0) + 1
                if isinstance(error, DetectContention) and failures[key] == 1:
                    log.warning(
                        "stuck scan skipped a project: state kept moving during detection "
                        "(%d tries)",
                        error.attempts,
                    )
                if failures[key] == 1 or failures[key] % FAILURE_EVENT_EVERY == 0:
                    _record_scan_failure(connection, project, error, failures[key])
    finally:
        connection.close()
    return scanned


class ScannerHandle:
    def __init__(self, thread, stop) -> None:
        self._thread, self._stop = thread, stop

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)


def start_background(
    database_path, interval_seconds: float, after_pass: Callable[[], None] | None = None
) -> ScannerHandle:
    """The periodic scanner: one ``scan_all`` pass every ``interval_seconds`` (0 disables).

    ``after_pass`` (the optional acting step, ``campaign_stuck_act``; None unless the operator
    turned it on) runs after each pass, in this thread, and never stops the scanner."""
    import threading

    stop = threading.Event()
    if interval_seconds <= 0:
        return ScannerHandle(None, stop)

    failures: dict[tuple[str, str], int] = {}

    def loop() -> None:
        while not stop.wait(interval_seconds):
            try:
                scan_all(database_path, failures=failures)
            except Exception:  # noqa: BLE001 - never crash the service; log no payloads
                pass
            if after_pass is not None:
                try:
                    after_pass()
                except Exception:  # noqa: BLE001 - never crash the service; log no payloads
                    pass

    thread = threading.Thread(target=loop, name="campaign-stuck-scanner", daemon=True)
    thread.start()
    return ScannerHandle(thread, stop)
