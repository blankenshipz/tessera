"""Log-only SQLite diagnostics: error detail, slow write transactions, connection pragmas.

Logs previously recorded only the exception class of a ``sqlite3.OperationalError``, which
cannot tell a lock wait from BUSY_SNAPSHOT, an I/O error or a full disk. These helpers add one
line of detail and change no behaviour: they never raise into the caller, never log SQL text,
bound parameters, row data or secrets, and read only PRAGMAs from a connection the caller
already holds.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

log = logging.getLogger(__name__)

# A write transaction held longer than this is logged once (milliseconds).
SLOW_WRITE_THRESHOLD_MS = 250.0
_MESSAGE_LIMIT = 200
_PRAGMAS = (
    "journal_mode",
    "busy_timeout",
    "synchronous",
    "cache_spill",
    "wal_autocheckpoint",
    "journal_size_limit",
)
# A WAL file larger than this is logged (at most once per interval per database). Half the
# 2 GB WAL-mode rollback trigger, so the warning comes before the trigger is reached.
WAL_WARN_BYTES = 1 << 30
WAL_WARN_INTERVAL_SECONDS = 60.0
_wal_warned_at: dict[str, float] = {}
_logged_scopes: set[str] = set()
_logged_lock = threading.Lock()


def pragma_snapshot(connection: sqlite3.Connection | None) -> dict[str, object]:
    """The connection settings in ``_PRAGMAS`` of an open connection; empty when unknown."""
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
    detail=None,
) -> None:
    """Log one line when ``clock() - started`` exceeds the slow-write threshold.

    ``detail`` is an optional callable returning extra ``key=value`` text, evaluated only for a
    slow write; it must carry timings, counts and code locations, never SQL, rows or secrets."""
    limit = SLOW_WRITE_THRESHOLD_MS if threshold_ms is None else threshold_ms
    held = (clock() - started) * 1000
    if held > limit:
        try:
            extra = detail() if detail is not None else ""
        except Exception:  # noqa: BLE001 - never disturb the caller
            extra = ""
        try:
            if extra:
                (logger or log).warning(
                    "slow_write_transaction op=%s held_ms=%.0f %s", label, held, extra
                )
            else:
                (logger or log).warning("slow_write_transaction op=%s held_ms=%.0f", label, held)
        except Exception:  # noqa: BLE001 - never disturb the caller
            pass


def caller_site(skip_files: tuple[str, ...] = ()) -> str:
    """``module.py:line:function`` of the nearest caller outside contextlib and ``skip_files``
    (file basenames); ``unknown`` when not found. Only a code location, never data."""
    try:
        frame = sys._getframe(1)
        skipped = {"contextlib.py", "sqlite_diagnostics.py", *skip_files}
        while frame is not None and os.path.basename(frame.f_code.co_filename) in skipped:
            frame = frame.f_back
        if frame is None:
            return "unknown"
        code = frame.f_code
        return f"{os.path.basename(code.co_filename)}:{frame.f_lineno}:{code.co_name}"
    except Exception:  # noqa: BLE001 - diagnostics must never disturb the caller
        return "unknown"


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
    """Log the connection settings in ``_PRAGMAS`` once per process for ``scope``."""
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


def wal_bytes(database_path) -> int | None:
    """Size of the database's ``-wal`` file, or None when there is none (or it is unreadable)."""
    try:
        return os.stat(f"{database_path}-wal").st_size
    except OSError:
        return None


def log_wal_size_if_large(
    database_path,
    *,
    threshold_bytes: int | None = None,
    logger: logging.Logger | None = None,
    clock=time.monotonic,
) -> int | None:
    """Log ``sqlite_wal_large`` when the WAL file exceeds the threshold; at most once per
    interval per database. One ``stat`` call; returns the size it saw. Never raises."""
    try:
        size = wal_bytes(database_path)
        limit = WAL_WARN_BYTES if threshold_bytes is None else threshold_bytes
        if size is None or size <= limit:
            return size
        key = str(database_path)
        now = clock()
        with _logged_lock:
            last = _wal_warned_at.get(key)
            if last is not None and now - last < WAL_WARN_INTERVAL_SECONDS:
                return size
            _wal_warned_at[key] = now
        (logger or log).warning("sqlite_wal_large wal_bytes=%d threshold_bytes=%d", size, limit)
        return size
    except Exception:  # noqa: BLE001 - diagnostics must never disturb the caller
        return None


