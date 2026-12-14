"""Automatic deletion of settled Salad container groups (the control half).

Salad never deletes a container group by itself, and a project's group list that grows past
one page breaks the guardian's proof that a group is absent. Control decides from its own
records which groups are finished with, and asks the guardian to delete each one over the
authenticated admin channel (``delete_settled_group``). The guardian holds the credential and
re-checks its own facts (bound frame, its own ``stopped`` status, no allocation uncertainty, a
fresh exact provider read showing the group stopped with zero instances and no pending change)
before it deletes anything.

An attempt is eligible only when every one of these holds; anything else, or anything that
cannot be read, keeps the group:

a. ``campaign_salad_attempts.phase = 'settled'`` with a bound ``provider_id``, ``route_id`` and
   ``proposal_digest``.
b. Nothing is held: ``campaign_stage_attempts.settled_cents`` is set, its
   ``settlement_basis`` is set and is not the provisional ``guardian_bounded_hold`` (confirmed
   or not), the recorded compute charges do not exceed the amount the settlement covers, and
   the attempt's execution frame is ``closed`` with a settlement row and a receipt digest.
c. Either the outputs were collected and verified (status ``succeeded``, ``salad_verdict =
   'ok'`` with Salad evidence, the attempt's manifest recorded with its digest and indexed as
   stage outputs), or the attempt is terminal with nothing to collect (a recorded Salad
   verdict with evidence, no manifest anywhere for its grant, and a readable plan that
   declares no output paths).
d. No authority can still act on the group: the grant is ``reconciled``, every lease of the
   grant is past its expiry (a reconciled grant cannot be renewed), and control's own route
   record shows the route's end confirmed by the provider.
e. The guardian's own read says ``stopped`` (``read_final`` with clean uncertainty flags, else
   the frame record verdict).
f. No deletion receipt (``campaign.salad_group_deleted``) exists for the attempt yet.

Each deletion is recorded as one receipted runner event. A refusal or error records nothing:
the attempt is retried only after ``RETRY_AFTER_SECONDS`` (in memory), and the guardian is
asked about at most ``MAX_DELETIONS_PER_SWEEP`` attempts per sweep. One attempt's failure
never stops the sweep.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from .guardian_record_reader import validate_delete_reply, validate_frame_record
from .sqlite_diagnostics import loop_error_label
from .store import _parse_utc, canonical_digest

log = logging.getLogger(__name__)

EVENT_TYPE = "campaign.salad_group_deleted"
MAX_DELETIONS_PER_SWEEP = 4
RETRY_AFTER_SECONDS = 900
# Candidates read from the records per sweep (records only; no guardian call).
CANDIDATE_SCAN_LIMIT = 64
STATE_KEY = "salad.settled_group_cleanup"
# Uncertainty flags of the guardian final that must be clean before control asks at all.
_UNCERTAINTY_FLAGS = ("orphan", "allocation_uncertain", "escalation_pending")
_COLLECTED_STATUSES = frozenset({"succeeded"})
_NOTHING_TO_COLLECT_STATUSES = frozenset(
    {"succeeded", "failed_transient", "failed_permanent", "cancelled"}
)

_CANDIDATES_SQL = """SELECT a.id AS attempt_id, a.campaign_id, a.stage_key, a.status,
    a.grant_id, a.admitted_attempt_id, a.settled_cents, a.settlement_basis,
    a.salad_verdict, a.salad_evidence_digest, a.manifest_id, a.manifest_digest,
    sa.provider_id, sa.route_id, sa.proposal_digest, sa.charged_cents,
    sa.manifest_id AS salad_manifest_id, sa.salad_evidence_digest AS salad_row_evidence,
    c.org_id, c.project_id, a.updated_at
    FROM campaign_salad_attempts sa
    JOIN campaign_stage_attempts a ON a.id = sa.attempt_id
    JOIN campaigns c ON c.id = a.campaign_id
    WHERE sa.phase = 'settled'
    AND sa.provider_id IS NOT NULL AND sa.provider_id <> ''
    AND sa.route_id IS NOT NULL AND sa.proposal_digest IS NOT NULL
    AND a.settled_cents IS NOT NULL AND a.settlement_basis IS NOT NULL
    AND a.settlement_basis <> 'guardian_bounded_hold'
    AND NOT EXISTS (SELECT 1 FROM events e WHERE e.event_type = ?
        AND e.org_id = c.org_id AND e.project_id = c.project_id
        AND json_extract(e.payload_json, '$.attempt_id') = a.id)
    AND (a.updated_at, a.id) > (?, ?)
    ORDER BY a.updated_at, a.id LIMIT ?"""
CURSOR_KEY = "salad.settled_group_cleanup.cursor"


def settled_group_min_age_seconds() -> float:
    """The guardian's own minimum age (one constant, ADR 0228), imported lazily so control does
    not load the guardian service at import time."""
    from .salad_safety_service import SETTLED_GROUP_MIN_AGE_SECONDS

    return SETTLED_GROUP_MIN_AGE_SECONDS


def reservation_of(row: dict[str, Any]) -> str:
    """The guardian reservation, exactly as the Salad driver computes it."""
    return canonical_digest([row["route_id"], row["proposal_digest"]])


def _receipted(connection: sqlite3.Connection, row: dict[str, Any]) -> bool:
    return (
        connection.execute(
            """SELECT 1 FROM events WHERE event_type=? AND org_id=? AND project_id=?
            AND json_extract(payload_json, '$.attempt_id')=? LIMIT 1""",
            (EVENT_TYPE, row["org_id"], row["project_id"], row["attempt_id"]),
        ).fetchone()
        is not None
    )


def _nothing_held(
    connection: sqlite3.Connection,
    row: dict[str, Any],
    now: datetime,
    min_age_seconds: float | None = None,
) -> bool:
    """Rule b: the settlement is final in control's books and the frame is closed with it."""
    if row["settlement_basis"] == "guardian_bounded_hold" or row["settled_cents"] is None:
        return False
    frame = connection.execute(
        """SELECT frame_id, state, settlement_id, receipt_digest, closed_at
        FROM execution_frames WHERE campaign_attempt_id=? AND org_id=? AND project_id=?""",
        (row["attempt_id"], row["org_id"], row["project_id"]),
    ).fetchone()
    if (
        frame is None
        or frame["state"] != "closed"
        or not frame["settlement_id"]
        or not frame["receipt_digest"]
        or not frame["closed_at"]
    ):
        return False
    if min_age_seconds is None:
        min_age_seconds = settled_group_min_age_seconds()
    try:
        age = (now - _parse_utc(frame["closed_at"])).total_seconds()
    except (TypeError, ValueError):
        return False
    if age < min_age_seconds:
        # Rule g: not before the minimum age after settlement (the guardian enforces the same
        # constant from its own terminal record; this only saves the call).
        return False
    settlement = connection.execute(
        """SELECT 1 FROM execution_frame_settlements WHERE frame_id=? AND settlement_id=?
        AND org_id=? AND project_id=? AND campaign_attempt_id=?""",
        (
            frame["frame_id"],
            frame["settlement_id"],
            row["org_id"],
            row["project_id"],
            row["attempt_id"],
        ),
    ).fetchone()
    if settlement is None:
        return False
    if row["admitted_attempt_id"] is not None:
        # A charge the settlement has not absorbed yet is still owed bookkeeping: keep.
        charged = connection.execute(
            """SELECT COALESCE(SUM(e.amount_cents), 0) AS total
            FROM experiment_budget_entries e JOIN campaign_stages st
              ON st.experiment_id = e.experiment_id
            WHERE st.campaign_id=? AND st.stage_key=? AND e.admitted_attempt_id=?
            AND e.category='compute'""",
            (row["campaign_id"], row["stage_key"], row["admitted_attempt_id"]),
        ).fetchone()["total"]
        covered = row["charged_cents"] if row["charged_cents"] is not None else row["settled_cents"]
        if int(charged) > int(covered):
            return False
    return True


