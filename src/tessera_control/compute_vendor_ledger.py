"""Sidecar SQLite ledger of compute vendor launches: what may still cost money.

A launch is written here before the vendor is asked to create anything, with its whole
``LaunchBinding``: neither ``bound_at`` nor ``deadline_at`` can be derived again, and RunPod
replays a create only for an identical body. The deadline watchdog reads the open rows, so a
launcher that dies leaves enough behind to find and remove its workload.

This is not the control database and has no migration there. It is one owner-only (0600) file in
an owner-only (0700) directory, with its own ``PRAGMA user_version``. Every write is one durable
transaction under an exclusive lock on ``<path>.lock``, held only for that write: launchers and
the watchdog are different processes and share the file.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, is_dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .compute_vendor_money import parse_rate_usd
from .compute_vendors import STATE_TOKEN_RE, LaunchBinding, _Json, utc_text

if TYPE_CHECKING:
    from .compute_vendor_bridge import Settlement

LEDGER_SCHEMA_VERSION = 1
LOCK_WAIT_SECONDS = 10.0
MAX_SETTLEMENT_BYTES = 65536
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")

BOUND = "bound"  # recorded; whether the vendor created anything is not known yet
LAUNCHED = "launched"  # the vendor confirmed the workload ``external_id``
UNCERTAIN = "uncertain"  # a create or its rollback had an unknown effect
CLEANUP_PENDING = "cleanup_pending"  # it must go, and its removal is not proved yet
SETTLED = "settled"  # proved gone; closed for good
OPEN_STATES = frozenset({BOUND, LAUNCHED, UNCERTAIN, CLEANUP_PENDING})

_COLUMNS = (
    "token",
    "vendor_id",
    "binding",
    "state",
    "external_id",
    "receipt_digest",
    "quoted_rate_usd",
    "reason",
    "settlement",
    "created_at",
    "updated_at",
    "settled_at",
)


class LedgerError(ValueError):
    """The ledger cannot be used, or refuses a write (fixed text)."""


@dataclass(frozen=True)
class LedgerEntry(_Json):
    binding: LaunchBinding
    state: str
    external_id: str | None
    receipt_digest: str | None
    quoted_rate_usd: str | None  # per hour, as quoted; None when the launcher did not say
    reason: str | None  # why the workload had to go, as a closed word
    settlement: Mapping[str, Any] | None
    created_at: str
    updated_at: str
    settled_at: str | None

    @property
    def token(self) -> str:
        return self.binding.token

    @property
    def vendor_id(self) -> str:
        return self.binding.vendor_id


def encode_binding(binding: LaunchBinding) -> str:
    return json.dumps(binding.to_json(), sort_keys=True, separators=(",", ":"), allow_nan=False)


def decode_binding(text: str) -> LaunchBinding:
    """The binding exactly as it was, or LedgerError: a changed one must not be replayed."""
    binding = None
    try:
        binding = LaunchBinding(**json.loads(text))
    except (TypeError, ValueError, RecursionError):
        pass
    if binding is None or encode_binding(binding) != text:
        raise LedgerError("ledger_binding_corrupt")
    return binding


def _plain(value: Any) -> str:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return utc_text(value)
    raise TypeError("not a settlement value")


def _encode_settlement(settlement: Any) -> str:
    if is_dataclass(settlement) and not isinstance(settlement, type):
        settlement = asdict(settlement)
    text = None
    if isinstance(settlement, Mapping) and settlement:
        try:
            text = json.dumps(
                dict(settlement),
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
                default=_plain,
            )
        except (TypeError, ValueError, RecursionError):
            pass
    if text is None or len(text) > MAX_SETTLEMENT_BYTES:
        raise LedgerError("ledger_settlement_invalid")
    return text


def open_private_file(path: Path) -> int:
    """A descriptor of one owner-only (0600) regular file, created when it is missing."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError:
        raise LedgerError("ledger_file_unavailable") from None
    if not _is_private(os.fstat(fd)):
        os.close(fd)
        raise LedgerError("ledger_file_not_private")
    return fd


def _is_private(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o077
        and info.st_nlink == 1
    )


