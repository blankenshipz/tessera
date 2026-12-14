"""Guard: nothing on the online paths opens the live control database outside SQLite (ADR 0314).

SQLite's locks are POSIX ``fcntl`` locks owned by the process: closing any other descriptor
of the file (or of its ``-journal``/``-wal``/``-shm``) cancels every lock the process holds
on it, so another process (the executor) can commit under serve's transactions. Python's
``open`` audit event fires for ``open()``, ``os.open``, ``Path.read_bytes`` and the ``shutil``
copies, while SQLite's own opens raise only ``sqlite3.connect``. An audit hook cannot be
removed, so one module-level hook records only while a test switches it on.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient
from test_credentials import owner_headers

from tessera_control import backup_schedule, db_journal, maintenance_lock, store
from tessera_control.api import create_app
from tessera_control.backup_schedule import Deps
from tessera_control.recovery import backup_state
from tessera_control.storage_retention_models import POLICY_FILE
from tessera_control.store import DATABASE_NAME, initialize_state

GIB = 1 << 30
_LIVE_SUFFIXES = ("", "-journal", "-wal", "-shm")
_watched: set[str] = set()
_seen: list[str] = []


def _hook(event: str, args: tuple) -> None:
    if event != "open" or not _watched:
        return
    path = args[0] if args else None
    if isinstance(path, (str, bytes, os.PathLike)):
        name = os.path.realpath(os.fsdecode(path))
        if name in _watched:
            _seen.append(name)


sys.addaudithook(_hook)


@contextmanager
def raw_opens_of(database: Path) -> Iterator[list[str]]:
    """Record every non-SQLite open of ``database`` and its sidecars inside the block."""
    base = os.path.realpath(database)
    _seen.clear()
    _watched.update(base + suffix for suffix in _LIVE_SUFFIXES)
    try:
        yield _seen
    finally:
        _watched.clear()


def _state(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    initialize_state(state)
    root = tmp_path / "backups"
    root.mkdir()
    policy = {"backup_root": str(root), "scheduled_backup": True}
    (state / POLICY_FILE).write_text(json.dumps(policy))
    return state


def test_the_hook_sees_a_raw_open(tmp_path: Path) -> None:
    database = _state(tmp_path) / DATABASE_NAME
    with raw_opens_of(database) as seen:
        connection = store._connect(database)
        connection.execute("SELECT count(*) FROM projects").fetchone()
        connection.close()
        assert seen == []
        database.read_bytes()
        os.close(os.open(f"{database}-journal", os.O_RDONLY | os.O_CREAT, 0o600))
    assert seen == [str(database.resolve()), f"{database.resolve()}-journal"]


def test_online_paths_never_open_the_live_database_raw(tmp_path: Path) -> None:
    state = _state(tmp_path)
    database = state / DATABASE_NAME
    holder = store._connect(database)  # serve's other connections stay open throughout
    try:
        with raw_opens_of(database) as seen:
            client = TestClient(create_app(state))
            assert client.get("/recovery", headers=owner_headers(state)).status_code == 200
            backup_state(state, tmp_path / "online-backup")
            receipt = backup_schedule.scheduled_pass(
                state,
                trigger="manual",
                now=datetime.now(UTC),
                deps=Deps(usage=lambda _path: (100 * GIB, 50 * GIB, 50 * GIB)),
            )
            assert receipt["status"] == "complete", receipt
            assert db_journal.checkpoint_on_stop(database) is None
        assert seen == []
    finally:
        holder.close()


def test_wal_stop_checkpoint_never_opens_the_live_database_raw(tmp_path: Path) -> None:
    state = _state(tmp_path)
    try:
        db_journal.switch_journal_mode(state, "wal")
    finally:
        maintenance_lock._release_process_locks()
    database = state / DATABASE_NAME
    service = store._connect(database)
    try:
        service.execute("SELECT count(*) FROM projects").fetchone()
        with raw_opens_of(database) as seen:
            assert db_journal.checkpoint_on_stop(database) == [0, 0, 0]
        assert seen == []
    finally:
        service.close()
