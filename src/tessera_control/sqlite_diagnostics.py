"""Log-only SQLite diagnostics: error detail, slow write transactions, connection pragmas.

Logs previously recorded only the exception class of a ``sqlite3.OperationalError``, which
cannot tell a lock wait from BUSY_SNAPSHOT, an I/O error or a full disk. These helpers add one
line of detail and change no behaviour: they never raise into the caller, never log SQL text,
bound parameters, row data or secrets, and read only PRAGMAs from a connection the caller
already holds.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

log = logging.getLogger(__name__)

# A write transaction held longer than this is logged once (milliseconds).
SLOW_WRITE_THRESHOLD_MS = 250.0
_MESSAGE_LIMIT = 200
_PRAGMAS = ("journal_mode", "busy_timeout", "synchronous")
_logged_scopes: set[str] = set()
_logged_lock = threading.Lock()


def pragma_snapshot(connection: sqlite3.Connection | None) -> dict[str, object]:
    """journal_mode, busy_timeout and synchronous of an open connection; empty when unknown."""
    values: dict[str, object] = {}
    if connection is None:
        return values
    for name in _PRAGMAS:
        try:
            row = connection.execute(f"PRAGMA {name}").fetchone()
        except Exception:  # noqa: BLE001 - diagnostics must never disturb the caller
            continue
        if row is not None:
            values[name] = row[0]
    return values


def describe_sqlite_error(
    error: BaseException,
    *,
    label: str,
    started: float | None = None,
    connection: sqlite3.Connection | None = None,
    clock=time.monotonic,
) -> str:
    """One log line of detail for a SQLite error: code, name, message, elapsed ms, operation.

    ``started`` is a ``clock()`` reading taken when the operation began. The message is the
    SQLite error text (not the statement), truncated; bound parameters never appear."""
    parts = [f"op={label}", f"error={type(error).__name__}"]
    name = getattr(error, "sqlite_errorname", None)
    code = getattr(error, "sqlite_errorcode", None)
    if name is not None:
        parts.append(f"sqlite_errorname={name}")
    if code is not None:
        parts.append(f"sqlite_errorcode={code}")
    parts.append(f"message={str(error)[:_MESSAGE_LIMIT]!r}")
    if started is not None:
        parts.append(f"elapsed_ms={(clock() - started) * 1000:.0f}")
    for key, value in pragma_snapshot(connection).items():
        parts.append(f"{key}={value}")
    return " ".join(parts)


def log_sqlite_error(
    error: BaseException,
    *,
    label: str,
    started: float | None = None,
    connection: sqlite3.Connection | None = None,
    level: int = logging.WARNING,
    logger: logging.Logger | None = None,
    clock=time.monotonic,
) -> None:
    """Log ``describe_sqlite_error`` for a sqlite3 error; anything else is ignored."""
    if not isinstance(error, sqlite3.Error):
        return
    try:
        (logger or log).log(
            level,
            "sqlite_error %s",
            describe_sqlite_error(
                error, label=label, started=started, connection=connection, clock=clock
            ),
        )
    except Exception:  # noqa: BLE001 - never disturb the caller
        pass


def log_if_slow(
    label: str,
    started: float,
    *,
    threshold_ms: float | None = None,
    logger: logging.Logger | None = None,
    clock=time.monotonic,
) -> None:
    """Log one line when ``clock() - started`` exceeds the slow-write threshold."""
    limit = SLOW_WRITE_THRESHOLD_MS if threshold_ms is None else threshold_ms
    held = (clock() - started) * 1000
    if held > limit:
        try:
            (logger or log).warning("slow_write_transaction op=%s held_ms=%.0f", label, held)
        except Exception:  # noqa: BLE001 - never disturb the caller
            pass


@contextmanager
def watch_write_transaction(
    label: str,
    *,
    threshold_ms: float | None = None,
    logger: logging.Logger | None = None,
    clock=time.monotonic,
) -> Iterator[None]:
    """Log one line if the block (a write transaction) is held longer than the threshold."""
    started = clock()
    try:
        yield
    finally:
        log_if_slow(label, started, threshold_ms=threshold_ms, logger=logger, clock=clock)


def log_connection_pragmas_once(
    connection: sqlite3.Connection, scope: str, *, logger: logging.Logger | None = None
) -> None:
    """Log journal_mode, busy_timeout and synchronous once per process for ``scope``."""
    with _logged_lock:
        if scope in _logged_scopes:
            return
        _logged_scopes.add(scope)
    values = pragma_snapshot(connection)
    try:
        (logger or log).info(
            "sqlite_connection scope=%s %s",
            scope,
            " ".join(f"{k}={v}" for k, v in values.items()),
        )
    except Exception:  # noqa: BLE001
        pass
