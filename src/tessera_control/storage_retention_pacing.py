"""Keep the storage retention thread from stalling the control service (v0.149.0).

The prune and the verify steps run inside ``tessera serve``. They never open the live database
for long, but they read backup bundles of many gigabytes, which used to evict the control
database from the page cache and saturate the disk while campaigns were starting. This module
holds the measures that bound that cost:

* ``verification_pass``: a pass-scoped memo, so each bundle is fully verified at most once per
  pass. An entry is keyed by the bundle's directory name, its manifest digest and the identity
  fingerprint of the whole bundle (``lstat`` of every entry); anything that changed misses.
  Only a fresh verification made inside the pass is remembered (never the verify cache).
* ``paced_chunks``: the one reader for bundle hashing and object copies: 1 MiB chunks,
  ``posix_fadvise`` SEQUENTIAL at open and DONTNEED on every finished range (skipped where the
  platform lacks it), and, inside a ``pacing`` block while work is live, a byte-rate limit.
* ``live_work``: one short read-only query of the control database: is any execution lease
  unexpired, or any Salad attempt in a route phase? Unreadable counts as live.
* ``stepwise_delete``: a bundle is first made unlistable (its manifest renamed to
  ``<manifest>.deleting``), then large files are truncated in 1 GiB steps with a pause before
  the tree is removed, so one deletion never issues a 17 GB unlink at once.
"""

from __future__ import annotations

import contextvars
import logging
import os
import stat
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO

log = logging.getLogger(__name__)

CHUNK = 1 << 20
_MIB = 1 << 20
DEFAULT_READ_MIB_PER_SECOND = 64
# A nonzero rate below this is raised to it: recovery's deadline is 30 s per GiB of its size
# bound, and a verification paced slower than about 34 MiB/s could run past it and wrongly
# report a healthy bundle as unrestorable.
MIN_READ_MIB_PER_SECOND = 48
DEFAULT_PRESSURE_DEFER_MAX_MINUTES = 120
DEFAULT_BACKUP_DEFER_LIVE_HOURS = 6
REASON_DEFERRED_LIVE = "deferred_live_work"
LIVE_RECHECK_SECONDS = 60.0
FIRST_TICK_DELAY_SECONDS = 300.0
TRUNCATE_STEP = 1 << 30
TRUNCATE_PAUSE_SECONDS = 0.2
TRUNCATE_PAUSE_LIVE_SECONDS = 2.0
DELETING_SUFFIX = ".deleting"
# The manifests that make a directory a listed backup (storage_retention_backups).
MANIFEST_NAMES = ("manifest.json", "snapshot-manifest.json")
LIVE_LOCK_WAIT_SECONDS = 1.0


# -- policy knobs (optional; unset keys are kept out of the policy digest) ----------------------


def read_mib_per_second(policy: Any) -> int:
    """The byte-rate limit while work is live, in MiB/s; 0 means unlimited."""
    value = getattr(policy, "maintenance_read_mib_per_second", None)
    if value is None:
        return DEFAULT_READ_MIB_PER_SECOND
    return 0 if value == 0 else max(int(value), MIN_READ_MIB_PER_SECOND)


def pressure_defer_max_minutes(policy: Any) -> int:
    value = getattr(policy, "pressure_defer_max_minutes", None)
    return DEFAULT_PRESSURE_DEFER_MAX_MINUTES if value is None else int(value)


def backup_defer_live_hours(policy: Any) -> int:
    value = getattr(policy, "scheduled_backup_defer_live_hours", None)
    return DEFAULT_BACKUP_DEFER_LIVE_HOURS if value is None else int(value)


# -- live work ----------------------------------------------------------------------------------


def live_work(state_dir: Path, now: datetime | None = None) -> bool:
    """Is any execution lease unexpired, or any Salad attempt in a route phase?

    One short read-only snapshot (``query_only``, deferred ``BEGIN``, 1 s lock wait) on an
    official control connection; never a raw descriptor on the database (ADR 0314). Any error
    counts as live, so an unreadable database defers maintenance (within its bound). A state
    directory without a database has nothing running."""
    from .deploy_upgrade import ROUTE_HOLDING_PHASES
    from .store import _connect, _database_path, bounded_lock_wait

    database = _database_path(Path(state_dir))
    if not database.exists():
        return False
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    try:
        with bounded_lock_wait(LIVE_LOCK_WAIT_SECONDS):
            connection = _connect(database)
        try:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            try:
                marks = ",".join("?" for _ in ROUTE_HOLDING_PHASES)
                routed = connection.execute(
                    f"SELECT 1 FROM campaign_salad_attempts WHERE phase IN ({marks}) LIMIT 1",
                    ROUTE_HOLDING_PHASES,
                ).fetchone()
                if routed is not None:
                    return True
                # A text prefix bound (any ISO form sorts by date first), then exact parsing.
                since = (moment - timedelta(days=1)).date().isoformat()
                rows = connection.execute(
                    "SELECT expires_at FROM execution_leases WHERE expires_at >= ?", (since,)
                ).fetchall()
            finally:
                connection.execute("ROLLBACK")
        finally:
            connection.close()
        for (value,) in rows:
            expires = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if expires.tzinfo is None or expires > moment:
                return True
        return False
    except Exception as error:  # noqa: BLE001 - unreadable counts as live
        log.info("live work could not be read (%s); treating it as live", type(error).__name__)
        return True