def _prepare_database(path: Path) -> None:
    """Create the file owner-only, or check the one that is there. An existing database is not
    opened here: closing a descriptor of it would drop the locks that another SQLite connection
    of this process holds."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        os.close(open_private_file(path))
        return
    if not _is_private(info):
        raise LedgerError("ledger_file_not_private")


def _private_path(path: str | os.PathLike[str]) -> Path:
    found = Path(path)
    if not found.is_absolute() or ".." in found.parts:
        raise LedgerError("ledger_path_not_absolute")
    try:
        info = found.parent.lstat()
    except OSError:
        raise LedgerError("ledger_directory_unavailable") from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise LedgerError("ledger_directory_not_private")
    return found


class LaunchLedger:
    """Open one per process and share it between threads, or open one per use."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        lock_wait_seconds: float = LOCK_WAIT_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.path = _private_path(path)
        self._now, self._sleep, self._clock = now, sleep, clock
        self._lock_wait_seconds = lock_wait_seconds
        self._threads = threading.RLock()
        self._lock_fd: int | None = open_private_file(Path(f"{self.path}.lock"))
        self._db: sqlite3.Connection = sqlite3.connect(":memory:")  # replaced under the lock
        try:
            with self._exclusive():
                _prepare_database(self.path)
                self._db.close()
                self._db = sqlite3.connect(
                    self.path,
                    timeout=lock_wait_seconds,
                    isolation_level=None,
                    check_same_thread=False,
                )
                self._open_schema()
        except sqlite3.Error:
            self.close()
            raise LedgerError("ledger_unreadable") from None
        except BaseException:
            self.close()
            raise

    def _open_schema(self) -> None:
        self._db.execute("PRAGMA trusted_schema=OFF")
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        tables = self._db.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
        # Judged before anything is written, so a refused file stays as it was.
        if version != LEDGER_SCHEMA_VERSION and (version != 0 or tables):
            raise LedgerError("ledger_schema_unsupported")
        # A rollback journal leaves no side files behind; EXTRA also syncs the directory.
        self._db.execute("PRAGMA journal_mode=DELETE")
        self._db.execute("PRAGMA synchronous=EXTRA")
        if version == 0:
            self._create()

    def _create(self) -> None:
        with self._transaction():
            self._db.execute(
                "CREATE TABLE launches (token TEXT PRIMARY KEY, vendor_id TEXT NOT NULL,"
                " binding TEXT NOT NULL, state TEXT NOT NULL, external_id TEXT,"
                " receipt_digest TEXT, quoted_rate_usd TEXT, reason TEXT, settlement TEXT,"
                " created_at TEXT NOT NULL, updated_at TEXT NOT NULL, settled_at TEXT)"
            )
            self._db.execute(f"PRAGMA user_version={LEDGER_SCHEMA_VERSION}")

    def close(self) -> None:
        with self._threads:
            self._db.close()
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None

    def __enter__(self) -> LaunchLedger:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # -- locking ---------------------------------------------------------------------------

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        with self._threads:
            if self._lock_fd is None:
                raise LedgerError("ledger_closed")
            until = self._clock() + self._lock_wait_seconds
            while True:
                try:
                    fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    pass
                if self._clock() >= until:
                    raise LedgerError("ledger_busy")
                self._sleep(0.05)
            try:
                yield
            finally:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    @contextmanager
    def _write(self) -> Iterator[None]:
        with self._exclusive(), self._transaction():
            yield

    # -- writes ----------------------------------------------------------------------------

    def record_binding(
        self,
        binding: LaunchBinding,
        *,
        external_id: str | None = None,
        receipt_digest: str | None = None,
        state: str = BOUND,
        quoted_rate_usd: str | None = None,
    ) -> LedgerEntry:
        """Record a launch before it is sent. Recording the same binding again is safe: values
        given fill in or advance the row, and the default state never takes it back. Another
        binding under the same token, or a launch already settled, is refused: replaying that
        one could start a second billed workload that nothing tracks."""
        encoded = encode_binding(binding)
        _check(state, external_id, receipt_digest, quoted_rate_usd, None)
        with self._write():
            row = self._row(binding.token)
            if row is None:
                moment = utc_text(self._now())
                self._db.execute(
                    "INSERT INTO launches (token, vendor_id, binding, state, external_id,"
                    " receipt_digest, quoted_rate_usd, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        binding.token,
                        binding.vendor_id,
                        encoded,
                        state,
                        external_id,
                        receipt_digest,
                        quoted_rate_usd,
                        moment,
                        moment,
                    ),
                )
            elif row["binding"] != encoded:
                raise LedgerError("ledger_binding_conflict")
            else:
                self._change(
                    row,
                    row["state"] if state == BOUND else state,
                    external_id=external_id,
                    receipt_digest=receipt_digest,
                    quoted_rate_usd=quoted_rate_usd,
                )
            return self._entry(self._row(binding.token))

    def update(
        self,
        token: str,
        state: str,
        external_id: str | None = None,
        receipt_digest: str | None = None,
        *,
        quoted_rate_usd: str | None = None,
        reason: str | None = None,
    ) -> LedgerEntry:
        """Move an open launch to another open state. None leaves a value as it is."""
        _check(state, external_id, receipt_digest, quoted_rate_usd, reason)
        with self._write():
            self._change(
                self._known(token),
                state,
                external_id=external_id,
                receipt_digest=receipt_digest,
                quoted_rate_usd=quoted_rate_usd,
                reason=reason,
            )
            return self._entry(self._row(token))

    def mark_settled(self, token: str, settlement: Settlement | Mapping[str, Any]) -> LedgerEntry:
        """Close a launch whose workload is proved gone. The first settlement stays: the same
        one again is accepted, another one is refused."""
        encoded = _encode_settlement(settlement)
        with self._write():
            row = self._known(token)
            if row["state"] == SETTLED:
                if row["settlement"] != encoded:
                    raise LedgerError("ledger_already_settled")
            else:
                moment = utc_text(self._now())
                self._db.execute(
                    "UPDATE launches SET state=?, settlement=?, settled_at=?, updated_at=?"
                    " WHERE token=?",
                    (SETTLED, encoded, moment, moment, token),
                )
            return self._entry(self._row(token))

    def _change(self, row: Mapping[str, Any], state: str, **values: str | None) -> None:
        if row["state"] == SETTLED:
            raise LedgerError("ledger_already_settled")
        wanted = values.get("external_id")
        if wanted is not None and row["external_id"] not in (None, wanted):
            raise LedgerError("ledger_external_id_conflict")
        changed = {
            name: value
            for name, value in {"state": state, **values}.items()
            if value is not None and value != row[name]
        }
        if not changed:
            return  # ``updated_at`` says when something was last learned
        changed["updated_at"] = utc_text(self._now())
        columns = ", ".join(f"{name}=?" for name in changed)
        self._db.execute(
            f"UPDATE launches SET {columns} WHERE token=?",  # noqa: S608 - fixed names
            (*changed.values(), row["token"]),
        )

    # -- reads -----------------------------------------------------------------------------

    def get(self, token: str) -> LedgerEntry | None:
        with self._threads:
            row = self._row(token)
            return None if row is None else self._entry(row)

    def list_open(self, *, on_corrupt: Callable[[str], None] | None = None) -> list[LedgerEntry]:
        """Every launch not settled, the earliest deadline first. A row that cannot be read is an
        error, or with ``on_corrupt`` is reported by token so that it does not hide the others."""
        return self._list("WHERE state<>?", (SETTLED,), on_corrupt)

    def list_all(self, *, on_corrupt: Callable[[str], None] | None = None) -> list[LedgerEntry]:
        return self._list("", (), on_corrupt)

    def _list(
        self, where: str, values: tuple[str, ...], on_corrupt: Callable[[str], None] | None
    ) -> list[LedgerEntry]:
        entries = []
        with self._threads:
            for row in self._select(where, values):
                try:
                    entries.append(self._entry(row))
                except LedgerError:
                    if on_corrupt is None:
                        raise
                    on_corrupt(str(row["token"]))
        return sorted(entries, key=lambda entry: (entry.binding.deadline_at, entry.token))

    def _select(self, where: str, values: tuple[str, ...]) -> list[dict[str, Any]]:
        rows = None
        try:
            rows = self._db.execute(
                f"SELECT {', '.join(_COLUMNS)} FROM launches {where}",  # noqa: S608 - fixed text
                values,
            ).fetchall()
        except sqlite3.Error:
            pass
        if rows is None:
            raise LedgerError("ledger_unreadable")
        return [dict(zip(_COLUMNS, row, strict=True)) for row in rows]

    def _row(self, token: str) -> dict[str, Any] | None:
        rows = self._select("WHERE token=?", (token,))
        return rows[0] if rows else None

    def _known(self, token: str) -> dict[str, Any]:
        row = self._row(token)
        if row is None:
            raise LedgerError("ledger_token_unknown")
        return row

    def _entry(self, row: Mapping[str, Any] | None) -> LedgerEntry:
        assert row is not None
        binding = decode_binding(row["binding"])
        if binding.token != row["token"] or binding.vendor_id != row["vendor_id"]:
            raise LedgerError("ledger_binding_corrupt")
        settlement = row["settlement"]
        if settlement is not None:
            try:
                settlement = json.loads(settlement)
            except ValueError:
                raise LedgerError("ledger_settlement_corrupt") from None
        return LedgerEntry(
            binding=binding,
            settlement=settlement,
            **{
                name: row[name]
                for name in _COLUMNS
                if name not in ("token", "vendor_id", "binding", "settlement")
            },
        )


def _check(
    state: str,
    external_id: str | None,
    receipt_digest: str | None,
    quoted_rate_usd: str | None,
    reason: str | None,
) -> None:
    if state not in OPEN_STATES:
        raise LedgerError("ledger_state_invalid")
    if external_id is not None and not (
        isinstance(external_id, str) and 0 < len(external_id) <= 128 and external_id.isprintable()
    ):
        raise LedgerError("ledger_external_id_invalid")
    if receipt_digest is not None and not (
        isinstance(receipt_digest, str) and _DIGEST_RE.fullmatch(receipt_digest)
    ):
        raise LedgerError("ledger_receipt_digest_invalid")
    if quoted_rate_usd is not None and (
        not isinstance(quoted_rate_usd, str) or parse_rate_usd(quoted_rate_usd) is None
    ):
        raise LedgerError("ledger_rate_invalid")
    if reason is not None and not STATE_TOKEN_RE.fullmatch(reason):
        raise LedgerError("ledger_reason_invalid")
