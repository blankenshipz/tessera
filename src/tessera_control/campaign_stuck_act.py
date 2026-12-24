"""The stuck scan's optional acting step (ADR 0295 addendum): off unless the operator turns it on.

The detector (``campaign_stuck``) only records findings. This step runs inside the control
service, after a scan pass, with the authority control already uses for the campaign (the
principal the runner acts as: the campaign's approver). It takes no new credential and is not the
on-platform agent. It acts on one reduce-only class, through the existing sanctioned operator
command's own store method, so every guard and refusal of that command applies unchanged:

* ``unclaimed_zero``: an ``unknown`` attempt of a non-terminal campaign that
  ``reconcile-unclaimed-attempts`` would accept (``campaign_unclaimed_recovery.assess_campaign``
  verdict ``reconcilable``). The step records the same audited request event the owner's command
  writes, marked ``automatic`` / ``requested_by: campaign_stuck_act`` in that event's own
  transaction, so the request is never read as a person's decision. The runner then unwinds the
  attempt at zero, releases its hold and requeues the stage under its own caps, and records the
  unwind as automatic. Like the owner's request, the step's lifts the runner's per-stage automatic
  limit for that attempt, so the step makes at most one request per campaign stage; a later
  unclaimed attempt of that stage is recorded ``record_only``
  (``stage_lift_spent_needs_a_person``) for the owner's command. This is also the unwind the
  runner's own lapsed-lease path uses, so a ``stale_execution_lease`` finding whose attempt is
  ``unknown`` takes it.

``retryable_infra`` (an ``unknown`` Salad attempt whose guardian frame control reads closed with no
output kept, which ``reconcile-retryable`` would accept) is checked but never run: ADR 0216 keeps
that reconcile a person's, so the step records it ``record_only``
(``closed_frame_needs_a_person``) with the guardian's bound, and ``tessera status`` names the
command.

It never charges an amount it computes. It never resumes, cancels, approves or retries a stage
itself, and it never acts on an acknowledged finding (a person has it). Every other finding stays
record-only: ``tessera status`` names the operator command to run.

Modes (``tessera serve --campaign-stuck-act``): ``off`` (default) makes no read and writes nothing.
``dry-run`` records ``would_act`` for what ``on`` would do and changes nothing else. ``on`` acts. At
most ``limit`` findings are acted on (or would be) per pass. Every outcome is a
``campaign.stuck_action`` event naming the finding, its occurrence, the class, the command and the
result. A refusal by the step's own checks, or a finding left record-only, is recorded once per
finding occurrence and reason, so a 300 s scan does not repeat it. A refusal by the command itself
is recorded once and the command is not called again at that occurrence. A finding ``acted`` on at
an occurrence is not taken again then; a dry-run ``would_act`` only stops further previews, never a
later ``on`` action.

At most ``MAX_EVALUATED`` findings are evaluated per pass. A finding already settled at its current
occurrence (acted on, refused by the command, or previewed in ``dry-run``) takes none of those
places. The others (refused by the step's own checks, or record-only) stay under evaluation, so
each pass starts after the last finding the previous pass evaluated and wraps around: however many
wait for a person, a newer one is reached within a bounded number of passes.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .campaign_models import TERMINAL_CAMPAIGN
from .campaign_unclaimed_recovery import AUTOMATIC_REQUESTER, REQUEST_EVENT, assess_campaign
from .grant_release import campaign_actor
from .salad_retryable_reconcile import _guardian_reader, guardian_read, retryable_refusal
from .sqlite_diagnostics import loop_error_label
from .store import Store, StoreError, _connect, canonical_digest

log = logging.getLogger(__name__)

ACTION_EVENT = "campaign.stuck_action"
MODES = ("off", "dry-run", "on")
DEFAULT_LIMIT = 2
LIMIT_RANGE = (1, 10)
# Findings looked at per pass (each may cost one read of the guardian's frame record).
MAX_EVALUATED = 20
# Where the next pass starts, per database: the ``(first_seen_at, id)`` of the last finding whose
# turn was used. In memory only: after a restart the first pass starts at the oldest finding.
_CURSORS: dict[str, tuple[str, str]] = {}
# Finding codes the step may act on; anything else is record-only.
ACTING_CODES = ("attempt_outcome_unknown", "stale_execution_lease")
UNCLAIMED = "unclaimed_zero"
RETRYABLE = "retryable_infra"
COMMANDS = {
    UNCLAIMED: "reconcile-unclaimed-attempts",
    RETRYABLE: "reconcile-retryable",
}
ACTED, WOULD_ACT, REFUSED, RECORD_ONLY = "acted", "would_act", "refused", "record_only"
# A closed frame qualifies for ``reconcile-retryable`` but stays a person's command: ADR 0216 keeps
# that reconcile human, and the step never records a settlement as a person's decision.
RETRYABLE_NEEDS_PERSON = "closed_frame_needs_a_person"
# The step's request lifts the runner's per-stage automatic limit (like the owner's), so it makes
# at most one per campaign stage; a later unclaimed attempt of that stage is left for a person.
STAGE_NEEDS_PERSON = "stage_lift_spent_needs_a_person"
# A refusal by the sanctioned command itself (not by the step's own checks).
BY_COMMAND = "command"
# Action records read per listing: at most a few exist per finding occurrence.
MAX_ACTION_ROWS = 500
UNCLAIMED_REASON = "automatic stuck step: the unknown attempt provably claimed no provider create"


@dataclass(frozen=True)
class ActSettings:
    """The operator's config key (``--campaign-stuck-act``) and the per-pass cap. The mode is the
    kill switch: ``off`` stops every action."""

    mode: str = "off"
    limit: int = DEFAULT_LIMIT

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"campaign stuck act mode must be one of {', '.join(MODES)}")
        if type(self.limit) is not int or not LIMIT_RANGE[0] <= self.limit <= LIMIT_RANGE[1]:
            raise ValueError(
                f"campaign stuck act limit must be an integer {LIMIT_RANGE[0]}-{LIMIT_RANGE[1]}"
            )


@dataclass
class _Plan:
    kind: str | None  # UNCLAIMED, RETRYABLE, or None (record-only / refused)
    outcome: str  # WOULD_ACT when kind is set, else REFUSED or RECORD_ONLY
    reason: str | None = None
    attempt_id: str | None = None
    grant_id: str | None = None
    expected_revision: int | None = None
    settlement_cents: int | None = None


def _open_findings(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every open finding of an acting code, oldest first (``_turn`` applies the bound)."""
    marks = ",".join("?" * len(ACTING_CODES))
    return connection.execute(
        f"""SELECT * FROM campaign_stuck_findings WHERE status='open' AND code IN ({marks})
        ORDER BY first_seen_at, id""",
        ACTING_CODES,
    ).fetchall()


