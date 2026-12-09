"""Offline, read-only report of what takes space in the control database (``tessera db
table-sizes``).

The service must be stopped, as for ``tessera db compact --dry-run``: the maintenance lock is
probed (never taken, so no lock file is created) and the database is opened read-only
(``mode=ro``; a WAL database without sidecars is read ``immutable`` so no ``-wal``/``-shm``
file appears). Nothing is written anywhere: no receipt, no lock, no journal.

Sizes come from SQLite's ``dbstat`` table, which reads every page once, so the report takes
about as long as reading the file. Each table is reported with its own pages and the pages of
its indexes, plus its row count (the cells on its leaf pages). Only names and numbers are
printed, never row contents. When this SQLite build has no ``dbstat``, the report says so and
gives row counts only.

The scan has a deadline (``max_seconds``, default 15 minutes): past it, SQLite is interrupted
and the command fails with nothing written. While it runs, the scan holds a read transaction.
On a rollback-journal (DELETE mode) database that is a shared lock: a service started during
the scan cannot commit until the report ends or hits its deadline, so stop services first and
keep them stopped. The maintenance lock is only probed at the start, never held. A WAL
database without sidecars is read ``immutable``: a writer that starts during the scan cannot
be blocked and makes the numbers inexact, never the file inconsistent.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import maintenance_lock
from .db_compact import _check_state, _open, _probe_readonly, _quoted
from .store import StoreError

DEFAULT_MAX_SECONDS = 900
MAX_SECONDS_LIMIT = 6 * 3600
_PROGRESS_STEPS = 10_000  # SQLite virtual-machine steps between deadline checks

_DBSTAT_QUERY = """
SELECT name,
       count(*) AS pages,
       sum(pgsize) AS bytes,
       sum(payload) AS payload,
       sum(unused) AS unused,
       sum(CASE WHEN pagetype = 'leaf' THEN ncell ELSE 0 END) AS leaf_cells
FROM dbstat
GROUP BY name
"""


def table_sizes(
    state_dir: Path,
    *,
    top: int | None = None,
    max_seconds: int = DEFAULT_MAX_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Return the report; raises ``StoreError`` when the service is running, the state
    directory is not safe (exactly like the compaction dry run) or the deadline passes."""
    if type(max_seconds) is not int or not 1 <= max_seconds <= MAX_SECONDS_LIMIT:
        raise StoreError(f"max_seconds must be between 1 and {MAX_SECONDS_LIMIT}.")
    deadline = clock() + max_seconds
    state_dir = Path(state_dir)
    maintenance_lock.probe_exclusive(state_dir)
    database, _info = _check_state(state_dir, readonly=True)
    journal = _probe_readonly(database)
    connection = _open(database, readonly=True)
    expired = False

    def past_deadline() -> int:
        nonlocal expired
        expired = expired or clock() > deadline
        return 1 if expired else 0  # nonzero interrupts the running statement

    connection.set_progress_handler(past_deadline, _PROGRESS_STEPS)
    try:
        return _report(connection, journal, top)
    except sqlite3.OperationalError as error:
        if expired:
            raise StoreError(
                f"The table-size report passed its {max_seconds} s limit and was stopped; "
                "nothing was written."
            ) from None
        raise StoreError(f"The table-size report failed: {type(error).__name__}.") from error
    finally:
        connection.close()


def _report(connection: sqlite3.Connection, journal: str, top: int | None) -> dict[str, Any]:
    connection.execute("PRAGMA query_only=ON")
    page_size = connection.execute("PRAGMA page_size").fetchone()[0]
    page_count = connection.execute("PRAGMA page_count").fetchone()[0]
    freelist = connection.execute("PRAGMA freelist_count").fetchone()[0]
    objects = connection.execute(
        "SELECT type, name, tbl_name FROM sqlite_schema WHERE type IN ('table', 'index')"
    ).fetchall()
    owner = {name: table for kind, name, table in objects}
    tables = sorted(name for kind, name, _ in objects if kind == "table")
    try:
        stats = connection.execute(_DBSTAT_QUERY).fetchall()
    except sqlite3.OperationalError as error:
        if "interrupt" in str(error):
            raise
        stats = None
    rows: dict[str, dict[str, Any]] = {
        name: {
            "table": name,
            "rows": 0,
            "table_bytes": 0,
            "index_bytes": 0,
            "indexes": 0,
            "payload_bytes": 0,
            "unused_bytes": 0,
        }
        for name in tables
    }
    if stats is None:
        for name in tables:
            rows[name]["rows"] = connection.execute(
                f"SELECT count(*) FROM {_quoted(name)}"
            ).fetchone()[0]
    else:
        for name, _pages, size, payload, unused, leaf_cells in stats:
            table = owner.get(name, name)
            entry = rows.setdefault(
                table,
                {
                    "table": table,
                    "rows": 0,
                    "table_bytes": 0,
                    "index_bytes": 0,
                    "indexes": 0,
                    "payload_bytes": 0,
                    "unused_bytes": 0,
                },
            )
            if name == table:
                entry["table_bytes"] += size or 0
                entry["rows"] += leaf_cells or 0
            else:
                entry["index_bytes"] += size or 0
                entry["indexes"] += 1
            entry["payload_bytes"] += payload or 0
            entry["unused_bytes"] += unused or 0
    file_bytes = page_size * page_count
    for entry in rows.values():
        entry["total_bytes"] = entry["table_bytes"] + entry["index_bytes"]
        entry["share_of_file"] = round(entry["total_bytes"] / file_bytes, 4) if file_bytes else 0.0
    ordered = sorted(rows.values(), key=lambda e: (-e["total_bytes"], -e["rows"], e["table"]))
    shown = ordered if top is None else ordered[:top]
    return {
        "status": "report",
        "read_only": True,
        "dbstat_available": stats is not None,
        "journal_mode": journal,
        "page_size": page_size,
        "page_count": page_count,
        "freelist_pages": freelist,
        "file_bytes": file_bytes,
        "free_bytes": freelist * page_size,
        "tables_total": len(ordered),
        "tables": shown,
    }
