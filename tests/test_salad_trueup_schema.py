"""Schema 97: the evidence and true-up tables for Salad settlement (empty unless used)."""

from __future__ import annotations

import sqlite3

import pytest

from tessera_control import salad_trueup_schema as schema
from tessera_control.migrations import (
    LATEST_SCHEMA_VERSION,
    SALAD_TRUEUP_SCHEMA_VERSION,
    migrate_database,
)
from tessera_control.recovery import _table_shapes
from tessera_control.store import _connect, _create_schema, initialize_state

TABLES = (schema.EVIDENCE_TABLE, schema.PERIODS_TABLE, schema.RELEASES_TABLE, schema.STATE_TABLE)
DIGEST = "ab" * 32


def _objects(connection: sqlite3.Connection) -> dict[str, str]:
    return {
        row[0]: row[1]
        for row in connection.execute(
            """SELECT name, sql FROM sqlite_master WHERE tbl_name LIKE 'salad_settlement_%'
            OR tbl_name LIKE 'salad_trueup_%' ORDER BY name"""
        )
    }


def test_the_salad_trueup_step_is_schema_97():
    assert SALAD_TRUEUP_SCHEMA_VERSION == 97
    assert LATEST_SCHEMA_VERSION >= SALAD_TRUEUP_SCHEMA_VERSION


def test_fresh_database_has_the_four_tables_and_they_are_empty(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    connection = _connect(state / "tessera.sqlite3")
    try:
        version = connection.execute("SELECT schema_version FROM schema_meta").fetchone()[0]
        assert version == LATEST_SCHEMA_VERSION
        for table in TABLES:
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0  # noqa: S608
        triggers = {name for name, sql in _objects(connection).items() if sql and "TRIGGER" in sql}
        assert triggers == {
            f"{table}_no_{event}"
            for table in schema.APPEND_ONLY_TABLES
            for event in ("update", "delete")
        }
    finally:
        connection.close()


def test_schema_96_database_migrates_to_97_with_fresh_parity_and_no_other_change(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    path = state / "tessera.sqlite3"
    connection = _connect(path)
    try:
        fresh_objects = _objects(connection)
        assert set(TABLES) <= set(fresh_objects)
        events_before = connection.execute("SELECT count(*) FROM events").fetchone()[0]
        # Children first: the releases and the state reference the periods.
        for table in (schema.RELEASES_TABLE, schema.STATE_TABLE, schema.EVIDENCE_TABLE):
            connection.execute(f"DROP TABLE {table}")
        connection.execute(f"DROP TABLE {schema.PERIODS_TABLE}")
        assert _objects(connection) == {}
        connection.execute("UPDATE schema_meta SET schema_version=96 WHERE singleton=1")
        connection.commit()
        before = _table_shapes(connection)
    finally:
        connection.close()
    assert migrate_database(path, _connect) == LATEST_SCHEMA_VERSION
    assert migrate_database(path, _connect) == LATEST_SCHEMA_VERSION  # a second run is a no-op
    fresh = sqlite3.connect(":memory:")
    try:
        _create_schema(fresh)
        fresh_shapes = _table_shapes(fresh)
    finally:
        fresh.close()
    connection = _connect(path)
    try:
        assert _objects(connection) == fresh_objects
        upgraded = _table_shapes(connection)
        assert upgraded[0] == fresh_shapes[0]
        assert sorted(map(str, upgraded[1])) == sorted(map(str, fresh_shapes[1]))
        # No existing table changed shape: the step only adds.
        for table, shape in before[0].items():
            assert upgraded[0][table] == shape, table
        assert connection.execute("SELECT count(*) FROM events").fetchone()[0] == events_before
        for table in TABLES:
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0  # noqa: S608
        schema.create_salad_trueup_schema(connection)  # idempotent
        assert _objects(connection) == fresh_objects
    finally:
        connection.close()


@pytest.fixture
def db():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    schema.create_salad_trueup_schema(connection)
    yield connection
    connection.close()


def _period(period_id="period_1", **changes):
    period = {
        "period_id": period_id,
        "org_id": "org_a",
        "billing_scope": "scope_test",
        "period_start": "2026-01-01T00:00:00Z",
        "period_end": "2026-01-02T00:00:00Z",
        "gross_usage_cents": 12,
        "target_cents": 24,
        "outcome": "released",
        "request_digest": DIGEST,
        "source_reference": "synthetic invoice 1",
        "evidence_digest": DIGEST,
        "actor": "principal_owner",
    }
    period.update(changes)
    return period


def test_periods_and_releases_are_append_only_and_checked(db):
    schema.insert_period(db, _period(), "2026-01-03T00:00:00Z")
    db.execute(
        f"INSERT INTO {schema.RELEASES_TABLE} VALUES ('a1','period_1',13,3,5,'t')"  # noqa: S608
    )
    for table in (schema.PERIODS_TABLE, schema.RELEASES_TABLE):
        for statement in (f"UPDATE {table} SET created_at='x'", f"DELETE FROM {table}"):  # noqa: S608
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                db.execute(statement)
    with pytest.raises(sqlite3.IntegrityError):  # one release per attempt, ever
        db.execute(
            f"INSERT INTO {schema.RELEASES_TABLE} VALUES ('a1','period_1',13,3,4,'t')"  # noqa: S608
        )
    for bad in ((13, 3, 2), (13, 3, 14), (13, 14, 13), (13, 0, 5), (0, 0, 0), (13, 3, 5.5)):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                f"INSERT INTO {schema.RELEASES_TABLE} VALUES ('a2','period_1',?,?,?,'t')",  # noqa: S608
                bad,
            )
    for changes in (
        {"target_cents": 11},  # below the billed total
        {"gross_usage_cents": -1},
        {"gross_usage_cents": 12.5},
        {"outcome": "lowered"},
        {"period_end": "2026-01-01T00:00:00Z"},
        {"request_digest": "xyz"},
        {"source_reference": ""},
    ):
        with pytest.raises(sqlite3.IntegrityError):
            schema.insert_period(db, _period("period_2", **changes), "t")
    assert db.execute(f"SELECT count(*) FROM {schema.PERIODS_TABLE}").fetchone()[0] == 1  # noqa: S608


def test_evidence_needs_exactly_one_of_bound_and_refusal_and_a_bound_within_the_hold(db):
    insert = (
        f"INSERT INTO {schema.EVIDENCE_TABLE} (attempt_id, org_id, hold_cents, bound_cents,"  # noqa: S608
        " refusal_code, uplift_percent, tail_seconds, evidence_digest, created_at)"
        " VALUES (?,'org_a',13,?,?,25,120,?,'t')"
    )
    db.execute(insert, ("a1", 3, None, DIGEST))
    db.execute(insert, ("a2", None, "estimate_above_hold", DIGEST))
    for bound, refusal in (
        (3, "estimate_above_hold"),
        (None, None),
        (0, None),
        (14, None),
        (2.5, None),
    ):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, ("a3", bound, refusal, DIGEST))


