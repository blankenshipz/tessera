"""A store whose schema setup fails must close its SQLite connection and keep the real error."""

from __future__ import annotations

import gc
import os
import sqlite3
import warnings
from pathlib import Path

import pytest

from tessera_agent.auto_research_jobs import AutoJobLedger
from tessera_agent.remote_reasoning_store import ReasoningStore
from tessera_agent.research_factory import ResearchPhaseDiagnostics

HAS_PROC = os.path.isdir("/proc/self/fd")
needs_proc = pytest.mark.skipif(not HAS_PROC, reason="needs /proc")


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


def _garbage(path: Path) -> None:
    path.write_bytes(b"garbage not sqlite " * 20)
    path.chmod(0o600)


def _private_dir(tmp_path: Path, name: str) -> Path:
    directory = tmp_path / name
    directory.mkdir(mode=0o700)
    return directory


def _ledger(directory: Path):
    db = directory / "l.db"
    return (lambda: AutoJobLedger(str(db))), db


def _store(directory: Path):
    return (lambda: ReasoningStore(directory)), directory / "reasoning.sqlite3"


def _diagnostics(directory: Path):
    return (
        lambda: ResearchPhaseDiagnostics(None, None, None, directory, "planner"),
        directory / "phase-diagnostics.sqlite3",
    )


def _read_ledger(ledger) -> None:
    assert ledger.has_job("p", "t", "c") is False


def _read_store(store) -> None:
    assert store.db.execute("SELECT count(*) FROM runs").fetchone()[0] == 0


def _read_diagnostics(diagnostics) -> None:
    assert diagnostics._db.execute("SELECT count(*) FROM evidence").fetchone()[0] == 0


IDS = ["ledger", "store", "diagnostics"]
OPENERS = [_ledger, _store, _diagnostics]
READERS = [_read_ledger, _read_store, _read_diagnostics]


@needs_proc
@pytest.mark.parametrize("opener", OPENERS, ids=IDS)
def test_failed_open_closes_connection_while_exception_is_held(tmp_path, opener):
    construct, db = opener(_private_dir(tmp_path, "state"))
    _garbage(db)
    before = _fds_on(db)
    held = []
    for _ in range(5):
        with pytest.raises(sqlite3.DatabaseError) as info:
            construct()
        held.append(info.value)
    # The held tracebacks keep each half-built store alive, so only an explicit close helps.
    assert _fds_on(db) == before
    assert "not a database" in str(held[0])


@pytest.mark.parametrize("opener", OPENERS, ids=IDS)
def test_failed_open_emits_no_resource_warning(tmp_path, opener):
    construct, db = opener(_private_dir(tmp_path, "state"))
    _garbage(db)
    gc.collect()  # flush unrelated garbage before recording
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            construct()
        except sqlite3.DatabaseError:
            pass
        else:
            pytest.fail("a garbage database file must not open")
        gc.collect()
    leaks = [
        w for w in caught if w.category is ResourceWarning and "unclosed database" in str(w.message)
    ]
    assert leaks == []


@pytest.mark.parametrize(("opener", "read"), list(zip(OPENERS, READERS, strict=True)), ids=IDS)
def test_successful_open_still_usable_and_closable(tmp_path, opener, read):
    construct, db = opener(_private_dir(tmp_path, "state"))
    for _ in range(2):  # the second open proves schema setup is idempotent
        opened = construct()
        try:
            read(opened)
        finally:
            opened.close()
        if HAS_PROC:
            assert _fds_on(db) == 0


def test_in_memory_ledger_unaffected():
    ledger = AutoJobLedger()
    try:
        _read_ledger(ledger)
    finally:
        ledger.close()