def _declared_outputs(connection: sqlite3.Connection, grant: sqlite3.Row) -> list[Any] | None:
    """The plan's declared output paths for the grant (as manifest checks read them), or None
    when the plan cannot be read."""
    revision = connection.execute(
        """SELECT execution_spec_json FROM task_revisions WHERE task_id = ? AND plan_digest = ?
        AND revision < ? ORDER BY revision DESC LIMIT 1""",
        (grant["task_id"], grant["plan_digest"], grant["task_revision"]),
    ).fetchone()
    try:
        declared = json.loads(revision["execution_spec_json"])["output_paths"]
    except (TypeError, KeyError, ValueError):
        return None
    return declared if isinstance(declared, list) else None


def _outputs_done(connection: sqlite3.Connection, row: dict[str, Any], grant: sqlite3.Row) -> bool:
    """Rule c: outputs collected and verified, or terminal with nothing to collect."""
    verdict, evidence = row["salad_verdict"], row["salad_evidence_digest"]
    if verdict not in ("ok", "failed") or not evidence:
        return False
    if (
        row["status"] in _COLLECTED_STATUSES
        and verdict == "ok"
        and row["manifest_id"]
        and row["manifest_digest"]
    ):
        manifest = connection.execute(
            "SELECT 1 FROM artifact_manifests WHERE id=? AND manifest_digest=? AND grant_id=?",
            (row["manifest_id"], row["manifest_digest"], row["grant_id"]),
        ).fetchone()
        indexed = connection.execute(
            """SELECT 1 FROM campaign_stage_io WHERE org_id=? AND project_id=?
            AND campaign_id=? AND stage_key=? AND attempt_id=? AND direction='output'
            AND manifest_id=? LIMIT 1""",
            (
                row["org_id"],
                row["project_id"],
                row["campaign_id"],
                row["stage_key"],
                row["attempt_id"],
                row["manifest_id"],
            ),
        ).fetchone()
        return manifest is not None and indexed is not None
    if row["status"] not in _NOTHING_TO_COLLECT_STATUSES:
        return False
    if row["manifest_id"] or row["manifest_digest"] or row["salad_manifest_id"]:
        return False
    uploaded = connection.execute(
        "SELECT 1 FROM artifact_manifests WHERE grant_id=? LIMIT 1", (row["grant_id"],)
    ).fetchone()
    if uploaded is not None:
        return False
    declared = _declared_outputs(connection, grant)
    return declared is not None and len(declared) == 0