# --- Named loop errors and the in-process database-error recorder (ADR 0311) ---------------

# Primary result codes that are a sign the database (or its disk) is unwell. Anything else,
# including generic SQLITE_ERROR (a code bug such as a missing table) and BUSY/LOCKED/INTERRUPT
# contention, is only logged.
_UNWELL_CODES = frozenset(
    {
        10,  # SQLITE_IOERR
        11,  # SQLITE_CORRUPT
        13,  # SQLITE_FULL
        14,  # SQLITE_CANTOPEN
        26,  # SQLITE_NOTADB
    }
)
_RECENT_LIMIT = 64
_recent_errors: list[tuple[float, str]] = []
_recent_lock = threading.Lock()


def sqlite_error_of(error: BaseException | None) -> sqlite3.Error | None:
    """The first ``sqlite3.Error`` in ``error`` and its ``__cause__``/``__context__`` chain."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen and len(seen) < 8:
        seen.add(id(error))
        if isinstance(error, sqlite3.Error):
            return error
        error = error.__cause__ or error.__context__
    return None


def sqlite_error_fields(error: BaseException | None) -> dict[str, object]:
    """``error_type``, ``sqlite_errorname`` and ``sqlite_errorcode`` of the SQLite error in the
    chain; empty when there is none. Never the message text (it can carry paths or values)."""
    found = sqlite_error_of(error)
    if found is None:
        return {}
    return {
        "error_type": type(found).__name__,
        "sqlite_errorname": getattr(found, "sqlite_errorname", None),
        "sqlite_errorcode": getattr(found, "sqlite_errorcode", None),
    }


def defers_backup(error: BaseException | None) -> bool:
    """Whether ``error`` hints that the control database is unwell (so a scheduled backup
    should wait): a ``sqlite3.DatabaseError`` whose primary result code is SQLITE_CORRUPT,
    SQLITE_NOTADB, SQLITE_IOERR, SQLITE_FULL or SQLITE_CANTOPEN, or a plain ``DatabaseError``
    (not a subclass) with no code. Generic SQLITE_ERROR, BUSY, LOCKED, INTERRUPT, constraint
    and programming errors do not count."""
    found = sqlite_error_of(error)
    if not isinstance(found, sqlite3.DatabaseError):
        return False
    code = getattr(found, "sqlite_errorcode", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return (code & 0xFF) in _UNWELL_CODES
    return type(found) is sqlite3.DatabaseError


def note_database_error(error: BaseException | None, *, clock=time.monotonic) -> bool:
    """Record ``error`` in the process-wide recorder when ``defers_backup`` says it counts.
    Thread-safe, bounded, never raises. Returns whether it was recorded."""
    try:
        if not defers_backup(error):
            return False
        found = sqlite_error_of(error)
        name = str(getattr(found, "sqlite_errorname", None) or type(found).__name__)[:40]
        with _recent_lock:
            _recent_errors.append((clock(), name))
            del _recent_errors[:-_RECENT_LIMIT]
        return True
    except Exception:  # noqa: BLE001 - diagnostics must never disturb the caller
        return False


def recent_database_errors(window_seconds: float, *, clock=time.monotonic) -> list[str]:
    """Names of the recorded database errors within the last ``window_seconds``, oldest first.
    Only this process's errors: another process (such as the CLI) sees an empty list."""
    cutoff = clock() - window_seconds
    with _recent_lock:
        return [name for at, name in _recent_errors if at >= cutoff]


def reset_database_errors() -> None:
    """Forget every recorded error (tests)."""
    with _recent_lock:
        _recent_errors.clear()


def loop_error_label(error: BaseException) -> str:
    """The exception class name plus, for a SQLite error in its chain, ``sqlite_errorname`` and
    ``sqlite_errorcode`` (never the message). Also notes the error in the recorder."""
    label = type(error).__name__
    try:
        fields = sqlite_error_fields(error)
        if fields:
            if fields["error_type"] != label:
                label += f" cause={fields['error_type']}"
            label += (
                f" sqlite_errorname={fields['sqlite_errorname']}"
                f" sqlite_errorcode={fields['sqlite_errorcode']}"
            )
        note_database_error(error)
    except Exception:  # noqa: BLE001 - diagnostics must never disturb the caller
        pass
    return label
