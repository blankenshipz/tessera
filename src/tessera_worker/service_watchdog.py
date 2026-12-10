"""Exit a long-running service that can no longer do its work, so its supervisor restarts it.

A service that keeps running while every health write and registry heartbeat fails looks
alive to ``Restart=on-failure`` and is never restarted. ``ServiceWatchdog`` ends the
process with ``RUNTIME_FAILURE`` (1, restarted; never ``CONFIG_REFUSED``, 2, which is not):

* after ``max_consecutive_failures`` failed health writes in a row, or as many failed
  heartbeats in a row (each kind counted on its own, reset by that kind's success);
  a refusal a restart cannot fix (see ``refusal``: a refused or revoked credential, a
  fenced lease) and a heartbeat lock wait that ran out are not counted at all: they
  neither add to nor reset the count, and the caller keeps logging them as before;
* at once when an error shows the process is out of file descriptors: ``OSError`` with
  ``EMFILE`` or ``ENFILE`` anywhere in its cause chain, or SQLite's "unable to open
  database file" while the process holds nearly its soft open-files limit.

It writes one JSON line (``"action": "watchdog_exit"``) and then calls ``os._exit``: an
ordinary interpreter exit would wait for non-daemon route threads, and the restart must not
depend on them. Route children run in their own session and outlive the executor
(``KillMode=process``); the restarted executor adopts them (ADR 0242).

On a successful health write it also notifies systemd (``READY=1`` then ``WATCHDOG=1``) when
``NOTIFY_SOCKET`` is set; nothing is sent otherwise. Standard library only (ADR 0283).
"""

from __future__ import annotations

import errno
import json
import os
import socket
import sqlite3
import sys
import threading
import urllib.error
from collections.abc import Callable
from typing import Any

DEFAULT_MAX_CONSECUTIVE_FAILURES = 6
EXHAUSTION_ERRNOS = frozenset({errno.EMFILE, errno.ENFILE})
_SQLITE_CANNOT_OPEN = "unable to open database file"
_FD_DIRECTORIES = ("/proc/self/fd", "/dev/fd")


def open_descriptor_count() -> int | None:
    """Open descriptors of this process, or None where they cannot be counted.

    Listing the directory needs a descriptor itself, so with none left it raises ``OSError``
    (``EMFILE``), which callers treat as exhaustion."""
    for directory in _FD_DIRECTORIES:
        try:
            return len(os.listdir(directory))
        except FileNotFoundError:
            continue
    return None


def soft_open_files_limit() -> int | None:
    try:
        import resource
    except ImportError:  # pragma: no cover - not POSIX
        return None
    soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    return None if soft == resource.RLIM_INFINITY else int(soft)


