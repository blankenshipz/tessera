"""One count of Salad API requests shared by the guardian and the executor's live checks (ADR 0349).

The provider limits requests per API key. The guardian bounds its own requests in memory
(``salad_limiter``); each route's live check is another process and used to be uncounted. Above
four routes both record every request in one small file next to the guardian's unix socket, a
directory only the service's own user can enter (mode 0700), and both read the common count
before a request that may wait.

* A stop is recorded, never asked about: no answer from this file can delay or refuse it.
* The file is advisory state, not evidence: send times and a one-byte source, nothing else. It
  is never a verdict about a route, a cost or a stop.
* Every operation is bounded (LOCK_WAIT_SECONDS) and answers None when the file cannot be used.
  The caller then falls back to its own fixed pace, never to an unbounded one.
* Times are ``time.monotonic()``: one clock for every process of a boot. An entry from the
  future (a file that survived a reboot) is dropped.
"""

from __future__ import annotations

import fcntl
import os
import stat
import struct
import threading
import time
from collections.abc import Callable
from pathlib import Path

LEDGER_NAME = "salad-requests.ledger"
# The provider's documented limit per API key, and the most both sides may plan to use of it.
KEY_REQUESTS_PER_MINUTE = 240
SHARED_REQUESTS_PER_MINUTE = 220
assert SHARED_REQUESTS_PER_MINUTE < KEY_REQUESTS_PER_MINUTE
WINDOW_SECONDS = 60.0
LOCK_WAIT_SECONDS = 0.05
# After a failed operation the file is left alone this long. A lock another process holds is not
# a failure: only that one call goes uncounted, after LOCK_WAIT_SECONDS.
RETRY_SECONDS = 5.0
GUARDIAN, EXECUTOR = 1, 2

_MAGIC = b"TSRLv1\0\0"
_ENTRY = struct.Struct("<dB7x")
# Far above what one key can carry in a minute; only bounds the read of a damaged file.
_MAX_ENTRIES = 4096


def ledger_path(guardian_socket: str | os.PathLike[str]) -> Path:
    """Both sides derive the path from the guardian's socket, so there is nothing to configure."""
    return Path(guardian_socket).parent / LEDGER_NAME


