"""A failing ``close()`` during cleanup must not hide why a store could not be opened."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from tessera_agent import auto_research_jobs, remote_reasoning_store, research_factory

HAS_PROC = os.path.isdir("/proc/self/fd")


class _CloseFails(sqlite3.Connection):
    close_calls = 0

    def close(self):
        type(self).close_calls += 1
        super().close()
        raise sqlite3.OperationalError("close failed")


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


def _open_ledger(directory: Path):
    return auto_research_jobs.AutoJobLedger(str(directory / "l.db"))


def _open_store(directory: Path):
    return remote_reasoning_store.ReasoningStore(directory)


def _open_diagnostics(directory: Path):
    return research_factory.ResearchPhaseDiagnostics(None, None, None, directory, "planner")


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


@pytest.mark.parametrize(
    ("module", "construct", "filename"),
    [
        (auto_research_jobs, _open_ledger, "l.db"),
        (remote_reasoning_store, _open_store, "reasoning.sqlite3"),
        (research_factory, _open_diagnostics, "phase-diagnostics.sqlite3"),
    ],
    ids=["ledger", "store", "diagnostics"],
)
def test_failing_close_does_not_mask_the_real_error(
    directory, monkeypatch, module, construct, filename
):
    db = directory / filename
    db.write_bytes(b"garbage not sqlite " * 20)
    db.chmod(0o600)
    real_connect = sqlite3.connect
    monkeypatch.setattr(_CloseFails, "close_calls", 0)
    monkeypatch.setattr(
        module.sqlite3,
        "connect",
        lambda *args, **kwargs: real_connect(*args, factory=_CloseFails, **kwargs),
    )
    with pytest.raises(sqlite3.DatabaseError, match="not a database") as info:
        construct(directory)
    assert "close failed" not in str(info.value)
    assert _CloseFails.close_calls == 1  # the failing close really ran


def test_diagnostics_chmod_failure_closes_connection(directory, monkeypatch):
    denied = PermissionError("chmod denied")

    def fail(*args, **kwargs):
        raise denied

    # Patches the shared ``os`` module, so only for the constructor call itself.
    with monkeypatch.context() as patch:
        patch.setattr(research_factory.os, "chmod", fail)
        with pytest.raises(PermissionError) as info:
            _open_diagnostics(directory)
    assert info.value is denied
    if HAS_PROC:
        assert _fds_on(directory / "phase-diagnostics.sqlite3") == 0


def test_ledger_mode_check_still_precedes_connect(directory, monkeypatch):
    db = directory / "l.db"
    db.touch()
    db.chmod(0o644)

    def unexpected_connect(*args, **kwargs):
        pytest.fail("the ledger connected before checking the file mode")

    monkeypatch.setattr(auto_research_jobs.sqlite3, "connect", unexpected_connect)
    with pytest.raises(ValueError, match="group or others"):
        _open_ledger(directory)
    if HAS_PROC:
        assert _fds_on(db) == 0
