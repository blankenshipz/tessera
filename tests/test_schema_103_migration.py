"""Schema 103: the holdout claim rebuild, three new tables and the slice-label column."""

from __future__ import annotations

import sqlite3

import pytest
from campaign_fixture import Env

from tessera_control.agent_tool_cursor import EXPECTED_TRIGGERS, create_agent_tool_schema
from tessera_control.migrations import (
    LATEST_SCHEMA_VERSION,
    PANEL_AND_HOLDOUT_SCHEMA_VERSION,
    migrate_database,
    migrate_panel_and_holdout_schema,
)
from tessera_control.recovery import _table_shapes
from tessera_control.store import _connect, initialize_state, migrate_state

# The schema 102 claim table, exactly as v0.152.1 created it.
CLAIMS_102 = """CREATE TABLE campaign_holdout_claims (
        id TEXT PRIMARY KEY,
        org_id TEXT NOT NULL REFERENCES organizations(id),
        project_id TEXT NOT NULL REFERENCES projects(id),
        partition_digest TEXT NOT NULL CHECK(length(partition_digest) = 64),
        claim_scope TEXT NOT NULL CHECK(length(claim_scope) BETWEEN 1 AND 128),
        campaign_id TEXT NOT NULL REFERENCES campaigns(id),
        stage_key TEXT NOT NULL,
        input_name TEXT NOT NULL,
        approval_id TEXT NOT NULL REFERENCES campaign_approvals(id),
        spec_digest TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('opened','scored','spent')),
        opened_at TEXT NOT NULL,
        closed_at TEXT,
        close_reason TEXT,
        scored_attempt INTEGER,
        metrics_json TEXT,
        statistic_json TEXT,
        UNIQUE(project_id, partition_digest, claim_scope),
        UNIQUE(campaign_id, stage_key))"""
NEW_TABLES = ("sealed_window_releases", "research_cut_verifications", "snapshot_external_files")
CLOCK_TRIGGERS = {
    f"agent_clock_campaign_holdout_claims_{event}" for event in ("insert", "update", "delete")
}
OLD_TRIGGERS = ("no_delete", "closed", "identity")
AT = "2026-12-01T00:00:00Z"


def _to_102(path) -> None:
    with sqlite3.connect(path) as db:
        undo_103(db)
        db.execute("UPDATE schema_meta SET schema_version=102")


def undo_103(db: sqlite3.Connection) -> None:
    """Rewrite a fresh database's claims, programs and new tables to their 102 shapes."""
    kept = [
        db.execute(
            "SELECT sql FROM sqlite_schema WHERE name=?", (f"campaign_holdout_claims_{name}",)
        ).fetchone()[0]
        for name in OLD_TRIGGERS
    ]
    for table in NEW_TABLES:
        db.execute(f"DROP TABLE {table}")
    db.execute("DROP TABLE campaign_holdout_claims")
    db.execute(CLAIMS_102)
    for statement in kept:
        db.execute(statement)
    create_agent_tool_schema(db)
    db.execute("ALTER TABLE research_attempt_programs DROP COLUMN slice_labels_json")


def _insert(db, env, claim, key, *, status="opened", digest=None, **values):
    row = {
        "id": claim,
        "org_id": env.owner["org_id"],
        "project_id": env.project["id"],
        "partition_digest": digest or key[-1] * 64,
        "claim_scope": "final",
        "campaign_id": env.campaign,
        "stage_key": key,
        "input_name": "holdout",
        "approval_id": env.approval,
        "spec_digest": "e" * 64,
        "status": status,
        "opened_at": AT,
        **values,
    }
    db.execute(
        f"INSERT INTO campaign_holdout_claims ({','.join(row)}) "
        f"VALUES ({','.join('?' * len(row))})",
        tuple(row.values()),
    )


@pytest.fixture
def env(tmp_path):
    env = Env(tmp_path)
    campaign, approval = env.approved()
    env.campaign, env.approval = campaign["id"], approval["id"]
    env.path = env.state / "tessera.sqlite3"
    return env


def _shapes(path):
    with sqlite3.connect(path) as db:
        return _table_shapes(db)


def test_upgrade_preserves_every_claim_and_restores_the_clock_triggers(env):
    assert PANEL_AND_HOLDOUT_SCHEMA_VERSION == LATEST_SCHEMA_VERSION
    _to_102(env.path)
    with _connect(env.path) as db:
        _insert(db, env, "c1", "s1")
        closed = {"closed_at": AT, "statistic_json": '{"metric":"net_sharpe"}'}
        _insert(db, env, "c2", "s2", status="scored", scored_attempt=1, metrics_json="{}", **closed)
        _insert(db, env, "c3", "s3", status="spent", close_reason="stage_failed", **closed)
        before = [dict(r) for r in db.execute("SELECT * FROM campaign_holdout_claims ORDER BY id")]
        violations = db.execute("PRAGMA foreign_key_check").fetchall()
    assert migrate_database(env.path, _connect) == LATEST_SCHEMA_VERSION
    with _connect(env.path) as db:
        after = [dict(r) for r in db.execute("SELECT * FROM campaign_holdout_claims ORDER BY id")]
        assert after == [r | {"released_at": None, "released_attempt": None} for r in before]
        assert len(after) == 3
        assert len(db.execute("PRAGMA foreign_key_check").fetchall()) == len(violations)
        triggers = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        assert CLOCK_TRIGGERS <= triggers
        assert sum(name.startswith("agent_clock_") for name in triggers) == EXPECTED_TRIGGERS
        # A closed claim is still immutable, and none can be deleted.
        with pytest.raises(sqlite3.IntegrityError, match="closed holdout claim"):
            db.execute("UPDATE campaign_holdout_claims SET close_reason='x' WHERE id='c3'")
        with pytest.raises(sqlite3.IntegrityError, match="permanent"):
            db.execute("DELETE FROM campaign_holdout_claims WHERE id='c1'")


