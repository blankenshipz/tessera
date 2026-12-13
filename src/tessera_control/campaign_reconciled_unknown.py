"""Runner sweep: a reconciled ``unknown`` attempt settles in a campaign of any status (ADR 0233).

A person (or the retryable route on control's own guardian read) can reconcile the grant of an
``unknown`` attempt at any time, including after its campaign's cancel finished past it (ADR
0216) or after the campaign failed. Only a campaign's own pass settled such an attempt, and
only for a runnable campaign, so in a cancelled or failed campaign it stayed ``unknown`` with
its campaign hold held forever. Once per runner pass this sweep:

* selects ``unknown``, unsettled attempts that hold a grant (a bounded, rotating window), in a
  campaign of any status, and skips those a campaign pass owns: a ``blocked`` campaign
  (``_drive_blocked`` settles and retries there) and a live campaign whose stage is still
  driven, including a stage of a ``running``/``stopping`` campaign held alone on the attempt
  (``blocked_unknown`` under ADR 0234's ``continue``: ``_drive_held_unknowns`` settles it). A
  live campaign's attempt is otherwise taken only once its grant has been reconciled for
  ``OWNER_GRACE_SECONDS``, so the owning pass always goes first;
* settles each one whose grant is ``reconciled`` at the provider's settlement for that grant
  (``_settlement_for``: the recorded settlement and its basis), as ``failed_permanent`` (the
  retryable class when the grant was reconciled as retryable): attempt, settlement (which
  releases the campaign hold through ``campaign_settlement``), one
  ``campaign.reconciled_unknown_settled`` event and one ``campaign.slot_freed`` in one
  transaction;
* retries one it cannot settle yet (a charge still awaited, an error) with backoff, never
  stopping the pass;
* names, once, an attempt nothing settles within ``NEEDS_OPERATOR_SECONDS`` (a reconciled one
  that keeps failing, or an unreconciled one in a campaign no pass drives):
  ``campaign.unknown_needs_operator`` with ``needs operator: <reason>``, which the stuck
  detector reports. Its slot and hold stay held; a person's reconcile is the exit.

An unsettled attempt whose status is already terminal (``failed_permanent``, say) when its
claimed route end goes unconfirmed keeps that status (H-21) but takes the ``unknown`` phase
(``SaladStageDriver._unknown``, one ``TERMINAL_HELD_EVENT``). The sweep treats it as it treats an
``unknown`` attempt: its slot stays held (``UNKNOWN_ROUTE_SQL``), it settles at its grant's
reconcile with its status kept, and it is named after ``NEEDS_OPERATOR_SECONDS`` while its grant
stays unreconciled, in a live campaign too (no stage driver settles a terminal attempt).
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from . import runner_faults as faults
from .campaign_infra_retry import INFRA_RECONCILED_RETRYABLE
from .campaign_slot_reclaim import record_slot_freed
from .store import _parse_utc

if TYPE_CHECKING:
    from .campaign_runner import CampaignRunner

log = logging.getLogger(__name__)

SETTLED_EVENT = "campaign.reconciled_unknown_settled"
NEEDS_OPERATOR_EVENT = "campaign.unknown_needs_operator"
SLOT_FREED_RECONCILED = "grant_reconciled"
# A terminal, unsettled attempt held in the ``unknown`` phase (its status kept).
TERMINAL_HELD_EVENT = "campaign.terminal_attempt_held_unknown"
# Terminal statuses ``_unknown`` never overwrites (``TERMINAL_ATTEMPT`` less ``unknown``; checked
# against it by the tests, since importing the runner here would be circular).
KEPT_STATUSES = (
    "cancelled",
    "failed_permanent",
    "failed_transient",
    "refused_budget",
    "succeeded",
)
_KEPT_SQL = "({})".format(",".join(f"'{status}'" for status in KEPT_STATUSES))
NEEDS_OPERATOR_PREFIX = "needs operator: "
# Closed reasons of a needs-operator naming.
UNRECONCILED = "unknown_attempt_grant_unreconciled"
UNSETTLED = "reconciled_unknown_attempt_not_settled"
NEEDS_OPERATOR_REASONS = {
    UNRECONCILED: "an unknown attempt of a campaign no pass drives still holds its grant, slot "
    "and hold; reconcile its grant",
    UNSETTLED: "a reconciled unknown attempt could not be settled; inspect its settlement",
}
# Attempts looked at per pass (a rotating window over the rest).
SWEEP_LIMIT = 20
# Backoff between tries of one attempt that could not settle: doubles from the first to the cap.
RETRY_SECONDS = 300
RETRY_MAX_SECONDS = 1800
# How long nothing may settle an attempt before it is named as needing an operator.
NEEDS_OPERATOR_SECONDS = 4 * 3600
# A live campaign's own pass gets this long after the reconcile before the sweep takes over.
OWNER_GRACE_SECONDS = 600

_CANDIDATES = f"""SELECT a.*, c.status AS campaign_status, c.project_id,
    c.updated_at AS campaign_updated_at, s.status AS stage_status,
    g.status AS grant_status, g.reconciled_at AS grant_reconciled_at
    FROM campaign_stage_attempts a
    JOIN campaigns c ON c.id=a.campaign_id
    JOIN campaign_stages s ON s.campaign_id=a.campaign_id AND s.stage_key=a.stage_key
    LEFT JOIN execution_grants g ON g.id=a.grant_id
    LEFT JOIN campaign_salad_attempts sa ON sa.attempt_id=a.id
    WHERE a.settled_cents IS NULL AND a.grant_id IS NOT NULL
    AND (a.status='unknown' OR (a.status IN {_KEPT_SQL} AND sa.phase='unknown'))
    AND c.status <> 'blocked' AND a.id > ? ORDER BY a.id LIMIT ?"""


class SweepState:
    """Per-process cursor and per-attempt backoff (lost on restart: the sweep then starts over,
    and the needs-operator clock reads only recorded times)."""

    def __init__(self) -> None:
        self.cursor = ""
        self.retry: dict[str, tuple[datetime, int]] = {}
        # Attempts already named as needing an operator (saves the per-pass event read).
        self.named: set[str] = set()


def _time(value: object) -> datetime | None:
    try:
        return None if value is None else _parse_utc(str(value))
    except (TypeError, ValueError):
        return None


def _owned(runner: CampaignRunner, row: dict[str, Any], now: datetime) -> bool:
    """True when a campaign pass settles this attempt itself (the sweep leaves it alone)."""
    from .campaign_delegation import FORWARD_LEGAL_STATUSES
    from .campaign_runner import TERMINAL_STAGE
    from .campaign_store import RUNNABLE_STATUSES

    status = row["campaign_status"]
    if status not in RUNNABLE_STATUSES:
        return False  # nothing drives a terminal campaign
    reconciled = _time(row["grant_reconciled_at"])
    if row["status"] != "unknown":
        # A terminal attempt held in the unknown phase: no stage driver settles it on a
        # reconcile, so the campaign's pass has only the grace after one.
        return reconciled is not None and now < reconciled + timedelta(seconds=OWNER_GRACE_SECONDS)
    if status != "cancel_requested" and row["stage_status"] not in TERMINAL_STAGE:
        return True  # the stage's own driver
    if status in FORWARD_LEGAL_STATUSES and row["stage_status"] == "blocked_unknown":
        # ADR 0234: a running campaign's stage held alone on this attempt is driven by the
        # campaign's own pass (``_drive_held_unknowns``), which settles, retries, falls back or
        # fails only that stage; settling it here would bypass that (the stage would then be
        # failed from its ended attempt). A non-isolating stage blocks its campaign instead.
        return True
    return reconciled is None or now < reconciled + timedelta(seconds=OWNER_GRACE_SECONDS)


def _held_since(runner: CampaignRunner, row: dict[str, Any]) -> datetime | None:
    """Since when nothing settles the attempt: its reconcile for a reconciled grant; otherwise
    the cancel's hold record (for a terminal attempt held unknown, its ``TERMINAL_HELD_EVENT``),
    else the campaign's last change (so the clock always runs)."""
    if row["grant_status"] == "reconciled":
        found = _time(row["grant_reconciled_at"])
        if found is not None:
            return found
    if row["status"] != "unknown":
        held = runner._one(
            """SELECT created_at FROM events WHERE project_id=? AND event_type=?
            AND json_extract(payload_json,'$.attempt_id')=? ORDER BY cursor LIMIT 1""",
            (row["project_id"], TERMINAL_HELD_EVENT, row["id"]),
        )
        return (None if held is None else _time(held["created_at"])) or _time(
            row["campaign_updated_at"]
        )
    held = runner._one(
        """SELECT created_at FROM events WHERE project_id=?
        AND event_type='campaign.cancel_held_unknown'
        AND json_extract(payload_json,'$.campaign_id')=?
        AND json_extract(payload_json,'$.stage_key')=?
        AND json_extract(payload_json,'$.attempt')=? ORDER BY cursor LIMIT 1""",
        (row["project_id"], row["campaign_id"], row["stage_key"], row["attempt"]),
    )
    return (None if held is None else _time(held["created_at"])) or _time(
        row["campaign_updated_at"]
    )


