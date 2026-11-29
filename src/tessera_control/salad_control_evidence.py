"""Control's own records of a provider create, for an ``absent`` guardian verdict (ADR 0233).

The guardian's ``absent`` verdict says its frame was never bound to a provider group. A person's
retryable reconcile may settle such an attempt at 0 (``guardian_absent_zero``, ADR 0231), and the
runner then settles the attempt at that recorded 0 even when control holds a create claim. Both
steps are safe only when control's own records agree that no create was ever acknowledged. This
module is that cross-check, fail closed: any provider group, allocation or machine id that control
recorded for the attempt, its operations, its routes or any receipt of them contradicts absence,
and so does any record control cannot read.

It reads only control's database (never the guardian or the provider) and writes nothing.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Any

# The refusal code (closed set: ``salad_retryable_reconcile.REFUSALS``).
CREATE_ACKNOWLEDGED = "create_acknowledged"
# Recorded ``settlement_basis`` values of an absent retryable reconcile: the deployed
# ``guardian_absent_zero`` (ADR 0231) and the earlier draft's ``guardian_absence``. Read from the
# recorded reconcile event only, never from a caller field.
ABSENT_RECONCILE_BASES = frozenset({"guardian_absent_zero", "guardian_absence"})
# Fields that name a provider resource on a receipt, a route state or a live-check receipt.
_RESOURCE_FIELDS = ("provider_id", "allocation_id", "machine_id")


def _loads(text: object) -> tuple[bool, Any]:
    """``(readable, value)`` of a stored JSON column (None reads as readable None)."""
    if text is None:
        return True, None
    try:
        return True, json.loads(str(text))
    except (TypeError, ValueError):
        return False, None


def _names_resource(value: object) -> bool:
    """True when ``value`` is not a mapping, or names any provider resource (fail closed)."""
    if type(value) is not dict:
        return True
    return any(value.get(name) for name in _RESOURCE_FIELDS)


def control_contradiction(
    row: Mapping[str, Any], route_state: object, *, route_state_readable: bool = True
) -> str | None:
    """``CREATE_ACKNOWLEDGED`` when one attempt row or route state shows a provider resource.

    ``row`` is the ``campaign_salad_attempts`` row (``provider_id``, ``live_receipt_json``);
    ``route_state`` one ``remote_execution.state`` payload (None when none is recorded). A provider
    group, allocation or machine id on the attempt, its live receipt, the route state or any of its
    receipts is an acknowledged create; so is an unreadable record."""
    if row.get("provider_id") is not None or not route_state_readable:
        return CREATE_ACKNOWLEDGED
    ok, receipt = _loads(row.get("live_receipt_json"))
    if not ok or (receipt is not None and _names_resource(receipt)):
        return CREATE_ACKNOWLEDGED
    if route_state is not None:
        if _names_resource(route_state):
            return CREATE_ACKNOWLEDGED
        receipts = route_state.get("receipts") or []  # type: ignore[union-attr]
        if type(receipts) is not list or any(_names_resource(r) for r in receipts):
            return CREATE_ACKNOWLEDGED
    return None


def acknowledged_create(connection: sqlite3.Connection, attempt_id: str) -> str | None:
    """``CREATE_ACKNOWLEDGED`` when control's records show a create acknowledged for the attempt,
    else None. Reads the attempt's Salad row, every recorded state of its route (and of any route
    proposed for the attempt), and every external operation of its grant and its own operation.
    A missing Salad row refuses (nothing to judge by). A pure read."""
    row = connection.execute(
        """SELECT sa.provider_id, sa.live_receipt_json, sa.route_id, sa.operation_id,
        a.grant_id FROM campaign_stage_attempts a
        JOIN campaign_salad_attempts sa ON sa.attempt_id=a.id WHERE a.id=?""",
        (attempt_id,),
    ).fetchone()
    if row is None:
        return CREATE_ACKNOWLEDGED
    row = dict(row)
    refusal = control_contradiction(row, None)
    if refusal is not None:
        return refusal
    operation = connection.execute(
        """SELECT 1 FROM external_operations WHERE provider_id IS NOT NULL
        AND (grant_id=? OR operation_id=?) LIMIT 1""",
        (row["grant_id"], row["operation_id"]),
    ).fetchone()
    if operation is not None:
        return CREATE_ACKNOWLEDGED
    states = connection.execute(
        """SELECT payload_json FROM events WHERE event_type='remote_execution.state'
        AND (json_extract(payload_json,'$.id')=?
             OR json_extract(payload_json,'$.proposal.attempt_id')=?)""",
        (row["route_id"], attempt_id),
    ).fetchall()
    for state in states:
        readable, parsed = _loads(state["payload_json"])
        refusal = control_contradiction(
            {"provider_id": None, "live_receipt_json": None},
            parsed,
            route_state_readable=readable and parsed is not None,
        )
        if refusal is not None:
            return refusal
    return None


def absent_reconcile_basis(
    connection: sqlite3.Connection, project_id: str, grant_id: str, attempt_id: str
) -> str | None:
    """The recorded basis of an absent retryable reconcile of this grant and attempt at 0
    (``ABSENT_RECONCILE_BASES``), or None. Read from the reconcile event control wrote."""
    from .campaign_infra_retry import RETRYABLE_RECONCILE_EVENT

    rows = connection.execute(
        """SELECT json_extract(payload_json,'$.settlement_basis') AS basis,
        json_extract(payload_json,'$.settlement_cents') AS cents,
        json_extract(payload_json,'$.attempt_id') AS attempt_id
        FROM events WHERE project_id=? AND event_type=?
        AND json_extract(payload_json,'$.grant_id')=?""",
        (project_id, RETRYABLE_RECONCILE_EVENT, grant_id),
    ).fetchall()
    for found in rows:
        if (
            found["basis"] in ABSENT_RECONCILE_BASES
            and found["cents"] == 0
            and found["attempt_id"] == attempt_id
        ):
            return str(found["basis"])
    return None
