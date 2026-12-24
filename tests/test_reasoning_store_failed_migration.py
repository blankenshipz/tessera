"""A failed ``ReasoningStore`` setup rolls back, frees the write lock and keeps its error."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from tessera_agent.remote_reasoning_store import ReasoningStore

HAS_PROC = os.path.isdir("/proc/self/fd")


class Boom(RuntimeError):
    pass


def _fds_on(path: Path) -> int:
    target = os.path.realpath(path)
    count = 0
    for name in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{name}") == target:
                count += 1
        except OSError:  # fd closed between listdir and readlink
            pass
    return count


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


def test_failed_legacy_migration_releases_write_lock(directory):
    db = directory / "reasoning.sqlite3"
    legacy = sqlite3.connect(db)
    legacy.execute("CREATE TABLE model_calls(run_id TEXT, receipt_json TEXT)")
    legacy.commit()
    legacy.close()
    db.chmod(0o600)

    with pytest.raises(sqlite3.OperationalError) as info:
        ReasoningStore(directory)
    held = info.value  # its traceback keeps the half-built store alive

    other = sqlite3.connect(db, timeout=0, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")  # "database is locked" if the migration is still open
        other.execute("ROLLBACK")
        tables = [
            row[0] for row in other.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        columns = {row[1] for row in other.execute("PRAGMA table_info(model_calls)")}
    finally:
        other.close()
    assert tables == ["model_calls"]
    assert columns == {"run_id", "receipt_json"}
    assert "no such column" in str(held)


@pytest.mark.parametrize("error", [Boom, KeyboardInterrupt])
def test_setup_error_propagates_unchanged_and_closes(directory, monkeypatch, error):
    raised = error("setup stopped")

    def fail(self):
        raise raised

    monkeypatch.setattr(ReasoningStore, "_migrate", fail)
    with pytest.raises(error) as info:
        ReasoningStore(directory)
    assert info.value is raised
    if HAS_PROC:
        assert _fds_on(directory / "reasoning.sqlite3") == 0
