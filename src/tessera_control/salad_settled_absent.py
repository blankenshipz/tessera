"""Release a slot held by an ended run whose container is gone and whose guardian final is
settled (ADR 0294).

The shape: an ``unknown`` Salad attempt of a cancelled (or otherwise terminal) campaign; the
guardian reads its frame ``absent``; the stored guardian final is closed and clean but shows
accrued cost, so the 0-cent absent path (``absent_refusal``) refuses ``absent_accrual_unproven``
and the attempt holds a route slot forever.

That attempt may be reconciled through the existing person's route
(``reconcile-retryable-salad``) at its hold, never below the guardian's final, only when ALL hold:

* the campaign is terminal (``succeeded``, ``stopped``, ``failed`` or ``cancelled``);
* the stored guardian final passes ``guardian_bound_refusal`` (closed, no orphan, no pending
  escalation, estimate and bill within the hold, a hold of at least 1 cent);
* no output was kept or collected;
* no Salad frame of the attempt reads ``open`` in control's latest guardian record;
* the provider shows the group ``absent`` twice: an earlier recorded ``salad-group-state`` read
  (an exact-name 404 and a complete project list) at least ``PROVIDER_ABSENT_MIN_GAP_SECONDS``
  old, and a fresh read made by the reconcile request itself.

Anything else is refused (fail closed). Pure reads only; the route applies the result.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from .campaign_models import TERMINAL_CAMPAIGN

SETTLED_ABSENT_BASIS = "guardian_absent_settled_final_bound"
# The earlier provider read must be at least this old: two reads some time apart.
PROVIDER_ABSENT_MIN_GAP_SECONDS = 300
GROUP_STATE_EVENT = "salad.provider_group_state_read"

REFUSALS = {
    "settled_absent_frame_open": "A Salad frame of this attempt still reads open in control's "
    "guardian records; nothing was reconciled.",
    "provider_absence_unconfirmed": "The fresh provider read did not show the container group "
    "absent (an exact-name 404 and a complete project list); nothing was reconciled.",
    "provider_absence_unrepeated": "No earlier provider read shows the group absent at least "
    f"{PROVIDER_ABSENT_MIN_GAP_SECONDS} seconds ago. Run `tessera campaign salad-group-state "
    "--attempt-id <attempt>`, wait, then retry; nothing was reconciled.",
}


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def prior_absent_read(
    connection: sqlite3.Connection, org_id: str, attempt_id: str, now: datetime
) -> str | None:
    """The time of the earliest recorded ``salad-group-state`` read of the attempt (in the
    organization) whose outcome was ``absent`` and that is at least the minimum gap old."""
    cutoff = now - timedelta(seconds=PROVIDER_ABSENT_MIN_GAP_SECONDS)
    for row in connection.execute(
        """SELECT created_at, payload_json FROM operator_audit_events
        WHERE org_id=? AND event_type=? AND decision='allowed'
        AND CASE WHEN json_valid(payload_json)
            THEN json_extract(payload_json, '$.attempt_id') END = ?
        ORDER BY rowid""",
        (org_id, GROUP_STATE_EVENT, attempt_id),
    ):
        try:
            payload = json.loads(row["payload_json"])
            at = _parse(row["created_at"])
        except (TypeError, ValueError):
            continue
        if (
            type(payload) is dict
            and payload.get("attempt_id") == attempt_id
            and payload.get("outcome") == "absent"
            and at <= cutoff
        ):
            return row["created_at"]
    return None


def frame_open(connection: sqlite3.Connection, attempt_id: str) -> bool:
    """True when any Salad frame of the attempt reads ``open`` in its latest guardian record."""
    for row in connection.execute(
        """SELECT (SELECT r.verdict FROM execution_frame_guardian_records r
        WHERE r.frame_id=f.frame_id ORDER BY r.sequence DESC LIMIT 1) AS verdict
        FROM execution_frames f WHERE f.campaign_attempt_id=?""",
        (attempt_id,),
    ):
        if row["verdict"] == "open":
            return True
    return False


def settled_absent_refusal(
    *,
    campaign_status: str | None,
    bound_refusal: str | None,
    kept: str | None,
    open_frame: bool,
    fresh_outcome: str | None,
    prior_read_at: str | None,
) -> str | None:
    """None when the attempt may be settled at its hold on this path; otherwise the closed code.
    ``campaign_not_terminal`` means this path does not apply (the caller keeps its own refusal).
    Pure."""
    if campaign_status not in TERMINAL_CAMPAIGN:
        return "campaign_not_terminal"
    if bound_refusal is not None:
        return bound_refusal
    if kept is not None:
        return kept
    if open_frame:
        return "settled_absent_frame_open"
    if fresh_outcome != "absent":
        return "provider_absence_unconfirmed"
    if prior_read_at is None:
        return "provider_absence_unrepeated"
    return None


def provider_read(reservation: str) -> dict[str, Any]:
    """Control's fresh ``group_state`` read through the guardian: ``{"outcome", "read_at",
    "provider_reads", "refusal"}``; anything but a clean answer has outcome ``unreadable``."""
    from .salad_group_state_api import _ask_guardian

    try:
        refusal, reply, code = _ask_guardian(reservation)
    except Exception:  # noqa: BLE001 - an unreachable guardian refuses
        refusal, reply, code = "guardian_unavailable", None, None
    if refusal is not None or type(reply) is not dict:
        return {
            "outcome": "unreadable",
            "read_at": None,
            "provider_reads": None,
            "refusal": refusal or code,
        }
    return {
        "outcome": reply.get("outcome"),
        "read_at": reply.get("read_at"),
        "provider_reads": reply.get("provider_reads"),
        "refusal": None,
    }


def settled_absent_reconciled(
    connection: sqlite3.Connection, project_id: str, grant_id: str, attempt_id: str
) -> bool:
    """True when control recorded a retryable reconcile of this grant and attempt on the
    settled-absent basis at a positive settlement (the event control wrote, never a caller
    field). Labels the unknown-attempt sweep's settlement (ADR 0233); a pure read."""
    from .campaign_infra_retry import RETRYABLE_RECONCILE_EVENT

    return (
        connection.execute(
            """SELECT 1 FROM events WHERE project_id=? AND event_type=?
            AND json_extract(payload_json,'$.grant_id')=?
            AND json_extract(payload_json,'$.attempt_id')=?
            AND json_extract(payload_json,'$.settlement_basis')=?
            AND json_extract(payload_json,'$.settlement_cents')>0 LIMIT 1""",
            (project_id, RETRYABLE_RECONCILE_EVENT, grant_id, attempt_id, SETTLED_ABSENT_BASIS),
        ).fetchone()
        is not None
    )
