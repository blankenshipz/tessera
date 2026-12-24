"""Explicit historical-fixture cleanup; never discard populated experiment evidence."""

import sqlite3


def drop_empty_experiment_schema(connection: sqlite3.Connection) -> None:
    """Remove v25-v35 experiment tables before testing a pre-v25 migration.

    These fixtures initialize current state to seed older authority/evidence. Just
    relabeling its schema version leaves future tables that a historical migration
    correctly refuses to overwrite. Assert emptiness so cleanup cannot hide lost data.
    The later store-clock triggers are removed too, once every table has been checked.
    """
    tables = (
        "research_admitted_conclusion_evidence",
        "admitted_experiment_artifact_evidence_references",
        "research_admitted_attempt_measurements",
        "research_admitted_attempt_artifacts",
        "research_experiment_admitted_attempt_resolutions",
        "research_experiment_admitted_attempt_states",
        "research_experiment_admitted_attempts",
        "research_conclusion_amendments",
        "research_conclusion_lineage",
        "research_conclusion_evidence",
        "experiment_artifact_evidence_references",
        "research_attempt_measurements",
        "research_attempt_artifacts",
        "research_experiment_attempts",
        "research_conclusions",
        "research_experiment_variants",
        "research_experiment_designs",
        "research_experiments",
        # ADR 0037: v60 chunk/ticket tables are also "future" tables.
        "provider_input_tickets",
        "snapshot_chunks",
        "snapshot_chunk_uploads",
    )
    present = {row[0] for row in connection.execute("SELECT name FROM sqlite_schema")}
    for table in tables:
        if table in present:
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0, table
    for table in tables:
        connection.execute(f"DROP TABLE IF EXISTS {table}")
    drop_agent_clock_triggers(connection)


def drop_agent_clock_triggers(connection: sqlite3.Connection) -> None:
    """Remove the schema-96 store-clock triggers from a reconstructed pre-v96 database.

    Clock triggers on tables that stay behind read the dropped tables through their project
    path, and SQLite re-parses every trigger on ALTER TABLE ... RENAME (the v22-to-v23
    step), so one dangling trigger fails the whole migration. No schema below 96 had these
    triggers; they hold no rows, and the 96, 97 and 103 steps re-create all of them. The
    clock tables are kept: they may hold rows and are created with IF NOT EXISTS.
    """
    names = [
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type='trigger' AND name LIKE 'agent_clock_%'"
        )
    ]
    for name in names:
        connection.execute(f"DROP TRIGGER {name}")
