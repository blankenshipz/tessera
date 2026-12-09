"""A route proposal no longer walks route-state history under the control writer lock (ADR 0258).

Queue 468: launching Salad routes a few minutes apart produced ~50 s ``command_write`` holds and
six executor heartbeat/lease-renewal give-ups. Each launch is preceded by the runner's route
proposal, whose "operation already has a route" check ``json_extract``-ed every
``remote_execution.state`` event of the org inside ``BEGIN IMMEDIATE`` (no match on a new
route, so no early exit), and whose task-limit count visited every route state too. Route
state history is the bulk of a large control database.

Synthetic state only; no provider, network or credential is contacted. Work is counted in
SQLite VM steps (a progress handler), not seconds, so the checks do not depend on host speed.
"""

from __future__ import annotations

import json
import sqlite3
from uuid import uuid4

import pytest
from test_remote_execution_routing import setup_route

from tessera_control import remote_execution, store
from tessera_control.remote_execution import RemoteExecutionStore
from tessera_control.route_propose_checks import (
    TASK_ROUTE_LIMIT,
    propose_counts,
    scan_before_propose,
)
from tessera_control.store import Conflict

ORG, OTHER_ORG, TASK, OP = "org_a", "org_b", "task_a", "operation_launch"
TICK = 10  # progress-handler granularity, in SQLite VM instructions

# The two in-lock reads before ADR 0258, as reference.
OLD_COUNT = (
    "SELECT count(*) FROM events WHERE org_id=? AND task_id=? "
    "AND event_type='remote_execution.state' AND resource_revision=1"
)
OLD_ROUTED = (
    "SELECT 1 FROM events WHERE org_id=? AND event_type='remote_execution.state' "
    "AND json_extract(payload_json,'$.proposal.operation_id')=?"
)


def _old(db, org=ORG, task=TASK, op=OP):
    return (
        db.execute(OLD_COUNT, (org, task)).fetchone()[0],
        db.execute(OLD_ROUTED, (org, op)).fetchone() is not None,
    )


# ------------------------------------------------------------------ a minimal event log


def _log(directory) -> sqlite3.Connection:
    db = sqlite3.connect(directory / "events.sqlite3", isolation_level=None)
    db.executescript(
        """CREATE TABLE events (cursor INTEGER PRIMARY KEY AUTOINCREMENT, org_id TEXT NOT NULL,
        task_id TEXT, event_type TEXT NOT NULL, resource_revision INTEGER NOT NULL,
        payload_json TEXT NOT NULL);
        CREATE INDEX events_by_type_cursor ON events(event_type, cursor);"""
    )
    return db


def _event(db, event_type, payload, *, org=ORG, task=TASK, revision=1):
    return db.execute(
        "INSERT INTO events (org_id, task_id, event_type, resource_revision, payload_json) "
        "VALUES (?,?,?,?,?)",
        (org, task, event_type, revision, json.dumps(payload)),
    ).lastrowid


def _route(db, op=OP, *, org=ORG, task=TASK, revision=1, pad=0):
    payload = {"id": "route_" + op, "proposal": {"operation_id": op}, "pad": "x" * pad}
    return _event(db, "remote_execution.state", payload, org=org, task=task, revision=revision)


def _filler(db, count, *, pad=200):
    """Other tasks' route saves (another arm's observes): the history a proposal must not walk."""
    db.execute("BEGIN")
    for n in range(count):
        _route(db, f"operation_other_{n % 7}", task=f"task_other_{n % 7}", revision=2, pad=pad)
    db.execute("COMMIT")


def _begin(db, op=OP, task=TASK):
    _event(db, "task.created", {}, task=task)
    _event(db, "execution.package_prepared", {"operation_id": op}, task=task)


