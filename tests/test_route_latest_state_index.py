"""The latest remote-execution state for a route is found through a partial index,
not a scan of every remote_execution.state event.

Synthetic databases only.
"""

from __future__ import annotations

import sqlite3
import threading
import time

from test_stuck_unknown_holders_once import ROUTES, _build

from tessera_control import campaign_provider_salad as salad
from tessera_control.campaign_salad_slots import _Reader
from tessera_control.migrations import LATEST_SCHEMA_VERSION, migrate_database
from tessera_control.route_state_lookup import (
    ROUTE_LATEST_STATE_INDEX_NAME,
    ROUTE_LATEST_STATE_INDEXES,
    ROUTE_LATEST_STATE_SQL,
    create_route_latest_state_indexes,
)
from tessera_control.store import _connect, bounded_lock_wait, initialize_state

STEP = 100
FILLER = 20_000


def _plan(connection: sqlite3.Connection, route_id: str) -> str:
    rows = connection.execute(
        "EXPLAIN QUERY PLAN " + ROUTE_LATEST_STATE_SQL, (route_id,)
    ).fetchall()
    return " ".join(" ".join(str(part) for part in row) for row in rows).upper()


def _steps(connection: sqlite3.Connection, route_ids: list[str]) -> int:
    counted = [0]

    def tick() -> int:
        counted[0] += STEP
        return 0

    connection.set_progress_handler(tick, STEP)
    try:
        reader = _Reader(connection)
        for route_id in route_ids:
            reader.one(ROUTE_LATEST_STATE_SQL, (route_id,))
    finally:
        connection.set_progress_handler(None, STEP)
    return counted[0]


def test_query_plan_uses_the_route_latest_state_index(tmp_path):
    world = _build(tmp_path, filler_events=200)
    connection = _connect(world.db_path)
    try:
        plan = _plan(connection, "route_0")
        assert ROUTE_LATEST_STATE_INDEX_NAME.upper() in plan
        assert "SCAN EVENTS" not in plan
    finally:
        connection.close()


def test_holders_match_the_unindexed_lookup(tmp_path):
    world = _build(tmp_path, filler_events=500)
    connection = _connect(world.db_path)
    try:
        indexed = salad.unknown_route_slot_holders(_Reader(connection))
        connection.execute(f"DROP INDEX {ROUTE_LATEST_STATE_INDEX_NAME}")
        unindexed = salad.unknown_route_slot_holders(_Reader(connection))
        create_route_latest_state_indexes(connection)  # restore, idempotent
    finally:
        connection.close()
    assert len(indexed) == ROUTES
    assert indexed == unindexed


def test_indexed_lookup_uses_far_fewer_vm_steps_than_a_type_scan(tmp_path):
    world = _build(tmp_path, filler_events=FILLER)
    route_ids = [f"route_{k}" for k in range(ROUTES)]
    connection = _connect(world.db_path)
    try:
        with_index = _steps(connection, route_ids)
        connection.execute(f"DROP INDEX {ROUTE_LATEST_STATE_INDEX_NAME}")
        without = _steps(connection, route_ids)
        create_route_latest_state_indexes(connection)
    finally:
        connection.close()
    assert with_index > 0
    assert with_index * 20 < without


def test_a_concurrent_writer_succeeds_during_the_lookup(tmp_path):
    world = _build(tmp_path, filler_events=FILLER)
    errors: list[BaseException] = []
    latencies: list[float] = []
    done = threading.Event()
    actor = world.env.owner["id"]

    def writer() -> None:
        while not done.is_set():
            started = time.perf_counter()
            try:
                with bounded_lock_wait(2):
                    connection = _connect(world.db_path)
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute(
                        "INSERT INTO events (org_id, project_id, event_type, "
                        "resource_revision, actor_principal_id, created_at, payload_json) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (
                            world.org,
                            world.project,
                            "worker.heartbeat",
                            1,
                            actor,
                            "2026-12-03T00:00:00Z",
                            "{}",
                        ),
                    )
                    connection.execute("COMMIT")
                finally:
                    connection.close()
            except BaseException as exc:  # noqa: BLE001 — collect and fail in the parent
                errors.append(exc)
                return
            latencies.append(time.perf_counter() - started)

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    connection = _connect(world.db_path)
    try:
        for _ in range(8):
            salad.unknown_route_slot_holders(_Reader(connection))
    finally:
        done.set()
        connection.close()
    thread.join(timeout=10)
    assert not errors
    assert latencies
    assert max(latencies) < 1.0


def test_schema_94_migration_adds_the_index_idempotently(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    path = state / "tessera.sqlite3"
    names = [ROUTE_LATEST_STATE_INDEX_NAME]
    assert LATEST_SCHEMA_VERSION == 103

    def indexes(connection: sqlite3.Connection) -> dict[str, str]:
        return {
            row[0]: row[1]
            for row in connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='index' AND name IN ({})".format(
                    ",".join("?" * len(names))
                ),
                names,
            )
        }

    connection = _connect(path)
    try:
        fresh = indexes(connection)
        assert set(fresh) == set(names)
        events_before = connection.execute("SELECT count(*) FROM events").fetchone()[0]
        connection.execute(f"DROP INDEX {ROUTE_LATEST_STATE_INDEX_NAME}")
        connection.execute("UPDATE schema_meta SET schema_version=93 WHERE singleton=1")
        connection.commit()
    finally:
        connection.close()

    assert migrate_database(path, _connect) == LATEST_SCHEMA_VERSION
    connection = _connect(path)
    try:
        assert indexes(connection) == fresh
        assert connection.execute("SELECT count(*) FROM events").fetchone()[0] == events_before
        create_route_latest_state_indexes(connection)
        assert indexes(connection) == fresh
        assert "json_extract(payload_json,'$.id')" in (fresh[ROUTE_LATEST_STATE_INDEX_NAME] or "")
        assert all(
            statement.split()[5] == ROUTE_LATEST_STATE_INDEX_NAME
            for statement in ROUTE_LATEST_STATE_INDEXES
        )
    finally:
        connection.close()