# -- pacing -------------------------------------------------------------------------------------


@dataclass
class Pacer:
    """Byte-rate limit for retention reads, applied only while ``live()`` says work is live."""

    mib_per_second: int
    live: Callable[[], bool]
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    _live: bool | None = field(default=None, init=False)
    _checked: float = field(default=0.0, init=False)
    _window_start: float | None = field(default=None, init=False)
    _window_bytes: int = field(default=0, init=False)

    def is_live(self) -> bool:
        now = self.clock()
        if self._live is None or now - self._checked >= LIVE_RECHECK_SECONDS:
            try:
                self._live = bool(self.live())
            except Exception:  # noqa: BLE001 - unreadable counts as live
                self._live = True
            self._checked = now
        return self._live

    def consume(self, count: int) -> None:
        if self.mib_per_second <= 0 or not self.is_live():
            self._window_start = None
            return
        now = self.clock()
        if self._window_start is None:
            self._window_start, self._window_bytes = now, 0
        self._window_bytes += count
        due = self._window_start + self._window_bytes / (self.mib_per_second * _MIB)
        if due > now:
            self.sleep(due - now)


_PACER: contextvars.ContextVar[Pacer | None] = contextvars.ContextVar(
    "retention_pacer", default=None
)


@contextmanager
def pacing(pacer: Pacer | None) -> Iterator[None]:
    """Apply ``pacer`` to every ``paced_chunks`` read inside the block (an outer one wins)."""
    if pacer is None or _PACER.get() is not None:
        yield
        return
    token = _PACER.set(pacer)
    try:
        yield
    finally:
        _PACER.reset(token)


def live_now() -> bool:
    """Whether the active pacer (if any) sees live work; ``False`` outside a paced pass."""
    pacer = _PACER.get()
    return pacer.is_live() if pacer is not None else False


def pacer_for(state_dir: Path, policy: Any) -> Pacer:
    return Pacer(read_mib_per_second(policy), lambda: live_work(state_dir))


def _fadvise(descriptor: int, offset: int, length: int, advice_name: str) -> None:
    advise = getattr(os, "posix_fadvise", None)
    advice = getattr(os, advice_name, None)
    if advise is None or advice is None:
        return
    try:
        advise(descriptor, offset, length, advice)
    except OSError:
        pass  # advisory only


def paced_chunks(file: BinaryIO, chunk_size: int = CHUNK) -> Iterator[bytes]:
    """Read ``file`` in 1 MiB chunks, dropping each finished range from the page cache."""
    try:
        descriptor = file.fileno()
    except (OSError, ValueError, AttributeError):
        descriptor = None
    if descriptor is not None:
        _fadvise(descriptor, 0, 0, "POSIX_FADV_SEQUENTIAL")
    offset = 0
    while chunk := file.read(chunk_size):
        if descriptor is not None:
            _fadvise(descriptor, offset, len(chunk), "POSIX_FADV_DONTNEED")
        offset += len(chunk)
        pacer = _PACER.get()
        if pacer is not None:
            pacer.consume(len(chunk))
        yield chunk


# -- verify each bundle at most once per pass ---------------------------------------------------