def test_fresh_and_migrated_shapes_are_equal(tmp_path):
    fresh, migrated = tmp_path / "fresh", tmp_path / "migrated"
    initialize_state(fresh)
    initialize_state(migrated)
    _to_102(migrated / "tessera.sqlite3")
    expected = _shapes(fresh / "tessera.sqlite3")
    assert _shapes(migrated / "tessera.sqlite3") != expected
    assert migrate_state(migrated) == LATEST_SCHEMA_VERSION
    assert _shapes(migrated / "tessera.sqlite3") == expected


def test_a_second_run_changes_nothing(env):
    _to_102(env.path)
    with _connect(env.path) as db:
        _insert(db, env, "c1", "s1")
    migrate_database(env.path, _connect)

    def state():
        with sqlite3.connect(env.path) as db:
            return (
                db.execute("SELECT name, sql FROM sqlite_schema ORDER BY name").fetchall(),
                db.execute("SELECT * FROM campaign_holdout_claims").fetchall(),
            )

    first = state()
    connection = _connect(env.path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        migrate_panel_and_holdout_schema(connection)
        connection.execute("COMMIT")
    finally:
        connection.close()
    assert state() == first


def test_a_failed_upgrade_leaves_the_102_database(env, monkeypatch):
    from tessera_control import schema_103

    _to_102(env.path)
    before = _shapes(env.path)

    def broken(connection):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(schema_103, "create_schema_103_tables", broken)
    with pytest.raises(RuntimeError, match="synthetic"):
        migrate_database(env.path, _connect)
    assert _shapes(env.path) == before


def test_the_release_stamp_void_and_live_claim_rules(env):
    stamp = "UPDATE campaign_holdout_claims SET released_at=?, released_attempt=? WHERE id=?"
    void = "UPDATE campaign_holdout_claims SET status='voided', closed_at=? WHERE id=?"
    with _connect(env.path) as db:
        _insert(db, env, "c1", "s1", digest="a" * 64)
        with pytest.raises(sqlite3.IntegrityError):  # both or neither
            db.execute("UPDATE campaign_holdout_claims SET released_at=? WHERE id='c1'", (AT,))
        db.execute(stamp, (AT, 1, "c1"))
        with pytest.raises(sqlite3.IntegrityError, match="recorded once"):
            db.execute(stamp, (AT, 2, "c1"))
        with pytest.raises(sqlite3.IntegrityError):  # a released claim cannot be voided
            db.execute(void, (AT, "c1"))
        with pytest.raises(sqlite3.IntegrityError):  # one live claim
            _insert(db, env, "c2", "s2", digest="a" * 64)
        _insert(db, env, "c3", "s3", digest="b" * 64)
        db.execute(void, (AT, "c3"))
        _insert(db, env, "c4", "s4", digest="b" * 64)  # the partition was not consumed
        with pytest.raises(sqlite3.IntegrityError, match="closed holdout claim"):
            db.execute("UPDATE campaign_holdout_claims SET close_reason='x' WHERE id='c3'")


def test_the_new_tables_are_append_only(env):
    with _connect(env.path) as db:
        db.execute("INSERT INTO snapshot_external_files VALUES ('up1', 'a', ?, 1)", ("a" * 64,))
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute("UPDATE snapshot_external_files SET size=2")
        assert db.execute("DELETE FROM snapshot_external_files").rowcount == 1

        db.execute(
            "INSERT INTO research_cut_verifications VALUES (?,'[]',?,?,'v1',0,?,?,'{}')",
            (env.snapshot_id, "a" * 64, "b" * 64, AT, AT),
        )
        for statement in (
            "UPDATE research_cut_verifications SET row_count=1",
            "DELETE FROM research_cut_verifications",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                db.execute(statement)

        _insert(db, env, "c1", "s1")
        db.execute(
            "INSERT INTO experiment_definitions (id, kind, title, org_id, created_at, created_by) "
            "VALUES ('rexp_x', 'plan', 'x', ?, ?, 'test')",
            (env.owner["org_id"], AT),
        )
        db.execute(
            "INSERT INTO sealed_window_releases VALUES "
            "('swr_1',1,?,'rexp_x',?,'a.b','2023-01-01','2023-12-31','c1','scored',?,?,?,?,?,?,?)",
            (
                env.owner["org_id"],
                *("a" * 64, "b" * 64, "c" * 64, "d" * 64),
                AT,
                env.owner["id"],
                *("0" * 64, "f" * 64),
            ),
        )
        for statement in (
            "UPDATE sealed_window_releases SET connector_id='c.d'",
            "DELETE FROM sealed_window_releases",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                db.execute(statement)
