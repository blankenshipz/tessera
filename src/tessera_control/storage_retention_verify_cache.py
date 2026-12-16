"""Remembered backup verifications, so an unchanged bundle is not re-hashed on every pass.

Planning and the verify sweep used to read every byte of every bundle they looked at, every
time (tens of gigabytes per step). A bundle that passed restore's own validation is now
remembered by its directory name together with a fingerprint of its on-disk identity: for the
bundle directory and every entry under it, the relative path, file type, size, inode, device,
modification time and change time (``lstat``, no symlink is followed). Any write through the
filesystem changes a change time, which user space cannot set back, so a rewritten, replaced,
added or removed file misses the cache and is hashed again.

What the fingerprint cannot see is corruption below the filesystem (the disk returning other
bytes for an unchanged inode). Two limits keep that bounded:

* an entry is trusted only for ``max_age_seconds`` (the policy's verify interval), after which
  the bundle is hashed in full again;
* the checks that guard a deletion never read the cache: right before the first deletion the
  bundles that must survive are re-hashed, and each deleted bundle is re-hashed before removal.

Each entry also records the verification it stands for (``tag``: strict or older-schema
rollback, and the schema and backup format versions of the release that made it). A release
with another schema or format, or the other kind of verification, never reads it: after a
migration every bundle is verified again by the new release's rules (an entry from a file
written before tags existed has none and is never honoured).

Only successful verifications are remembered; a failure is always checked again. The file is
private (0600 in a 0700 directory) and bounded; a damaged or oversized file, or one not owned
by this user or writable by its group or others, is treated as empty. An entry cannot cause a
deletion (the deletion guards never read it); a forged one could at most hide a rotted bundle
from planning and the sweep until it expires.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

CACHE_DIR = "cache"  # under the receipt directory; not a receipt (status reads only *.json there)
CACHE_NAME = "backup-verify.json"
_MAX_BYTES = 4 * 1024 * 1024
_MAX_ENTRIES = 10_000
_FINGERPRINT_ENTRY_LIMIT = 100_000  # a bundle holds at most a few thousand objects


class FingerprintError(Exception):
    """The bundle's identity could not be read; it is never answered from the cache."""


def fingerprint(directory: Path) -> str:
    """Digest of the bundle's on-disk identity (no content is read)."""
    rows: list[tuple[str, int, int, int, int, int, int]] = []

    def add(relative: str, info: os.stat_result) -> None:
        rows.append(
            (
                relative,
                stat.S_IFMT(info.st_mode),
                info.st_size,
                info.st_ino,
                info.st_dev,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )
        )

    try:
        top = directory.lstat()
        if not stat.S_ISDIR(top.st_mode):
            raise FingerprintError("not a plain directory")
        add(".", top)
        stack = [(directory, "")]
        while stack:
            path, prefix = stack.pop()
            with os.scandir(path) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    relative = f"{prefix}{entry.name}"
                    add(relative, info)
                    if len(rows) > _FINGERPRINT_ENTRY_LIMIT:
                        raise FingerprintError("too many entries")
                    if stat.S_ISDIR(info.st_mode):
                        stack.append((Path(entry.path), relative + "/"))
    except OSError as error:
        raise FingerprintError(type(error).__name__) from error
    rows.sort()
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


class VerifyCache:
    """Successful verifications by bundle directory name; ``save`` writes it back atomically."""

    def __init__(self, path: Path, *, max_age_seconds: int, now: datetime | None = None) -> None:
        self.path = path
        self.max_age_seconds = max_age_seconds
        self.now = (now or datetime.now(UTC)).astimezone(UTC)
        self.entries: dict[str, dict[str, Any]] = {}
        self.hits = 0
        self.misses = 0
        self._dirty = False
        self._load()

    @classmethod
    def for_state(
        cls, receipt_directory: Path, *, max_age_seconds: int, now: datetime | None = None
    ) -> VerifyCache:
        return cls(
            receipt_directory / CACHE_DIR / CACHE_NAME, max_age_seconds=max_age_seconds, now=now
        )

    def _load(self) -> None:
        try:
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return
        try:
            with os.fdopen(descriptor, "rb") as handle:
                info = os.fstat(handle.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
                ):
                    return  # only a private file this user wrote is trusted
                raw = handle.read(_MAX_BYTES + 1)
            if len(raw) > _MAX_BYTES:
                return
            loaded = json.loads(raw)
        except (OSError, ValueError):
            return
        if not isinstance(loaded, dict) or not isinstance(loaded.get("entries"), dict):
            return
        for name, entry in loaded["entries"].items():
            if isinstance(name, str) and _valid_entry(entry):
                self.entries[name] = entry

    def hit(self, name: str, print_: str, manifest: dict[str, Any], *, tag: str) -> bool:
        """True when this exact bundle (same identity, same manifest) verified recently, by the
        same kind of verification under the same schema and backup formats (``tag``)."""
        entry = self.entries.get(name)
        fresh = False
        if (
            entry is not None
            and entry.get("tag") == tag
            and entry["fingerprint"] == print_
            and entry["backup_id"] == manifest.get("backup_id")
            and entry["sha256"] == manifest.get("sha256")
        ):
            try:
                verified = datetime.fromisoformat(entry["verified_at"])
                age = (self.now - verified).total_seconds()
                fresh = 0 <= age < self.max_age_seconds
            except ValueError:
                fresh = False
        if fresh:
            self.hits += 1
        else:
            self.misses += 1
        return fresh

    def record(self, name: str, print_: str, manifest: dict[str, Any], *, tag: str) -> None:
        self.entries[name] = {
            "tag": tag,
            "fingerprint": print_,
            "backup_id": manifest["backup_id"],
            "sha256": manifest["sha256"],
            "verified_at": self.now.isoformat(),
        }
        self._dirty = True

    def clear(self) -> None:
        if self.entries:
            self.entries.clear()
            self._dirty = True

    def forget(self, name: str) -> None:
        if self.entries.pop(name, None) is not None:
            self._dirty = True

    def keep_only(self, names: Iterable[str]) -> None:
        """Drop entries for bundles that are no longer present."""
        present = set(names)
        for name in [n for n in self.entries if n not in present]:
            self.forget(name)

    def stats(self) -> dict[str, int]:
        return {"cache_hits": self.hits, "cache_misses": self.misses}

    def save(self) -> None:
        """Best effort: a cache that cannot be written only means more hashing next time."""
        if not self._dirty:
            return
        entries = dict(
            sorted(self.entries.items(), key=lambda item: item[1]["verified_at"], reverse=True)[
                :_MAX_ENTRIES
            ]
        )
        try:
            directory = self.path.parent
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(directory, 0o700)
            temporary = directory / f".{self.path.name}.tmp"
            descriptor = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(descriptor, "w") as handle:
                json.dump({"entries": entries}, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            self._dirty = False
        except OSError:
            return


def _valid_entry(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and all(isinstance(entry.get(k), str) for k in ("fingerprint", "backup_id", "sha256"))
        and isinstance(entry.get("verified_at"), str)
    )
