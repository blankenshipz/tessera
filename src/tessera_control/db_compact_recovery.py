"""Files an interrupted ``tessera db compact`` leaves in the state directory, and their removal.

A compaction killed outright (``SIGKILL``, power loss) runs no cleanup. By where it died:

* before the swap: ``.compact-<id>``, the copy that was never swapped in, perhaps with SQLite
  sidecars, and in the last instant ``.precompact-<id>`` as a second hard link of the live
  database, which makes every backup and compaction refuse the database;
* after the swap: ``.precompact-<id>``, the previous database, now a different file.

A file counts as a leftover only if it has exactly a name compaction generates, is a regular
file owned by this user, and its inode and link count fit one of those cases. Everything else,
a foreign hard link in particular, is never touched, and the callers' refusals still apply.

A leftover may only be removed while the maintenance lock proves that no compaction is running,
because a running one owns the same names. The next compaction holds the lock exclusively and
removes everything. A backup removes only the extra link, and for that a shared hold is enough:
a compaction needs the lock exclusively, so none can run beside it.

Files are inspected with ``lstat`` alone, because a descriptor on the live database would cancel
this process's SQLite locks when closed (ADR 0314).
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import maintenance_lock
from .store import DATABASE_NAME, StoreError

TEMP_PREFIX = f".{DATABASE_NAME}.compact-"
PREVIOUS_PREFIX = f".{DATABASE_NAME}.precompact-"
SIDECARS = ("-wal", "-shm", "-journal")

# secrets.token_hex(8) after either prefix; only the copy is ever opened under its own name.
_COPY = re.compile(re.escape(TEMP_PREFIX) + r"[0-9a-f]{16}")
_SIDECAR = re.compile(_COPY.pattern + "(?:" + "|".join(SIDECARS) + ")")
_PREVIOUS = re.compile(re.escape(PREVIOUS_PREFIX) + r"[0-9a-f]{16}")

LIVE_LINK = "live_link"  # a second name of the live database
PREVIOUS_DATABASE = "previous_database"  # the database from before a finished swap
UNSWAPPED_COPY = "unswapped_copy"
COPY_SIDECAR = "unswapped_copy_sidecar"


@dataclass(frozen=True)
class Leftover:
    path: Path
    kind: str
    size: int
    identity: tuple[int, int]

    def report(self) -> dict[str, Any]:
        return {"name": self.path.name, "kind": self.kind, "bytes": self.size}


def _classify(name: str, info: os.stat_result, live: os.stat_result) -> str | None:
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        return None
    same = (info.st_dev, info.st_ino) == (live.st_dev, live.st_ino)
    if _PREVIOUS.fullmatch(name):
        if same:
            return LIVE_LINK
        return PREVIOUS_DATABASE if info.st_nlink == 1 else None
    if same or info.st_nlink != 1:
        return None
    if _COPY.fullmatch(name):
        return UNSWAPPED_COPY
    return COPY_SIDECAR if _SIDECAR.fullmatch(name) else None


def find_leftovers(state_dir: Path) -> list[Leftover]:
    """The proven leftovers, by name; nothing if there is no regular live database."""
    live = os.lstat(state_dir / DATABASE_NAME)
    if not stat.S_ISREG(live.st_mode):
        return []
    found = []
    for name in sorted(os.listdir(state_dir)):
        if not name.startswith((TEMP_PREFIX, PREVIOUS_PREFIX)):
            continue
        path = state_dir / name
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue
        kind = _classify(name, info, live)
        if kind is not None:
            found.append(Leftover(path, kind, info.st_size, (info.st_dev, info.st_ino)))
    return found


def links_explained(state_dir: Path) -> bool:
    """Whether leftovers account for every extra link of the live database."""
    links = sum(item.kind == LIVE_LINK for item in find_leftovers(state_dir))
    return os.lstat(state_dir / DATABASE_NAME).st_nlink == 1 + links


def _remove(state_dir: Path, leftovers: list[Leftover]) -> None:
    for item in leftovers:
        info = os.lstat(item.path)
        if (info.st_dev, info.st_ino) != item.identity:
            raise StoreError("A compaction leftover changed while it was being removed.")
        item.path.unlink()
    if leftovers:
        _fsync_directory(state_dir)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def remove_leftovers(state_dir: Path, *, verify_live: Callable[[], None]) -> list[dict[str, Any]]:
    """Remove every leftover and report them. The caller holds the exclusive maintenance lock.

    ``verify_live`` runs before anything is removed if a previous database is among them: until
    the live file is proven good, that leftover may be the only good copy outside the backup.
    If it raises, everything stays. With an unexplained link nothing is removed either."""
    leftovers = find_leftovers(state_dir)
    if not leftovers or not links_explained(state_dir):
        return []
    if any(item.kind == PREVIOUS_DATABASE for item in leftovers):
        verify_live()
        # The swap must be durable before the file it replaced goes away.
        _fsync_directory(state_dir)
    _remove(state_dir, leftovers)
    return [item.report() for item in leftovers]


def release_live_links(state_dir: Path) -> None:
    """Before a backup: drop the extra links a killed compaction left on the live database.

    Does nothing, and creates no lock file, unless leftovers explain every extra link. Only
    those links go; other leftovers do not hinder a backup and wait for the next compaction.
    Works beside running services and inside a scheduled pass, which hold the lock shared.
    Never raises for a lock it cannot take (a compaction holds it) or a file it cannot remove:
    the caller's own link check then refuses as it always did."""
    try:
        if os.lstat(state_dir / DATABASE_NAME).st_nlink == 1 or not links_explained(state_dir):
            return
        with _no_compaction(state_dir):
            # Again under the lock: what was seen before may have been a running compaction's.
            if links_explained(state_dir):
                _remove_live_links(state_dir)
    except (OSError, StoreError):
        return


@contextmanager
def _no_compaction(state_dir: Path) -> Iterator[None]:
    """Hold the maintenance lock, exclusively or else shared; either keeps compactions out.

    ``MaintenanceBusy`` if neither can be had, that is, while someone holds it exclusively."""
    with ExitStack() as stack:
        try:
            stack.enter_context(maintenance_lock.exclusive(state_dir))
        except maintenance_lock.MaintenanceBusy:
            stack.enter_context(maintenance_lock.shared(state_dir))
        yield


def _remove_live_links(state_dir: Path) -> None:
    for item in find_leftovers(state_dir):
        if item.kind == LIVE_LINK:
            try:
                _remove(state_dir, [item])
            except FileNotFoundError:
                continue  # another backup, also under a shared hold, removed it first