def test_state_is_a_singleton_and_the_latch_clears_only_by_acknowledgement(db):
    assert schema.read_state(db) is None
    assert not schema.release_enabled(None) and not schema.latched(None)
    db.execute(
        f"INSERT INTO {schema.STATE_TABLE} (singleton, release_enabled_by, release_enabled_at,"  # noqa: S608
        " revision) VALUES (1,'principal_owner','t1',1)"
    )
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(f"INSERT INTO {schema.STATE_TABLE} (singleton, revision) VALUES (2,1)")  # noqa: S608
    state = schema.read_state(db)
    assert schema.release_enabled(state) and not schema.latched(state)
    schema.set_latch(db, reason="billed_above_bounds", period_id="period_1")
    state = schema.read_state(db)
    assert schema.latched(state) and schema.release_enabled(state) and state["revision"] == 2
    db.execute(f"UPDATE {schema.STATE_TABLE} SET acknowledged_by='p', acknowledged_at='t2'")  # noqa: S608
    assert not schema.latched(schema.read_state(db))
    schema.set_latch(db, reason="billed_above_known", period_id="period_2")
    state = schema.read_state(db)
    assert schema.latched(state) and state["acknowledged_by"] is None
    assert (state["latched_reason"], state["latched_period_id"]) == (
        "billed_above_known",
        "period_2",
    )


def test_set_latch_creates_the_singleton_without_enabling_release(db):
    schema.set_latch(db, reason="billed_above_known", period_id="period_1")
    state = schema.read_state(db)
    assert schema.latched(state) and not schema.release_enabled(state)
