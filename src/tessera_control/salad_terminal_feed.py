"""The Salad executor's terminal-attempt feed: one JSON line per attempt end (ADR 0263).

A small, owner-only (0600), append-only JSONL file in the executor's own work directory that
a local watcher can ``tail`` to post a must-act notice when an attempt ends without a manifest,
without the owner header on argv and without reading the control database. It is a
notification aid only: it carries no authority, is never read back by control, and a lost or
unwritable line never changes a fence, lease, custody, budget or verdict decision.

Each line names the campaign, attempt and stage, the UTC time and a closed outcome:
``manifest`` or ``no_manifest:<reason>`` (``salad_no_manifest.NO_MANIFEST_REASONS``:
the same token the executor journals). No stderr, provider text,
paths, credentials or SQL ever reach it. One line per attempt: attempt ids already in the feed
(the current file and its one rotated predecessor) are read once per process, so a restart or a
replayed report writes no second line. The file is bounded: past ``MAX_BYTES`` it is renamed to
``<name>.1`` (replacing the previous one) before the next append.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .salad_no_manifest import NO_MANIFEST_REASONS

FEED_SCHEMA = "tessera.salad.terminal-attempt.v1"
DEFAULT_FEED_NAME = "terminal-attempts.jsonl"
MAX_BYTES = 1024 * 1024  # about 4000 lines before one rotation
LINE_CAP = 1024
# Lines not yet written (a failed append), retried on later passes of this process; bounded.
MAX_PENDING = 256

VIAS = frozenset({"finish", "no_receipt", "route_lost"})
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,159}$")


def _token(value: Any) -> str | None:
    return value if type(value) is str and _TOKEN.fullmatch(value) else None


def feed_entry(
    item: Mapping[str, Any],
    *,
    reason: str | None,
    via: str,
    at: datetime,
    partial: bool = False,
) -> dict[str, Any]:
    """One closed feed line. ``reason`` None means a manifest was recorded."""
    if reason is not None and reason not in NO_MANIFEST_REASONS:
        raise ValueError("unknown no-manifest reason")
    if via not in VIAS:
        raise ValueError("unknown terminal path")
    attempt = _token(item.get("attempt_id"))
    if attempt is None:
        raise ValueError("attempt id")
    return {
        "schema": FEED_SCHEMA,
        "at": at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "campaign_id": _token(item.get("campaign_id")),
        "attempt_id": attempt,
        "stage_key": _token(item.get("stage_key")),
        "outcome": "manifest" if reason is None else f"no_manifest:{reason}",
        "manifest": reason is None,
        "partial": bool(partial) and reason is None,
        "reason": reason,
        "via": via,
    }


class TerminalFeed:
    """Append-only, owner-only, bounded feed; at most one line per attempt id."""

    def __init__(self, path: Path | str, *, max_bytes: int = MAX_BYTES) -> None:
        self.path = Path(path)
        if not self.path.is_absolute() or ".." in self.path.parts:
            raise ValueError("terminal feed path must be absolute")
        self.max_bytes = max_bytes
        self._seen: set[str] | None = None
        self._pending: list[dict[str, Any]] = []

    @property
    def rotated(self) -> Path:
        return self.path.with_name(self.path.name + ".1")

    def _load(self) -> set[str]:
        if self._seen is None:
            seen: set[str] = set()
            for path in (self.rotated, self.path):
                for line in _read_lines(path, self.max_bytes * 2):
                    try:
                        value = json.loads(line)
                    except ValueError:
                        continue  # a torn last line is skipped, never fatal
                    if type(value) is dict and type(value.get("attempt_id")) is str:
                        seen.add(value["attempt_id"])
            self._seen = seen
        return self._seen

    def signal(self, entry: dict[str, Any]) -> bool:
        """Queue and write ``entry`` unless its attempt already has a line. True when this
        call added a new signal (written now, or pending after a failed write or read)."""
        attempt = entry["attempt_id"]
        if any(p["attempt_id"] == attempt for p in self._pending):
            return False
        try:
            seen: set[str] | None = self._load()
            failure: Exception | None = None
        except Exception as error:  # noqa: BLE001 - queued below, retried by ``flush``
            seen, failure = None, error
        if seen is not None and attempt in seen:
            return False
        # Queued even when the feed could not be read: the entry stays pending and a later
        # ``flush`` retries it, so a read failure never drops the attempt's line.
        if len(self._pending) >= MAX_PENDING:
            self._pending.pop(0)
        self._pending.append(entry)
        if failure is not None:
            raise failure
        self.flush()
        return True

    def flush(self) -> None:
        """Write pending lines; raise the first failure (the lines stay pending)."""
        seen = self._load()
        while self._pending:
            entry = self._pending[0]
            if entry["attempt_id"] in seen:  # a line appeared since it was queued
                self._pending.pop(0)
                continue
            line = json.dumps(entry, sort_keys=True, separators=(",", ":"))
            if len(line) > LINE_CAP:
                raise ValueError("terminal feed line bound")
            self._append(line + "\n")
            seen.add(entry["attempt_id"])
            self._pending.pop(0)

    @property
    def pending(self) -> int:
        return len(self._pending)

    def _append(self, line: str) -> None:
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(self.path, flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1
            ):
                raise ValueError("terminal feed file is not private")
            if info.st_size + len(line) > self.max_bytes and info.st_size > 0:
                os.replace(self.path, self.rotated)
                os.close(fd)
                fd = os.open(self.path, flags, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX)
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_nlink != 1
                ):
                    raise ValueError("terminal feed file is not private")
            data = line.encode()
            written = os.write(fd, data)
            if written != len(data):
                raise OSError("short terminal feed write")
            os.fsync(fd)
        finally:
            os.close(fd)


def _read_lines(path: Path, cap: int) -> list[str]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return []
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError("terminal feed file is not private")
        data = b""
        while len(data) <= cap:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    return data[-cap:].decode("utf-8", errors="replace").splitlines()


def default_feed_path(work_directory: Path | str) -> Path:
    return Path(work_directory) / DEFAULT_FEED_NAME
