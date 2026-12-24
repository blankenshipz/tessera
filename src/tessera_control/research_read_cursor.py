"""Pinned, replayable research reads (``as_of_cursor``).

A research read answers with ``cursor``: a revision of the state the read depends on (its
domain's tables, and for data the operator config and data-root files). Sending that value
back as ``as_of_cursor`` pins the read: the same cursor gives the same bytes, or the read is
refused with ``cursor_moved`` (409) because the state has changed since. A changed world can
never answer under an old cursor.

The revision is a content digest, not a row sequence: plan/gate versions, data requests and
enrollment proposals change in place, so a max-rowid revision would miss a decision. One
cursor covers every read of its domain, so a caller can pin several reads to one snapshot.
Responses carry no read-time clock values; ids and timestamps in them are stored values.

This module is byte-identical on every research branch that uses it.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Annotated, Any

from fastapi import Query

from .store import Conflict

CURSOR_PATTERN = r"^rev_[0-9a-f]{32}$"
CURSOR_MOVED = "cursor_moved"
CURSOR_UNSTABLE = "cursor_unstable"
AsOfCursor = Annotated[
    str | None,
    Query(
        pattern=CURSOR_PATTERN,
        description="Pin the read to this revision (from an earlier response's `cursor`); "
        "409 `cursor_moved` when the state has changed since.",
    ),
]

# A domain is a list of ``(glob, columns)``: every table whose name matches ``glob``, read in
# rowid order with ``columns`` (``*`` for all).
EXPERIMENTS_DOMAIN: tuple[tuple[str, str], ...] = (
    ("experiment_definition*", "*"),
    ("research_experiment*", "*"),
    ("research_module_state", "*"),
    ("campaigns", "id, status, spec_json"),
    ("campaign_standing_approvals", "id, status, spec_json"),
)
LEDGER_DOMAIN: tuple[tuple[str, str], ...] = (
    ("research_attempt_*", "*"),
    ("experiment_definition_versions", "id, experiment_id, status, content_digest"),
)
DATA_DOMAIN: tuple[tuple[str, str], ...] = (
    ("research_data_*", "*"),
    ("source_snapshot*", "*"),
)

_LOG_INDEX = "rows.idx.sqlite"  # and its -wal, -shm and -journal
_SEGMENTS = "segments"


def _tables(connection: sqlite3.Connection, glob: str) -> list[str]:
    return [
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name GLOB ? ORDER BY name",
            (glob,),
        )
    ]


def domain_revision(
    database_path: str | Path,
    domain: Sequence[tuple[str, str]],
    extra: Iterable[bytes] = (),
) -> str:
    """The revision of a domain: a digest of its tables' rows (read in one snapshot)."""
    digest = hashlib.sha256()
    connection = sqlite3.connect(str(database_path))
    try:
        connection.execute("BEGIN")
        for glob, columns in domain:
            for table in _tables(connection, glob):
                digest.update(f"\x1e{table}\x1f".encode())
                cursor = connection.execute(f'SELECT {columns} FROM "{table}" ORDER BY rowid')
                for row in cursor:
                    digest.update(json.dumps(list(row), default=str).encode())
                    digest.update(b"\n")
        connection.execute("ROLLBACK")
    finally:
        connection.close()
    for item in extra:
        digest.update(b"\x1d")
        digest.update(item)
    return "rev_" + digest.hexdigest()[:32]


def files_revision(root: str | Path | None) -> bytes:
    """Path, size and mtime of every file under ``root`` (data-root logs and cuts).

    Left out: log indexes (``rows.idx.sqlite`` and its SQLite files) and the segment store. Both
    are derived, and the logs and cut manifests listed here already pin what they hold, so
    rebuilding an index or storing a segment does not move a pinned cursor."""
    if root is None:
        return b"-"
    base = Path(root)
    if not base.exists():
        return b"absent"
    lines = []
    for path in sorted(base.rglob("*")):
        if path.name.startswith(_LOG_INDEX) or path.relative_to(base).parts[0] == _SEGMENTS:
            continue
        if path.is_file():
            stat = path.stat()
            lines.append(f"{path.relative_to(base)}\x1f{stat.st_size}\x1f{stat.st_mtime_ns}")
    return "\n".join(lines).encode()


def pinned_read(
    revision: Callable[[], str], read: Callable[[], dict[str, Any]], as_of: str | None
) -> dict[str, Any]:
    """Run ``read`` between two revisions; answer with ``cursor`` only when they agree."""
    before = revision()
    for _ in range(3):
        if as_of is not None and as_of != before:
            raise Conflict(f"{CURSOR_MOVED}: the state changed since {as_of}; now {before}")
        body = read()
        after = revision()
        if after == before:
            return {**body, "cursor": after}
        before = after
    raise Conflict(f"{CURSOR_UNSTABLE}: the state kept changing during the read; retry")


__all__ = [
    "CURSOR_MOVED",
    "CURSOR_PATTERN",
    "CURSOR_UNSTABLE",
    "DATA_DOMAIN",
    "EXPERIMENTS_DOMAIN",
    "LEDGER_DOMAIN",
    "AsOfCursor",
    "domain_revision",
    "files_revision",
    "pinned_read",
]