def test_the_scan_plus_newer_events_equals_the_old_single_read(tmp_path):
    db = _log(tmp_path)
    _filler(db, 40)
    _begin(db)
    _filler(db, 40)
    for page in (1, 3, 1000):
        scan = scan_before_propose(db, ORG, TASK, OP, page_events=page)
        assert propose_counts(db, ORG, TASK, OP, scan) == _old(db) == (0, False)
    scan = scan_before_propose(db, ORG, TASK, OP, page_events=3)
    # Routes committed after the scan (before the lock) are still seen inside it.
    _route(db, "operation_sibling")
    _route(db, OP)
    assert propose_counts(db, ORG, TASK, OP, scan) == _old(db) == (2, True)
    for page in (1, 7, 1000):
        rescan = scan_before_propose(db, ORG, TASK, OP, page_events=page)
        assert (rescan.first_routes, rescan.operation_routed) == (2, True)
        assert propose_counts(db, ORG, TASK, OP, rescan) == _old(db)
    # Another org's routes never count, and a scan for another identity is not used.
    _route(db, OP, org=OTHER_ORG)
    _route(db, "operation_x", org=OTHER_ORG)
    foreign = scan_before_propose(db, OTHER_ORG, TASK, OP)
    assert propose_counts(db, ORG, TASK, OP, foreign) == _old(db) == (2, True)
    other_op = scan_before_propose(db, ORG, TASK, "operation_new")
    assert propose_counts(db, ORG, TASK, OP, other_op) == _old(db)
    assert propose_counts(db, ORG, TASK, OP, None) == _old(db)


def test_missing_floors_read_the_whole_log_and_the_limit_caps_the_walk(tmp_path):
    db = _log(tmp_path)
    # No task.created or package_prepared event: floor 0, so an early route still counts.
    _route(db, OP)
    _filler(db, 30)
    scan = scan_before_propose(db, ORG, TASK, OP, page_events=4)
    assert (scan.first_routes, scan.operation_routed) == (1, True)
    assert propose_counts(db, ORG, TASK, "operation_new", None)[0] == 1
    for n in range(TASK_ROUTE_LIMIT + 5):
        _route(db, f"operation_t{n}")
    scan = scan_before_propose(db, ORG, TASK, "operation_new", page_events=4)
    assert scan.first_routes == TASK_ROUTE_LIMIT  # stops counting at the limit
    count, routed = propose_counts(db, ORG, TASK, "operation_new", scan)
    assert count >= TASK_ROUTE_LIMIT and not routed


def test_a_deleted_counted_route_can_only_over_count(tmp_path):
    db = _log(tmp_path)
    _begin(db)
    counted = _route(db, "operation_sibling")
    scan = scan_before_propose(db, ORG, TASK, OP)
    db.execute("DELETE FROM events WHERE cursor=?", (counted,))
    count, _ = propose_counts(db, ORG, TASK, OP, scan)
    assert count == 1 and _old(db)[0] == 0  # refuses sooner, never admits more


def test_the_scan_holds_no_transaction_between_windows(tmp_path):
    db = _log(tmp_path)
    _begin(db)
    _filler(db, 200)
    seen: list[bool] = []
    db.set_trace_callback(lambda _sql: seen.append(db.in_transaction))
    scan = scan_before_propose(db, ORG, TASK, OP, page_events=10)
    db.set_trace_callback(None)
    assert scan.operation_routed is False
    assert len(seen) > 20 and not any(seen)  # many short statements, none in a transaction
    db.execute("BEGIN")
    with pytest.raises(ValueError):
        scan_before_propose(db, ORG, TASK, OP)
    db.execute("ROLLBACK")


GROUP = {"organization": "o", "project": "p", "group": "attempt-operation_launch"}


def _group_state(db, group, *, org=ORG):
    payload = {"proposal": {"operation_id": "op_" + group["group"], "selection": {"salad": group}}}
    return _event(db, "remote_execution.state", payload, org=org, task="task_other")


