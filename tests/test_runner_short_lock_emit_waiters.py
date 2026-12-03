"""Runner write-lock scans stay short: emit_once and release_waiters_ahead.

The events table is indexed only by (project_id, cursor) and (event_type, cursor), so a
json_extract scan of an event type under BEGIN IMMEDIATE starves other writers. The old SQL
is kept below as the oracle for exact parity.
"""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest
from campaign_fixture import Env

from tessera_control import campaign_release_scope as crs
from tessera_control.campaign_runner import CampaignRunner

WAITING = crs.RELEASE_WAITING_EVENT
AWAITING = "campaign.stage_awaiting_human"


def _oracle_waiters(connection, project_id, snapshot_id, attempt) -> int:
    return int(
        connection.execute(
            """SELECT count(*) AS n FROM campaign_stage_attempts w
        JOIN campaigns wc ON wc.id=w.campaign_id
        JOIN campaign_stages ws ON ws.campaign_id=w.campaign_id AND ws.stage_key=w.stage_key
        WHERE wc.project_id=? AND ws.input_snapshot_id=? AND wc.status IN ('running','stopping')
        AND w.id<>? AND w.status='reserved' AND w.release_id IS NULL
        AND (w.created_at < ? OR (w.created_at = ? AND w.id < ?))
        AND NOT EXISTS (SELECT 1 FROM campaign_steering s
            WHERE s.campaign_id=w.campaign_id AND s.paused=1)
        AND EXISTS (SELECT 1 FROM events e WHERE e.project_id=wc.project_id
            AND e.event_type='campaign.stage_waiting_release'
            AND json_extract(e.payload_json, '$.attempt_id')=w.id)""",
            (
                project_id,
                snapshot_id,
                attempt["id"],
                attempt["created_at"],
                attempt["created_at"],
                attempt["id"],
            ),
        ).fetchone()["n"]
    )


def _oracle_seen(connection, project_id, event_type, campaign_id, match) -> bool:
    clauses = " AND ".join(f"json_extract(payload_json, '$.{name}') IS ?" for name in match)
    return (
        connection.execute(
            f"""SELECT 1 FROM events WHERE project_id=? AND event_type=?
            AND json_extract(payload_json, '$.campaign_id') = ? AND {clauses} LIMIT 1""",
            (project_id, event_type, campaign_id, *match.values()),
        ).fetchone()
        is not None
    )


def _insert_event(db, env, event_type, payload):
    db.execute(
        """INSERT INTO events (org_id, project_id, event_type, resource_revision,
        actor_principal_id, created_at, payload_json) VALUES (?,?,?,?,?,?,?)""",
        (
            env.project["org_id"],
            env.project["id"],
            event_type,
            1,
            env.owner["id"],
            "2026-01-01T00:00:00Z",
            json.dumps(payload),
        ),
    )


def _raw(env):
    db = sqlite3.connect(env.state / "tessera.sqlite3", isolation_level=None)
    db.row_factory = sqlite3.Row
    return db


@pytest.fixture
def world(tmp_path):
    env = Env(tmp_path)
    runner = CampaignRunner(env.state)
    campaign = env.submit()
    row = dict(env.query("SELECT * FROM campaigns WHERE id=?", campaign["id"])[0])
    return SimpleNamespace(env=env, runner=runner, campaign=row, ctx=SimpleNamespace(campaign=row))


def _count(env, event_type):
    return len(env.query("SELECT 1 FROM events WHERE event_type=?", event_type))


# -- release_waiters_ahead -------------------------------------------------------------


