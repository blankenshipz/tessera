"""The historical-fixture cleanup must leave a schema that real migrations can process."""

from __future__ import annotations

import sqlite3

import pytest
from migration_fixture_helpers import strip_empty_runtime_v55
from schema_fixtures import drop_empty_experiment_schema

from tessera_control.agent_tool_cursor import EXPECTED_TRIGGERS
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.store import initialize_state, migrate_state


def _clock_trigger_count(connection: sqlite3.Connection) -> int:
    return connection.execute(
        "SELECT count(*) FROM sqlite_schema WHERE type='trigger' AND name LIKE 'agent_clock_%'"
    ).fetchone()[0]


def _schema_object_count(connection: sqlite3.Connection) -> int:
    return connection.execute("SELECT count(*) FROM sqlite_schema").fetchone()[0]


def test_experiment_cleanup_leaves_no_dangling_trigger(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        assert _clock_trigger_count(connection) == EXPECTED_TRIGGERS
        drop_empty_experiment_schema(connection)
        assert _clock_trigger_count(connection) == 0
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")
        }
        assert {"agent_state_clocks", "agent_state_versions"} <= tables
        # A rename re-parses every trigger, so it rejects a dangling one of any name.
        connection.execute("ALTER TABLE schema_meta RENAME TO schema_meta_probe")
        connection.execute("ALTER TABLE schema_meta_probe RENAME TO schema_meta")


def test_cleaned_fixture_migrates_and_restores_the_store_clock(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        drop_empty_experiment_schema(connection)
        strip_empty_runtime_v55(connection)
        connection.execute("UPDATE schema_meta SET schema_version=22")
    assert migrate_state(state) == LATEST_SCHEMA_VERSION
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        assert _clock_trigger_count(connection) == EXPECTED_TRIGGERS


def test_experiment_cleanup_refuses_populated_table_before_any_drop(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        # A minimal stand-in avoids seeding the real table's parent rows.
        connection.execute("DROP TABLE snapshot_chunk_uploads")
        connection.execute("CREATE TABLE snapshot_chunk_uploads (id TEXT)")
        connection.execute("INSERT INTO snapshot_chunk_uploads VALUES ('retained')")
        before = _schema_object_count(connection), _clock_trigger_count(connection)
        with pytest.raises(AssertionError, match="snapshot_chunk_uploads"):
            drop_empty_experiment_schema(connection)
        assert (_schema_object_count(connection), _clock_trigger_count(connection)) == before