def _recorded(
    connection: sqlite3.Connection, findings: list[Any], project_id: str | None = None
) -> dict[str, list[tuple[dict[str, Any], str]]]:
    """``campaign.stuck_action`` records at each finding's current occurrence, newest first, as
    ``(payload, created_at)``. One query over the action events (``events_by_type_cursor``),
    matching each finding's current occurrence in the query itself, so records of a finding's
    earlier occurrences never take a place in the ``MAX_ACTION_ROWS`` bound; never one query per
    finding."""
    current = {f["id"]: f["occurrences"] for f in findings}
    out: dict[str, list[tuple[dict[str, Any], str]]] = {fid: [] for fid in current}
    if not current:
        return out
    pairs = " OR ".join(
        [
            "(json_extract(payload_json,'$.finding_id')=?"
            " AND json_extract(payload_json,'$.occurrence')=?)"
        ]
        * len(current)
    )
    scope, args = ("AND project_id=?", (project_id,)) if project_id is not None else ("", ())
    rows = connection.execute(
        f"""SELECT payload_json, created_at FROM events WHERE event_type=? {scope}
        AND ({pairs}) ORDER BY cursor DESC LIMIT ?""",
        (ACTION_EVENT, *args, *(v for item in current.items() for v in item), MAX_ACTION_ROWS),
    ).fetchall()
    for row in rows:
        payload = json.loads(row["payload_json"])
        fid = payload.get("finding_id")
        if fid in current and payload.get("occurrence") == current[fid]:
            out[fid].append((payload, row["created_at"]))
    return out


