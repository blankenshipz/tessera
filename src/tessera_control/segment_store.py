"""Content-addressed segment files under a data root: ``segments/<sha256[:2]>/<sha256>``.

A segment is one part of a segmented cut (``dated_rows_segments``). Its name is the sha256 of its
bytes, so cuts that share a month share one file. A file is written once: staged, fsynced, made
read-only (0440) and renamed into place. Links are never followed, neither for a segment nor for
its directory.

``TESSERA_MAX_SEGMENT_STORE_BYTES`` (default 64 GiB) caps the stored bytes; a new segment that
would pass it is refused with ``segment_store_full`` and nothing is stored. Every change takes
``segments/.lock``, so two writers cannot pass the cap together. Names that start with a dot
(the lock and staged files) are not segments.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import os
import re
import stat
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from .dated_rows import DatedRowError, _fsync_directory

SEGMENTS_DIRECTORY = "segments"
ENV_MAX_SEGMENT_STORE = "TESSERA_MAX_SEGMENT_STORE_BYTES"
DEFAULT_MAX_SEGMENT_STORE_BYTES = 64 * 1024**3
SEGMENT_STORE_FULL = "segment_store_full"
_STAGING = ".staging-"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_PREFIX = re.compile(r"[0-9a-f]{2}")


class SegmentStoreError(DatedRowError):
    """A segment that cannot be named, stored or read safely."""


class SegmentStoreFull(SegmentStoreError):  # noqa: N818 - names the condition
    """The new segment would take the store past its cap."""

    code = SEGMENT_STORE_FULL


def max_segment_store_bytes(environ: Mapping[str, str] | None = None) -> int:
    """The operator's cap. A malformed or negative value is an error, never "no cap"."""
    raw = (os.environ if environ is None else environ).get(ENV_MAX_SEGMENT_STORE)
    if raw is None or raw == "":
        return DEFAULT_MAX_SEGMENT_STORE_BYTES
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        raise SegmentStoreError(f"{ENV_MAX_SEGMENT_STORE} must be a whole number of bytes")
    return value


@dataclass(frozen=True)
class StoredSegment:
    sha256: str
    size: int
    reused: bool  # an identical segment was already stored


class StagedSegment:
    """A segment being written. ``commit`` names it by its digest."""

    def __init__(self, store: SegmentStore, path: Path, handle: BinaryIO):
        self._store, self._path, self._handle = store, path, handle
        self._digest = hashlib.sha256()
        self.size = 0

    def write(self, data: bytes) -> None:
        self._handle.write(data)
        self._digest.update(data)
        self.size += len(data)

    def commit(self) -> StoredSegment:
        self._handle.flush()
        os.fsync(self._handle.fileno())
        os.fchmod(self._handle.fileno(), 0o440)
        return self._store._place(self._path, self._digest.hexdigest(), self.size)


class SegmentStore:
    """The segments of one data root. Nothing is created until something is staged."""

    def __init__(self, data_root: str | os.PathLike[str], *, max_bytes: int | None = None):
        self.data_root = Path(data_root)
        self.root = self.data_root / SEGMENTS_DIRECTORY
        self._max_bytes = max_bytes

    @property
    def max_bytes(self) -> int:
        return max_segment_store_bytes() if self._max_bytes is None else self._max_bytes

    def path(self, sha256: str) -> Path:
        """Where the segment with this digest is or would be."""
        if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
            raise SegmentStoreError("a segment is named by a lowercase sha256")
        return self.root / sha256[:2] / sha256

    # -- writing -----------------------------------------------------------------------------

    @contextlib.contextmanager
    def staged(self) -> Iterator[StagedSegment]:
        """A segment to write and ``commit``; without a commit nothing of it stays."""
        self.data_root.mkdir(parents=True, exist_ok=True)
        _real_directory(self.root)
        with self._locked():
            self._drop_abandoned()
            path = self.root / (_STAGING + uuid.uuid4().hex)
            flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            handle = open(os.open(path, flags, 0o600), "wb")
            # Held while the file is open: ``_drop_abandoned`` knows a live writer by it.
            fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield StagedSegment(self, path, handle)
        finally:
            handle.close()
            path.unlink(missing_ok=True)

    def put(self, data: bytes) -> StoredSegment:
        with self.staged() as segment:
            segment.write(data)
            return segment.commit()

    def _place(self, staged: Path, sha256: str, size: int) -> StoredSegment:
        target = self.path(sha256)
        with self._locked():
            _real_directory(target.parent)
            held = _regular_size(target)
            if held == size:
                return StoredSegment(sha256, size, reused=True)
            # A file of another size is a damaged segment: it is replaced and its bytes freed.
            used = self.used_bytes() - (held or 0)
            if used + size > self.max_bytes:
                raise SegmentStoreFull(
                    f"{SEGMENT_STORE_FULL}: {used} bytes are stored and a segment of {size} more "
                    f"would pass {ENV_MAX_SEGMENT_STORE} ({self.max_bytes})"
                )
            os.replace(staged, target)
            _fsync_directory(target.parent)
        return StoredSegment(sha256, size, reused=False)

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
        fd = os.open(self.root / ".lock", flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _drop_abandoned(self) -> None:
        """Remove what killed writers staged. A live writer holds a lock on its file."""
        for path in self.root.glob(_STAGING + "*"):
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            except OSError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                path.unlink(missing_ok=True)
            except BlockingIOError:
                pass
            finally:
                os.close(fd)

    # -- reading -----------------------------------------------------------------------------

    def has(self, sha256: str, size: int) -> bool:
        return _regular_size(self.path(sha256)) == size

    def open(self, sha256: str) -> BinaryIO:
        """The segment's bytes, not verified. The caller hashes what it reads."""
        path = self.path(sha256)
        try:
            folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                fd = os.open(path.name, flags, dir_fd=folder)
            finally:
                os.close(folder)
        except OSError as error:
            if error.errno in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
                raise SegmentStoreError(f"segment {sha256} is not in the store") from None
            raise
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise SegmentStoreError(f"segment {sha256} is not a regular file")
        return open(fd, "rb")

    def used_bytes(self) -> int:
        """The bytes of every stored segment, counted from the files."""
        total = 0
        with contextlib.suppress(FileNotFoundError), os.scandir(self.root) as folders:
            for folder in folders:
                if not _PREFIX.fullmatch(folder.name) or not folder.is_dir(follow_symlinks=False):
                    continue
                with os.scandir(folder.path) as entries:
                    for entry in entries:
                        if entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
        return total


def _real_directory(path: Path) -> None:
    """Make ``path`` durably if it is missing; refuse a link or anything else in its place."""
    try:
        path.mkdir()
    except FileExistsError:
        if not stat.S_ISDIR(path.lstat().st_mode):
            raise SegmentStoreError(f"{path.name!r} is not a directory of the store") from None
    else:
        _fsync_directory(path.parent)


def _regular_size(path: Path) -> int | None:
    """The size of a regular file; None for a missing file, a link or anything else."""
    try:
        found = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return found.st_size if stat.S_ISREG(found.st_mode) else None


__all__ = [
    "DEFAULT_MAX_SEGMENT_STORE_BYTES",
    "ENV_MAX_SEGMENT_STORE",
    "SEGMENTS_DIRECTORY",
    "SEGMENT_STORE_FULL",
    "SegmentStore",
    "SegmentStoreError",
    "SegmentStoreFull",
    "StagedSegment",
    "StoredSegment",
    "max_segment_store_bytes",
]
