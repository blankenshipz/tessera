"""Per-thread reuse of SQLite connections to one control database.

A new SQLite connection parses the whole schema on its first statement: 12-15 ms of CPU for the
control database, paid by every connection a request opens. ``checkout`` hands out a connection
the same thread opened earlier, with its parsed schema, and otherwise opens one. Nothing read
from the database is kept here: SQLite re-validates its pages and schema at the start of every
read transaction, so a reused connection sees the same committed state a new one would. An idle
connection gives its page cache back; its schema and Python's prepared statements stay.

Each checkout is a new ``Lease`` that behaves like a fresh ``sqlite3.Connection``. Closing it
closes its cursors, rolls back an open transaction and returns the connection, but only if it is
known to be clean. Anything that may leave a mark on the connection (a PRAGMA that is not a plain
read, ATTACH, DDL, a registered function or hook, a database error, also one while rows are
fetched) makes the close a real one. An ``IntegrityError`` does not: it only refuses a statement.

One difference from a new connection remains: the SQL functions ``last_insert_rowid()``,
``changes()`` and ``total_changes()`` may still answer for an earlier lease until this one writes.
Use ``Cursor.lastrowid``, ``Cursor.rowcount`` and ``Lease.total_changes``, or ask right after the
write.

Not reused at all: a database file that did not exist before the open, a database with a
``-wal`` file (an open WAL connection holds a shared lock, and the last close checkpoints), and a
connection from a replaced ``sqlite3.connect`` that returns another class.

Nested reads. In rollback-journal mode a thread that holds a read snapshot (``BEGIN`` and a read)
must not start a read on a second connection: a writer about to commit lets no new reader in and
waits for the snapshot to end, and the snapshot would wait for the nested read, until the lock
wait runs out. So a nested plain read, or a nested deferred transaction of plain reads, runs on
the connection that holds the snapshot. It sees what its own connection would: nobody can commit
while the snapshot holds its shared lock, so the snapshot *is* the committed state, credentials
and revocations included. That is not so in WAL mode, where nested reads are never joined, nor
once the outer transaction wrote, which ends the sharing. Everything else a nested caller runs
goes to a connection of its own, opened when first needed. A nested SELECT outside a transaction
must be read to its end before the outer transaction ends or writes: that closes its cursor, and
fetching the remaining rows raises ``ProgrammingError``.
"""

from __future__ import annotations

import atexit
import os
import re
import sqlite3
import threading
import weakref
from collections import OrderedDict
from collections.abc import Callable, Hashable
from contextlib import suppress
from typing import Any

# Idle connections only; connections in use are bounded by their callers, as before.
MAX_IDLE_PER_THREAD = 3
MAX_IDLE_TOTAL = 64

# Statements that leave nothing behind on a connection once its transaction has ended.
_CLEAN_SQL = re.compile(
    r"\s*(?:(?:SELECT|INSERT|UPDATE|DELETE|REPLACE|WITH|VALUES|EXPLAIN"
    r"|BEGIN|COMMIT|END|ROLLBACK|SAVEPOINT|RELEASE)\b"
    r"|PRAGMA\s+(?:database_list|table_info|table_xinfo|index_list|index_info|index_xinfo"
    r"|foreign_key_list|page_count|freelist_count)\b)",
    re.IGNORECASE,
)

# These answer from the journal mode the connection saw at its last read, and do not read again.
_JOURNAL_SQL = re.compile(r"\s*PRAGMA\s+(?:\w+\.)?(?:journal_mode|wal_checkpoint)\b", re.IGNORECASE)

# A deferred transaction: it takes no lock before its first read.
_BEGIN_SQL = re.compile(r"\s*BEGIN(?:\s+DEFERRED)?(?:\s+TRANSACTION)?\s*;?\s*$", re.IGNORECASE)
_END_SQL = re.compile(
    r"\s*(?:COMMIT|END|ROLLBACK)(?:\s+TRANSACTION)?\s*;?\s*$",
    re.IGNORECASE,
)
_READ_SQL = re.compile(r"\s*(?:SELECT|VALUES|WITH|EXPLAIN|PRAGMA)\b", re.IGNORECASE)
# A WITH statement that writes, or a question about the asking connection itself.
_NOT_SHARED_SQL = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|REPLACE\s+INTO|changes|total_changes|last_insert_rowid)\b",
    re.IGNORECASE,
)


