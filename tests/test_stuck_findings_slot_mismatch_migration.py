"""campaign_stuck_findings admits salad_slot_mismatch (ADR 0241): fresh schema and migration 93.

The old CHECK made the write of a planned slot mismatch fail and the whole project's stuck scan
with it. Existing databases keep the old CHECK until the table is rebuilt."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_campaign_stuck_slot_fingerprint import (  # noqa: F401
    _db,
    _scan,
    _scan_failures,
    world,
)

from tessera_control import campaign_stuck as stuck
from tessera_control.migrations import (
    LATEST_SCHEMA_VERSION,
    STUCK_SLOT_MISMATCH_SCHEMA_VERSION,
    migrate_stuck_slot_mismatch_schema,
)

OLD_TABLE = """CREATE TABLE campaign_stuck_findings (
        id TEXT PRIMARY KEY,
        org_id TEXT NOT NULL REFERENCES organizations(id),
        project_id TEXT NOT NULL REFERENCES projects(id),
        campaign_id TEXT NOT NULL REFERENCES campaigns(id),
        stage_key TEXT,
        code TEXT NOT NULL CHECK(code IN ('campaign_blocked','delegation_lapsed',
            'attempt_outcome_unknown','stale_execution_lease','runner_lease_stale',
            'no_progress','heavy_stage_on_local','heavy_stage_refused_local')),
        subject TEXT NOT NULL,
        suggested_action TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('open','acknowledged','resolved')),
        occurrences INTEGER NOT NULL CHECK(occurrences >= 1),
        first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, resolved_at TEXT,
        evidence_json TEXT NOT NULL, receipt_sha256 TEXT NOT NULL,
        acknowledged_by TEXT, acknowledged_at TEXT,
        note TEXT CHECK(note IS NULL OR length(note) <= 500))"""

COLUMNS = (
    "id,org_id,project_id,campaign_id,stage_key,code,subject,suggested_action,status,"
    "occurrences,first_seen_at,last_seen_at,resolved_at,evidence_json,receipt_sha256,"
    "acknowledged_by,acknowledged_at,note"
)
TRIGGERS = {"campaign_stuck_findings_no_delete", "campaign_stuck_findings_identity"}
INDEX = "campaign_stuck_findings_by_project"


def _insert(db, code, ident, status="open", note=None, extra=("o", "p", "c")):
    db.execute(
        f"INSERT INTO campaign_stuck_findings ({COLUMNS}) VALUES "
        "(?,?,?,?,'s1',?,?,'act',?,3,'t0','t1',NULL,'{\"k\": 1}','sha','alice','t2',?)",
        (ident, *extra, code, f"subj-{ident}", status, note),
    )


def _base(db):
    db.executescript(
        """CREATE TABLE organizations (id TEXT PRIMARY KEY);
        CREATE TABLE projects (id TEXT PRIMARY KEY);
        CREATE TABLE campaigns (id TEXT PRIMARY KEY);
        CREATE TABLE schema_meta (singleton INTEGER PRIMARY KEY, schema_version INTEGER NOT NULL);
        INSERT INTO schema_meta VALUES (1, 118);
        INSERT INTO organizations VALUES ('o'); INSERT INTO projects VALUES ('p');
        INSERT INTO campaigns VALUES ('c');
        CREATE TABLE operator_backup_health (singleton INTEGER PRIMARY KEY,
            last_success_at TEXT, last_backup_id TEXT);
        INSERT INTO operator_backup_health VALUES (1, 'x', 'b');
        CREATE TABLE control_recovery (singleton INTEGER PRIMARY KEY, state TEXT);
        INSERT INTO control_recovery VALUES (1, 'active');"""
    )


def _old_db():
    db = sqlite3.connect(":memory:")
    db.execute("PRAGMA foreign_keys=ON")
    _base(db)
    db.execute(OLD_TABLE)
    db.execute(f"CREATE INDEX {INDEX} ON campaign_stuck_findings(project_id, status, last_seen_at)")
    # the old trigger set, as create_stuck_schema made it
    stuck.create_stuck_schema(db)
    for name, status, note in (
        ("a", "open", None),
        ("b", "acknowledged", "looked at it"),
        ("c", "resolved", "x" * 500),
        ("d", "acknowledged", "unicode é✓ note"),
    ):
        _insert(db, "no_progress", f"stuck_{name}", status, note)
    _insert(db, "heavy_stage_on_local", "stuck_e")
    db.commit()
    return db


def _names(db, kind):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type=?", (kind,))}


def test_fresh_schema_accepts_a_slot_mismatch_finding():
    db = sqlite3.connect(":memory:")
    _base(db)
    stuck.create_stuck_schema(db)
    _insert(db, "salad_slot_mismatch", "stuck_new")
    with pytest.raises(sqlite3.IntegrityError):
        _insert(db, "bogus", "stuck_bad")


def test_old_table_refuses_the_code_until_migrated():
    db = _old_db()
    with pytest.raises(sqlite3.IntegrityError):
        _insert(db, "salad_slot_mismatch", "stuck_new")


def test_migration_preserves_every_row_and_keeps_index_and_triggers():
    db = _old_db()
    before = db.execute(f"SELECT {COLUMNS} FROM campaign_stuck_findings ORDER BY id").fetchall()
    assert len(before) == 5
    db.execute("BEGIN IMMEDIATE")
    migrate_stuck_slot_mismatch_schema(db)
    db.commit()
    after = db.execute(f"SELECT {COLUMNS} FROM campaign_stuck_findings ORDER BY id").fetchall()
    assert after == before
    assert db.execute("SELECT schema_version FROM schema_meta").fetchone() == (
        STUCK_SLOT_MISMATCH_SCHEMA_VERSION,
    )
    assert INDEX in _names(db, "index")
    assert TRIGGERS <= _names(db, "trigger")
    assert db.execute("SELECT count(*) FROM sqlite_schema WHERE name LIKE '%_old'").fetchone() == (
        0,
    )
    assert db.execute(
        "SELECT last_success_at, last_backup_id FROM operator_backup_health"
    ).fetchone() == (None, None)
    # triggers still enforce
    with pytest.raises(sqlite3.IntegrityError, match="permanent"):
        db.execute("DELETE FROM campaign_stuck_findings WHERE id='stuck_a'")
    with pytest.raises(sqlite3.IntegrityError, match="identity"):
        db.execute("UPDATE campaign_stuck_findings SET subject='z' WHERE id='stuck_a'")
    db.execute("UPDATE campaign_stuck_findings SET note='ok' WHERE id='stuck_a'")  # mutable field
    # the new code is storable, other codes still are not, the CHECKs are intact
    _insert(db, "salad_slot_mismatch", "stuck_new")
    with pytest.raises(sqlite3.IntegrityError):
        _insert(db, "bogus", "stuck_bad")
    with pytest.raises(sqlite3.IntegrityError):
        _insert(db, "no_progress", "stuck_note", note="n" * 501)
    with pytest.raises(sqlite3.IntegrityError):  # foreign keys still apply
        _insert(db, "no_progress", "stuck_fk", extra=("o", "p", "missing"))


def test_migration_is_idempotent():
    db = _old_db()
    migrate_stuck_slot_mismatch_schema(db)
    sql_once = db.execute(
        "SELECT sql FROM sqlite_schema WHERE name='campaign_stuck_findings'"
    ).fetchone()
    once = db.execute(f"SELECT {COLUMNS} FROM campaign_stuck_findings ORDER BY id").fetchall()
    db.execute("UPDATE schema_meta SET schema_version=118")
    migrate_stuck_slot_mismatch_schema(db)
    assert (
        db.execute("SELECT sql FROM sqlite_schema WHERE name='campaign_stuck_findings'").fetchone()
        == sql_once
    )
    assert (
        db.execute(f"SELECT {COLUMNS} FROM campaign_stuck_findings ORDER BY id").fetchall() == once
    )
    assert TRIGGERS <= _names(db, "trigger") and INDEX in _names(db, "index")


def test_a_failed_copy_aborts_and_rolls_back(monkeypatch):
    db = _old_db()
    db.isolation_level = None
    db.execute("BEGIN IMMEDIATE")
    real = stuck.create_stuck_schema

    def lossy(connection):
        real(connection)
        connection.execute(
            "CREATE TEMP TRIGGER drop_a AFTER INSERT ON campaign_stuck_findings "
            "WHEN NEW.id='stuck_a' BEGIN UPDATE campaign_stuck_findings SET occurrences=9 "
            "WHERE id='stuck_a'; END"
        )

    monkeypatch.setattr(stuck, "create_stuck_schema", lossy)
    with pytest.raises(ValueError, match="did not preserve"):
        migrate_stuck_slot_mismatch_schema(db)
    db.execute("ROLLBACK")
    assert db.execute(
        "SELECT count(*), max(occurrences) FROM campaign_stuck_findings"
    ).fetchone() == (5, 3)
    assert db.execute("SELECT schema_version FROM schema_meta").fetchone() == (118,)
    with pytest.raises(sqlite3.IntegrityError):
        _insert(db, "salad_slot_mismatch", "stuck_new")


def test_the_latest_version_is_this_migration_or_later():
    assert LATEST_SCHEMA_VERSION >= STUCK_SLOT_MISMATCH_SCHEMA_VERSION


def test_a_scan_with_a_planned_slot_mismatch_completes_and_writes_the_finding(world):  # noqa: F811
    assert _scan(world) == 1
    assert _scan_failures(world) == []
    connection = sqlite3.connect(_db(world))
    try:
        rows = connection.execute(
            "SELECT code, status FROM campaign_stuck_findings WHERE code='salad_slot_mismatch'"
        ).fetchall()
    finally:
        connection.close()
    assert rows == [("salad_slot_mismatch", "open")]
    assert stuck.scan_all(_db(world), clock=lambda: datetime.now(UTC)) == 1  # a rescan is clean
    assert _scan_failures(world) == []
