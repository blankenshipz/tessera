"""Schema 103: panel-scale cuts and the holdout lifecycle.

``create_schema_103_tables`` makes the three new tables and serves fresh databases and the
migration alike, so both converge:

* ``snapshot_external_files``: a snapshot file whose bytes are a content-addressed segment
  under ``data_root``. Its rows can be deleted (segment garbage collection, a discarded staged
  composition) but never changed. ``owner_id`` has no foreign key: composition stages rows
  under an upload id first.
* ``research_cut_verifications``: the append-only record that a segmented cut was verified.
* ``sealed_window_releases``: the append-only, hash-chained release of a sealed window.

``upgrade_to_schema_103`` also rebuilds ``campaign_holdout_claims`` (the ``voided`` status, the
write-once release stamp, and one *live* claim per partition and scope instead of one claim)
and adds ``research_attempt_programs.slice_labels_json``. The claim indexes and triggers have
one definition, ``campaign_holdout.create_holdout_schema``. Nothing reads or writes the new
tables and columns yet.
"""

from __future__ import annotations

import sqlite3

_TABLES = (
    """CREATE TABLE IF NOT EXISTS snapshot_external_files (
    owner_id TEXT NOT NULL,
    relative_path TEXT NOT NULL CHECK (length(relative_path) BETWEEN 1 AND 1024),
    file_sha256 TEXT NOT NULL CHECK (length(file_sha256) = 64),
    size INTEGER NOT NULL CHECK (size >= 1),
    PRIMARY KEY (owner_id, relative_path))""",
    """CREATE INDEX IF NOT EXISTS snapshot_external_files_by_sha
    ON snapshot_external_files(file_sha256)""",
    """CREATE TRIGGER IF NOT EXISTS snapshot_external_files_no_update
    BEFORE UPDATE ON snapshot_external_files
    BEGIN SELECT RAISE(ABORT, 'external snapshot files are immutable'); END""",
    """CREATE TABLE IF NOT EXISTS research_cut_verifications (
    snapshot_id TEXT PRIMARY KEY REFERENCES source_snapshots(id),
    request_ids_json TEXT NOT NULL,
    manifest_sha256 TEXT NOT NULL CHECK (length(manifest_sha256) = 64),
    segments_root TEXT NOT NULL CHECK (length(segments_root) = 64),
    verifier_version TEXT NOT NULL,
    row_count INTEGER NOT NULL CHECK (row_count >= 0),
    available_at TEXT NOT NULL,
    verified_at TEXT NOT NULL,
    result_json TEXT NOT NULL)""",
    """CREATE TRIGGER IF NOT EXISTS research_cut_verifications_no_update
    BEFORE UPDATE ON research_cut_verifications
    BEGIN SELECT RAISE(ABORT, 'cut verifications are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_cut_verifications_no_delete
    BEFORE DELETE ON research_cut_verifications
    BEGIN SELECT RAISE(ABORT, 'cut verifications are append-only'); END""",
    """CREATE TABLE IF NOT EXISTS sealed_window_releases (
    id TEXT PRIMARY KEY CHECK (id GLOB 'swr_*'),
    seq INTEGER NOT NULL UNIQUE CHECK (seq >= 1),
    org_id TEXT NOT NULL REFERENCES organizations(id),
    experiment_id TEXT NOT NULL REFERENCES experiment_definitions(id),
    plan_content_digest TEXT NOT NULL CHECK (length(plan_content_digest) = 64),
    connector_id TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    claim_id TEXT NOT NULL REFERENCES campaign_holdout_claims(id),
    claim_status TEXT NOT NULL CHECK (claim_status IN ('scored','spent')),
    statistic_digest TEXT NOT NULL CHECK (length(statistic_digest) = 64),
    receipt_digest TEXT NOT NULL CHECK (length(receipt_digest) = 64),
    ledger_entry_hash TEXT NOT NULL CHECK (length(ledger_entry_hash) = 64),
    released_at TEXT NOT NULL,
    released_by TEXT NOT NULL REFERENCES principals(id),
    prev_hash TEXT NOT NULL CHECK (length(prev_hash) = 64),
    entry_hash TEXT NOT NULL UNIQUE CHECK (length(entry_hash) = 64),
    CHECK (window_start <= window_end),
    UNIQUE (experiment_id, connector_id, window_start, window_end))""",
    """CREATE TRIGGER IF NOT EXISTS sealed_window_releases_no_update
    BEFORE UPDATE ON sealed_window_releases
    BEGIN SELECT RAISE(ABORT, 'sealed-window releases are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS sealed_window_releases_no_delete
    BEFORE DELETE ON sealed_window_releases
    BEGIN SELECT RAISE(ABORT, 'sealed-window releases are append-only'); END""",
)