def _position(finding: sqlite3.Row) -> tuple[str, str]:
    return finding["first_seen_at"], finding["id"]


def _settled(mode: str, earlier: list[dict[str, Any]]) -> str | None:
    """The outcome that settled a finding at its current occurrence for this mode, else None. A
    refusal by the step's own checks and a record-only outcome never settle: they can change."""
    if any(e.get("outcome") == ACTED for e in earlier):
        return ACTED
    # A dry-run preview blocks only further previews, never a real action in ``on``.
    if mode == "dry-run" and any(e.get("outcome") == WOULD_ACT for e in earlier):
        return WOULD_ACT
    # The command itself refused at this occurrence: not called again (no new record, no cap
    # place, no reads) until the finding recurs or a person handles it.
    if any(e.get("outcome") == REFUSED and e.get("refused_by") == BY_COMMAND for e in earlier):
        return REFUSED
    return None


def _turn(
    connection: sqlite3.Connection, mode: str, after: tuple[str, str] | None
) -> tuple[list[tuple[sqlite3.Row, list[dict[str, Any]]]], int]:
    """This pass's findings with their earlier records, and how many command-refused ones were
    passed over: the first ``MAX_EVALUATED`` unsettled ones after ``after``, oldest first and
    wrapping around. Records are read one batch at a time, only until the places are filled."""
    findings = _open_findings(connection)
    if after is not None:
        findings = [f for f in findings if _position(f) > after] + [
            f for f in findings if _position(f) <= after
        ]
    turn: list[tuple[sqlite3.Row, list[dict[str, Any]]]] = []
    skipped = 0
    for start in range(0, len(findings), MAX_EVALUATED):
        batch = findings[start : start + MAX_EVALUATED]
        records = _recorded(connection, batch)
        for finding in batch:
            earlier = [payload for payload, _ in records[finding["id"]]]
            settled = _settled(mode, earlier)
            if settled is None:
                turn.append((finding, earlier))
                if len(turn) == MAX_EVALUATED:
                    return turn, skipped
            elif settled == REFUSED:
                skipped += 1
    return turn, skipped


def _stage_lift_spent(
    connection: sqlite3.Connection, campaign: sqlite3.Row, stage_key: str
) -> bool:
    """True when the step already made a request for this stage of the campaign. Its request lifts
    the runner's per-stage automatic limit like the owner's, so the step makes at most one per
    stage; past that the stage's next unclaimed unwind is a person's request."""
    return (
        connection.execute(
            """SELECT 1 FROM events WHERE project_id=? AND event_type=?
            AND json_extract(payload_json,'$.campaign_id')=?
            AND json_extract(payload_json,'$.stage_key')=?
            AND json_extract(payload_json,'$.requested_by')=? LIMIT 1""",
            (campaign["project_id"], REQUEST_EVENT, campaign["id"], stage_key, AUTOMATIC_REQUESTER),
        ).fetchone()
        is not None
    )


def _plan_unclaimed(
    connection: sqlite3.Connection, campaign: sqlite3.Row, attempt_id: str
) -> tuple[_Plan | None, str | None]:
    """``(plan, refusal)``: a plan when ``reconcile-unclaimed-attempts`` would accept this attempt,
    a ``record_only`` plan when it was already requested, else the closed refusal code."""
    if campaign["status"] in TERMINAL_CAMPAIGN:
        return None, "campaign_finished"
    for entry in assess_campaign(connection, campaign):
        if entry["campaign_attempt_id"] != attempt_id:
            continue
        if entry["verdict"] == "reconcilable":
            if _stage_lift_spent(connection, campaign, entry["stage_key"]):
                return _Plan(None, RECORD_ONLY, STAGE_NEEDS_PERSON, attempt_id=attempt_id), None
            return _Plan(UNCLAIMED, WOULD_ACT, attempt_id=attempt_id, settlement_cents=0), None
        if entry["verdict"] == "requested":
            return _Plan(None, RECORD_ONLY, "already_requested", attempt_id=attempt_id), None
        return None, str(entry.get("refusal") or "refused")
    return None, "attempt_not_unknown"


