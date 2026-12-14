from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlite_lock_probe import other_process_exclusive
from test_credentials import owner_headers

from tessera_control import store
from tessera_control.api import create_app
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.recovery import backup_state, restore_state, verify_restorable
from tessera_control.store import DATABASE_NAME, StoreError, initialize_state


def test_online_backup_restore_holds_writes_but_keeps_reads(tmp_path: Path) -> None:
    source = tmp_path / "source"
    initialize_state(source)
    client = TestClient(create_app(source))
    project = client.post(
        "/projects",
        headers=owner_headers(source) | {"Idempotency-Key": "project"},
        json={"name": "Preserved project"},
    )
    assert project.status_code == 201
    backup = tmp_path / "backup"
    manifest = backup_state(source, backup)
    assert set(entry.name for entry in backup.iterdir()) == {"manifest.json", "snapshot.sqlite3"}
    assert manifest["schema_version"] == LATEST_SCHEMA_VERSION
    restored = tmp_path / "restored"
    database, header = restore_state(backup, restored)
    assert database.name == "tessera.sqlite3" and header.stat().st_mode & 0o777 == 0o600
    restored_client = TestClient(create_app(restored))
    status = restored_client.get("/recovery", headers=owner_headers(restored))
    assert status.status_code == 200
    assert status.json()["state"] == "held_restore"
    assert status.json()["recovery_hold"] is True
    assert status.json()["original_branch_fenced"] is False
    assert status.json()["unknown_post_backup_activity"] is True
    assert status.json()["promotion"] == {
        "supported": False,
        "mode": "manual_fenced_rebuild_only",
        "original_writer_fence_required": True,
        "external_operation_reconciliation_required": True,
        "fresh_enrollment_required": True,
        "fresh_human_authorization_required": True,
    }
    assert restored_client.get("/projects", headers=owner_headers(restored)).json()["projects"] == [
        project.json()
    ]
    body = {"name": "must remain read-only"}
    headers = owner_headers(restored) | {"Idempotency-Key": "held"}
    assert restored_client.post("/projects", headers=headers, json=body).status_code == 403
    assert restored_client.post("/projects", headers=headers, json=body).status_code == 403
    assert stat.S_IMODE(restored.stat().st_mode) == 0o700


def test_held_restore_backup_does_not_change_database_bytes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    initialize_state(source)
    backup = tmp_path / "backup"
    backup_state(source, backup)
    restored = tmp_path / "restored"
    database, _header = restore_state(backup, restored)
    before = database.read_bytes()

    held_backup = tmp_path / "held-backup"
    backup_state(restored, held_backup)

    assert database.read_bytes() == before
    assert (held_backup / "snapshot.sqlite3").is_file()


def test_restore_rejects_tampered_backup_and_existing_destination(tmp_path: Path) -> None:
    source = tmp_path / "source"
    initialize_state(source)
    backup = tmp_path / "backup"
    backup_state(source, backup)
    (backup / "snapshot.sqlite3").write_bytes(b"tampered")
    target = tmp_path / "target"
    try:
        restore_state(backup, target)
    except Exception as error:
        assert "Backup" in str(error)
    else:
        raise AssertionError("tampered backup was restored")
    clean_backup = tmp_path / "clean-backup"
    backup_state(source, clean_backup)
    target.mkdir(exist_ok=True)
    try:
        restore_state(clean_backup, target)
    except Exception as error:
        assert "destination" in str(error)
    else:
        raise AssertionError("existing destination was restored")


# -- online backup keeps the process's SQLite locks (ADR 0314) ----------------------------------


def test_online_backup_keeps_other_connections_locks(tmp_path: Path) -> None:
    """The backup runs inside ``tessera serve``; a raw open/close of the live file there
    cancelled every lock serve's other connections held, so another process could commit
    under them (torn snapshots, live SQLITE_CORRUPT). Fails on v0.146.1."""
    state = tmp_path / "state"
    initialize_state(state)
    database = state / DATABASE_NAME
    holder = store._connect(database)
    try:
        holder.execute("BEGIN")
        holder.execute("SELECT count(*) FROM projects").fetchone()
        assert other_process_exclusive(database).startswith("refused: database is locked")
        # The scheduled pass's shape: health is recorded later, by the pass. (A health write
        # here would take fresh kernel locks and hide a cancelled one from the probe.)
        backup_state(state, tmp_path / "backup", record_health=False)
        assert other_process_exclusive(database).startswith("refused: database is locked")
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert other_process_exclusive(database) == "got exclusive"


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_online_backup_refuses_an_unsafe_live_database(tmp_path: Path, kind: str) -> None:
    state = tmp_path / "state"
    initialize_state(state)
    database = state / DATABASE_NAME
    real = tmp_path / "elsewhere.sqlite3"
    os.replace(database, real)
    if kind == "symlink":
        database.symlink_to(real)
    elif kind == "hardlink":
        os.link(real, database)
    else:
        os.mkfifo(database)
    with pytest.raises(StoreError, match="regular file with one link"):
        backup_state(state, tmp_path / "backup")
    assert not (tmp_path / "backup").exists()