class RequestLedger:
    """The shared send times of the last WINDOW_SECONDS. Safe across threads and processes."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        clock: Callable[[], float] = time.monotonic,
        limit: int = SHARED_REQUESTS_PER_MINUTE,
    ) -> None:
        self.path, self.limit, self._clock = Path(path), limit, clock
        self._mutex = threading.Lock()
        self._fd: int | None = None
        self._identity: tuple[int, int] | None = None
        self._retry_at: float | None = None
        self.failures = 0

    def close(self) -> None:
        with self._mutex:
            self._close()

    def _close(self) -> None:
        fd, self._fd, self._identity = self._fd, None, None
        if fd is not None:
            os.close(fd)

    def _open(self) -> int:
        """The open file; reopened when the path names another one (the socket directory is
        recreated when the guardian restarts, while a live check keeps running)."""
        if self._fd is not None:
            try:
                info = os.stat(self.path, follow_symlinks=False)
                if (info.st_dev, info.st_ino) == self._identity:
                    return self._fd
            except FileNotFoundError:
                pass
            self._close()
        parent = os.stat(self.path.parent, follow_symlinks=False)
        if (
            not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.getuid()
            or stat.S_IMODE(parent.st_mode) != 0o700
        ):
            raise OSError("unsafe ledger directory")
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open(self.path, flags, 0o600)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1
            ):
                raise OSError("unsafe ledger file")
        except BaseException:
            os.close(fd)
            raise
        self._fd, self._identity = fd, (info.st_dev, info.st_ino)
        return fd

    def _read(self, fd: int, now: float) -> list[tuple[float, int]]:
        raw = os.pread(fd, len(_MAGIC) + _MAX_ENTRIES * _ENTRY.size, 0)
        body = raw[len(_MAGIC) :]
        if raw[: len(_MAGIC)] != _MAGIC or len(body) % _ENTRY.size:
            return []  # new or damaged: counting starts again
        return [
            (at, source)
            for at, source in _ENTRY.iter_unpack(body)
            if now - WINDOW_SECONDS < at <= now
        ]

    def _transact(self, change: Callable[[list[tuple[float, int]], float], tuple[object, int]]):
        """Run ``change(entries, now) -> (answer, (count, source))`` under the file lock and
        append what it asks for. None on any failure, or when another holder keeps the lock."""
        # Bounded like the file lock, so one thread's wedged file never holds another up.
        if not self._mutex.acquire(timeout=LOCK_WAIT_SECONDS):
            return None
        try:
            if self._retry_at is not None and time.monotonic() < self._retry_at:
                return None
            self._retry_at = None
            try:
                fd = self._open()
                give_up = time.monotonic() + LOCK_WAIT_SECONDS
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= give_up:
                            return None  # contention: the file is fine, so keep using it
                        time.sleep(0.001)
                try:
                    now = self._clock()
                    entries = self._read(fd, now)
                    answer, (count, source) = change(entries, now)
                    if count:
                        entries = (entries + [(now, source)] * count)[-_MAX_ENTRIES:]
                        data = _MAGIC + b"".join(_ENTRY.pack(*entry) for entry in entries)
                        os.pwrite(fd, data, 0)
                        os.ftruncate(fd, len(data))
                    return answer
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except TimeoutError:
                raise  # the caller's own alarm, never this file's failure
            except (OSError, ValueError, struct.error):
                self.failures += 1
                self._retry_at = time.monotonic() + RETRY_SECONDS
                self._close()
                return None
        finally:
            self._mutex.release()

    def record(self, source: int, count: int = 1) -> bool:
        """Count requests that are sent whatever the total is. False when not recorded."""
        return self._transact(lambda entries, now: (True, (count, source))) is True

    def others(self, source: int) -> int | None:
        """How many requests of the window came from another source; None when unreadable."""
        return self._transact(lambda entries, now: (sum(s != source for _, s in entries), (0, 0)))

    def take(
        self, source: int, count: int, *, reserve: int = 0, share: int | None = None
    ) -> bool | None:
        """Count ``count`` requests only if the total stays within the limit minus ``reserve``
        and this source within ``share``. One atomic step, so two processes never both take the
        last room. None when the file cannot be used."""

        def change(entries, now):
            own = sum(s == source for _, s in entries)
            fits = len(entries) + count <= self.limit - reserve and (
                share is None or own + count <= share
            )
            return fits, (count if fits else 0, source)

        return self._transact(change)


# -- the executor's side: one per live check --------------------------------------------------

# One observe is three GETs (ADR 0327). A launch step is its preflight plus the action's requests.
OBSERVE_REQUESTS = 3
LAUNCH_REQUESTS = 7
# Room an observe leaves for the guardian (its own background class leaves the same), and the
# most all live checks' observes may use together, also when the guardian does not record here.
OBSERVE_RESERVE = 50
OBSERVE_SHARE = 60
# An observe put off this long goes ahead of the guardian's background polls (which leave 30), so
# waiting observes are served one by one and never all at once at the limit below. It and a
# launch still leave more than the guardian's polls of a frame being stopped do (10).
OBSERVE_LATE_SECONDS = 60.0
OBSERVE_LATE_RESERVE = 20
LAUNCH_RESERVE = 20
# An observe that finds no room is put off at most this long since the last one, then sent (and
# counted) anyway: 16 routes then make at most 24 requests a minute.
OBSERVE_DEFER_SECONDS = 120.0
# Without a usable ledger each live check observes at most this often: 16 routes make 48 requests
# a minute, which fits beside the guardian's own default limit.
UNSHARED_OBSERVE_SECONDS = 60.0
# How long a create or start waits for room before its preflight, never inside its use-time clock.
LAUNCH_WAIT_SECONDS = 10.0
# Room taken but not used is forgotten after this long (it stays counted in the ledger).
CREDIT_SECONDS = 30.0


class ExecutorRequestGate:
    """The transport's ``gate`` hook of one live check, and its two admission questions.

    Called with the request kind just before each provider request; it counts the request
    (against room already taken, else as one more) and never refuses it. Admission happens a
    step earlier, per operation, where waiting or skipping is harmless."""

    def __init__(
        self,
        ledger: RequestLedger,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.ledger, self._clock, self._sleep = ledger, clock, sleep
        self._credits, self._credits_until = 0, 0.0

    def __call__(self, kind: str | None = None) -> None:
        if self._credits > 0 and self._clock() < self._credits_until:
            self._credits -= 1
            return
        self._credits = 0
        self.ledger.record(EXECUTOR)

    def _take(self, count: int, **room) -> bool | None:
        taken = self.ledger.take(EXECUTOR, count, **room)
        if taken:
            self._credits, self._credits_until = count, self._clock() + CREDIT_SECONDS
        return taken

    def observe_deferred(self, age: float) -> bool:
        """Whether to put off an observe, ``age`` seconds after the last one began."""
        if age >= OBSERVE_DEFER_SECONDS:
            return False
        reserve = OBSERVE_LATE_RESERVE if age >= OBSERVE_LATE_SECONDS else OBSERVE_RESERVE
        taken = self._take(OBSERVE_REQUESTS, reserve=reserve, share=OBSERVE_SHARE)
        if taken is None:
            return age < UNSHARED_OBSERVE_SECONDS
        return not taken

    def await_launch(self) -> None:
        """Before a create or start preflight: wait a bounded time for room, then go on."""
        give_up = self._clock() + LAUNCH_WAIT_SECONDS
        while self._take(LAUNCH_REQUESTS, reserve=LAUNCH_RESERVE) is False:
            if self._clock() >= give_up:
                return
            self._sleep(0.25)
