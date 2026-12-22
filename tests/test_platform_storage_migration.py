"""The platform storage migration (schema 100: 94 on its branch, 95 and then 98 before it was
renumbered at merge): from 99, and re-run.

Additive only: three new tables and their indexes. A database at 99 migrates to the same
shape as a fresh one, the backup health is staled (as every migration does), and running
the migration again changes nothing."""

from __future__ import annotations

import sqlite3

from tessera_control.migrations import (
    LATEST_SCHEMA_VERSION,
    PLATFORM_STORAGE_SCHEMA_VERSION,
    migrate_platform_storage_schema,
)
from tessera_control.recovery import _table_shapes
from tessera_control.store import initialize_state, migrate_state

TABLES = ("storage_object_refs", "storage_uploads", "storage_licence_policies")


def _objects(path):
    with sqlite3.connect(path / "tessera.sqlite3") as connection:
        rows = connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_schema "
            f"WHERE tbl_name IN ({','.join('?' for _ in TABLES)}) ORDER BY type, name",
            TABLES,
        ).fetchall()
        shapes = _table_shapes(connection)
    return rows, shapes


def _to_99(path):
    with sqlite3.connect(path / "tessera.sqlite3") as connection:
        for name in ("storage_uploads", "storage_object_refs", "storage_licence_policies"):
            connection.execute(f"DROP TABLE {name}")
        connection.execute("UPDATE schema_meta SET schema_version=99")
        connection.execute(
            "UPDATE operator_backup_health SET last_success_at='synthetic',last_backup_id='old'"
        )


def test_a_99_database_migrates_to_the_fresh_100_shape_and_stales_the_backup(tmp_path):
    # Holdout statistic typing (101, ADR 0343), the gate-compute record (102, ADR 0344) and
    # panel cuts with the holdout lifecycle (103) follow; migrating from 99 runs the chain.
    assert PLATFORM_STORAGE_SCHEMA_VERSION == 100 and LATEST_SCHEMA_VERSION == 103
    fresh, migrated = tmp_path / "fresh", tmp_path / "migrated"
    initialize_state(fresh)
    initialize_state(migrated)
    _to_99(migrated)
    with sqlite3.connect(migrated / "tessera.sqlite3") as connection:
        principals = connection.execute("SELECT count(*) FROM principals").fetchone()[0]
        assert not connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='storage_object_refs'"
        ).fetchone()
    assert migrate_state(migrated) == LATEST_SCHEMA_VERSION
    expected_rows, expected_shapes = _objects(fresh)
    actual_rows, actual_shapes = _objects(migrated)
    assert actual_rows == expected_rows and len(actual_rows) >= 3 + 4
    assert actual_shapes == expected_shapes
    with sqlite3.connect(migrated / "tessera.sqlite3") as connection:
        version = connection.execute("SELECT schema_version FROM schema_meta").fetchone()[0]
        assert version == LATEST_SCHEMA_VERSION
        health = connection.execute(
            "SELECT last_success_at, last_backup_id FROM operator_backup_health"
        ).fetchone()
        assert health == (None, None)
        assert connection.execute("SELECT count(*) FROM principals").fetchone()[0] == principals
        columns = {row[1] for row in connection.execute("PRAGMA table_info(storage_object_refs)")}
        assert {"org_id", "project_id"} <= columns
        upload_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(storage_uploads)")
        }
        assert {"org_id", "project_id"} <= upload_columns


def test_the_migration_re_runs_without_change(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    before = _objects(state)
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        migrate_platform_storage_schema(connection)
        migrate_platform_storage_schema(connection)
    assert _objects(state) == before
    assert migrate_state(state) == LATEST_SCHEMA_VERSION
    assert migrate_state(state) == LATEST_SCHEMA_VERSION
    assert _objects(state) == before
