"""Atomic staging for the backup directories an operator or a deploy makes (ADR 0352).

A backup used to be written in place under its final name with the manifest last, so a run that
stopped in the middle left a full-size ``backup-<stamp>/snapshot.sqlite3`` with no manifest that
no retention rule could own. ``staged_backup`` gives the writer a hidden sibling directory,
``.backup-<kind>-<stamp>-<id>.partial``, and renames it to the final name only once its manifest
is there. Any failure, an interrupt included, removes the staging directory. A process killed
outright leaves only the staging name, which retention recognises
(``storage_retention_models.STAGING_RE``) and removes or sets aside once it is stale.
"""

from __future__ import annotations

import logging
import os
import secrets
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

log = logging.getLogger(__name__)


def fsync_file(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def staging_path(output: Path, kind: str) -> Path:
    """A new staging name beside ``output``; the random part keeps two writers apart."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return output.parent / f".backup-{kind}-{stamp}-{secrets.token_hex(4)}.partial"


@contextmanager
def staged_backup(output: Path, *, kind: str, manifest: str) -> Iterator[Path]:
    """Yield a private staging directory; on success it becomes ``output`` by one rename.

    The caller has already checked that ``output`` is new and its parent is safe. The rename is
    refused when the staging directory has no ``manifest`` file or ``output`` appeared in the
    meantime. On any ``BaseException`` the staging directory is removed (best effort) and the
    error goes on unchanged."""
    staging = staging_path(output, kind)
    staging.mkdir(mode=0o700)  # exclusive: from here the directory is ours to remove
    try:
        os.chmod(staging, 0o700)
        yield staging
        if not stat.S_ISREG((staging / manifest).lstat().st_mode):
            raise OSError("the backup manifest is not a regular file")
        _fsync_directory(staging)
        if os.path.lexists(output):
            raise FileExistsError("the backup output appeared while the backup was made")
        os.rename(staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)  # already gone after the rename
        if os.path.lexists(staging):
            log.warning("a failed backup's staging directory could not be removed")
        raise
    _fsync_directory(output.parent)


__all__ = ["fsync_file", "staged_backup", "staging_path"]
