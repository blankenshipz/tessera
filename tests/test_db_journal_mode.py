"""The control database's offline journal-mode switch, checkpoint and clean-stop checks.

Covers: a switch round trip leaves no sidecar files; the services-stopped backup succeeds after a
clean stop and refuses with a live WAL; the WAL file stays bounded under a long reader; and every
opener of the control database works in both journal modes.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from sqlite_lock_probe import other_process_exclusive

from tessera_control import (
    db_journal,
    deploy_request,
    deploy_state,
    deploy_stored_state,
    deploy_upgrade,
    deployment,
    maintenance_lock,
    recovery,
    store,
)
from tessera_control.cli import main as cli_main
from tessera_control.db_compact import compact_state
from tessera_control.store import (
    DATABASE_NAME,
    Store,
    StoreError,
    bounded_lock_wait,
    initialize_state,
)

SIDECARS = ("-wal", "-shm", "-journal")


def _sidecars(state_dir: Path) -> list[str]:
    return [s for s in SIDECARS if os.path.lexists(f"{state_dir / DATABASE_NAME}{s}")]


def _header(state_dir: Path) -> bytes:
    with open(state_dir / DATABASE_NAME, "rb") as file:
        return file.read(20)[18:20]


def _owner(state_dir: Path) -> dict:
    token = (state_dir / "owner.header").read_text().split("Bearer ", 1)[1].strip()
    return Store(state_dir).authenticate(token)


@pytest.fixture
def state(tmp_path: Path) -> Path:
    state_dir = tmp_path / "state"
    initialize_state(state_dir)
    yield state_dir
    maintenance_lock._release_process_locks()


def _switch(state_dir: Path, mode: str) -> dict:
    return db_journal.switch_journal_mode(state_dir, mode)


def _add_projects(connection: sqlite3.Connection, count: int, size: int = 1000) -> None:
    """Rows in a real control table, so backups still match the supported schema."""
    for _ in range(count):
        connection.execute(
            "INSERT INTO projects (id, org_id, name, created_at) "
            "VALUES ('project_' || hex(randomblob(8)), ?, hex(randomblob(?)), ?)",
            (store.LOCAL_ORG_ID, size, store.utc_now()),
        )


def _add_rows(state_dir: Path, count: int) -> None:
    connection = store._connect(state_dir / DATABASE_NAME)
    try:
        _add_projects(connection, count)
    finally:
        connection.close()


def _project_count(state_dir: Path) -> int:
    connection = sqlite3.connect(state_dir / DATABASE_NAME)
    try:
        return connection.execute("SELECT count(*) FROM projects").fetchone()[0]
    finally:
        connection.close()


# -- switch round trip -------------------------------------------------------------------------


def test_switch_round_trip_leaves_no_sidecars_and_keeps_data(state: Path) -> None:
    principal = _owner(state)
    assert _header(state) == b"\x01\x01"

    to_wal = _switch(state, "wal")
    assert to_wal["status"] == "switched" and to_wal["clean"] is True
    assert (to_wal["journal_mode_before"], to_wal["journal_mode_after"]) == ("delete", "wal")
    assert _header(state) == b"\x02\x02"
    assert _sidecars(state) == []

    # The live services keep the file's mode and work in it.
    connection = store._connect(state / DATABASE_NAME)
    try:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA journal_size_limit").fetchone()[0] == (
            store.CONTROL_JOURNAL_SIZE_LIMIT_BYTES
        )
        assert connection.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == (
            store.CONTROL_WAL_AUTOCHECKPOINT_PAGES
        )
    finally:
        connection.close()
    projects = _project_count(state)
    _add_rows(state, 50)
    assert _owner(state)["id"] == principal["id"]
    assert _sidecars(state) == []  # the last connection to close folded and removed the WAL

    back = _switch(state, "delete")
    assert back["status"] == "switched" and back["clean"] is True
    assert _header(state) == b"\x01\x01"
    assert _sidecars(state) == []
    connection = sqlite3.connect(state / DATABASE_NAME)
    try:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert connection.execute("SELECT count(*) FROM projects").fetchone()[0] == projects + 50
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()

    receipts = sorted((state / db_journal.RECEIPT_DIR).iterdir())
    assert len(receipts) == 2
    assert all(oct(path.stat().st_mode & 0o777) == "0o600" for path in receipts)
    assert [json.loads(path.read_text())["journal_mode_after"] for path in receipts] == [
        "wal",
        "delete",
    ]


def test_switch_to_the_current_mode_only_checkpoints(state: Path) -> None:
    _switch(state, "wal")
    again = _switch(state, "wal")
    assert again["status"] == "unchanged" and again["clean"] is True
    assert _header(state) == b"\x02\x02"


def test_dry_run_writes_nothing(state: Path) -> None:
    before = sorted(os.listdir(state))
    plan = db_journal.switch_journal_mode(state, "wal", dry_run=True)
    assert plan == {
        "status": "dry_run",
        "journal_mode_before": "delete",
        "journal_mode_target": "wal",
        "change_needed": True,
        "sidecars_before": {},
    }
    assert sorted(os.listdir(state)) == before
    assert _header(state) == b"\x01\x01"


def test_cli_switch_and_checkpoint(state: Path, capsys) -> None:
    assert cli_main(["db", "journal-mode", "--state-dir", str(state), "--to", "wal"]) == 0
    assert json.loads(capsys.readouterr().out)["journal_mode_after"] == "wal"
    assert cli_main(["db", "checkpoint", "--state-dir", str(state)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "checkpointed"
    assert cli_main(["db", "journal-mode", "--state-dir", str(state), "--to", "delete"]) == 0
    assert _header(state) == b"\x01\x01"
    with pytest.raises(SystemExit):
        cli_main(["db", "journal-mode", "--state-dir", str(state), "--to", "memory"])


def test_switch_refuses_while_a_service_holds_the_state_dir(state: Path, capsys) -> None:
    with maintenance_lock.shared(state):
        with pytest.raises(maintenance_lock.MaintenanceBusy):
            _switch(state, "wal")
        assert cli_main(["db", "journal-mode", "--state-dir", str(state), "--to", "wal"]) == 1
    assert "db journal-mode failed" in capsys.readouterr().err
    assert _header(state) == b"\x01\x01"


@pytest.mark.parametrize("start", ["delete", "wal"])
def test_switch_refuses_while_another_connection_is_open(state: Path, start: str) -> None:
    if start == "wal":
        _switch(state, "wal")
    target = "delete" if start == "wal" else "wal"
    reader = sqlite3.connect(state / DATABASE_NAME, isolation_level=None)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM schema_meta").fetchone()
        with pytest.raises(StoreError, match="another process|stop all services"):
            _switch(state, target)
    finally:
        reader.close()
    assert _header(state) == (b"\x02\x02" if start == "wal" else b"\x01\x01")


def test_switch_refuses_a_stray_wal_next_to_a_rollback_database(state: Path) -> None:
    Path(f"{state / DATABASE_NAME}-wal").write_bytes(b"x" * 64)
    with pytest.raises(StoreError, match="non-empty -wal"):
        _switch(state, "wal")
    assert _header(state) == b"\x01\x01"


# -- clean stop and the services-stopped backup ------------------------------------------------


_CRASH = """
import os, sqlite3, sys
connection = sqlite3.connect(sys.argv[1], isolation_level=None)
connection.execute("PRAGMA wal_autocheckpoint=0")
connection.execute("CREATE TABLE IF NOT EXISTS lab_rows (value BLOB)")
for _ in range(20):
    connection.execute("INSERT INTO lab_rows VALUES (randomblob(1000))")