def _near_limit(count: int | None, limit: int | None) -> bool:
    if count is None or limit is None:
        return False
    return count >= limit - max(16, limit // 20)


def _chain(error: BaseException | None):
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        error = error.__cause__ or error.__context__


def descriptor_exhaustion(
    error: BaseException | None,
    *,
    count: Callable[[], int | None] = open_descriptor_count,
    limit: Callable[[], int | None] = soft_open_files_limit,
) -> str | None:
    """A short reason when ``error`` shows the process is out of descriptors, else None."""
    cannot_open = False
    for link in _chain(error):
        if isinstance(link, OSError) and link.errno in EXHAUSTION_ERRNOS:
            return errno.errorcode.get(link.errno, str(link.errno))
        if isinstance(link, sqlite3.OperationalError) and _SQLITE_CANNOT_OPEN in str(link):
            cannot_open = True
    if not cannot_open:
        return None
    try:
        held = count()
    except OSError as error:
        if error.errno in EXHAUSTION_ERRNOS:
            return errno.errorcode.get(error.errno, "OSError")
        return None
    return "sqlite_cannot_open_near_fd_limit" if _near_limit(held, limit()) else None


def _lock_contention(error: BaseException | None) -> bool:
    """A lock wait that ran out: the heartbeat persistence thread rides it out, not a fault."""
    return any(
        isinstance(link, sqlite3.OperationalError)
        and ("locked" in str(link) or "busy" in str(link))
        for link in _chain(error)
    )


# Refusal classes of the control stores (``tessera_control.store``: ``Forbidden`` covers an
# unknown, revoked, expired or retired worker credential; ``Conflict`` a fenced lease or
# stale epoch; ``NotFound`` a record that is gone) and of HTTP clients. Matched by class
# name along the MRO so this module stays standard-library only.
REFUSAL_CLASS_NAMES = frozenset(
    {"Forbidden", "Unauthorized", "Conflict", "NotFound", "PermissionDenied"}
)
REFUSAL_HTTP_STATUSES = frozenset({401, 403, 404, 409})


def _http_status(error: BaseException) -> int | None:
    if isinstance(error, urllib.error.HTTPError):
        return error.code
    for attribute in ("status_code", "status"):
        value = getattr(error, attribute, None)
        if type(value) is int:
            return value
    return None


def refusal(error: BaseException | None) -> str | None:
    """The refusal class name when ``error`` is a refusal a restart cannot fix, else None.

    A refusal is a control-store refusal class (``REFUSAL_CLASS_NAMES``) or an HTTP 401, 403,
    404 or 409 anywhere in the cause chain, provided no link is an ``OSError`` or
    ``sqlite3.Error``: a refusal that wraps a real I/O or database failure still counts."""
    found = None
    for link in _chain(error):
        if isinstance(link, (OSError, sqlite3.Error)) and not isinstance(
            link, urllib.error.HTTPError
        ):
            return None
        if found is not None:
            continue
        if any(klass.__name__ in REFUSAL_CLASS_NAMES for klass in type(link).__mro__):
            found = type(link).__name__
        elif _http_status(link) in REFUSAL_HTTP_STATUSES:
            found = type(link).__name__
    return found


def sd_notify(message: bytes, environ=os.environ) -> bool:
    """Send one datagram to systemd's ``NOTIFY_SOCKET``; False when unset or it failed."""
    address = environ.get("NOTIFY_SOCKET")
    if not address:
        return False
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(message)
    except OSError:
        return False
    return True


class ServiceWatchdog:
    """Consecutive-failure counters and the descriptor-exhaustion check; thread-safe.

    ``exit`` and ``notify`` are injectable for tests; by default they end the process with
    ``os._exit`` and notify systemd."""

    KINDS = ("health", "heartbeat")

    def __init__(
        self,
        *,
        name: str,
        max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES,
        exit_code: int = 1,
        exit: Callable[[int], Any] = os._exit,
        notify: Callable[[bytes], Any] = sd_notify,
        stream=None,
        exhaustion: Callable[[BaseException | None], str | None] = descriptor_exhaustion,
    ) -> None:
        if type(max_consecutive_failures) is not int or max_consecutive_failures < 1:
            raise ValueError("max_consecutive_failures must be a positive integer")
        if exit_code == 2:
            raise ValueError("exit code 2 means a refused configuration and is not restarted")
        self.name = name
        self.max_consecutive_failures = max_consecutive_failures
        self.exit_code = exit_code
        self._exit = exit
        self._notify = notify
        self._stream = stream
        self._exhaustion = exhaustion
        self._lock = threading.Lock()
        self.consecutive = dict.fromkeys(self.KINDS, 0)
        self.refused = dict.fromkeys(self.KINDS, 0)
        self.tripped: dict[str, Any] | None = None
        self._ready_sent = False

    def succeeded(self, kind: str) -> None:
        with self._lock:
            self.consecutive[kind] = 0
            if kind != "health":
                return
            message = b"WATCHDOG=1" if self._ready_sent else b"READY=1\nWATCHDOG=1"
            self._ready_sent = True
        try:
            self._notify(message)
        except Exception:  # noqa: BLE001 - a notification never stops the service
            pass

    def failed(self, kind: str, error: BaseException | None = None) -> None:
        """One failed ``kind`` write; may end the process.

        A refusal (``refusal``) and a heartbeat lock wait that ran out leave the count as it
        was: a restart cannot fix a refusal, so it must not lead to endless restarts."""
        if self.observe(error, kind):
            return
        if kind == "heartbeat" and _lock_contention(error):
            return
        try:
            refused = refusal(error)
        except Exception:  # noqa: BLE001 - an unclassifiable error counts as a failure
            refused = None
        if refused is not None:
            with self._lock:
                self.refused[kind] += 1
            return
        with self._lock:
            self.consecutive[kind] += 1
            count = self.consecutive[kind]
        if count >= self.max_consecutive_failures:
            self._trip(
                f"{kind}_failed_consecutively",
                kind=kind,
                consecutive=count,
                error_class=None if error is None else type(error).__name__,
            )

    def observe(self, error: BaseException | None, kind: str | None = None) -> bool:
        """End the process when ``error`` shows descriptor exhaustion; True when it tripped."""
        if error is None:
            return False
        try:
            reason = self._exhaustion(error)
        except Exception:  # noqa: BLE001 - the check itself must never raise into the caller
            reason = None
        if reason is None:
            return False
        self._trip(
            "descriptors_exhausted",
            kind=kind,
            detail=reason,
            error_class=type(error).__name__,
        )
        return True

    def _trip(self, reason: str, **detail: Any) -> None:
        with self._lock:
            if self.tripped is not None:
                return
            self.tripped = {"reason": reason, **detail}
        line = {
            "service": self.name,
            "action": "watchdog_exit",
            "reason": reason,
            "exit_code": self.exit_code,
            "max_consecutive_failures": self.max_consecutive_failures,
            **{key: value for key, value in detail.items() if value is not None},
        }
        stream = self._stream or sys.stdout
        try:
            print(json.dumps(line, sort_keys=True), file=stream, flush=True)
        except Exception:  # noqa: BLE001 - exit even when the log cannot be written
            pass
        try:
            sys.stderr.flush()
        except Exception:  # noqa: BLE001
            pass
        self._exit(self.exit_code)