def _settle(runner: CampaignRunner, row: dict[str, Any]) -> bool:
    """One transaction: the attempt ``failed_permanent`` (a terminal attempt held unknown keeps
    its status), its settlement, the event and the freed slot. False while the settlement still
    waits (a charge, a basis)."""
    from .campaign_runner import _Waiting
    from .salad_control_evidence import absent_reconcile_basis
    from .salad_settled_absent import SETTLED_ABSENT_BASIS, settled_absent_reconciled

    ctx = runner._load(row["campaign_id"])
    if ctx is None:
        return False
    found = runner._one("SELECT * FROM campaign_stage_attempts WHERE id=?", (row["id"],))
    if found is None:
        return False
    attempt = dict(found)
    try:
        cents, basis = runner._settlement_for(runner._spec_stage(ctx, row["stage_key"]), attempt)
    except (_Waiting, KeyError):
        return False
    retryable = runner._reconciled_retryable(ctx, row["grant_id"])
    with runner.store.runner_connection() as connection:
        runner._hold_lease(connection)
        current = connection.execute(
            f"""SELECT a.*, g.status AS grant_status FROM campaign_stage_attempts a
            JOIN execution_grants g ON g.id=a.grant_id
            LEFT JOIN campaign_salad_attempts sa ON sa.attempt_id=a.id
            WHERE a.id=? AND a.settled_cents IS NULL
            AND (a.status='unknown' OR (a.status IN {_KEPT_SQL} AND sa.phase='unknown'))""",
            (row["id"],),
        ).fetchone()
        if current is None or current["grant_status"] != "reconciled":
            return False  # settled or changed since it was read: nothing to do
        campaign = connection.execute(
            "SELECT * FROM campaigns WHERE id=?", (row["campaign_id"],)
        ).fetchone()
        kept = current["status"] != "unknown"
        if not kept:
            runner._touch(
                connection,
                "campaign_stage_attempts",
                "id=? AND status='unknown'",
                (row["id"],),
                status="failed_permanent",
                failure_class=INFRA_RECONCILED_RETRYABLE if retryable else row["failure_class"],
            )
        runner._settle(connection, row["id"], cents, basis)
        reconcile_basis = absent_reconcile_basis(
            connection, row["project_id"], row["grant_id"], row["id"]
        ) or (
            SETTLED_ABSENT_BASIS
            if retryable
            and settled_absent_reconciled(connection, row["project_id"], row["grant_id"], row["id"])
            else ("guardian_bound" if retryable else "human")
        )
        runner.store.record_runner_event(
            connection,
            dict(campaign),
            SETTLED_EVENT,
            {
                "campaign_id": row["campaign_id"],
                "campaign_status": campaign["status"],
                "stage_key": row["stage_key"],
                "attempt": row["attempt"],
                "attempt_id": row["id"],
                "grant_id": row["grant_id"],
                "settlement_cents": cents,
                "settlement_basis": basis,
                "reconcile_basis": reconcile_basis,
                "hold_released_cents": int(row["hold_cents"] or 0),
                "retryable": retryable,
                "status_kept": current["status"] if kept else None,
                "slot_freed": True,
                "automatic": True,
            },
        )
        record_slot_freed(
            connection,
            dict(campaign),
            dict(current),
            reason=SLOT_FREED_RECONCILED,
            trigger="reconciled_unknown_sweep",
            record_event=runner.store.record_runner_event,
            grant_id=row["grant_id"],
        )
    return True


