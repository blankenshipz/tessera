"""Schema 107: which domain modules each project uses.

``create_schema_107_tables`` serves fresh databases and the migration alike, so both converge.
It is additive and idempotent:

* ``project_modules``: one row per module an owner activated on a project. Removing the module
  deletes its row and nothing else. ``config_json`` is reserved for per-project settings: it is
  recorded, and nothing reads it yet (a module's settings are still the server's).

``backfill_project_modules`` runs once, in the migration: a project that already uses a module
keeps it, so an upgrade refuses no campaign that was admitted before.
"""

from __future__ import annotations

import sqlite3

_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS project_modules (
    project_id TEXT NOT NULL REFERENCES projects(id),
    module_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    activated_at TEXT NOT NULL,
    -- NULL when the migration activated it from the project's existing campaigns.
    activated_by TEXT REFERENCES principals(id),
    config_json TEXT,
    PRIMARY KEY (project_id, module_id))""",
    """CREATE INDEX IF NOT EXISTS project_modules_by_module
    ON project_modules(module_id, project_id)""",
)

# Every table whose stored spec is (or will become) a campaign of the project. A standing
# approval or an approved submission may name a module before its first campaign exists.
_SPEC_TABLES = ("campaigns", "campaign_standing_approvals", "campaign_submission_approvals")


def create_schema_107_tables(connection: sqlite3.Connection) -> None:
    """The table with its index. Additive and idempotent."""
    # One statement at a time: ``executescript`` would COMMIT the migration's transaction.
    for statement in _STATEMENTS:
        connection.execute(statement)


def backfill_project_modules(connection: sqlite3.Connection) -> None:
    """Activate every module a project's stored campaign specs already name.

    ``activated_at`` is when the first of them was created. An unreadable spec names no module.
    """
    # CASE fixes the order: json_type and json_extract raise on text that is not JSON.
    sources = " UNION ALL ".join(
        f"""SELECT project_id, created_at,
        CASE WHEN json_valid(spec_json) THEN
            CASE WHEN json_type(spec_json, '$.module_id')='text'
            THEN json_extract(spec_json, '$.module_id') END
        END AS module_id FROM {table}"""
        for table in _SPEC_TABLES
    )
    connection.execute(
        f"""INSERT OR IGNORE INTO project_modules
        (project_id, module_id, revision, activated_at, activated_by, config_json)
        SELECT project_id, module_id, 1, MIN(created_at), NULL, NULL FROM ({sources})
        WHERE module_id IS NOT NULL AND module_id <> ''
        GROUP BY project_id, module_id"""
    )


__all__ = ["backfill_project_modules", "create_schema_107_tables"]