def _is_read(sql: str) -> bool:
    """Whether a statement ``_CLEAN_SQL`` accepts reads the database and nothing else. A word in
    a literal may make this False, which only costs the nested read its sharing."""
    return bool(_READ_SQL.match(sql)) and not _NOT_SHARED_SQL.search(sql)


_Identity = tuple[int, int, int, int, int]


def _identity(path: str) -> _Identity | None:
    """The file a fresh open of ``path`` would reach, with what decides if it may be opened.

    An idle connection keeps its file open, so the inode number cannot be given to a new file."""
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid)


class _Entry:
    __slots__ = ("raw", "key", "path", "identity", "wait_ms", "row_factory", "text_factory")

    def __init__(self, raw, key, path, identity, wait_ms):
        self.raw: sqlite3.Connection = raw
        self.key = key
        self.path: str = path
        self.identity: _Identity = identity
        self.wait_ms: int = wait_ms
        self.row_factory = raw.row_factory
        self.text_factory = raw.text_factory


class _Owner:
    """One thread's claim on its idle connections; dropped when the thread exits."""

    def __init__(self, pool: _Pool):
        self._pool = pool

    def __del__(self):
        with suppress(Exception):
            self._pool.drop_owner(id(self))


class _Pool:
    def __init__(self) -> None:
        self._local = threading.local()
        # Re-entrant because ``_Owner.__del__`` may run wherever its thread state is released.
        self._lock = threading.RLock()
        # id(entry) -> (owner id, entry), least recently used first.
        self._idle: OrderedDict[int, tuple[int, _Entry]] = OrderedDict()
        self._inherited: list[Any] = []
        self.generation = 0

    def _owner(self) -> int:
        owner = getattr(self._local, "owner", None)
        if owner is None:
            owner = self._local.owner = _Owner(self)
        return id(owner)

    def snapshots(self) -> weakref.WeakSet[Lease]:
        """This thread's leases that began a deferred transaction."""
        found = getattr(self._local, "snapshots", None)
        if found is None:
            found = self._local.snapshots = weakref.WeakSet()
        return found

    def take(self, key: Hashable, identity: _Identity) -> _Entry | None:
        owner, found, stale = self._owner(), None, []
        with self._lock:
            for token, (held_by, entry) in reversed(list(self._idle.items())):
                if entry.key != key:
                    continue
                if entry.identity != identity:  # replaced file: no thread may use it again
                    stale.append(self._idle.pop(token)[1])
                elif found is None and held_by == owner:
                    found = self._idle.pop(token)[1]
        _close_all(stale)
        return found

    def forget(self, key: Hashable) -> None:
        """Drop every idle connection for ``key``: its file is gone."""
        with self._lock:
            tokens = [token for token, (_, entry) in self._idle.items() if entry.key == key]
            stale = [self._idle.pop(token)[1] for token in tokens]
        _close_all(stale)

    def put(self, entry: _Entry) -> None:
        owner, evicted = self._owner(), []
        with self._lock:
            self._idle[id(entry)] = (owner, entry)
            mine = [token for token, (held_by, _) in self._idle.items() if held_by == owner]
            for token in mine[:-MAX_IDLE_PER_THREAD]:
                evicted.append(self._idle.pop(token)[1])
            while len(self._idle) > MAX_IDLE_TOTAL:
                evicted.append(self._idle.popitem(last=False)[1][1])
        _close_all(evicted)

    def drop_owner(self, owner: int) -> None:
        with self._lock:
            tokens = [token for token, (held_by, _) in self._idle.items() if held_by == owner]
            dropped = [self._idle.pop(token)[1] for token in tokens]
        _close_all(dropped)

    def clear(self) -> None:
        with self._lock:
            dropped = [entry for _, entry in self._idle.values()]
            self._idle.clear()
        _close_all(dropped)

    def idle_count(self) -> int:
        with self._lock:
            return len(self._idle)

    def after_fork_in_child(self) -> None:
        """Never use or close the parent's connections; keep them referenced so that no
        deallocation closes them either. The parent's lock may be held by a lost thread."""
        self._inherited.append(self._idle)
        self._idle = OrderedDict()
        self._lock = threading.RLock()
        self.generation += 1