def _name_needs_operator(
    runner: CampaignRunner, row: dict[str, Any], reason: str, since: datetime
) -> bool:
    """Once per attempt: the needs-operator event (the slot and hold stay held)."""
    with runner.store.runner_connection() as connection:
        runner._hold_lease(connection)
        seen = connection.execute(
            """SELECT 1 FROM events WHERE project_id=? AND event_type=?
            AND json_extract(payload_json,'$.attempt_id')=? LIMIT 1""",
            (row["project_id"], NEEDS_OPERATOR_EVENT, row["id"]),
        ).fetchone()
        if seen is not None:
            return False
        campaign = connection.execute(
            "SELECT * FROM campaigns WHERE id=?", (row["campaign_id"],)
        ).fetchone()
        runner.store.record_runner_event(
            connection,
            dict(campaign),
            NEEDS_OPERATOR_EVENT,
            {
                "campaign_id": row["campaign_id"],
                "campaign_status": campaign["status"],
                "stage_key": row["stage_key"],
                "attempt": row["attempt"],
                "attempt_id": row["id"],
                "grant_id": row["grant_id"],
                "grant_status": row["grant_status"],
                "code": reason,
                "reason": NEEDS_OPERATOR_PREFIX + NEEDS_OPERATOR_REASONS[reason],
                "held_since": since.isoformat(),
                "deadline_seconds": NEEDS_OPERATOR_SECONDS,
                "slot_held": True,
                "hold_cents": int(row["hold_cents"] or 0),
            },
        )
    return True


