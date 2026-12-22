"""Segmented (``tessera-dated-rows-v2``) cuts: the admission seam, with no format support yet.

``availability`` offers each cut manifest here first. ``None`` means "not a segmented cut this
version can admit", and the ordinary v1 rules decide, which refuse a v2 manifest.
"""

from __future__ import annotations

import sqlite3


def available_at(
    connection: sqlite3.Connection, snapshot_id: str, manifest_bytes: bytes
) -> str | None:
    """A verified segmented cut's availability, or None when this is not one."""
    return None


def bare_cut_paths(
    connection: sqlite3.Connection, snapshot_id: str, manifest_bytes: bytes
) -> frozenset[str] | None:
    """Every path a segmented cut's snapshot may hold, or None when this is not one."""
    return None


__all__ = ["available_at", "bare_cut_paths"]
