"""External snapshot files: chunk rows whose bytes are one content-addressed segment file.

A ``snapshot_external_files`` row (schema 103) says that a file of a chunk-stored owner keeps
its bytes at ``<data_root>/segments/<sha256[:2]>/<sha256>`` instead of in
``snapshot_chunks.content``. The file's chunk rows stay, with their real offset, size and sha256
and an empty ``content``. ``snapshot_chunks.read_chunk`` is the one reader; this module holds the
row helpers, the segment layout and the symlink-free range read.

Rows are immutable (a trigger refuses UPDATE): to change one, delete it and insert another in
the same transaction.
"""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path

from .research_data_config import DataConfigError, load_data_config
from .store import Conflict

SEGMENTS_DIR = "segments"
MAX_EXTERNAL_PATH_CHARS = 1024  # the table's CHECK on relative_path
_SHA256 = re.compile(r"[0-9a-f]{64}")
_COLUMNS = "owner_id, relative_path, file_sha256, size"

# The bytes of upload ``u`` (a ``snapshot_chunk_uploads`` row) that are not held in SQLite.
UPLOAD_EXTERNAL_BYTES_SQL = (
    "(SELECT COALESCE(SUM(e.size), 0) FROM snapshot_external_files e WHERE e.owner_id = u.id)"
)


class ExternalFileError(Conflict):
    """An external file row or its segment is invalid or unreadable (fixed text, no paths)."""


@dataclass(frozen=True)
class ExternalFile:
    owner_id: str
    relative_path: str
    file_sha256: str
    size: int


# -- rows -----------------------------------------------------------------------------------


def insert(
    connection: sqlite3.Connection, owner_id: str, relative_path: str, file_sha256: str, size: int
) -> None:
    """Record one external file. The caller holds the transaction that writes its chunk rows."""
    _check_sha256(file_sha256)
    if size < 1 or not 1 <= len(relative_path) <= MAX_EXTERNAL_PATH_CHARS:
        raise ExternalFileError("External snapshot file has an invalid path or size.")
    connection.execute(
        f"INSERT INTO snapshot_external_files ({_COLUMNS}) VALUES (?, ?, ?, ?)",
        (owner_id, relative_path, file_sha256, size),
    )


def for_owner(connection: sqlite3.Connection, owner_id: str) -> dict[str, ExternalFile]:
    """Every external file of an owner, by relative path."""
    rows = connection.execute(
        f"SELECT {_COLUMNS} FROM snapshot_external_files WHERE owner_id = ? ORDER BY relative_path",
        (owner_id,),
    )
    return {row[1]: ExternalFile(*row) for row in rows}


def for_file(
    connection: sqlite3.Connection, owner_id: str, relative_path: str
) -> ExternalFile | None:
    row = connection.execute(
        f"SELECT {_COLUMNS} FROM snapshot_external_files WHERE owner_id = ? AND relative_path = ?",
        (owner_id, relative_path),
    ).fetchone()
    return None if row is None else ExternalFile(*row)


def references(connection: sqlite3.Connection, file_sha256: str) -> list[ExternalFile]:
    """Every row that names a segment; an unreferenced segment holds no snapshot's bytes."""
    rows = connection.execute(
        f"SELECT {_COLUMNS} FROM snapshot_external_files WHERE file_sha256 = ? "
        "ORDER BY owner_id, relative_path",
        (file_sha256,),
    )
    return [ExternalFile(*row) for row in rows]


def delete_for_owner(connection: sqlite3.Connection, owner_id: str) -> int:
    """Delete an owner's external rows (never a segment file); return how many."""
    return connection.execute(
        "DELETE FROM snapshot_external_files WHERE owner_id = ?", (owner_id,)
    ).rowcount


# -- segment files --------------------------------------------------------------------------


def _check_sha256(sha256: str) -> None:
    if not isinstance(sha256, str) or _SHA256.fullmatch(sha256) is None:
        raise ExternalFileError("External snapshot file has an invalid sha256.")


def external_file_path(data_root: Path, sha256: str) -> Path:
    """The frozen segment layout. The digest is checked, so it can never leave the root."""
    _check_sha256(sha256)
    return Path(data_root) / SEGMENTS_DIR / sha256[:2] / sha256


def resolve_data_root(connection: sqlite3.Connection) -> Path:
    """The operator's ``data_root`` for the control database behind ``connection``.

    ``research-data.json`` lives in the state directory, next to the database file, so readers
    that hold only a connection find the same root as the data API."""
    for _seq, name, file in connection.execute("PRAGMA database_list").fetchall():
        if name != "main" or not file:
            continue
        try:
            config = load_data_config(Path(file).parent)
        except (DataConfigError, OSError):
            raise ExternalFileError("The data root config is invalid or unreadable.") from None
        if config is not None:
            return Path(config.data_root)
    raise ExternalFileError("No data root is configured for external snapshot files.")


def _open_segment(data_root: Path, sha256: str) -> int:
    """A descriptor of the segment, opened one component at a time so that no symlink below
    ``data_root`` is followed. The root itself is the operator's own path and may be a link."""
    parts = external_file_path(data_root, sha256).relative_to(data_root).parts
    directory = os.open(data_root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts[:-1]:
            inner = os.open(
                part,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=directory,
            )
            os.close(directory)
            directory = inner
        # O_NONBLOCK: a FIFO in place of the segment is refused below instead of hanging here.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        return os.open(parts[-1], flags, dir_fd=directory)
    finally:
        os.close(directory)


def read_external_range(data_root: Path, external: ExternalFile, offset: int, size: int) -> bytes:
    """Exactly ``size`` bytes at ``offset`` of a segment. The caller checks their sha256."""
    if offset < 0 or size < 0 or offset + size > external.size:
        raise ExternalFileError("External snapshot file range is out of bounds.")
    try:
        descriptor = _open_segment(Path(data_root), external.file_sha256)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_size != external.size:
                raise ExternalFileError("External snapshot file is not the recorded segment.")
            content = bytearray()
            while len(content) < size:
                part = os.pread(descriptor, size - len(content), offset + len(content))
                if not part:
                    raise ExternalFileError("External snapshot file is shorter than recorded.")
                content += part
        finally:
            os.close(descriptor)
    except OSError:
        raise ExternalFileError("External snapshot file cannot be read.") from None
    return bytes(content)


__all__ = [
    "UPLOAD_EXTERNAL_BYTES_SQL",
    "ExternalFile",
    "ExternalFileError",
    "delete_for_owner",
    "external_file_path",
    "for_file",
    "for_owner",
    "insert",
    "read_external_range",
    "references",
    "resolve_data_root",
]