def _waiter_world(env, n=12):
    camps = [env.submit()["id"] for _ in range(3)]
    db = _raw(env)
    db.execute("PRAGMA foreign_keys=OFF")
    db.execute("UPDATE campaigns SET status='running'")
    snap = "snap_syn"
    template = db.execute("SELECT * FROM campaign_stages LIMIT 1").fetchone()
    columns = template.keys()
    for i in range(n):
        c = camps[i % 3]
        row = dict(zip(columns, tuple(template), strict=True))
        row.update(campaign_id=c, stage_key=f"syn_{i}", topo_index=100 + i, input_snapshot_id=snap)
        marks = ",".join("?" * len(columns))
        db.execute(
            f"INSERT INTO campaign_stages ({','.join(columns)}) VALUES ({marks})",
            [row[k] for k in columns],
        )
        db.execute(
            """INSERT INTO campaign_stage_attempts (id,campaign_id,stage_key,attempt,status,
            hold_cents,settled_cents,release_id,grant_id,operation_id,revision,created_at,
            updated_at) VALUES (?,?,?,1,'reserved',0,NULL,NULL,NULL,NULL,1,?,?)""",
            (f"att_{i:03d}", c, f"syn_{i}", f"2026-01-01T00:00:{i:02d}Z", "x"),
        )
        if i % 2 == 0:  # only even attempts ever waited; plus noise events
            _insert_event(db, env, WAITING, {"campaign_id": c, "attempt_id": f"att_{i:03d}"})
        _insert_event(db, env, "campaign.stage_progress", {"attempt_id": f"att_{i:03d}"})
    db.execute("UPDATE campaign_steering SET paused=1 WHERE campaign_id=?", (camps[2],))
    return db, snap


def _attempt(db, i):
    return db.execute(
        "SELECT * FROM campaign_stage_attempts WHERE id=?", (f"att_{i:03d}",)
    ).fetchone()


def test_waiters_ahead_matches_the_old_query(world):
    db, snap = _waiter_world(world.env)
    project = world.env.project["id"]
    for i in range(12):
        attempt = _attempt(db, i)
        assert crs.release_waiters_ahead(db, project, snap, attempt) == _oracle_waiters(
            db, project, snap, attempt
        )
    assert crs.release_waiters_ahead(db, project, snap, _attempt(db, 11)) > 0


def test_waiters_work_is_one_event_pass_not_one_per_candidate(world):
    db, snap = _waiter_world(world.env, n=30)
    statements: list[str] = []
    db.set_trace_callback(statements.append)
    crs.release_waiters_ahead(db, world.env.project["id"], snap, _attempt(db, 29))
    db.set_trace_callback(None)
    event_scans = [s for s in statements if "FROM events" in s]
    assert len(event_scans) == 1
    assert "EXISTS" not in event_scans[0].upper()
    assert len(statements) <= 3  # candidates, one event pass


def test_waiters_with_no_candidates_never_reads_events(world):
    db, snap = _waiter_world(world.env, n=1)
    statements: list[str] = []
    db.set_trace_callback(statements.append)
    assert crs.release_waiters_ahead(db, world.env.project["id"], snap, _attempt(db, 0)) == 0
    assert not [s for s in statements if "FROM events" in s]


# -- emit_once --------------------------------------------------------------------------


def test_emit_once_is_exactly_once_and_matches_the_oracle(world):
    runner, ctx, env = world.runner, world.ctx, world.env
    project, cid = world.campaign["project_id"], world.campaign["id"]
    cases = [
        {"stage_key": "a", "attempt": None, "reason": "r"},
        {"stage_key": "a", "attempt": 1, "reason": "r"},
        {"stage_key": "b", "attempt": 1, "reason": "r"},
    ]
    for _ in range(3):
        for match in cases:
            runner.emit_once(ctx, AWAITING, match, {"records": ["x"]})
    assert _count(env, AWAITING) == 3
    db = _raw(env)
    for match in [*cases, {"stage_key": "zzz", "attempt": None, "reason": "r"}]:
        expected = match["stage_key"] != "zzz"
        assert _oracle_seen(db, project, AWAITING, cid, match) == expected
        with runner.store.runner_connection() as connection:
            assert runner.emit_seen(connection, ctx, AWAITING, match) == expected