def test_online_backup_refuses_a_missing_live_database(tmp_path: Path) -> None:
    state = tmp_path / "state"
    initialize_state(state)
    (state / DATABASE_NAME).unlink()
    with pytest.raises(OSError):
        backup_state(state, tmp_path / "backup")
    assert not (state / DATABASE_NAME).exists() and not (tmp_path / "backup").exists()


_WRITER = """
import os, random, sqlite3, sys, time
database, org, stop = sys.argv[1], sys.argv[2], sys.argv[3]
connection = sqlite3.connect(database, timeout=30, isolation_level=None)
commits, deadline = 0, time.monotonic() + 30
while not os.path.exists(stop) and time.monotonic() < deadline:
    connection.execute("BEGIN IMMEDIATE")
    for _ in range(5):
        connection.execute(
            "INSERT INTO projects (id, org_id, name, created_at) "
            "VALUES ('project_' || hex(randomblob(8)), ?, hex(randomblob(1000)), "
            "strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))",
            (org,),
        )
    connection.execute(
        "DELETE FROM projects WHERE id IN (SELECT id FROM projects ORDER BY random() LIMIT 3)"
    )
    connection.execute(
        "UPDATE projects SET name = hex(randomblob(900 + ?)) "
        "WHERE id = (SELECT id FROM projects ORDER BY random() LIMIT 1)",
        (random.randrange(200),),
    )
    connection.execute("COMMIT")
    commits += 1
    time.sleep(0.005)  # leave room for serve's own writes (busy handlers poll, they do not queue)
    if commits == 1:
        print("ready", flush=True)
connection.close()
print(commits, flush=True)
"""


def test_online_backup_with_writer_process_and_held_reader(tmp_path: Path) -> None:
    """The realistic shape: serve holds a read transaction as the backup starts, serve
    readers keep querying, and another process (the executor) commits throughout. The copy
    must be a whole snapshot and no reader may see a torn page."""
    state = tmp_path / "state"
    initialize_state(state)
    database = state / DATABASE_NAME
    fill = sqlite3.connect(database, isolation_level=None)
    try:
        fill.execute("BEGIN")
        fill.execute(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 9000) "
            "INSERT INTO projects (id, org_id, name, created_at) "
            "SELECT 'project_' || hex(randomblob(8)), ?, hex(randomblob(1000)), "
            "strftime('%Y-%m-%dT%H:%M:%fZ', 'now') FROM n",
            (store.LOCAL_ORG_ID,),
        )
        fill.execute("COMMIT")
    finally:
        fill.close()
    assert 30 << 20 < database.stat().st_size < 60 << 20

    stop_file = tmp_path / "stop-writer"
    writer = subprocess.Popen(
        [sys.executable, "-c", _WRITER, str(database), store.LOCAL_ORG_ID, str(stop_file)],
        stdout=subprocess.PIPE,
        text=True,
    )
    errors: list[str] = []
    stop = threading.Event()
    held = threading.Event()
    started = threading.Event()

    def hold() -> None:
        connection = store._connect(database)
        try:
            connection.execute("BEGIN")
            connection.execute("SELECT count(*) FROM projects").fetchone()
            held.set()
            started.wait(30)
            time.sleep(0.2)
            connection.execute("ROLLBACK")
        except sqlite3.DatabaseError as error:
            errors.append(f"holder: {error}")
            held.set()
        finally:
            connection.close()

    def read() -> None:
        while not stop.is_set():
            try:
                connection = store._connect(database)
                try:
                    connection.execute(
                        "SELECT count(*), sum(length(name)) FROM projects"
                    ).fetchone()
                    connection.execute(
                        "SELECT id, name FROM projects WHERE org_id = ? "
                        "ORDER BY created_at DESC, id LIMIT 50",
                        (store.LOCAL_ORG_ID,),
                    ).fetchall()
                finally:
                    connection.close()
            except sqlite3.DatabaseError as error:
                errors.append(f"reader: {error}")
            # Back-to-back readers would keep the process's SHARED lock up for good and starve
            # the writer process in rollback mode; serve's readers are not a tight loop.
            stop.wait(0.01)

    threads = [threading.Thread(target=hold)] + [threading.Thread(target=read) for _ in range(2)]
    try:
        assert writer.stdout is not None and writer.stdout.readline().strip() == "ready"
        for thread in threads:
            thread.start()
        assert held.wait(30)
        started.set()
        manifest = backup_state(state, tmp_path / "backup")
        time.sleep(0.2)  # let the writer and the readers run past the end of the copy
    finally:
        started.set()
        stop.set()
        stop_file.touch()
        for thread in threads:
            if thread.ident is not None:
                thread.join(60)
        output, _ = writer.communicate(timeout=60)
    assert writer.returncode == 0
    assert int(output.split()[-1]) > 1
    assert errors == []
    assert manifest["schema_version"] == LATEST_SCHEMA_VERSION
    assert verify_restorable(tmp_path / "backup")