def _due(state: SweepState, attempt_id: str, now: datetime) -> bool:
    found = state.retry.get(attempt_id)
    return found is None or now >= found[0]


def _back_off(state: SweepState, attempt_id: str, now: datetime) -> None:
    tries = state.retry.get(attempt_id, (now, 0))[1] + 1
    delay = min(RETRY_SECONDS * 2 ** (tries - 1), RETRY_MAX_SECONDS)
    state.retry[attempt_id] = (now + timedelta(seconds=delay), tries)


def sweep(runner: CampaignRunner, state: SweepState, limit: int = SWEEP_LIMIT) -> list[str]:
    """One bounded pass (see the module docstring); the actions taken, for the tick report."""
    from .campaign_runner import _is_busy, _LeaseLost

    now = runner.now()
    for stale in [k for k, (due, _) in state.retry.items() if due < now - timedelta(days=1)]:
        del state.retry[stale]
    try:
        rows = [dict(r) for r in runner._rows(_CANDIDATES, (state.cursor, limit))]
    except sqlite3.OperationalError as error:
        if not _is_busy(error):
            raise
        runner._sweep_busy = True  # nothing was swept: the tick must not call this pass quiet
        return []
    state.cursor = rows[-1]["id"] if len(rows) == limit else ""
    actions: list[str] = []
    for row in rows:
        try:
            _one_attempt(runner, state, row, now, actions)
        except (_LeaseLost, faults.HostFault):
            raise
        except sqlite3.OperationalError as error:
            if not _is_busy(error):
                raise  # the runner's I/O-streak and host-fault classification sees it
            log.warning("reconciled unknown attempt %s: store busy, next pass", row["id"])
            runner._sweep_busy = True
        except Exception as error:  # noqa: BLE001 - one attempt never stops the pass
            log.error(
                "reconciled unknown attempt %s sweep error: %s", row["id"], type(error).__name__
            )
            _back_off(state, row["id"], now)
    return actions


def _one_attempt(
    runner: CampaignRunner,
    state: SweepState,
    row: dict[str, Any],
    now: datetime,
    actions: list[str],
) -> None:
    """Settle, back off or name one candidate. Raises what ``sweep`` sorts: a lost lease, a
    host fault or a sqlite operational error (busy or not) propagate unchanged."""
    from .campaign_runner import _LeaseLost

    if _owned(runner, row, now):
        return
    reconciled = row["grant_status"] == "reconciled"
    if reconciled and _due(state, row["id"], now):
        try:
            settled = _settle(runner, row)
        except (_LeaseLost, faults.HostFault, sqlite3.OperationalError):
            raise
        except Exception as error:  # noqa: BLE001 - a failed settle backs off, then names
            log.error(
                "reconciled unknown attempt %s settle error: %s",
                row["id"],
                type(error).__name__,
            )
            settled = False
        if settled:
            state.retry.pop(row["id"], None)
            actions.append(f"reconciled_unknown_settled:{row['id']}")
            return
        _back_off(state, row["id"], now)
    if row["id"] in state.named:
        return
    since = _held_since(runner, row)
    if since is None or now < since + timedelta(seconds=NEEDS_OPERATOR_SECONDS):
        return
    reason = UNSETTLED if reconciled else UNRECONCILED
    if _name_needs_operator(runner, row, reason, since):
        actions.append(f"unknown_needs_operator:{row['id']}")
    state.named.add(row["id"])
