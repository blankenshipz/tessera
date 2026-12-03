"""The unclaimed proof and the no-start evidence scan read a bounded slice of the event log.

The control database has one writer lock; a proof that parsed every route state held it long
enough to starve the Salad executor's heartbeats. The verdict must not change: each case here
is compared with the original unbounded query, and the number of JSON field reads shows the
narrowing."""

from __future__ import annotations

import json
import sqlite3

import pytest

from tessera_control import salad_unclaimed as su
from tessera_control.execution import _task_floor
from tessera_control.salad_precreate import sent_launch_effects

ORG = "org_1"
OP = "a" * 32


def _db() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript(
        """CREATE TABLE events (cursor INTEGER PRIMARY KEY AUTOINCREMENT, org_id TEXT,
        project_id TEXT, task_id TEXT, event_type TEXT, payload_json TEXT);
        CREATE INDEX events_by_type_cursor ON events(event_type, cursor);
        CREATE TABLE external_operations (operation_id TEXT, org_id TEXT, grant_id TEXT,
        adapter_version TEXT, provider_id TEXT);"""
    )
    return db


def _add(db, typ, payload, task="t1"):
    db.execute(
        "INSERT INTO events (org_id,project_id,task_id,event_type,payload_json) VALUES (?,?,?,?,?)",
        (ORG, "p", task, typ, json.dumps(payload)),
    )


def _operation(db, op=OP, grant="g1"):
    db.execute(
        "INSERT INTO external_operations VALUES (?,?,?,?,NULL)",
        (op, ORG, grant, "kubernetes-job-v1"),
    )
    _add(db, "execution.package_prepared", {"operation_id": op})


def _state(route, op, **extra):
    return {
        "id": route,
        "proposal": {"operation_id": op},
        "effects": [],
        "desired": "hold",
        **extra,
    }


def _old_unclaimed_proof(connection, org_id, grant_id):
    """The proof as it was before the cursor bound (oracle)."""
    operations = connection.execute(
        "SELECT operation_id, adapter_version FROM external_operations WHERE grant_id=?",
        (grant_id,),
    ).fetchall()
    if len(operations) != 1 or operations[0]["adapter_version"] != su.ADAPTER:
        return "operation_count", {}
    operation_id = operations[0]["operation_id"]
    proof = {"operation_id": operation_id, "route_ids": []}
    claims = connection.execute(
        """SELECT 1 FROM events WHERE org_id=? AND event_type='salad_proxy.claim'
        AND json_extract(payload_json,'$.operation_id')=?
        AND json_extract(payload_json,'$.action') IN ('create','start')""",
        (org_id, operation_id),
    ).fetchall()
    if claims:
        return "create_claimed", proof
    seen: set[str] = set()
    for row in connection.execute(
        """SELECT payload_json FROM events WHERE org_id=? AND event_type='remote_execution.state'
        AND json_extract(payload_json,'$.proposal.operation_id')=? ORDER BY cursor DESC""",
        (org_id, operation_id),
    ):
        state = json.loads(row["payload_json"])
        if state["id"] in seen:
            continue
        seen.add(state["id"])
        if sent_launch_effects(state):
            return "route_effect", proof
        if state.get("desired") == "run":
            return "route_wants_run", proof
    proof["route_ids"] = sorted(seen)
    return None, proof


def _scenarios():
    def clean(db):
        _operation(db)
        _add(db, "remote_execution.state", _state("r1", OP))
        _add(db, "remote_execution.state", _state("r1", OP, revision=2))

    def wants_run(db):
        clean(db)
        _add(db, "remote_execution.state", _state("r2", OP, desired="run"))

    def effect(db):
        clean(db)
        _add(
            db,
            "remote_execution.state",
            _state("r2", OP, effects=[{"id": "n1", "action": "create"}]),
        )

    def claimed(db):
        clean(db)
        _add(
            db,
            "salad_proxy.claim",
            {"operation_id": OP, "nonce": "n1", "route_id": "r1", "action": "start"},
        )

    def no_package_event(db):
        db.execute(
            "INSERT INTO external_operations VALUES (?,?,?,?,NULL)", (OP, ORG, "g1", su.ADAPTER)
        )
        _add(db, "remote_execution.state", _state("r1", OP, desired="run"))

    def other_operation_only(db):
        clean(db)
        _add(db, "remote_execution.state", _state("r9", "b" * 32, desired="run"))

    return {
        "clean": clean,
        "wants_run": wants_run,
        "effect": effect,
        "claimed": claimed,
        "no_package_event": no_package_event,
        "other_operation_only": other_operation_only,
    }


@pytest.mark.parametrize("name", sorted(_scenarios()))
def test_verdict_matches_the_unbounded_proof(name):
    db = _db()
    _scenarios()[name](db)
    assert su.unclaimed_proof(db, ORG, "g1") == _old_unclaimed_proof(db, ORG, "g1")


def test_wrong_operation_count_is_unchanged():
    db = _db()
    assert su.unclaimed_proof(db, ORG, "g1") == ("operation_count", {})


def _vm_steps(db, call):
    """SQLite virtual-machine instructions run by ``call`` (a proxy for rows read)."""
    steps = [0]

    def tick():
        steps[0] += 1
        return 0

    db.set_progress_handler(tick, 1)
    try:
        result = call()
    finally:
        db.set_progress_handler(None, 0)
    return result, steps[0]


def test_proof_reads_only_the_operations_tail_of_a_large_log():
    db = _db()
    for i in range(20_000):  # older routes of other operations
        _add(db, "remote_execution.state", _state(f"old{i}", f"{i:032x}"))
    _operation(db)
    _add(db, "remote_execution.state", _state("r1", OP))
    for i in range(50):
        _add(db, "remote_execution.state", _state(f"new{i}", f"{i + 90_000:032x}"))
    expected, old_steps = _vm_steps(db, lambda: _old_unclaimed_proof(db, ORG, "g1"))
    result, new_steps = _vm_steps(db, lambda: su.unclaimed_proof(db, ORG, "g1"))
    assert result == expected == (None, expected[1])
    assert new_steps * 20 < old_steps


def test_task_floor_bounds_evidence_and_falls_back_to_zero():
    db = _db()
    assert _task_floor(db, ORG, "t1") == 0
    _add(db, "execution.package_prepared", {"operation_id": "x"}, task="t0")
    _add(db, "task.created", {}, task="t1")
    _add(db, "task.created", {}, task="t2")
    assert _task_floor(db, ORG, "t1") == 2
    assert _task_floor(db, ORG, "t2") == 3
    assert _task_floor(db, "other_org", "t1") == 0