def _close_all(entries: list[_Entry]) -> None:
    for entry in entries:
        with suppress(sqlite3.Error):
            entry.raw.close()


_pool = _Pool()
idle_count = _pool.idle_count
close_idle = _pool.clear
atexit.register(_pool.clear)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_pool.after_fork_in_child)


class _Cursor(sqlite3.Cursor):
    """A cursor that reports to its lease, and is closed with it: a half-read SELECT would
    otherwise keep its shared lock on the database after the connection was given back."""

    _lease: Lease
    _on: sqlite3.Connection

    @property
    def connection(self):
        return self._lease

    def _bind(self, raw: sqlite3.Connection) -> None:
        """Start over as an unused cursor of ``raw``."""
        row_factory = self.row_factory
        super().__init__(raw)
        self.row_factory = row_factory
        self._on = raw

    def execute(self, sql, parameters=(), /):
        lease = self._lease
        raw, run = lease._route(sql)
        if raw is not self._on or not run:
            self._bind(raw)
        lease._track(self)
        if not run:
            return self
        try:
            super().execute(sql, parameters)
        except sqlite3.Error as error:
            lease._failed(error, raw)
            raise
        lease._ran(raw, sql)
        return self

    def executemany(self, sql, parameters, /):
        self._own(sql)
        try:
            return super().executemany(sql, parameters)
        except sqlite3.Error as error:
            self._lease._failed(error)
            raise

    def executescript(self, sql_script, /):
        self._own(None)
        return super().executescript(sql_script)

    # SQLite computes rows as they are fetched, so a database error may first show up here.

    def _fetch(self, fetch: Callable[..., Any], *args, **kwargs) -> Any:
        try:
            return fetch(*args, **kwargs)
        except sqlite3.Error as error:
            self._lease._failed(error, self._on)
            raise

    def fetchone(self):
        return self._fetch(super().fetchone)

    def fetchmany(self, *args, **kwargs):
        return self._fetch(super().fetchmany, *args, **kwargs)

    def fetchall(self):
        return self._fetch(super().fetchall)

    def __next__(self):
        return self._fetch(super().__next__)

    def __iter__(self):
        # A generator, because a Python ``__next__`` per row would slow down long scans.
        step = super().__next__
        try:
            while True:
                try:
                    row = step()
                except StopIteration:
                    return
                yield row
        except sqlite3.Error as error:
            self._lease._failed(error, self._on)
            raise

    def _own(self, sql: Any) -> None:
        lease = self._lease
        raw = lease._taint() if sql is None else lease._before(sql)
        lease._end_snapshot()
        if raw is not self._on:
            self._bind(raw)


# The state of a lease's own deferred transaction, as far as nested reads may share it.
_NONE, _BEGUN, _HELD = 0, 1, 2


