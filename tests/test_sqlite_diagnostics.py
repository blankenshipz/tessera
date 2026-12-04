"""SQLite error-detail and slow-write logging: log-only, no parameters or secrets."""

from __future__ import annotations

import logging
import sqlite3
import time

import pytest

from tessera_control import sqlite_diagnostics as diag

SECRET = "tok_SECRET_VALUE_123"


def _locked_error(tmp_path):
    path = tmp_path / "t.db"
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("CREATE TABLE t (v TEXT)")
    holder.execute("BEGIN IMMEDIATE")
    waiter = sqlite3.connect(path, timeout=0.05, isolation_level=None)
    started = time.monotonic()
    try:
        waiter.execute("BEGIN IMMEDIATE")
        waiter.execute("INSERT INTO t VALUES (?)", (SECRET,))
    except sqlite3.OperationalError as error:
        return error, started, waiter, holder
    raise AssertionError("expected a lock error")


def test_held_lock_logs_name_message_elapsed_label(tmp_path, caplog):
    error, started, waiter, holder = _locked_error(tmp_path)
    with caplog.at_level(logging.WARNING, logger=diag.log.name):
        diag.log_sqlite_error(error, label="runner_tick", started=started, connection=waiter)
    holder.close()
    waiter.close()
    text = caplog.text
    assert "sqlite_errorname=SQLITE_BUSY" in text
    assert "sqlite_errorcode=5" in text
    assert "database is locked" in text
    assert "elapsed_ms=" in text
    assert "op=runner_tick" in text
    assert "journal_mode=" in text and "busy_timeout=" in text
    assert SECRET not in text and "INSERT" not in text


def test_slow_write_logs_exactly_one_line(caplog):
    with caplog.at_level(logging.WARNING, logger=diag.log.name):
        with diag.watch_write_transaction("slow_op"):
            time.sleep(0.3)
    lines = [r for r in caplog.records if "slow_write_transaction" in r.getMessage()]
    assert len(lines) == 1
    assert "op=slow_op" in lines[0].getMessage() and "held_ms=" in lines[0].getMessage()


def test_fast_write_logs_nothing(caplog):
    with caplog.at_level(logging.DEBUG, logger=diag.log.name):
        with diag.watch_write_transaction("fast_op"):
            time.sleep(0.05)
    assert not [r for r in caplog.records if "slow_write_transaction" in r.getMessage()]


def test_pragmas_logged_once_without_data(tmp_path, caplog):
    connection = sqlite3.connect(tmp_path / "p.db")
    diag._logged_scopes.discard("test_scope")
    with caplog.at_level(logging.INFO, logger=diag.log.name):
        diag.log_connection_pragmas_once(connection, "test_scope")
        diag.log_connection_pragmas_once(connection, "test_scope")
    connection.close()
    lines = [r for r in caplog.records if "sqlite_connection" in r.getMessage()]
    assert len(lines) == 1
    message = lines[0].getMessage()
    assert "journal_mode=" in message and "busy_timeout=" in message and "synchronous=" in message


def test_non_sqlite_errors_and_dead_connections_are_safe(caplog):
    diag.log_sqlite_error(ValueError("x"), label="op")
    closed = sqlite3.connect(":memory:")
    closed.close()
    line = diag.describe_sqlite_error(
        sqlite3.OperationalError("disk I/O error"), label="op", connection=closed
    )
    assert "op=op" in line and "journal_mode" not in line


def test_write_retry_give_up_logs_detail(tmp_path, caplog):
    from tessera_control.control_write_retry import retry_control_write

    error, _started, waiter, holder = _locked_error(tmp_path)
    waiter.close()
    holder.close()

    def call():
        raise error

    events = []
    with caplog.at_level(logging.WARNING, logger=diag.log.name):
        with pytest.raises(sqlite3.OperationalError):
            retry_control_write(
                "heartbeat",
                call,
                on_event=lambda a, d: events.append(a),
                max_attempts=1,
                sleep=lambda _s: None,
            )
    assert events == ["control_write_gave_up"]
    assert "op=heartbeat" in caplog.text and "sqlite_errorname=SQLITE_BUSY" in caplog.text
    assert "elapsed_ms=" in caplog.text


def test_connect_logs_pragmas_once_per_process(tmp_path, caplog):
    from tessera_control import store

    diag._logged_scopes.discard("control")
    with caplog.at_level(logging.INFO, logger=diag.log.name):
        store._connect(tmp_path / "c.db").close()
        store._connect(tmp_path / "c.db").close()
    lines = [r for r in caplog.records if "sqlite_connection scope=control" in r.getMessage()]
    assert len(lines) == 1 and "busy_timeout=45000" in lines[0].getMessage()
