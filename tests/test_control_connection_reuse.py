"""Control connections are reused per thread and stay indistinguishable from new ones."""

from __future__ import annotations

import gc
import os
import shutil
import sqlite3
import threading
import time
from contextlib import closing

import pytest

from tessera_control import connection_reuse
from tessera_control.deployment import backend_status
from tessera_control.store import (
    CONTROL_BUSY_TIMEOUT_SECONDS,
    Store,
    _connect,
    _connected,
    bounded_lock_wait,
    initialize_state,
)


@pytest.fixture(autouse=True)
def no_idle_connections():
    connection_reuse.close_idle()
    yield
    connection_reuse.close_idle()


@pytest.fixture
def state(tmp_path):
    initialize_state(tmp_path / "state")
    return tmp_path / "state"


@pytest.fixture
def db(state):
    return state / "tessera.sqlite3"


@pytest.fixture
def opens(monkeypatch):
    made, real = [], sqlite3.connect

    def connect(*args, **kwargs):
        if args[0] != ":memory:":
            made.append(str(args[0]))
        return real(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    return made


def name(connection):
    return connection.execute("SELECT name FROM organizations").fetchone()[0]


def pragma(connection, setting):
    return connection.execute(f"PRAGMA {setting}").fetchone()[0]


def descriptors(path):
    found = 0
    for fd in os.listdir("/proc/self/fd"):
        try:
            found += os.readlink(f"/proc/self/fd/{fd}").startswith(str(path))
        except OSError:
            pass
    return found


def test_store_and_probe_reuse_their_connections(state, opens):
    token = next(state.glob("*header*")).read_text().split()[-1]
    store = Store(state)
    for _ in range(5):
        store.authenticate(token)
        assert backend_status(state)["status"] == "ready"
    assert len(opens) == 2  # one read-write, one read-only


def test_revocation_is_seen_by_a_reused_connection(state, db):
    token = next(state.glob("*header*")).read_text().split()[-1]
    store = Store(state)
    store.authenticate(token)
    with closing(sqlite3.connect(db)) as other, other:
        other.execute("UPDATE credentials SET revoked_at='2020-01-01T00:00:00Z'")
    with pytest.raises(Exception, match="Unauthorized"):
        store.authenticate(token)


def test_probe_sees_committed_changes_and_a_missing_file(state, db):
    assert backend_status(state)["status"] == "ready"
    with closing(sqlite3.connect(db)) as other, other:
        other.execute("UPDATE control_recovery SET state='held_restore'")
    assert backend_status(state)["reason"] == "recovery_hold"
    db.rename(state / "moved")
    assert backend_status(state)["reason"] == "state_unavailable"
    shutil.copy(state / "moved", db)
    assert backend_status(state)["reason"] == "recovery_hold"
    assert descriptors(state / "moved") == 0  # the old file is let go at the next open


def test_nested_connections_are_separate(db, opens):
    with closing(_connect(db)) as first, closing(_connect(db)) as second:
        first.execute("BEGIN IMMEDIATE")
        first.execute("UPDATE organizations SET name='inner'")
        assert name(second) != "inner"
        first.execute("ROLLBACK")
    assert len(opens) == 2


def test_open_transaction_and_half_read_cursor_end_at_close(db, opens):
    connection = _connect(db)
    before = name(connection)
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("UPDATE organizations SET name='left open'")
    cursor = connection.execute("SELECT name FROM sqlite_schema")
    cursor.fetchone()
    connection.close()
    connection.close()  # harmless twice, as before
    with pytest.raises(sqlite3.ProgrammingError):
        cursor.fetchone()
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("SELECT 1")
    with closing(_connect(db)) as again:
        assert not again.in_transaction
        assert again.total_changes == 0
        assert name(again) == before
    assert len(opens) == 1
    with closing(sqlite3.connect(db, timeout=0, isolation_level=None)) as other:
        other.execute("BEGIN EXCLUSIVE")  # no lock was left behind


def test_exception_rolls_back_and_success_commits(db):
    with pytest.raises(RuntimeError), _connected(db) as connection:
        connection.execute("BEGIN")
        connection.execute("UPDATE organizations SET name='failed'")
        raise RuntimeError
    with _connected(db) as connection:
        assert name(connection) != "failed"
        connection.execute("BEGIN")
        connection.execute("UPDATE organizations SET name='kept'")
    with _connected(db) as connection:
        assert name(connection) == "kept"


@pytest.mark.parametrize(
    "change",
    [
        lambda c: c.execute("PRAGMA query_only = ON"),
        lambda c: c.execute("PRAGMA foreign_keys = OFF"),
        lambda c: c.execute("CREATE TEMP TABLE left_over (x)"),
        lambda c: c.execute("/* hidden */ ATTACH ':memory:' AS extra"),
        lambda c: c.cursor().execute("ATTACH ':memory:' AS extra"),
        lambda c: c.executescript("CREATE TEMP TABLE left_over (x)"),
        lambda c: c.create_function("f", 0, lambda: 1),
        lambda c: c.set_trace_callback(print),
        lambda c: setattr(c, "isolation_level", "DEFERRED"),
    ],
)
def test_a_marked_connection_is_not_reused(db, opens, change):
    with closing(_connect(db)) as connection:
        change(connection)
    assert connection_reuse.idle_count() == 0
    with closing(_connect(db)) as connection:
        assert pragma(connection, "foreign_keys") == 1
        assert pragma(connection, "query_only") == 0
        assert connection.isolation_level is None
    assert len(opens) == 2


def test_row_factory_is_reset(db, opens):
    with closing(_connect(db)) as connection:
        connection.row_factory = None
    with closing(_connect(db)) as connection:
        assert connection.row_factory is sqlite3.Row
    assert len(opens) == 1


def test_bounded_lock_wait_applies_to_a_reused_connection(db, opens):
    _connect(db).close()
    with closing(sqlite3.connect(db, isolation_level=None)) as holder:
        holder.execute("BEGIN EXCLUSIVE")
        with bounded_lock_wait(0.05), closing(_connect(db)) as connection:
            # Raises at once rather than after the default wait.
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                name(connection)
        holder.execute("ROLLBACK")
    with bounded_lock_wait(0.05):
        with closing(_connect(db)) as connection:
            name(connection)
    with closing(_connect(db)) as connection:
        assert pragma(connection, "busy_timeout") == int(CONTROL_BUSY_TIMEOUT_SECONDS * 1000)
    assert len([path for path in opens if path == str(db)]) == 3  # holder, first, after the error


def test_replaced_file_is_seen(db, tmp_path, opens):
    copy = tmp_path / "copy"
    shutil.copy(db, copy)
    with closing(sqlite3.connect(copy)) as other, other:
        other.execute("UPDATE organizations SET name='restored'")
    with closing(_connect(db)) as connection:
        assert name(connection) != "restored"
    os.replace(copy, db)
    with closing(_connect(db)) as connection:
        assert name(connection) == "restored"
    db.unlink()
    with closing(_connect(db)) as connection, pytest.raises(sqlite3.OperationalError):
        name(connection)  # a new, empty database, as a fresh open makes


def test_wal_database_is_not_kept_open(db):
    with closing(sqlite3.connect(db)) as other:
        other.execute("PRAGMA journal_mode=WAL")
    with closing(_connect(db)) as connection:
        name(connection)
    assert connection_reuse.idle_count() == 0
    assert not os.path.exists(f"{db}-wal")


def test_switched_journal_mode_is_reported_by_a_reused_connection(db):
    with closing(_connect(db)) as connection:
        name(connection)
    with closing(sqlite3.connect(db)) as other:
        other.execute("PRAGMA journal_mode=WAL")
    with closing(_connect(db)) as connection:
        assert pragma(connection, "journal_mode") == "wal"


def test_other_thread_is_refused(db):
    refused = []

    def use(connection):
        for call in (lambda: connection.execute("SELECT 1"), connection.close):
            try:
                call()
            except sqlite3.ProgrammingError:
                refused.append(True)

    with closing(_connect(db)) as connection:
        thread = threading.Thread(target=use, args=(connection,))
        thread.start()
        thread.join()
        assert refused == [True, True]
        name(connection)


def test_idle_connections_are_bounded_and_end_with_their_thread(db, monkeypatch):
    held = [_connect(db) for _ in range(8)]
    for connection in held:
        connection.close()
    assert descriptors(db) == connection_reuse.MAX_IDLE_PER_THREAD
    connection_reuse.close_idle()

    monkeypatch.setattr(connection_reuse, "MAX_IDLE_TOTAL", 4)
    used, leave = threading.Barrier(11), threading.Event()

    def work():
        with closing(_connect(db)) as connection:
            name(connection)
        used.wait(30)
        leave.wait(30)

    threads = [threading.Thread(target=work) for _ in range(10)]
    for thread in threads:
        thread.start()
    used.wait(30)
    assert connection_reuse.idle_count() == descriptors(db) == 4
    leave.set()
    for thread in threads:
        thread.join()
    gc.collect()
    assert connection_reuse.idle_count() == descriptors(db) == 0


def test_unclosed_connection_releases_its_descriptor(db):
    connection = _connect(db)
    name(connection)
    del connection
    assert descriptors(db) == 0


def test_forked_child_opens_its_own(db):
    _connect(db).close()
    assert connection_reuse.idle_count() == 1
    child = os.fork()
    if child == 0:
        code = 1
        try:
            fresh = connection_reuse.idle_count() == 0
            with closing(_connect(db)) as connection:
                name(connection)
            code = 0 if fresh and descriptors(db) == 2 else 2
        finally:
            os._exit(code)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 0
    assert connection_reuse.idle_count() == 1


# SQLite computes the rows one by one; the last one fails.
LATE_ERROR = (
    "SELECT abs(x) FROM (SELECT 1 AS x UNION ALL SELECT 2 UNION ALL SELECT 3"
    " UNION ALL SELECT -9223372036854775808)"
)


def step_all(cursor):
    while True:
        next(cursor)


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize(
    "fetch",
    [
        lambda cursor: [cursor.fetchone() for _ in range(5)],
        lambda cursor: cursor.fetchmany(size=5),
        lambda cursor: cursor.fetchall(),
        lambda cursor: list(cursor),
        step_all,
    ],
    ids=["fetchone", "fetchmany", "fetchall", "iteration", "next"],
)
def test_an_error_while_fetching_retires_the_connection(db, opens, fetch, shared):
    with closing(_connect(db)) as outer:
        if shared:
            outer.execute("BEGIN")
            name(outer)
        with closing(_connect(db)) if shared else closing(outer) as connection:
            cursor = connection.execute(LATE_ERROR)
            assert (cursor._on is outer._raw) and len(opens) == 1
            with pytest.raises(sqlite3.OperationalError, match="overflow"):
                fetch(cursor)
        if shared:
            name(outer)  # its snapshot goes on
    assert connection_reuse.idle_count() == 0


def test_a_failed_commit_retires_the_connection(db):
    with closing(_connect(db)) as connection, closing(sqlite3.connect(db)) as reader:
        connection._raw.execute("PRAGMA busy_timeout = 0")
        reader.execute("BEGIN")
        name(reader)
        connection.execute("BEGIN")
        connection.execute("UPDATE organizations SET name='never'")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            connection.commit()
    assert connection_reuse.idle_count() == 0


def test_fetching_works_as_on_a_plain_cursor(db):
    with closing(_connect(db)) as connection:
        connection.row_factory = None
        rows = "SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL SELECT 4"
        cursor = connection.execute(rows)
        for row in cursor:
            assert row == (1,)
            break
        assert next(cursor) == (2,)
        assert cursor.fetchmany() == [(3,)]
        assert list(cursor) == [(4,)]
        assert cursor.fetchone() is None and cursor.fetchall() == [] == list(cursor)
        with pytest.raises(StopIteration):
            next(cursor)
    assert connection_reuse.idle_count() == 1


def test_an_idle_connection_keeps_its_parsed_schema(db):
    with closing(_connect(db)) as connection:
        name(connection)
        idle = connection._raw
    explain = "EXPLAIN SELECT id FROM organizations"  # needs the schema, but runs nothing
    with closing(sqlite3.connect(db, isolation_level=None)) as holder:
        holder.execute("BEGIN EXCLUSIVE")
        with closing(sqlite3.connect(db, timeout=0)) as fresh:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                fresh.execute(explain)
        idle.execute("PRAGMA busy_timeout = 0").close()
        assert idle.execute(explain).fetchall()


def test_giving_a_connection_back_waits_for_no_lock(db):
    with closing(sqlite3.connect(db, isolation_level=None)) as holder:
        connection = _connect(db)  # has read nothing yet, not even the schema
        holder.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        connection.close()
        assert time.monotonic() - started < 5
    assert connection_reuse.idle_count() == 1