_CLAIMS_V103 = """CREATE TABLE campaign_holdout_claims_v103 (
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
    status TEXT NOT NULL CHECK(status IN ('opened','scored','spent','voided')),
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    close_reason TEXT,
    scored_attempt INTEGER,
    metrics_json TEXT,
    statistic_json TEXT,
    released_at TEXT,
    released_attempt INTEGER,
    CHECK ((released_at IS NULL) = (released_attempt IS NULL)),
    CHECK (status <> 'voided' OR (released_at IS NULL AND closed_at IS NOT NULL)),
    UNIQUE(campaign_id, stage_key))"""
_CLAIM_COLUMNS = (
    "id, org_id, project_id, partition_digest, claim_scope, campaign_id, stage_key, input_name, "
    "approval_id, spec_digest, status, opened_at, closed_at, close_reason, scored_attempt, "
    "metrics_json, statistic_json"
)


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def create_schema_103_tables(connection: sqlite3.Connection) -> None:
    """The three new tables with their index and triggers. Additive and idempotent."""
    # One statement at a time: ``executescript`` would COMMIT the migration's transaction.
    for statement in _TABLES:
        connection.execute(statement)


def _rebuild_holdout_claims(connection: sqlite3.Connection) -> None:
    """A CHECK and a table-level UNIQUE cannot be altered in place: copy every claim, under
    its own id, into the new shape. Skipped once ``released_at`` exists."""
    from .campaign_holdout import create_holdout_schema

    if "released_at" in _columns(connection, "campaign_holdout_claims"):
        return
    count = "SELECT count(*) FROM campaign_holdout_claims"
    before = connection.execute(count).fetchone()[0]
    connection.execute(_CLAIMS_V103)
    connection.execute(
        f"INSERT INTO campaign_holdout_claims_v103 ({_CLAIM_COLUMNS}) "
        f"SELECT {_CLAIM_COLUMNS} FROM campaign_holdout_claims"
    )
    connection.execute("DROP TRIGGER IF EXISTS campaign_holdout_claims_no_delete")
    connection.execute("DROP TABLE campaign_holdout_claims")
    connection.execute("ALTER TABLE campaign_holdout_claims_v103 RENAME TO campaign_holdout_claims")
    # The live index and the four claim triggers, from their one definition.
    create_holdout_schema(connection)
    if connection.execute(count).fetchone()[0] != before:
        raise ValueError("Migration v103 changed the number of holdout claims.")


def upgrade_to_schema_103(connection: sqlite3.Connection) -> None:
    """Bring a schema 102 database to the schema 103 shape. The caller holds the write
    transaction (``migrate_database`` opens it with ``BEGIN IMMEDIATE``). Idempotent."""
    from .agent_tool_cursor import create_agent_tool_schema

    preexisting = len(connection.execute("PRAGMA foreign_key_check").fetchall())
    connection.execute("PRAGMA defer_foreign_keys=ON")
    _rebuild_holdout_claims(connection)
    create_schema_103_tables(connection)
    if "slice_labels_json" not in _columns(connection, "research_attempt_programs"):
        connection.execute(
            "ALTER TABLE research_attempt_programs ADD COLUMN slice_labels_json TEXT"
        )
    # Dropping the claims table dropped its three ``agent_clock_*`` triggers. Without them the
    # store clock is incomplete and no cursor is served.
    create_agent_tool_schema(connection)
    # Older databases may carry violations this step cannot own; it must never add any.
    if len(connection.execute("PRAGMA foreign_key_check").fetchall()) > preexisting:
        raise ValueError("Migration v103 introduced foreign key violations.")


__all__ = ["create_schema_103_tables", "upgrade_to_schema_103"]