os._exit(0)  # no close: the WAL keeps its frames, as after a crash
"""


def _crash_with_wal(state_dir: Path) -> None:
    subprocess.run([sys.executable, "-c", _CRASH, str(state_dir / DATABASE_NAME)], check=True)
    assert os.path.getsize(f"{state_dir / DATABASE_NAME}-wal") > 0


def test_crash_leaves_a_live_wal_that_blocks_backup_until_checkpointed(
    state: Path, tmp_path: Path
) -> None:
    _switch(state, "wal")
    _crash_with_wal(state)
    with pytest.raises(StoreError, match="live journal"):
        db_journal.require_no_live_wal(state / DATABASE_NAME)
    with pytest.raises(StoreError, match="live journal"):
        deploy_upgrade.take_backup(state, tmp_path / "refused")
    assert not (tmp_path / "refused").exists()

    result = db_journal.switch_journal_mode(state, None)
    assert result["status"] == "checkpointed" and result["clean"] is True
    assert result["sidecars_before"]["-wal"] > 0
    assert _sidecars(state) == []
    db_journal.require_no_live_wal(state / DATABASE_NAME)
    connection = sqlite3.connect(state / DATABASE_NAME)
    try:
        assert connection.execute("SELECT count(*) FROM lab_rows").fetchone()[0] == 20
    finally:
        connection.close()


@pytest.mark.parametrize("mode", ["delete", "wal"])
def test_stopped_backup_succeeds_after_a_clean_stop(state: Path, tmp_path: Path, mode) -> None:
    _switch(state, mode)
    _add_rows(state, 30)
    stopped = db_journal.checkpoint_on_stop(state / DATABASE_NAME)
    assert stopped == (None if mode == "delete" else [0, 0, 0])  # nothing else open
    made = deploy_upgrade.take_backup(state, tmp_path / "backup")
    assert made["kind"] == "validated"
    bundle = tmp_path / "backup"
    assert not [p.name for p in bundle.iterdir() if p.name.endswith(SIDECARS)]
    assert recovery.verify_restorable(bundle)
    with open(bundle / recovery.BACKUP_DATABASE, "rb") as file:
        assert file.read(20)[18:20] == b"\x01\x01"  # backups are always rollback-journal files
    # The read-only backup source may leave empty sidecars behind; they hold nothing.
    db_journal.require_no_live_wal(state / DATABASE_NAME)
    db_journal.switch_journal_mode(state, None)
    assert _sidecars(state) == []


@pytest.mark.parametrize("mode", ["delete", "wal"])
def test_checkpoint_on_stop_keeps_other_connections_locks(state: Path, mode: str) -> None:
    """A stopping service may still have threads mid-transaction: the stop checkpoint asks
    SQLite for the journal mode instead of reading the header through a raw descriptor,
    whose close cancelled every lock of the process (ADR 0314). Rollback mode: a read
    transaction must keep another process out; WAL mode: a write transaction must."""
    _switch(state, mode)
    database = state / DATABASE_NAME
    holder = store._connect(database)
    try:
        holder.execute("BEGIN")
        holder.execute("SELECT count(*) FROM projects").fetchone()
        if mode == "wal":
            _add_projects(holder, 1)  # WAL readers never block a writer; a writer does
        assert other_process_exclusive(database).startswith("refused: database is locked")
        with bounded_lock_wait(0.5):
            db_journal.checkpoint_on_stop(database)
        assert other_process_exclusive(database).startswith("refused: database is locked")
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert other_process_exclusive(database) == "got exclusive"
    assert db_journal.checkpoint_on_stop(database) == (None if mode == "delete" else [0, 0, 0])


def test_stopped_backup_refuses_with_a_live_wal(state: Path, tmp_path: Path) -> None:
    _switch(state, "wal")
    service = store._connect(state / DATABASE_NAME)  # a service that did not stop
    try:
        _add_projects(service, 3)
        with pytest.raises(StoreError, match="live journal"):
            deploy_upgrade.take_backup(state, tmp_path / "backup")
        assert not (tmp_path / "backup").exists()
        # A service's own stop folds the WAL in: afterwards the stopped backup goes through.
        busy, frames, done = db_journal.checkpoint_on_stop(state / DATABASE_NAME)
        assert (busy, frames == done) == (0, True)
        assert os.path.getsize(f"{state / DATABASE_NAME}-wal") == 0
    finally:
        service.close()
    assert _sidecars(state) == []
    assert deploy_upgrade.take_backup(state, tmp_path / "backup")["kind"] == "validated"


def test_online_backup_of_a_wal_database_is_a_standalone_snapshot(
    state: Path, tmp_path: Path
) -> None:
    _switch(state, "wal")
    service = store._connect(state / DATABASE_NAME)
    try:
        _add_projects(service, 3)
        assert os.path.getsize(f"{state / DATABASE_NAME}-wal") > 0
        recovery.backup_state(state, tmp_path / "online")
    finally:
        service.close()
    bundle = tmp_path / "online"
    assert sorted(p.name for p in bundle.iterdir()) == sorted(
        [recovery.BACKUP_DATABASE, recovery.BACKUP_MANIFEST]
    )
    assert recovery.verify_restorable(bundle)


# -- the WAL stays bounded ---------------------------------------------------------------------


def test_wal_stays_bounded_under_a_long_reader(state: Path, monkeypatch, caplog) -> None:
    limit = 256 << 10
    monkeypatch.setattr(store, "CONTROL_JOURNAL_SIZE_LIMIT_BYTES", limit)
    monkeypatch.setattr(store, "CONTROL_WAL_AUTOCHECKPOINT_PAGES", 64)
    _switch(state, "wal")
    database = state / DATABASE_NAME
    wal = Path(f"{database}-wal")
    writer = store._connect(database)
    reader = store._connect(database)
    try:
        writer.execute("CREATE TABLE lab_rows (value BLOB)")
        # Without a reader, auto-checkpoints keep the log near the checkpoint size.
        for _ in range(400):
            writer.execute("INSERT INTO lab_rows VALUES (randomblob(3000))")
        assert wal.stat().st_size <= limit + 2 * 64 * 4096

        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM lab_rows").fetchone()
        grown = 0
        for _ in range(600):
            writer.execute("INSERT INTO lab_rows VALUES (randomblob(3000))")
            grown = max(grown, wal.stat().st_size)
        # The reader pins the log: it grows by what was written while it ran, and no further.
        assert limit < grown <= 600 * 4 * (4096 + 24) + limit + 2 * 64 * 4096
        caplog.set_level(logging.WARNING, logger="tessera_control.sqlite_diagnostics")
        monkeypatch.setattr("tessera_control.sqlite_diagnostics.WAL_WARN_BYTES", limit)
        store._connect(database).close()  # any new connection logs an oversized log
        assert any("sqlite_wal_large" in r.getMessage() for r in caplog.records)
        reader.execute("COMMIT")

        # Once no reader needs it, the next commits restart the log and truncate it.
        for _ in range(80):
            writer.execute("INSERT INTO lab_rows VALUES (randomblob(3000))")
        assert wal.stat().st_size <= limit + 2 * 64 * 4096
        assert wal.stat().st_size < grown
    finally:
        reader.close()
        writer.close()
    assert _sidecars(state) == []


# -- every opener works in both modes ----------------------------------------------------------


@pytest.mark.parametrize("mode", ["delete", "wal"])
def test_every_control_database_opener_works_in_both_modes(
    state: Path, tmp_path: Path, mode: str
) -> None:
    from tessera_agent import first_call_readiness, reasoning_admission
    from tessera_control.campaign_store import CampaignStore
    from tessera_operator import stopped_observation

    _switch(state, mode)
    database = state / DATABASE_NAME
    principal = _owner(state)  # control API store (tessera serve)

    # Executor-side stores and the live check open through the same factory.
    with pytest.raises(store.NotFound):  # the read ran; there is no such project
        CampaignStore(state).list_campaigns(principal, "project_none")
    store.validate_database(database)
    assert store.migrate_state(state) == store.SCHEMA_VERSION

    # Deploy and readiness tooling (read-only connections).
    assert deploy_state._read_schema_version(state) == store.SCHEMA_VERSION
    connection = deploy_stored_state._connect(state)
    try:
        assert connection.execute("SELECT count(*) FROM schema_meta").fetchone()[0] == 1
    finally:
        connection.close()
    assert deploy_request.in_flight_attempts(state) == []
    assert deployment.backend_status(state)
    opened, failing = first_call_readiness._open_control_database("control", state)
    assert failing is None
    try:
        assert opened.execute("SELECT count(*) FROM schema_meta").fetchone()[0] == 1
    finally:
        opened.close()
    opened = reasoning_admission._open_read_only(state)
    try:
        assert opened.execute("SELECT count(*) FROM schema_meta").fetchone()[0] == 1
    finally:
        opened.close()

    # Maintenance: compaction dry run, online backup.
    assert compact_state(state, backup_root=tmp_path, dry_run=True)["journal_mode"] == mode
    recovery.backup_state(state, tmp_path / "bundle")
    assert recovery.verify_restorable(tmp_path / "bundle")

    # Read-only openers leave at most empty sidecars; they are not a live WAL.
    db_journal.require_no_live_wal(database)
    db_journal.switch_journal_mode(state, None)
    assert _sidecars(state) == []
    assert _header(state) == (b"\x02\x02" if mode == "wal" else b"\x01\x01")

    # The operator's stopped observation needs a database without sidecars, which a clean stop
    # (or `tessera db checkpoint`) gives in either mode.
    observed = stopped_observation.read_db(str(tmp_path.parent.resolve()), _relative(tmp_path))
    assert observed["schema"] == store.SCHEMA_VERSION
    assert _sidecars(state) == []


def _relative(tmp_path: Path) -> str:
    return f"{tmp_path.name}/state/{DATABASE_NAME}"