def _plan_retryable(
    connection: sqlite3.Connection, project_id: str, attempt: sqlite3.Row, reservation: Any
) -> tuple[_Plan | None, str | None]:
    """A plan when ``reconcile-retryable`` would accept this attempt's grant, else the refusal.

    The same checks the store makes, in its order: an unresolved grant, control's own records
    (``retryable_refusal``), control's own read of the guardian's frame record (an ``absent``
    verdict takes the 0-cent path), and the hold within the grant. Conservative: a refusal the
    store could still turn round on the guardian's fresh final (ADR 0233) is left refused."""
    grant = connection.execute(
        "SELECT * FROM execution_grants WHERE id=? AND project_id=?",
        (attempt["grant_id"], project_id),
    ).fetchone()
    if grant is None or grant["status"] not in ("active", "cancel_requested"):
        return None, "grant_not_unresolved"
    local, _, _ = retryable_refusal(connection, grant["id"])
    if local not in (None, "no_guardian_final"):
        return None, local
    if reservation is None:
        return None, "no_unknown_attempt"
    read_refusal, record = guardian_read(_guardian_reader(), reservation)
    if read_refusal is not None or record is None:
        return None, read_refusal or "guardian_unreadable"
    refusal, found, bound = retryable_refusal(
        connection, grant["id"], absent=record["verdict"] == "absent"
    )
    if refusal is None and found is not None and bound > int(grant["max_exposure_cents"]):
        refusal = "hold_above_grant"
    if refusal is not None or found is None:
        return None, refusal or "no_unknown_attempt"
    return (
        _Plan(
            RETRYABLE,
            WOULD_ACT,
            attempt_id=attempt["id"],
            grant_id=grant["id"],
            expected_revision=int(grant["revision"]),
            settlement_cents=bound,
        ),
        None,
    )