class Lease:
    """One caller's use of a reusable connection, with the interface of ``sqlite3.Connection``.

    Methods not defined here go to the real connection and make the close a real one.

    ``_raw`` is the lease's own connection, None until it is needed. ``_host`` is the lease whose
    snapshot this one's transaction reads through, if it does."""

    __slots__ = (
        "_raw",
        "_entry",
        "_key",
        "_identity",
        "_acquire",
        "_defaults",
        "_row_factory",
        "_text_factory",
        "_closed",
        "_clean",
        "_cursors",
        "_thread",
        "_generation",
        "_changes",
        "_snapshot",
        "_host",
        "_guests",
        "__weakref__",
    )

    def __init__(self, key, identity, acquire, defaults):
        self._raw: sqlite3.Connection | None = None
        self._entry: _Entry | None = None
        self._key: Hashable = key
        self._identity: _Identity = identity
        self._acquire = acquire
        self._defaults = defaults
        self._row_factory, self._text_factory = defaults
        self._closed = False
        self._clean = True
        self._cursors: weakref.WeakSet[_Cursor] = weakref.WeakSet()
        self._thread = threading.get_ident()
        self._generation = _pool.generation
        self._changes = 0
        self._snapshot = _NONE
        self._host: Lease | None = None
        self._guests: weakref.WeakSet[_Cursor | Lease] = weakref.WeakSet()

    @property
    def __class__(self):
        # isinstance(lease, sqlite3.Connection) holds, but type(lease) is still Lease. Code that
        # compares the type, such as SQLiteInvocationGate in tessera_mcp, refuses a lease; it
        # needs a real connection, or its check settled, before it is given a control connection.
        return sqlite3.Connection

    def _adopt(self, entry: _Entry, clean: bool) -> None:
        self._entry, self._raw = entry, entry.raw
        self._clean = self._clean and clean
        self._changes = entry.raw.total_changes
        entry.raw.row_factory = self._row_factory
        entry.raw.text_factory = self._text_factory

    def _check(self) -> None:
        if threading.get_ident() != self._thread:
            # The same refusal as check_same_thread, which the real connection has off so that
            # an idle one can be closed by whichever thread evicts it.
            raise sqlite3.ProgrammingError(
                "SQLite objects created in a thread can only be used in that same thread."
            )
        if self._closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")

    def _use(self) -> sqlite3.Connection:
        """The lease's own connection, in the transaction the caller believes it is in."""
        self._check()
        if self._raw is None:
            raw, entry, clean = self._acquire()
            if entry is None:
                raw.close()
                raise sqlite3.OperationalError("The control database connection was replaced.")
            self._adopt(entry, clean)
        raw = self._raw
        assert raw is not None
        if self._host is not None:
            # Pinned while the host still holds its lock, this is the same committed state.
            # Without a lock wait: a writer in the way is itself waiting for the host to end.
            self._shared()
            assert self._entry is not None
            raw.execute("PRAGMA busy_timeout = 0").close()
            try:
                raw.execute("BEGIN")
                raw.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchall()
            except BaseException:
                self._clean = False
                raw.rollback()
                raise
            finally:
                raw.execute(f"PRAGMA busy_timeout = {self._entry.wait_ms}").close()
            self._leave()
        return raw

    def _shared(self) -> sqlite3.Connection:
        """The host's connection, if its snapshot is still the one that was joined."""
        host = self._host
        assert host is not None
        if host._closed or self not in host._guests or not host._raw.in_transaction:
            raise sqlite3.OperationalError("The shared read snapshot has ended.")
        return host._raw

    def _leave(self) -> None:
        host, self._host = self._host, None
        if host is not None:
            host._guests.discard(self)

    def _end_snapshot(self) -> None:
        """Before this lease's transaction ends or writes: no nested read may still use it."""
        if self._snapshot == _NONE:
            return
        self._snapshot = _NONE
        _pool.snapshots().discard(self)
        guests = list(self._guests)
        for guest in guests:
            if isinstance(guest, _Cursor):
                guest.close()
            else:
                # Callers nest, so this is rare. A guest that cannot move to a connection of
                # its own gets an error from its next read, never another state.
                with suppress(sqlite3.Error):
                    guest._use()
        self._guests.clear()

    def _taint(self) -> sqlite3.Connection:
        raw = self._use()
        self._end_snapshot()
        self._clean = False
        return raw

    def _before(self, sql: Any) -> sqlite3.Connection:
        """The lease's own connection, about to run ``sql``."""
        raw = self._use()
        if self._clean and not (isinstance(sql, str) and _CLEAN_SQL.match(sql)):
            self._taint()
            if isinstance(sql, str) and _JOURNAL_SQL.match(sql) and not raw.in_transaction:
                # Another process may have switched the file since; a read notices. A new
                # connection reads here too, to load the schema, with the same lock wait.
                raw.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchall()
        return raw

    def _route(self, sql: Any) -> tuple[sqlite3.Connection, bool]:
        """The connection for ``sql``, and False if there is nothing to run on it because it
        only begins or ends a transaction inside another lease's snapshot."""
        self._check()
        if not (isinstance(sql, str) and _CLEAN_SQL.match(sql)):
            return self._before(sql), True
        if self._host is not None:
            if _is_read(sql):
                return self._shared(), True
            if _END_SQL.match(sql):
                raw = self._host._raw
                self._leave()
                return raw, False
            if _BEGIN_SQL.match(sql):
                raise sqlite3.OperationalError("cannot start a transaction within a transaction")
            return self._use(), True
        if self._raw is not None and self._raw.in_transaction:
            if self._snapshot != _NONE and not _is_read(sql):
                self._end_snapshot()
            return self._raw, True
        if self._clean and self._text_factory is self._defaults[1]:
            begins = _BEGIN_SQL.match(sql)
            if begins or _is_read(sql):
                host = _snapshot_holder(self._key, self._identity)
                if host is not None:
                    if begins:
                        self._host = host
                        host._guests.add(self)
                    return host._raw, not begins
        return self._use(), True

    def _track(self, cursor: _Cursor) -> None:
        if cursor._on is not self._raw:
            for host in _pool.snapshots():
                if host._raw is cursor._on:
                    host._guests.add(cursor)

    def _ran(self, raw: sqlite3.Connection, sql: Any) -> None:
        if raw is not self._raw:
            return
        if self._snapshot == _BEGUN:
            self._snapshot = _HELD
        elif self._snapshot == _NONE and self._clean and _BEGIN_SQL.match(sql):
            self._snapshot = _BEGUN
            _pool.snapshots().add(self)

    def _failed(self, error: sqlite3.Error, raw: sqlite3.Connection | None = None) -> None:
        if isinstance(error, sqlite3.IntegrityError):
            return
        self._clean = False
        for host in _pool.snapshots():
            if host._raw is raw:
                host._clean = False

    def cursor(self, factory=None):
        if factory is not None:
            return self._taint().cursor(factory)
        self._check()
        raw = self._raw
        if raw is None:
            host = self._host or _snapshot_holder(self._key, self._identity)
            raw = self._use() if host is None or host._raw is None else host._raw
        cursor = raw.cursor(_Cursor)
        cursor.row_factory = self._row_factory
        cursor._lease, cursor._on = self, raw
        self._cursors.add(cursor)
        return cursor

    def execute(self, sql, parameters=(), /):
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql, parameters, /):
        return self.cursor().executemany(sql, parameters)

    def executescript(self, sql_script, /):
        return self.cursor().executescript(sql_script)

    def _finish(self, end: Callable[[sqlite3.Connection], Any]) -> Any:
        self._check()
        if self._host is not None:
            self._leave()
        elif self._raw is not None:
            self._end_snapshot()
            try:
                return end(self._raw)
            except sqlite3.Error as error:
                self._failed(error)
                raise
        return None

    def commit(self) -> None:
        self._finish(lambda raw: raw.commit())

    def rollback(self) -> None:
        self._finish(lambda raw: raw.rollback())

    def __enter__(self):
        self._check()
        return self

    def __exit__(self, *details):
        return bool(self._finish(lambda raw: raw.__exit__(*details)))

    @property
    def in_transaction(self) -> bool:
        self._check()
        return self._host is not None or (self._raw is not None and self._raw.in_transaction)

    @property
    def total_changes(self) -> int:
        self._check()
        return 0 if self._raw is None else self._raw.total_changes - self._changes

    @property
    def row_factory(self):
        self._check()
        return self._row_factory

    @row_factory.setter
    def row_factory(self, value) -> None:
        self._check()
        self._row_factory = value
        if self._raw is not None:
            self._raw.row_factory = value

    @property
    def text_factory(self):
        self._check()
        return self._text_factory

    @text_factory.setter
    def text_factory(self, value) -> None:
        # Rows are decoded with the setting of the connection they are read on.
        raw = self._use()
        self._end_snapshot()
        self._text_factory = raw.text_factory = value

    @property
    def isolation_level(self):
        return self._use().isolation_level

    @isolation_level.setter
    def isolation_level(self, value) -> None:
        self._taint().isolation_level = value

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(self._taint(), name)

    def close(self) -> None:
        if threading.get_ident() != self._thread:
            self._check()  # raises
        if self._closed:
            return
        kept = False
        try:
            self._leave()
            self._end_snapshot()
            for cursor in list(self._cursors):
                cursor.close()
            kept = (
                self._raw is not None
                and self._clean
                and self._generation == _pool.generation
                and self._reset(self._raw)
            )
        finally:
            self._closed = True
            raw, self._raw = self._raw, None
            if raw is not None and not kept:
                raw.close()
        if kept:
            _pool.put(self._entry)

    def _reset(self, raw: sqlite3.Connection) -> bool:
        entry = self._entry
        assert entry is not None
        try:
            if raw.in_transaction:
                raw.rollback()
            raw.row_factory = entry.row_factory
            raw.text_factory = entry.text_factory
            if (
                raw.in_transaction
                or os.path.exists(entry.path + "-wal")
                or _identity(entry.path) != entry.identity
            ):
                return False
            # Frees the page cache, up to 2 MiB, and keeps the parsed schema. Takes no lock.
            raw.execute("PRAGMA shrink_memory").close()
        except sqlite3.Error:
            return False
        return True

    def __del__(self):
        # Never closed: really close it, so its descriptor does not wait for a cyclic collection.
        raw = getattr(self, "_raw", None)
        if raw is not None and self._generation == _pool.generation:
            with suppress(Exception):
                raw.close()