class PassMemo:
    """Fresh verifications made in this pass, keyed by name, manifest digest and identity, and
    by the kind of verification (``mode``: strict current-schema, or the older-schema rollback
    check), so one kind never answers for the other.

    A failed verification of an unchanged bundle is remembered too and raised again for the rest
    of the pass, so a corrupt bundle is read in full at most once per pass. That only ever
    refuses more (a deletion guard that meets it refuses); ``verified`` reports successes only.
    """

    def __init__(self) -> None:
        self._seen: set[tuple[str, str, str, str]] = set()
        self._failed: dict[tuple[str, str, str, str], BaseException] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(
        directory: Path, manifest: dict[str, Any], mode: str
    ) -> tuple[str, str, str, str] | None:
        from .storage_retention_verify_cache import FingerprintError, fingerprint

        try:
            return (mode, directory.name, str(manifest.get("sha256")), fingerprint(directory))
        except FingerprintError:
            return None

    def verified(self, directory: Path, manifest: dict[str, Any], mode: str = "strict") -> bool:
        key = self._key(directory, manifest, mode)
        with self._lock:
            return key is not None and key in self._seen

    def verify(
        self,
        directory: Path,
        manifest: dict[str, Any],
        check: Callable[[], None],
        mode: str = "strict",
    ) -> None:
        """Run ``check`` (a full verification) unless this pass already verified this exact
        bundle; remember the outcome (success, or the failure raised again later) only when
        the bundle was unchanged across the check."""
        before = self._key(directory, manifest, mode)
        with self._lock:
            if before is not None and before in self._seen:
                return
            remembered = self._failed.get(before) if before is not None else None
        if remembered is not None:
            raise remembered.with_traceback(None)
        try:
            check()
        except Exception as error:
            if before is not None and self._key(directory, manifest, mode) == before:
                with self._lock:
                    self._failed[before] = error
            raise
        if before is not None and self._key(directory, manifest, mode) == before:
            with self._lock:
                self._seen.add(before)


_MEMO: contextvars.ContextVar[PassMemo | None] = contextvars.ContextVar(
    "retention_pass_memo", default=None
)


def current_memo() -> PassMemo | None:
    return _MEMO.get()


@contextmanager
def verification_pass() -> Iterator[PassMemo]:
    """Scope one pass: nested scopes share the outer memo."""
    outer = _MEMO.get()
    if outer is not None:
        yield outer
        return
    memo = PassMemo()
    token = _MEMO.set(memo)
    try:
        yield memo
    finally:
        _MEMO.reset(token)


# -- stepwise delete ----------------------------------------------------------------------------


def deleting_marker(directory: Path) -> Path | None:
    """The renamed manifest of a bundle whose deletion started, else ``None``."""
    for name in MANIFEST_NAMES:
        marker = directory / (name + DELETING_SUFFIX)
        try:
            if stat.S_ISREG(marker.lstat().st_mode):
                return marker
        except OSError:
            continue
    return None


def hide(directory: Path) -> None:
    """Make the bundle unlistable and unrestorable: rename its manifest to ``*.deleting``."""
    for name in MANIFEST_NAMES:
        path = directory / name
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                continue
        except FileNotFoundError:
            continue
        os.rename(path, directory / (name + DELETING_SUFFIX))
        _fsync_dir(directory)
        return
    if deleting_marker(directory) is None:
        raise FileNotFoundError("backup manifest is missing")


def _fsync_dir(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _shrink(path: Path, size: int, pause: float, sleep: Callable[[float], None]) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        held = os.fstat(descriptor)
        if not stat.S_ISREG(held.st_mode) or held.st_nlink != 1:
            return  # another name shares the data (an operator's hard link): unlink only
        while size > TRUNCATE_STEP:
            size -= TRUNCATE_STEP
            os.ftruncate(descriptor, size)
            sleep(pause)
    finally:
        os.close(descriptor)


def remove_tree(
    directory: Path, *, live: bool = False, sleep: Callable[[float], None] = time.sleep
) -> None:
    """Remove ``directory`` without following symlinks, truncating files over 1 GiB down in
    1 GiB steps with a pause (longer while work is live) before each unlink. A file with
    another hard link is only unlinked, never truncated (the other name keeps its data)."""
    pause = TRUNCATE_PAUSE_LIVE_SECONDS if live else TRUNCATE_PAUSE_SECONDS
    for current, dirs, files in os.walk(directory, topdown=False, followlinks=False):
        base = Path(current)
        for name in files:
            path = base / name
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size > TRUNCATE_STEP:
                _shrink(path, info.st_size, pause, sleep)
            path.unlink()
        for name in dirs:
            path = base / name
            if path.is_symlink():
                path.unlink()
            else:
                path.rmdir()
    directory.rmdir()


__all__ = [
    "DELETING_SUFFIX",
    "FIRST_TICK_DELAY_SECONDS",
    "Pacer",
    "PassMemo",
    "REASON_DEFERRED_LIVE",
    "backup_defer_live_hours",
    "current_memo",
    "deleting_marker",
    "hide",
    "live_now",
    "live_work",
    "paced_chunks",
    "pacer_for",
    "pacing",
    "pressure_defer_max_minutes",
    "read_mib_per_second",
    "remove_tree",
    "verification_pass",
]