def plan(connection: sqlite3.Connection, finding: sqlite3.Row, retryable_store: Any) -> _Plan:
    """What the step would do for one open finding (reads only; may read the guardian record)."""
    evidence = json.loads(finding["evidence_json"])
    attempt_id = evidence.get("attempt_id") if isinstance(evidence, dict) else None
    if not isinstance(attempt_id, str):
        return _Plan(None, RECORD_ONLY, "no_attempt_named")
    attempt = connection.execute(
        """SELECT a.* FROM campaign_stage_attempts a JOIN campaigns c ON c.id = a.campaign_id
        WHERE a.id=? AND a.campaign_id=? AND c.org_id=? AND c.project_id=?""",
        (attempt_id, finding["campaign_id"], finding["org_id"], finding["project_id"]),
    ).fetchone()
    if attempt is None:
        return _Plan(None, RECORD_ONLY, "attempt_not_found", attempt_id=attempt_id)
    if attempt["status"] != "unknown" or attempt["settled_cents"] is not None:
        # A live attempt whose lease lapsed: the runner's own lapsed-lease unwind or a person.
        return _Plan(None, RECORD_ONLY, "attempt_not_unknown", attempt_id=attempt_id)
    campaign = connection.execute(
        "SELECT * FROM campaigns WHERE id=? AND org_id=? AND project_id=?",
        (finding["campaign_id"], finding["org_id"], finding["project_id"]),
    ).fetchone()
    if campaign is None:
        return _Plan(None, RECORD_ONLY, "campaign_not_found", attempt_id=attempt_id)
    unclaimed, unclaimed_refusal = _plan_unclaimed(connection, campaign, attempt_id)
    if unclaimed is not None:
        return unclaimed
    salad = connection.execute(
        "SELECT 1 FROM campaign_salad_attempts WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    if salad is None or attempt["grant_id"] is None:
        return _Plan(None, REFUSED, unclaimed_refusal, attempt_id=attempt_id)
    reservation = retryable_store._reservation(attempt["grant_id"], connection)
    retry, retry_refusal = _plan_retryable(connection, finding["project_id"], attempt, reservation)
    if retry is not None:
        # ``reconcile-retryable`` would accept, but it stays a person's command (ADR 0216 item 3,
        # as amended by ADR 0295): recorded with the settlement it would use, never run.
        retry.outcome, retry.reason = RECORD_ONLY, RETRYABLE_NEEDS_PERSON
        return retry
    return _Plan(
        None,
        REFUSED,
        f"{unclaimed_refusal}; {retry_refusal}",
        attempt_id=attempt_id,
        grant_id=attempt["grant_id"],
    )


def _owner_principal(
    connection: sqlite3.Connection, store: Any, org_id: str, campaign_id: str
) -> tuple[dict[str, Any] | None, str | None]:
    """The principal the runner acts as for the campaign, only when it is an owner principal
    (ADR 0202): the sanctioned commands are owner routes. ``(principal, actor_id)``."""
    actor_id = campaign_actor(connection, campaign_id)
    if not actor_id:
        return None, None
    try:
        live = Store._live_principal(connection, {"id": actor_id, "org_id": org_id})
    except StoreError:
        return None, actor_id
    if not store.owner_access(live):
        return None, actor_id
    return {"id": actor_id, "org_id": org_id}, actor_id


def _act(
    plan_: _Plan, finding: sqlite3.Row, principal: dict[str, Any], campaigns: Any, retryable: Any
) -> tuple[str, str | None, dict[str, Any]]:
    """Run the sanctioned command's own store method, marked automatic in its own transaction.
    Only ``unclaimed_zero`` acts. ``(outcome, reason, result)``."""
    if plan_.kind != UNCLAIMED:
        return REFUSED, "class_not_acting", {"refused_by": BY_COMMAND}
    key = f"stuck-act:{finding['id']}:{finding['occurrences']}"
    body = {"reason": UNCLAIMED_REASON, "dry_run": False}
    try:
        _, response = campaigns.reconcile_unclaimed_attempts(
            principal, finding["campaign_id"], key, canonical_digest(body), body, automatic=True
        )
    except StoreError as error:
        return REFUSED, str(error)[:300], {"refused_by": BY_COMMAND}
    requested = list(response.get("requested") or [])
    if not requested:
        return REFUSED, "nothing_requested", {"refused_by": BY_COMMAND}
    return ACTED, None, {"requested_attempt_ids": requested}


def _record(
    connection: sqlite3.Connection,
    finding: sqlite3.Row,
    actor_id: str | None,
    mode: str,
    plan_: _Plan,
    outcome: str,
    reason: str | None,
    result: dict[str, Any],
) -> None:
    payload = {
        "finding_id": finding["id"],
        "occurrence": finding["occurrences"],
        "campaign_id": finding["campaign_id"],
        "stage_key": finding["stage_key"],
        "code": finding["code"],
        "mode": mode,
        "class": plan_.kind,
        "command": COMMANDS.get(plan_.kind or ""),
        "outcome": outcome,
        "reason": None if reason is None else str(reason)[:300],
        "attempt_id": plan_.attempt_id,
        "grant_id": plan_.grant_id,
        "settlement_cents": plan_.settlement_cents,
        "automatic": True,
        **result,
    }
    connection.execute("BEGIN IMMEDIATE")
    try:
        Store._event(
            connection,
            {"id": actor_id or "", "org_id": finding["org_id"]},
            finding["project_id"],
            None,
            ACTION_EVENT,
            1,
            payload,
        )
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise


def act_once(
    database_path: Any, settings: ActSettings, campaigns: Any, retryable: Any
) -> dict[str, int]:
    """One acting pass. ``off`` returns at once with nothing read or written."""
    summary = {ACTED: 0, WOULD_ACT: 0, REFUSED: 0, RECORD_ONLY: 0, "capped": 0, "skipped": 0}
    if settings.mode == "off":
        return summary
    connection = _connect(database_path)
    try:
        taken = 0
        cursor_key = str(Path(database_path).resolve())
        previous = _CURSORS.get(cursor_key)
        turn, summary["skipped"] = _turn(connection, settings.mode, previous)
        for finding, earlier in turn:
            # Moved before the work, so a finding that raises is not the next pass's first again.
            # It stops before the first capped finding, which then has the next pass's first turn.
            if not summary["capped"]:
                previous, _CURSORS[cursor_key] = _CURSORS.get(cursor_key), _position(finding)
            try:
                plan_ = plan(connection, finding, retryable)
            except Exception as error:  # noqa: BLE001 - one finding never stops the pass
                plan_ = _Plan(None, REFUSED, f"plan_failed:{type(error).__name__}")
            principal, actor_id = (None, None)
            if plan_.outcome == WOULD_ACT:
                principal, actor_id = _owner_principal(
                    connection, campaigns, finding["org_id"], finding["campaign_id"]
                )
                if principal is None:
                    plan_ = _Plan(
                        None,
                        REFUSED,
                        "actor_not_owner",
                        attempt_id=plan_.attempt_id,
                        grant_id=plan_.grant_id,
                    )
            else:
                actor_id = campaign_actor(connection, finding["campaign_id"])
            if plan_.outcome != WOULD_ACT:
                if any(
                    e.get("outcome") == plan_.outcome and e.get("reason") == plan_.reason
                    for e in earlier
                ):
                    continue
                _record(connection, finding, actor_id, settings.mode, plan_, plan_.outcome,
                        plan_.reason, {})  # fmt: skip
                summary[plan_.outcome] += 1
                continue
            if taken >= settings.limit:
                if not summary["capped"] and previous is not None:
                    _CURSORS[cursor_key] = previous
                summary["capped"] += 1
                continue
            taken += 1
            if settings.mode == "dry-run":
                _record(connection, finding, actor_id, settings.mode, plan_, WOULD_ACT, None, {})
                summary[WOULD_ACT] += 1
                continue
            assert principal is not None
            outcome, reason, result = _act(plan_, finding, principal, campaigns, retryable)
            _record(connection, finding, actor_id, settings.mode, plan_, outcome, reason, result)
            summary[outcome] += 1
    finally:
        connection.close()
    return summary


def make_pass(
    database_path: Any, settings: ActSettings, campaigns: Any, retryable: Any
) -> Callable[[], None] | None:
    """The scanner's after-pass hook, or None when the step is off (nothing is scheduled)."""
    if settings.mode == "off":
        return None

    def run() -> None:
        try:
            summary = act_once(database_path, settings, campaigns, retryable)
        except Exception as error:  # noqa: BLE001 - never crash the scanner; log no payloads
            log.warning("stuck acting pass failed: %s", loop_error_label(error))
            return
        if summary[ACTED] or summary[WOULD_ACT] or summary["capped"]:
            log.info("stuck acting pass (%s): %s", settings.mode, summary)

    return run


def last_actions(
    connection: sqlite3.Connection, project_id: str, findings: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """The newest ``campaign.stuck_action`` per listed finding at its current occurrence (one
    bounded query for the whole listing)."""
    out: dict[str, dict[str, Any]] = {}
    for fid, records in _recorded(connection, findings, project_id).items():
        if not records:
            continue
        payload, created_at = records[0]
        out[fid] = {
            "mode": payload.get("mode"),
            "class": payload.get("class"),
            "command": payload.get("command"),
            "outcome": payload.get("outcome"),
            "reason": payload.get("reason"),
            "recorded_at": created_at,
        }
    return out


__all__ = [
    "ACTION_EVENT",
    "ActSettings",
    "act_once",
    "last_actions",
    "make_pass",
    "plan",
]
