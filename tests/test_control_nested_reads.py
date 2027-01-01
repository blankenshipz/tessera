"""A nested read inside a read snapshot never waits behind a writer that waits for the snapshot."""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import closing

import pytest

from tessera_control import connection_reuse
from tessera_control.store import Forbidden, Store, _connect, initialize_state

NAME = "SELECT name FROM organizations"
RENAME = "UPDATE organizations SET name='new'"


@pytest.fixture
def state(tmp_path):
    connection_reuse.close_idle()
    initialize_state(tmp_path / "state")
    yield tmp_path / "state"
    connection_reuse.close_idle()


@pytest.fixture
def db(state):
    return state / "tessera.sqlite3"


@pytest.fixture
def outer(db):
    with closing(_connect(db)) as connection:
        connection.execute("BEGIN")
        connection.execute(NAME).fetchone()
        yield connection


def name(connection):
    return connection.execute(NAME).fetchone()[0]


def refused(db):
    """A connection of its own cannot start a read: a writer is waiting to commit."""
    with closing(sqlite3.connect(db, timeout=0)) as probe:
        try:
            probe.execute(NAME).fetchone()
        except sqlite3.OperationalError:
            return True
    return False


@pytest.fixture
def committing(db, outer):
    """A writer in another thread, stuck in COMMIT until ``outer`` ends its snapshot."""
    errors = []

    def write():
        try:
            with closing(_connect(db)) as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(RENAME)
                connection.execute("COMMIT")
        except sqlite3.Error as error:
            errors.append(error)

    thread = threading.Thread(target=write)
    thread.start()
    deadline = time.monotonic() + 10
    while not refused(db):
        assert time.monotonic() < deadline
        time.sleep(0.005)
    yield thread
    outer.close()
    thread.join(30)
    assert not thread.is_alive() and not errors


def test_nested_reads_pass_a_pending_writer(state, db, outer, committing):
    token = next(state.glob("*header*")).read_text().split()[-1]
    before, started = name(outer), time.monotonic()
    with closing(_connect(db)) as inner:
        assert name(inner) == before
        inner.execute("BEGIN")
        assert inner.in_transaction
        assert inner.execute(f"WITH o AS ({NAME}) SELECT * FROM o").fetchone()["name"] == before
        with pytest.raises(sqlite3.OperationalError, match="within a transaction"):
            inner.execute("BEGIN")
        with closing(_connect(db)) as third:
            assert name(third) == before
        inner.execute("COMMIT")
        assert not inner.in_transaction
    Store(state).authenticate(token)
    assert outer.in_transaction and name(outer) == before
    assert time.monotonic() - started < 5
    outer.close()
    committing.join(30)
    with closing(_connect(db)) as later:
        assert name(later) == "new"


def test_connection_opened_before_the_snapshot_also_shares_it(db):
    with closing(_connect(db)) as inner, closing(_connect(db)) as outer:
        name(inner)
        outer.execute("BEGIN")
        name(outer)
        inner.execute("BEGIN")
        name(inner)
        assert inner._host is outer


def test_closing_or_rolling_back_the_nested_one_keeps_the_outer_snapshot(db, outer):
    for end in (lambda c: c.close(), lambda c: c.rollback(), lambda c: c.execute("ROLLBACK")):
        inner = _connect(db)
        inner.execute("BEGIN")
        rows = inner.execute("SELECT name FROM sqlite_schema")
        rows.fetchone()
        end(inner)
        assert outer.in_transaction
        inner.close()
        with pytest.raises(sqlite3.ProgrammingError):
            rows.fetchone()
    outer.close()
    with closing(sqlite3.connect(db, timeout=0)) as writer:  # no shared lock was left behind
        writer.execute(RENAME)
        writer.commit()


def test_uncommitted_writes_are_not_shared(db):
    with closing(_connect(db)) as outer, closing(_connect(db)) as inner:
        outer.execute("BEGIN")
        before = name(outer)
        inner.execute("BEGIN")
        assert name(inner) == before
        outer.execute(RENAME)
        assert (name(outer), name(inner)) == ("new", before)
        with closing(_connect(db)) as late:
            assert name(late) == before
        inner.execute("COMMIT")
        outer.execute("ROLLBACK")


def test_nested_write_does_not_touch_the_outer_connection(db, outer):
    with closing(_connect(db)) as inner:
        cursor = inner.execute(NAME)
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute(RENAME)
        assert inner.execute("SELECT changes()").fetchone()[0] == 1
        assert name(inner) == "new" != name(outer)
        assert outer.total_changes == 0
        inner.execute("ROLLBACK")
    assert outer.in_transaction


def test_nested_snapshot_outlives_the_outer_one_unchanged(db, outer):
    before = name(outer)
    with closing(_connect(db)) as inner:
        inner.execute("BEGIN")
        outer.execute("COMMIT")
        with closing(sqlite3.connect(db, timeout=0)) as writer:
            writer.execute(RENAME)
            with pytest.raises(sqlite3.OperationalError):
                writer.commit()
            writer.rollback()
        assert inner.in_transaction and name(inner) == before


def test_nested_snapshot_that_cannot_move_fails_instead_of_changing(db, outer, committing):
    with closing(_connect(db)) as inner:
        inner.execute("BEGIN")
        started = time.monotonic()
        outer.close()
        assert time.monotonic() - started < 5
        with pytest.raises(sqlite3.OperationalError, match="snapshot has ended"):
            name(inner)


def test_row_factory_is_the_nested_callers_own(db, outer):
    with closing(_connect(db)) as inner:
        inner.row_factory = None
        assert type(inner.execute(NAME).fetchone()) is tuple
        assert type(outer.execute(NAME).fetchone()) is sqlite3.Row


def test_wal_revocation_is_seen_by_a_nested_read(state, db):
    """In WAL mode others commit during a snapshot, so nested reads must not use it."""
    with closing(sqlite3.connect(db)) as switch:
        assert switch.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        token = next(state.glob("*header*")).read_text().split()[-1]
        store = Store(state)
        with closing(_connect(db)) as outer:
            outer.execute("BEGIN")
            name(outer)
            store.authenticate(token)
            switch.execute("UPDATE credentials SET revoked_at='2020-01-01T00:00:00Z'")
            switch.execute("UPDATE principals SET revoked_at='2020-01-01T00:00:00Z'")
            switch.commit()
            with pytest.raises(Forbidden):
                store.authenticate(token)


def test_half_read_nested_cursor_is_closed_with_the_outer_transaction(db, outer):
    with closing(_connect(db)) as inner:
        rows = inner.execute("SELECT name FROM sqlite_schema")
        rows.fetchone()
        outer.execute("COMMIT")
        with pytest.raises(sqlite3.ProgrammingError, match="closed cursor"):
            rows.fetchone()
        name(inner)


def test_a_snapshot_with_its_own_text_factory_is_not_shared(db):
    with closing(_connect(db)) as outer, closing(_connect(db)) as inner:
        outer.text_factory = bytes
        outer.execute("BEGIN")
        assert type(name(outer)) is bytes
        assert type(name(inner)) is str
