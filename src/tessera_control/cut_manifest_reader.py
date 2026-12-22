"""The one reader for a cut snapshot's manifest (``dated-rows.json``).

A snapshot keeps the file inline (``snapshot_files``) or as chunks (``snapshot_chunks``).
Reading only one of the two makes the other look absent, and an absent manifest means "not a
cut, no licence labels". Every consumer reads the manifest here instead: a file the snapshot's
inventory lists is returned verified, or the read raises. It never reads as absent.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from .store import StoreError

CUT_MANIFEST_PATH = "dated-rows.json"
MAX_CUT_MANIFEST_BYTES = 4 * 1024 * 1024
_HEX = frozenset("0123456789abcdef")


class CutManifestUnreadable(ValueError):  # noqa: N818 - condition name
    """The manifest cannot be read and verified; the caller must fail closed.

    ``inventory`` is true when the snapshot's inventory cannot say what the file must be (it is
    missing, malformed, or lists the path without a usable size and sha256), and false when the
    stored file does not match what the inventory says."""

    def __init__(self, detail: str, *, inventory: bool = False) -> None:
        super().__init__(detail)
        self.inventory = inventory


def _transient(error: sqlite3.OperationalError) -> bool:
    """SQLITE_BUSY or SQLITE_LOCKED: the caller retries; nothing is known to be unreadable."""
    return (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF in {5, 6}


def _as_bytes(raw: Any) -> bytes:
    return raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)


def _inventory_entry(
    connection: sqlite3.Connection, snapshot_id: str, path: str
) -> tuple[int, str] | None:
    """The ``(size, sha256)`` the inventory gives ``path``, or None when it does not list it."""
    row = connection.execute(
        "SELECT manifest_json FROM source_snapshots WHERE id=?", (snapshot_id,)
    ).fetchone()
    if row is None:
        raise CutManifestUnreadable(f"snapshot {snapshot_id!r} has no inventory", inventory=True)
    try:
        entries = json.loads(row[0])["entries"]
        if not isinstance(entries, list):
            raise TypeError("entries")
        listed = [entry for entry in entries if entry["relative_path"] == path]
    except (TypeError, ValueError, KeyError, RecursionError):
        raise CutManifestUnreadable(
            f"snapshot {snapshot_id!r}: its inventory cannot be read", inventory=True
        ) from None
    if not listed:
        return None
    size, digest = listed[0].get("size"), listed[0].get("sha256")
    if (
        len(listed) != 1
        or type(size) is not int
        or size < 0
        or not isinstance(digest, str)
        or len(digest) != 64
        or not set(digest) <= _HEX
    ):
        raise CutManifestUnreadable(
            f"snapshot {snapshot_id!r}: its inventory does not pin {path!r}", inventory=True
        )
    return size, digest


def _inline(connection: sqlite3.Connection, snapshot_id: str, path: str) -> bytes | None:
    # One byte past the bound is enough to tell that a file is over it.
    row = connection.execute(
        "SELECT substr(CAST(content AS BLOB), 1, ?) FROM snapshot_files "
        "WHERE snapshot_id=? AND relative_path=?",
        (MAX_CUT_MANIFEST_BYTES + 1, snapshot_id, path),
    ).fetchone()
    return None if row is None or row[0] is None else _as_bytes(row[0])


def _chunked(connection: sqlite3.Connection, snapshot_id: str, path: str, size: int) -> bytes:
    from .snapshot_chunks import read_chunk

    content = bytearray()
    # ``read_chunk`` reads its row by column name, so a connection without a row factory would
    # make every chunked manifest look unreadable.
    factory, connection.row_factory = connection.row_factory, sqlite3.Row
    try:
        for row in connection.execute(
            "SELECT seq FROM snapshot_chunks WHERE owner_id=? AND relative_path=? ORDER BY seq",
            (snapshot_id, path),
        ).fetchall():
            meta, part = read_chunk(connection, snapshot_id, row[0])
            if meta["offset"] != len(content) or len(content) + len(part) > size:
                raise CutManifestUnreadable(f"snapshot {snapshot_id!r}: {path!r} has wrong chunks")
            content += part
    finally:
        connection.row_factory = factory
    return bytes(content)


def read_cut_manifest(
    connection: sqlite3.Connection, snapshot_id: str, path: str = CUT_MANIFEST_PATH
) -> bytes | None:
    """The verified bytes of ``path``, or None when the snapshot holds no such file.

    A listed file is read from its inline row, else assembled from its chunks (each verified by
    ``read_chunk``), and must match the inventory's size and sha256 and be at most 4 MiB. An
    inline row the inventory does not list has nothing to be verified against; it is returned
    rather than hidden, so whatever licence it declares still counts. Everything else raises
    ``CutManifestUnreadable``; only a busy or locked database raises ``OperationalError``."""
    try:
        entry = _inventory_entry(connection, snapshot_id, path)
        if entry is not None and entry[0] > MAX_CUT_MANIFEST_BYTES:
            raise CutManifestUnreadable(f"snapshot {snapshot_id!r}: {path!r} is over 4 MiB")
        content = _inline(connection, snapshot_id, path)
        if content is None and entry is not None:
            content = _chunked(connection, snapshot_id, path, entry[0])
    except sqlite3.OperationalError as error:
        if _transient(error):
            raise
        raise CutManifestUnreadable(
            f"snapshot {snapshot_id!r}: its files cannot be read", inventory=True
        ) from None
    except (StoreError, sqlite3.Error, TypeError, IndexError) as error:
        raise CutManifestUnreadable(f"snapshot {snapshot_id!r}: {path!r}: {error}") from None
    if content is None:
        return None
    if len(content) > MAX_CUT_MANIFEST_BYTES:
        raise CutManifestUnreadable(f"snapshot {snapshot_id!r}: {path!r} is over 4 MiB")
    if entry is not None and (
        len(content) != entry[0] or hashlib.sha256(content).hexdigest() != entry[1]
    ):
        raise CutManifestUnreadable(
            f"snapshot {snapshot_id!r}: {path!r} is missing or differs from the inventory"
        )
    return content


__all__ = [
    "CUT_MANIFEST_PATH",
    "MAX_CUT_MANIFEST_BYTES",
    "CutManifestUnreadable",
    "read_cut_manifest",
]