def test_cold_cache_in_a_new_process_does_not_emit_twice(world):
    match = {"stage_key": "a", "attempt": 2}
    world.runner.emit_once(world.ctx, AWAITING, match, {})
    CampaignRunner(world.env.state).emit_once(world.ctx, AWAITING, match, {})  # nothing cached
    assert _count(world.env, AWAITING) == 1


def test_event_from_another_process_after_the_cache_was_filled_is_honored(world):
    runner, ctx, env = world.runner, world.ctx, world.env
    runner.emit_once(ctx, AWAITING, {"stage_key": "a", "attempt": None}, {})  # cache warm
    late = {"stage_key": "late", "attempt": None}
    CampaignRunner(env.state).emit_once(ctx, AWAITING, late, {})  # another process
    runner.emit_once(ctx, AWAITING, late, {})
    assert _count(env, AWAITING) == 2


def test_event_appended_after_the_cached_cursor_in_the_write_is_honored(world):
    runner, ctx, env = world.runner, world.ctx, world.env
    runner.emit_once(ctx, AWAITING, {"stage_key": "a", "attempt": None}, {})
    mid = {"stage_key": "mid", "attempt": None}
    with runner.store.runner_connection() as connection:
        # An own, uncommitted write newer than the cache's watermark.
        runner.store.record_runner_event(connection, world.campaign, AWAITING, dict(mid))
        runner._emit_once_in(connection, ctx, AWAITING, mid, {})
    assert _count(env, AWAITING) == 2


def test_rolled_back_emit_is_not_remembered(world):
    runner, ctx, env = world.runner, world.ctx, world.env
    match = {"stage_key": "r", "attempt": 1}
    with pytest.raises(RuntimeError):
        with runner.store.runner_connection() as connection:
            runner._emit_once_in(connection, ctx, AWAITING, match, {})
            runner._emit_once_in(connection, ctx, AWAITING, {"stage_key": "q", "attempt": 1}, {})
            raise RuntimeError("boom")
    assert _count(env, AWAITING) == 0
    runner.emit_once(ctx, AWAITING, match, {})
    runner.emit_once(ctx, AWAITING, match, {})
    assert _count(env, AWAITING) == 1


def test_in_transaction_statements_are_bounded_to_cursor_after_the_cache(world):
    runner, ctx, env = world.runner, world.ctx, world.env
    etype = "campaign.stage_progress"
    cid, project = world.campaign["id"], world.campaign["project_id"]
    db = _raw(env)
    for i in range(300):
        _insert_event(db, env, etype, {"campaign_id": cid, "stage_key": f"s{i}"})
    runner.emit_once(ctx, etype, {"stage_key": "s0"}, {})  # warms the cache (a hit)
    before = _count(env, etype)
    with runner.store.runner_connection() as connection:
        statements: list[str] = []
        connection.set_trace_callback(statements.append)
        runner._emit_once_in(connection, ctx, etype, {"stage_key": "s299"}, {})  # cached hit
        assert not [s for s in statements if "json_extract" in s and "FROM events" in s]
        statements.clear()
        runner._emit_once_in(connection, ctx, etype, {"stage_key": "fresh"}, {})  # miss
        scans = [s for s in statements if "json_extract" in s and "FROM events" in s]
        assert len(scans) == 1 and "cursor>" in scans[0].replace(" ", "")
        plan = " ".join(
            r[3]
            for r in connection.execute(
                "EXPLAIN QUERY PLAN SELECT 1 FROM events WHERE project_id=? AND event_type=? "
                "AND cursor>? AND json_extract(payload_json,'$.campaign_id')=? LIMIT 1",
                (project, etype, 10**9, cid),
            )
        )
        assert "cursor>" in plan  # an index range, not a whole-type scan
        connection.set_trace_callback(None)
    assert _count(env, etype) == before + 1