def test_the_salad_group_guard_reads_windows_before_the_lock_and_newer_events_inside(tmp_path):
    from tessera_control.remote_execution_salad import SaladRouteHooks

    hooks = SaladRouteHooks()
    selection = {"salad": GROUP}
    op = {"project_id": "pr", "worker_principal_id": "w"}

    def admit(*_args):
        return None

    def scan():
        return scan_before_propose(
            db,
            ORG,
            TASK,
            OP,
            group_reserved=lambda c, low, high: hooks.group_reserved(c, selection, low, high),
            page_events=5,
        )

    db = _log(tmp_path)
    _filler(db, 40)
    _begin(db)
    clear = scan()
    assert clear.group_reserved is False
    hooks.on_propose(
        db, op, selection, admit, reserved_through=clear.reserved_through(ORG, TASK, OP)
    )
    # Another org already reserved the group (the guard spans every org), before the scan:
    # found by the windows, with no floor, refused without reading old events in the lock.
    _group_state(db, GROUP, org=OTHER_ORG)
    _filler(db, 40)
    early = scan()
    assert early.group_reserved is True
    with pytest.raises(Conflict, match="group already reserved"):
        hooks.on_propose(db, op, selection, admit, reserved_through=(early.watermark, True))
    # Reserved after a clean scan: the in-lock read of newer events still refuses.
    with pytest.raises(Conflict, match="group already reserved"):
        hooks.on_propose(db, op, selection, admit, reserved_through=(clear.watermark, False))
    with pytest.raises(Conflict, match="group already reserved"):
        hooks.on_propose(db, op, selection, admit)  # no scan: the whole log, as before
    other = dict(GROUP, group="attempt-other")
    hooks.on_propose(db, op, {"salad": other}, admit, reserved_through=(clear.watermark, False))
    assert clear.reserved_through(OTHER_ORG, TASK, OP) is None  # a scan for another identity


def _steps(db, call):
    counts = {"in": 0, "out": 0}

    def tick():
        counts["in" if db.in_transaction else "out"] += TICK
        return 0

    db.set_progress_handler(tick, TICK)
    try:
        return call(), counts
    finally:
        db.set_progress_handler(None, 0)


def test_in_lock_work_does_not_grow_with_route_state_history(tmp_path):
    def measure(name, history):
        directory = tmp_path / name
        directory.mkdir()
        db = _log(directory)
        _filler(db, history)  # before this task existed (most of a 9 GB control database)
        _begin(db)
        _filler(db, 50)  # since its package: another arm's saves during the launch

        def locked(call):
            def run():
                db.execute("BEGIN IMMEDIATE")
                try:
                    return call()
                finally:
                    db.execute("ROLLBACK")

            return _steps(db, run)

        scan = scan_before_propose(db, ORG, TASK, OP)
        new, new_steps = locked(lambda: propose_counts(db, ORG, TASK, OP, scan))
        old, old_steps = locked(lambda: _old(db))
        assert new == old == (0, False)
        _, scan_steps = _steps(db, lambda: scan_before_propose(db, ORG, TASK, OP))
        db.close()
        return new_steps["in"], old_steps["in"], scan_steps

    new_small, old_small, scan_small = measure("small", 1000)
    new_big, old_big, scan_big = measure("big", 9000)
    assert old_big - old_small > 8000  # the old reads walk every added row under the lock
    assert new_big - new_small < 200
    # The scan itself starts at the floors, so older history costs it little too, and none of
    # it is done inside a transaction.
    assert scan_small["in"] == scan_big["in"] == 0
    assert scan_big["out"] - scan_small["out"] < 2000


# ----------------------------------------------------- the real proposal (queue 468 replay)


def _instrument(monkeypatch):
    """Count the VM work of every control connection, inside and outside a transaction."""
    counts = {"in": 0, "out": 0}
    real = store._connect

    def connect(path):
        connection = real(path)

        def tick():
            counts["in" if connection.in_transaction else "out"] += TICK
            return 0

        connection.set_progress_handler(tick, TICK)
        return connection

    monkeypatch.setattr(store, "_connect", connect)
    monkeypatch.setattr(remote_execution, "_connect", connect)
    return counts