def _route_end_confirmed(connection: sqlite3.Connection, row: dict[str, Any]) -> bool:
    from .campaign_provider_salad import route_end_confirmed

    state = connection.execute(
        """SELECT payload_json FROM events WHERE event_type='remote_execution.state'
        AND org_id=? AND project_id=? AND json_extract(payload_json,'$.id')=?
        ORDER BY cursor DESC LIMIT 1""",
        (row["org_id"], row["project_id"], row["route_id"]),
    ).fetchone()
    try:
        parsed = None if state is None else json.loads(state["payload_json"])
    except (TypeError, ValueError):
        return False
    return route_end_confirmed(parsed)


def _no_authority(
    connection: sqlite3.Connection, row: dict[str, Any], grant: sqlite3.Row, now: datetime
) -> bool:
    """Rule d: no grant, lease or route that could still act on the group."""
    if grant["status"] != "reconciled":
        return False
    for lease in connection.execute(
        "SELECT expires_at FROM execution_leases WHERE grant_id=?", (row["grant_id"],)
    ):
        try:
            if _parse_utc(lease["expires_at"]) > now:
                return False
        except (TypeError, ValueError):
            return False
    return _route_end_confirmed(connection, row)


def records_eligible(
    connection: sqlite3.Connection,
    row: dict[str, Any],
    now: datetime,
    min_age_seconds: float | None = None,
) -> bool:
    """Rules a to d and f from control's own records; any read error keeps the group."""
    if (
        not row.get("provider_id")
        or not row.get("route_id")
        or not row.get("proposal_digest")
        or not row.get("grant_id")
    ):
        return False
    if _receipted(connection, row):
        return False
    grant = connection.execute(
        "SELECT * FROM execution_grants WHERE id=? AND project_id=?",
        (row["grant_id"], row["project_id"]),
    ).fetchone()
    if grant is None:
        return False
    return (
        _nothing_held(connection, row, now, min_age_seconds)
        and _outputs_done(connection, row, grant)
        and _no_authority(connection, row, grant, now)
    )


def guardian_stopped(reader: Any, reservation: str) -> bool:
    """Rule e: the guardian's own read shows ``stopped``. Never raises."""
    try:
        read_final = getattr(reader, "read_final", None)
        if callable(read_final):
            final = read_final(reservation)
            return (
                type(final) is dict
                and final.get("status") == "stopped"
                and all(final.get(flag) is False for flag in _UNCERTAINTY_FLAGS)
            )
        read = getattr(reader, "read", None)
        record = read(reservation) if callable(read) else None
        checked = validate_frame_record(record, reservation)
        return checked is not None and checked["verdict"] == "stopped"
    except Exception:  # noqa: BLE001 - an unreadable guardian keeps the group
        return False