def _snapshot_holder(key: Hashable, identity: _Identity) -> Lease | None:
    """This thread's lease, if any, whose open snapshot is the committed state of the database."""
    for lease in _pool.snapshots():
        if (
            lease._snapshot == _HELD
            and lease._key == key
            and lease._identity == identity
            and lease._generation == _pool.generation
            and lease._raw is not None
            and lease._raw.in_transaction
            # Rows are decoded by the connection they are read on.
            and lease._text_factory is lease._defaults[1]
            # In WAL mode others commit while a snapshot is open. The file cannot be switched
            # to it while the snapshot holds its lock.
            and not os.path.exists(key[0] + "-wal")  # type: ignore[index]
        ):
            return lease
    return None


def checkout(
    database_path: os.PathLike[str] | str,
    kind: str,
    wait_seconds: float,
    opener: Callable[[bool], sqlite3.Connection],
) -> sqlite3.Connection:
    """A connection to ``database_path`` with a lock wait of ``wait_seconds``.

    ``opener`` opens and configures a new one, given the ``check_same_thread`` to use (a lease
    does that check itself); its errors reach the caller.
    ``kind`` separates connections that ``opener`` configures differently."""
    path = os.path.abspath(database_path)
    # A replaced ``sqlite3.connect`` must see its own opens, never an earlier connection.
    key = (path, kind, sqlite3.connect)
    wait_ms = int(wait_seconds * 1000)
    identity = _identity(path)
    if identity is None:
        _pool.forget(key)
        return opener(True)

    def acquire() -> tuple[sqlite3.Connection, _Entry | None, bool]:
        return _acquire(path, key, identity, wait_ms, opener)

    holder = _snapshot_holder(key, identity)
    if holder is not None:  # opening one could already wait for a lock, so only if needed
        return Lease(key, identity, acquire, holder._defaults)  # type: ignore[return-value]
    raw, entry, clean = acquire()
    if entry is None:
        return raw
    lease = Lease(key, identity, acquire, (entry.row_factory, entry.text_factory))
    lease._adopt(entry, clean)
    return lease  # type: ignore[return-value]


def _acquire(
    path: str,
    key: Hashable,
    identity: _Identity,
    wait_ms: int,
    opener: Callable[[bool], sqlite3.Connection],
) -> tuple[sqlite3.Connection, _Entry | None, bool]:
    """A reused or new connection, its entry unless it is of another class, and whether it is
    known to be on the file ``identity``."""
    entry = _pool.take(key, identity)
    if entry is not None:
        try:
            if entry.wait_ms != wait_ms:
                entry.raw.execute(f"PRAGMA busy_timeout = {wait_ms}").close()
                entry.wait_ms = wait_ms
            return entry.raw, entry, True
        except sqlite3.Error:
            _close_all([entry])
    raw = opener(False)
    if type(raw) is not sqlite3.Connection:
        return raw, None, False
    # If the file was replaced during the open it is unknown which one this is.
    return raw, _Entry(raw, key, path, identity, wait_ms), _identity(path) == identity
