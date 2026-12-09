"""``tessera db table-sizes``: an offline, read-only size report on a synthetic database."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from tessera_control import db_table_sizes, maintenance_lock
from tessera_control.cli import main
from tessera_control.store import DATABASE_NAME, StoreError, initialize_state


def _synthetic(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    initialize_state(state)
    connection = sqlite3.connect(state / DATABASE_NAME)
    try:
        connection.execute("CREATE TABLE synthetic_blobs (id INTEGER PRIMARY KEY, body BLOB)")
        connection.execute("CREATE INDEX synthetic_blobs_body ON synthetic_blobs (length(body))")
        connection.executemany(
            "INSERT INTO synthetic_blobs (body) VALUES (?)", [(b"x" * 4000,) for _ in range(300)]
        )
        connection.commit()
    finally:
        connection.close()
    return state


def _tree(path: Path) -> dict[str, tuple[int, int]]:
    return {
        str(p.relative_to(path)): (p.stat().st_size, p.stat().st_mtime_ns)
        for p in sorted(path.rglob("*"))
    }


def test_the_report_runs_on_a_synthetic_database_and_writes_nothing(tmp_path, capsys) -> None:
    state = _synthetic(tmp_path)
    before = _tree(state)
    assert main(["db", "table-sizes", "--state-dir", str(state)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert _tree(state) == before  # no lock file, journal, receipt or sidecar appeared
    assert report["read_only"] is True and report["dbstat_available"] is True
    assert report["file_bytes"] == (state / DATABASE_NAME).stat().st_size
    largest = report["tables"][0]
    assert largest["table"] == "synthetic_blobs" and largest["rows"] == 300
    assert largest["indexes"] == 1 and largest["index_bytes"] > 0
    assert largest["table_bytes"] >= 300 * 4000
    assert largest["total_bytes"] == largest["table_bytes"] + largest["index_bytes"]
    names = {t["table"] for t in report["tables"]}
    assert {"schema_meta", "control_recovery"} <= names
    assert (
        sum(t["total_bytes"] for t in report["tables"]) + report["free_bytes"]
        == report["file_bytes"]
    )
    # names and numbers only: no row content
    assert "xxxx" not in json.dumps(report)


def test_top_limits_the_tables_shown(tmp_path, capsys) -> None:
    state = _synthetic(tmp_path)
    assert main(["db", "table-sizes", "--state-dir", str(state), "--top", "1"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [t["table"] for t in report["tables"]] == ["synthetic_blobs"]
    assert report["tables_total"] > 1


def test_refused_while_the_service_holds_the_maintenance_lock(tmp_path, capsys) -> None:
    state = _synthetic(tmp_path)
    with maintenance_lock.shared(state):
        with pytest.raises(maintenance_lock.MaintenanceBusy):
            db_table_sizes.table_sizes(state)
        assert main(["db", "table-sizes", "--state-dir", str(state)]) == 1
    assert "db table-sizes failed" in capsys.readouterr().err


def test_refused_while_another_process_writes(tmp_path) -> None:
    state = _synthetic(tmp_path)
    writer = sqlite3.connect(state / DATABASE_NAME, isolation_level=None)
    try:
        writer.execute("BEGIN EXCLUSIVE")
        with pytest.raises(StoreError):
            db_table_sizes.table_sizes(state)
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_row_counts_only_without_dbstat(tmp_path, monkeypatch) -> None:
    state = _synthetic(tmp_path)
    monkeypatch.setattr(db_table_sizes, "_DBSTAT_QUERY", "SELECT * FROM no_such_dbstat")
    report = db_table_sizes.table_sizes(state)
    assert report["dbstat_available"] is False
    (blobs,) = [t for t in report["tables"] if t["table"] == "synthetic_blobs"]
    assert blobs["rows"] == 300 and blobs["total_bytes"] == 0


def test_the_scan_stops_at_its_deadline_and_writes_nothing(tmp_path, monkeypatch) -> None:
    state = _synthetic(tmp_path)
    monkeypatch.setattr(db_table_sizes, "_PROGRESS_STEPS", 1)
    before = _tree(state)
    ticks = iter([0.0] + [10_000.0] * 1_000_000)
    with pytest.raises(StoreError, match="limit"):
        db_table_sizes.table_sizes(state, max_seconds=5, clock=lambda: next(ticks))
    assert _tree(state) == before


def test_max_seconds_is_bounded(tmp_path) -> None:
    state = _synthetic(tmp_path)
    with pytest.raises(StoreError):
        db_table_sizes.table_sizes(state, max_seconds=0)
