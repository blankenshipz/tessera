"""Schema 105: durable agent memory records and the tables that feed context search.

``create_schema_105_tables`` serves fresh databases and the migration alike, so both converge.
It is additive and idempotent:

* ``agent_memory_records``: one row per memory record, holding its current text. An owner's
  delete clears ``title`` and ``body`` and keeps the row, so the id stays taken.
* ``agent_memory_revisions``: the append-only log of every change to a record. It holds digests
  and the names of the changed fields, never a record's text.
* ``context_documents``: searchable documents projected from their own records.
* ``context_index_cursors``: how far each kind of source has been projected in a project.

The full-text index is not here: it is derived data and lives in its own file, so this database
holds no virtual tables.
"""

from __future__ import annotations

import sqlite3

_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS agent_memory_records (
    memory_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('working', 'run_summary', 'handoff', 'fact', 'lesson',
        'anti_pattern', 'preference', 'hypothesis', 'decision')),
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    subject_refs_json TEXT NOT NULL DEFAULT '[]',
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    confidence TEXT NOT NULL DEFAULT 'unknown'
        CHECK (confidence IN ('unknown', 'low', 'medium', 'high')),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'superseded', 'refuted', 'archived')),
    supersedes TEXT,
    review_after TEXT,
    expires_at TEXT,
    pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)),
    author_agent TEXT,
    run_id TEXT,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    body_sha256 TEXT NOT NULL,
    body_bytes INTEGER NOT NULL CHECK (body_bytes >= 0),
    legacy_key TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived_at TEXT,
    deleted_at TEXT,
    CHECK (deleted_at IS NULL OR (title = '' AND body = '' AND status = 'archived')))""",
    """CREATE INDEX IF NOT EXISTS agent_memory_records_by_status
    ON agent_memory_records(org_id, project_id, status, kind)""",
    """CREATE INDEX IF NOT EXISTS agent_memory_records_by_update
    ON agent_memory_records(org_id, project_id, updated_at, memory_id)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS agent_memory_records_by_legacy_key
    ON agent_memory_records(org_id, project_id, legacy_key) WHERE legacy_key IS NOT NULL""",
    """CREATE TABLE IF NOT EXISTS agent_memory_revisions (
    memory_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    org_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    event_kind TEXT NOT NULL CHECK (event_kind IN ('created', 'imported', 'updated', 'archived',
        'owner_edited', 'owner_pinned', 'owner_unpinned', 'owner_archived', 'owner_deleted')),
    actor_id TEXT NOT NULL,
    actor_role TEXT NOT NULL CHECK (actor_role IN ('owner', 'agent', 'system')),
    body_sha256 TEXT NOT NULL,
    diff_summary_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (memory_id, revision))""",
    """CREATE INDEX IF NOT EXISTS agent_memory_revisions_by_project
    ON agent_memory_revisions(org_id, project_id, created_at)""",
    """CREATE TRIGGER IF NOT EXISTS agent_memory_revisions_no_update
    BEFORE UPDATE ON agent_memory_revisions
    BEGIN SELECT RAISE(ABORT, 'agent memory revisions are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS agent_memory_revisions_no_delete
    BEFORE DELETE ON agent_memory_revisions
    BEGIN SELECT RAISE(ABORT, 'agent memory revisions are append-only'); END""",
    """CREATE TABLE IF NOT EXISTS context_documents (
    doc_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_revision INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    subject_refs_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL,
    author_agent TEXT,
    visibility_token TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    source_created_at TEXT,
    indexed_at TEXT NOT NULL,
    updated_at TEXT NOT NULL)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS context_documents_by_source
    ON context_documents(org_id, project_id, source_kind, source_id)""",
    """CREATE INDEX IF NOT EXISTS context_documents_by_update
    ON context_documents(org_id, project_id, updated_at, doc_id)""",
    """CREATE TABLE IF NOT EXISTS context_index_cursors (
    project_id TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    last_source_id TEXT,
    last_updated_at TEXT,
    last_revision INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, source_kind))""",
)


def create_schema_105_tables(connection: sqlite3.Connection) -> None:
    """The four tables with their indexes and triggers. Additive and idempotent."""
    # One statement at a time: ``executescript`` would COMMIT the migration's transaction.
    for statement in _STATEMENTS:
        connection.execute(statement)


__all__ = ["create_schema_105_tables"]
