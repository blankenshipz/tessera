"""A route proposal's event-log checks, read before the writer lock in short windows.

``RemoteExecutionStore.propose`` refuses a proposal when the task already has 32 routes, the
operation already has a route, or (Salad) the provider group is already reserved
(``RouteHooks.group_reserved``). All three read ``remote_execution.state`` events, and every
route save appends the whole route state as a new event, so that event type is the bulk of a
large control database. On a new proposal nothing matches, so there is no early exit: the
operation and group checks ``json_extract``-ed every route state inside ``BEGIN IMMEDIATE``,
just before each Salad launch, and heartbeat and lease-renewal writes gave up behind it
(ADR 0258).

Now the walk happens before the lock (``scan_before_propose``): from the newest committed
cursor down to the record's floor, in windows of ``PAGE_EVENTS`` cursors, each window its own
autocommit statement, so neither a write lock nor a long read lock (which in rollback-journal
mode keeps every writer from committing) is held across the walk. Inside the transaction
(``propose_counts``) only events newer than the scan's watermark are read and added.

The group guard spans every org and its group name is not bound to the operation at proposal
time, so it has no floor: its windows cover the whole log, still before the lock.

Floors (the same reasoning as ADR 0250): a route state of the task needs the task row, written
with its ``task.created`` event; a route state of the operation needs its retained runtime
package, written with its ``execution.package_prepared`` event. No such event means floor 0
(the whole log), so a missing event never narrows a check.

Equivalence: events are append-only and cursors grow with commit order, so the pre-lock count
plus the newer events equals the old single read. If an event the scan counted were deleted
before the lock, the sum could only over-count, which refuses a proposal (fail closed), never
admits one the old read would have refused.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

PAGE_EVENTS = 1000
TASK_ROUTE_LIMIT = 32
_MAX_CURSOR = 2**63 - 1

_FIRST_ROUTES_SQL = (
    "SELECT count(*) FROM events WHERE event_type='remote_execution.state' "
    "AND cursor > ? AND cursor <= ? AND org_id=? AND task_id=? AND resource_revision=1"
)
_OPERATION_ROUTE_SQL = (
    "SELECT 1 FROM events WHERE event_type='remote_execution.state' "
    "AND cursor > ? AND cursor <= ? AND org_id=? "
    "AND json_extract(payload_json,'$.proposal.operation_id')=? LIMIT 1"
)


@dataclass(frozen=True)
class ProposeScan:
    """What ``scan_before_propose`` read: every event at or below ``watermark``."""

    org_id: str
    task_id: str
    operation_id: str
    watermark: int
    first_routes: int  # the task's route first revisions, capped at TASK_ROUTE_LIMIT
    operation_routed: bool  # the operation already has a route state
    group_reserved: bool  # the target hook's group guard matched (False: no guard)

    def matches(self, org_id: str, task_id: str, operation_id: str) -> bool:
        return (self.org_id, self.task_id, self.operation_id) == (org_id, task_id, operation_id)

    def reserved_through(self, org_id: str, task_id: str, operation_id: str):
        """``(watermark, group_reserved)`` for ``RouteHooks.on_propose``; None if not ours."""
        if not self.matches(org_id, task_id, operation_id):
            return None
        return self.watermark, self.group_reserved


def task_floor(connection: sqlite3.Connection, org_id: str, task_id: str) -> int:
    row = connection.execute(
        "SELECT MIN(cursor) FROM events WHERE org_id=? AND event_type='task.created' AND task_id=?",
        (org_id, task_id),
    ).fetchone()
    return int(row[0] or 0)


def operation_floor(connection: sqlite3.Connection, org_id: str, operation_id: str) -> int:
    row = connection.execute(
        "SELECT MIN(cursor) FROM events WHERE org_id=? "
        "AND event_type='execution.package_prepared' "
        "AND json_extract(payload_json,'$.operation_id')=?",
        (org_id, operation_id),
    ).fetchone()
    return int(row[0] or 0)


def _windows(high: int, floor: int, page: int):
    """(low, high] cursor windows from ``high`` down to just below ``floor``, newest first."""
    lowest = max(floor - 1, 0)
    while high > lowest:
        low = max(lowest, high - page)
        yield low, high
        high = low


def scan_before_propose(
    connection: sqlite3.Connection,
    org_id: str,
    task_id: str,
    operation_id: str,
    *,
    group_reserved: Callable[[sqlite3.Connection, int, int], bool] | None = None,
    page_events: int = PAGE_EVENTS,
) -> ProposeScan:
    """The checks over the committed log, in short autocommit reads (no transaction).

    ``group_reserved(connection, low, high)`` is the target hook's windowed group guard."""
    if connection.in_transaction:
        raise ValueError("the pre-lock scan must run outside a transaction")
    if page_events < 1:
        raise ValueError("page_events must be positive")
    watermark = int(connection.execute("SELECT COALESCE(MAX(cursor), 0) FROM events").fetchone()[0])
    tasks = task_floor(connection, org_id, task_id)
    first_routes = 0
    for low, high in _windows(watermark, tasks, page_events):
        first_routes += connection.execute(
            _FIRST_ROUTES_SQL, (low, high, org_id, task_id)
        ).fetchone()[0]
        if first_routes >= TASK_ROUTE_LIMIT:
            first_routes = TASK_ROUTE_LIMIT  # the limit is all the check needs to know
            break
    routed = False
    floor = max(tasks, operation_floor(connection, org_id, operation_id))
    for low, high in _windows(watermark, floor, page_events):
        if connection.execute(_OPERATION_ROUTE_SQL, (low, high, org_id, operation_id)).fetchone():
            routed = True
            break
    reserved = False
    if group_reserved is not None:
        for low, high in _windows(watermark, 0, page_events):
            if group_reserved(connection, low, high):
                reserved = True
                break
    return ProposeScan(org_id, task_id, operation_id, watermark, first_routes, routed, reserved)


def propose_counts(
    connection: sqlite3.Connection,
    org_id: str,
    task_id: str,
    operation_id: str,
    scan: ProposeScan | None,
) -> tuple[int, bool]:
    """(task route first revisions, operation already routed), in the caller's transaction.

    With a scan for the same org, task and operation only events newer than its watermark are
    read; otherwise (no scan, or one for another identity) the whole log, exactly as before."""
    if scan is not None and scan.matches(org_id, task_id, operation_id):
        since = scan.watermark
        first_routes, routed = scan.first_routes, scan.operation_routed
    else:
        since, first_routes, routed = 0, 0, False
    first_routes += connection.execute(
        _FIRST_ROUTES_SQL, (since, _MAX_CURSOR, org_id, task_id)
    ).fetchone()[0]
    if not routed:
        routed = (
            connection.execute(
                _OPERATION_ROUTE_SQL, (since, _MAX_CURSOR, org_id, operation_id)
            ).fetchone()
            is not None
        )
    return first_routes, routed