def _add_route_history(database, count, pad=400):
    """Other routes' state saves in the same org, shaped like real ones (valid references)."""
    with sqlite3.connect(database) as db:
        org_id, project_id, actor = db.execute(
            "SELECT org_id, project_id, actor_principal_id FROM events "
            "WHERE event_type='task.created' ORDER BY cursor DESC LIMIT 1"
        ).fetchone()
        db.execute(
            """WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < ?)
            INSERT INTO events (org_id, project_id, task_id, event_type, resource_revision,
            actor_principal_id, created_at, payload_json)
            SELECT ?, ?, NULL, 'remote_execution.state', 2, ?, '2026-12-04T18:35:00Z',
            json_object('id', 'route_other_' || (i % 7),
                'proposal', json_object('operation_id', 'operation_other_' || (i % 7)),
                'pad', substr(hex(zeroblob(?)), 1, ?))
            FROM n""",
            (count, org_id, project_id, actor, pad, pad * 2),
        )


def _proposal_in_lock_work(tmp_path, history):
    """Propose a Salad route after ``history`` other route saves; return the in-lock VM work of
    that proposal, then of a refused duplicate proposal of the same operation."""
    holder: dict[str, dict[str, int]] = {}
    original = RemoteExecutionStore.propose
    tmp_path.mkdir()
    with pytest.MonkeyPatch.context() as patch:

        def propose(self, actor, task_id, key, payload):
            if not holder:  # the launch's proposal: history first, then count its work
                _add_route_history(self.database_path, history)
                holder["counts"] = _instrument(patch)
            return original(self, actor, task_id, key, payload)

        patch.setattr(RemoteExecutionStore, "propose", propose)
        h = setup_route(tmp_path, approve=False)
        live = holder["counts"]
        proposed = (live["in"], live["out"])
        live.update({"in": 0, "out": 0})
        with pytest.raises(Conflict, match="Salad group already reserved"):
            h.store.propose(h.journey.actor, h.route["task_id"], uuid4().hex, h.body)
        refused = (live["in"], live["out"])
        assert len(h.store.list(h.journey.actor, h.route["task_id"])["routes"]) == 1
    return proposed, refused


def test_two_launches_propose_routes_without_walking_history_under_the_lock(tmp_path):
    """Queue 468 at the store: a launch's proposal, with little and with a lot of other routes'
    history, does the same work while it holds the writer lock, so the executor's heartbeat and
    lease renewal (2 s waits, 12 s budget) get the lock; the walk moved before the lock."""
    (small_in, small_out), (small_dup_in, _) = _proposal_in_lock_work(tmp_path / "small", 0)
    (big_in, big_out), (big_dup_in, _) = _proposal_in_lock_work(tmp_path / "big", 6000)
    # Old behaviour: each of these walks all 6000 added route states inside BEGIN IMMEDIATE.
    assert big_in - small_in < 1500, (small_in, big_in)
    assert big_dup_in - small_dup_in < 1500, (small_dup_in, big_dup_in)
    # The walk still happens, before the lock, in short autocommit reads.
    assert big_out - small_out > 6000, (small_out, big_out)


def test_a_route_committed_between_the_scan_and_the_lock_still_refuses(tmp_path):
    """The real proposal: a route state of the same operation that lands after the pre-lock scan
    (and with another group, so only the operation check can see it) is read inside the lock."""
    real_scan = remote_execution.scan_before_propose

    def scan_then_race(db, org_id, task_id, operation_id, **kwargs):
        scan = real_scan(db, org_id, task_id, operation_id, **kwargs)
        assert scan.operation_routed is False and scan.group_reserved is False
        org, project, actor = db.execute(
            "SELECT org_id, project_id, actor_principal_id FROM events "
            "WHERE event_type='task.created' ORDER BY cursor DESC LIMIT 1"
        ).fetchone()
        payload = {
            "id": "route_racer",
            "proposal": {
                "operation_id": operation_id,
                "selection": {"salad": {"organization": "o", "project": "p", "group": "g"}},
            },
        }
        db.execute(
            "INSERT INTO events (org_id, project_id, task_id, event_type, resource_revision, "
            "actor_principal_id, created_at, payload_json) "
            "VALUES (?, ?, NULL, 'remote_execution.state', 1, ?, '2026-12-04T18:35:00Z', ?)",
            (org, project, actor, json.dumps(payload)),
        )
        return scan

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(remote_execution, "scan_before_propose", scan_then_race)
        with pytest.raises(Conflict, match="Operation already has a route"):
            setup_route(tmp_path, approve=False)
