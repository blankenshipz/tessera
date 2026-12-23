"""Restore's time limit is checked for the last time before anything is published."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tessera_control import recovery
from tessera_control.store import DATABASE_NAME, OWNER_HEADER_NAME, StoreError, initialize_state


@pytest.fixture
def bundle(tmp_path: Path) -> Path:
    initialize_state(tmp_path / "state")
    recovery.backup_state(tmp_path / "state", tmp_path / "bundle")
    return tmp_path / "bundle"


def _expire_when_written(monkeypatch, name: str) -> None:
    """The clock jumps past the limit once the named file has been written."""
    late = [0.0]
    real_clock, real_write = recovery.time.monotonic, recovery._write_exclusive

    def write(path: Path, *args, **kwargs) -> None:
        real_write(path, *args, **kwargs)
        if path.name == name:
            late[0] = recovery.MAX_BACKUP_SECONDS + 1

    monkeypatch.setattr(recovery, "_write_exclusive", write)
    monkeypatch.setattr(recovery.time, "monotonic", lambda: real_clock() + late[0])


@pytest.mark.parametrize("name", [OWNER_HEADER_NAME, recovery.RESTORE_MARKER])
def test_time_running_out_during_publication_does_not_fail_the_restore(
    bundle: Path, tmp_path: Path, monkeypatch, name: str
) -> None:
    _expire_when_written(monkeypatch, name)
    held = tmp_path / "held"
    database, header = recovery.restore_state(bundle, held)
    assert (database, header) == (held / DATABASE_NAME, held / OWNER_HEADER_NAME)
    assert {path.name for path in held.iterdir()} == {
        DATABASE_NAME,
        OWNER_HEADER_NAME,
        recovery.RESTORE_MARKER,
    }
    assert header.read_text().startswith("Authorization: Bearer ")
    assert database.stat().st_nlink == 1
    connection = sqlite3.connect(database)
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        state = connection.execute("SELECT state FROM control_recovery").fetchone()[0]
        assert state == "held_restore"
    finally:
        connection.close()


def test_a_limit_exceeded_before_publication_publishes_nothing(
    bundle: Path, tmp_path: Path, monkeypatch
) -> None:
    late = [0.0]
    real_clock, real_connect = recovery.time.monotonic, recovery._connect

    class Late:
        """The restore's own connection; closing it is the last step before publication."""

        def __init__(self, path: Path) -> None:
            self._connection = real_connect(path)

        def __getattr__(self, name: str):
            return getattr(self._connection, name)

        def close(self) -> None:
            self._connection.close()
            late[0] = recovery.MAX_BACKUP_SECONDS + 1

    monkeypatch.setattr(recovery, "_connect", Late)
    monkeypatch.setattr(recovery.time, "monotonic", lambda: real_clock() + late[0])
    held = tmp_path / "held"
    with pytest.raises(StoreError, match="time limit"):
        recovery.restore_state(bundle, held)
    for name in (DATABASE_NAME, OWNER_HEADER_NAME, recovery.RESTORE_MARKER):
        assert not (held / name).exists()