def _candidates(rt: Any) -> list[dict[str, Any]]:
    """The next page of candidates after this process's rotating cursor, so records that stay
    ineligible (a failed run with declared outputs and no manifest) can never hold the scan
    window and starve later eligible ones. A short page wraps the cursor to the start."""
    cursor = rt.provider_state.get(CURSOR_KEY) or ("", "")
    with rt.connection() as connection:
        rows = [
            dict(r)
            for r in connection.execute(
                _CANDIDATES_SQL, (EVENT_TYPE, cursor[0], cursor[1], CANDIDATE_SCAN_LIMIT)
            )
        ]
    if len(rows) < CANDIDATE_SCAN_LIMIT:
        rt.provider_state[CURSOR_KEY] = ("", "")
    else:
        rt.provider_state[CURSOR_KEY] = (rows[-1]["updated_at"], rows[-1]["attempt_id"])
    return rows


def _check_records(
    rt: Any, row: dict[str, Any], now: datetime, min_age_seconds: float | None = None
) -> bool:
    with rt.connection() as connection:
        return records_eligible(connection, row, now, min_age_seconds)


def _record_receipt(rt: Any, row: dict[str, Any], reply: dict[str, Any]) -> bool:
    """One receipted runner event per deletion, written once (re-checked in the transaction)."""
    with rt.connection() as connection:
        hold = getattr(rt, "_hold_lease", None)
        if callable(hold):
            hold(connection)
        if _receipted(connection, row):
            return False
        campaign = connection.execute(
            "SELECT * FROM campaigns WHERE id=? AND org_id=? AND project_id=?",
            (row["campaign_id"], row["org_id"], row["project_id"]),
        ).fetchone()
        if campaign is None:
            return False
        recorded = str(row["provider_id"]).replace("-", "").lower()
        rt.store.record_runner_event(
            connection,
            dict(campaign),
            EVENT_TYPE,
            {
                "attempt_id": row["attempt_id"],
                "stage_key": row["stage_key"],
                "provider_id": row["provider_id"],
                "guardian_provider_id": reply["provider_id"],
                "provider_id_matches": recorded == reply["provider_id"],
                "reservation": reply["reservation"],
                "already_deleted": reply["already_deleted"],
                "guardian_event_sequence": reply["event_sequence"],
                "guardian_event_digest": reply["event_digest"],
            },
        )
        return True


def sweep_settled_groups(
    rt: Any,
    reader: Any,
    *,
    limit: int = MAX_DELETIONS_PER_SWEEP,
    now: datetime | None = None,
    min_age_seconds: float | None = None,
) -> list[str]:
    """Ask the guardian to delete the groups of eligible settled attempts; the attempt ids
    whose deletion was receipted. Never raises for one attempt (a lost runner lease still
    propagates, so the runner stops this sweep as it does any other)."""
    from .campaign_runner import _LeaseLost

    delete = getattr(reader, "delete_settled_group", None)
    if not callable(delete) or limit < 1:
        return []
    when = now or rt.now()
    retry_at: dict[str, datetime] = rt.provider_state.setdefault(STATE_KEY, {})
    deleted: list[str] = []
    asked = 0
    try:
        candidates = _candidates(rt)
    except _LeaseLost:
        raise
    except Exception as error:  # noqa: BLE001 - an unreadable store deletes nothing
        log.error("settled group cleanup could not read candidates: %s", type(error).__name__)
        return []
    for row in candidates:
        if asked >= limit:
            break
        key = row["attempt_id"]
        due = retry_at.get(key)
        if due is not None and when < due:
            continue
        try:
            if not _check_records(rt, row, when, min_age_seconds):
                continue
            reservation = reservation_of(row)
            asked += 1
            reply = None
            if guardian_stopped(reader, reservation):
                try:
                    reply = validate_delete_reply(delete(reservation), reservation)
                except Exception:  # noqa: BLE001 - a refusal is never a deletion
                    reply = None
            if reply is None:
                retry_at[key] = when + timedelta(seconds=RETRY_AFTER_SECONDS)
                continue
            retry_at.pop(key, None)
            if _record_receipt(rt, row, reply):
                deleted.append(key)
        except _LeaseLost:
            raise
        except Exception as error:  # noqa: BLE001 - one attempt never stops the sweep
            retry_at[key] = when + timedelta(seconds=RETRY_AFTER_SECONDS)
            log.error("settled group cleanup of one attempt failed: %s", loop_error_label(error))
    return deleted
