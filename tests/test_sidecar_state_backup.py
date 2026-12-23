"""Sidecar state backup, its line on the scheduled receipt, and the retention status fields."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from test_backup_schedule import T0, deps, receipts, setup
from test_storage_retention_backups import NOW, make_bundle

from tessera_control import sidecar_state_backup as ssb
from tessera_control.backup_schedule import MONITORS_FILE, scheduled_pass
from tessera_control.research_data_backup import DataBackupError
from tessera_control.sidecar_state_backup import SidecarSource
from tessera_control.storage_retention_models import POLICY_FILE
from tessera_control.storage_retention_pressure import pressure_pass
from tessera_control.storage_retention_status import pressure_status, schedule_status


def database(path: Path, rows: int = 3, *, wal: bool = True) -> sqlite3.Connection:
    connection = sqlite3.connect(path, check_same_thread=False)
    if wal:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    connection.execute("CREATE TABLE pair (side TEXT, n INTEGER)")
    connection.executemany("INSERT INTO pair VALUES ('a', ?)", [(n,) for n in range(rows)])
    connection.commit()
    return connection


def rows_of(path: Path) -> int:
    connection = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        return connection.execute("SELECT count(*) FROM pair").fetchone()[0]
    finally:
        connection.close()


def test_databases_and_ledgers_are_copied_with_a_manifest(tmp_path):
    live = database(tmp_path / "guardian.db")  # its rows are still only in the WAL
    ledger = tmp_path / "decisions.jsonl"
    ledger.write_bytes(b'{"d":1}\n{"d":2}\n{"d"')
    out = tmp_path / "copy"
    result = ssb.backup(
        [
            SidecarSource(tmp_path / "guardian.db", "guardian"),
            SidecarSource(ledger),
            SidecarSource(tmp_path / "peer.sqlite3", required=False),
        ],
        out,
    )
    live.close()
    assert result["ok"] is True
    document = json.loads((out / ssb.MANIFEST).read_text())
    guardian, decisions, peer = document["entries"]
    assert (guardian["kind"], guardian["rel_path"]) == ("sqlite", "guardian.sqlite3")
    assert guardian["source_path"] == str(tmp_path / "guardian.db")
    assert guardian["size_bytes"] == (out / "guardian.sqlite3").stat().st_size
    assert rows_of(out / "guardian.sqlite3") == 3
    assert (decisions["kind"], decisions["torn_tail_bytes"]) == ("jsonl", 4)
    assert (out / "decisions.jsonl").read_bytes() == b'{"d":1}\n{"d":2}\n'
    assert (peer["status"], peer["rel_path"], peer["sha256"]) == ("missing", None, None)
    assert sorted(os.listdir(out)) == ["decisions.jsonl", "guardian.sqlite3", ssb.MANIFEST]
    assert out.stat().st_mode & 0o777 == 0o700
    assert (out / "guardian.sqlite3").stat().st_mode & 0o777 == 0o600
    assert not [n for n in os.listdir(tmp_path) if n.endswith(".partial")]
    assert ssb.verify(out)["ok"]


def test_a_wal_database_being_written_is_copied_at_one_instant(tmp_path):
    source = tmp_path / "service.db"
    writer = database(source, rows=0)
    stop = threading.Event()
    written = threading.Event()

    def write():
        n = 0
        while not stop.is_set():
            with writer:  # both rows or neither
                writer.execute("INSERT INTO pair VALUES ('a', ?)", (n,))
                writer.execute("INSERT INTO pair VALUES ('b', ?)", (n,))
            n += 1
            written.set()

    thread = threading.Thread(target=write)
    thread.start()
    try:
        assert written.wait(10)
        for n in range(3):
            assert ssb.backup([SidecarSource(source)], tmp_path / f"copy-{n}")["ok"]
    finally:
        stop.set()
        thread.join(20)
    for n in range(3):
        copy = tmp_path / f"copy-{n}"
        assert ssb.verify(copy)["ok"]
        connection = sqlite3.connect(copy / "service.db.sqlite3")
        counts = dict(connection.execute("SELECT side, count(*) FROM pair GROUP BY side"))
        connection.close()
        assert counts["a"] == counts["b"] > 0
    assert writer.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    writer.close()


def test_one_bad_source_does_not_lose_the_others(tmp_path):
    (tmp_path / "bad.db").write_bytes(b"not a database" * 100)
    (tmp_path / "link.db").symlink_to(tmp_path / "good.db")
    database(tmp_path / "good.db", wal=False).close()
    names = ("bad.db", "link.db", "gone.db", "good.db")
    out = tmp_path / "copy"
    result = ssb.backup([SidecarSource(tmp_path / n) for n in names], out)
    assert result["ok"] is False
    assert [e["status"] for e in result["entries"]] == ["error", "error", "missing", "ok"]
    assert sorted(os.listdir(out)) == ["good.db.sqlite3", ssb.MANIFEST]
    checked = ssb.verify(out)
    assert not checked["ok"] and checked["problems"][0]["problem"] == "a source was not copied"


def test_a_bad_request_writes_nothing(tmp_path):
    database(tmp_path / "a.db", wal=False).close()
    good = SidecarSource(tmp_path / "a.db", "a")
    for sources in ([], [good, good], [SidecarSource(good.path, "../a")]):
        with pytest.raises(DataBackupError):
            ssb.backup(sources, tmp_path / "copy")
    (tmp_path / "there").mkdir()
    with pytest.raises(DataBackupError):
        ssb.backup([good], tmp_path / "there")
    assert sorted(os.listdir(tmp_path)) == ["a.db", "there"]


def test_verify_finds_changed_missing_and_extra_files(tmp_path):
    database(tmp_path / "a.db", wal=False).close()
    (tmp_path / "l.jsonl").write_text("{}\n")
    out = tmp_path / "copy"
    ssb.backup([SidecarSource(tmp_path / "a.db"), SidecarSource(tmp_path / "l.jsonl")], out)
    with (out / "a.db.sqlite3").open("ab") as handle:
        handle.write(b"x")
    (out / "l.jsonl").unlink()
    (out / "new").write_text("x")
    assert {p["problem"] for p in ssb.verify(out)["problems"]} == {
        "sha256_mismatch", "file_missing", "not_in_manifest",
    }  # fmt: skip


def test_the_command_line(tmp_path, capsys):
    database(tmp_path / "a.db", wal=False).close()
    listed = tmp_path / "sources.json"
    listed.write_text(json.dumps([{"path": str(tmp_path / "gone.jsonl"), "required": False}]))
    out = tmp_path / "copy"
    source = f"guardian={tmp_path / 'a.db'}"
    arguments = ["--out", str(out), "--source", source, "--sources-file", str(listed)]
    assert ssb.main(["backup", *arguments]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert ssb.main(["verify", str(out)]) == 0
    capsys.readouterr()
    assert ssb.main(["backup", *arguments]) == 1  # the output exists now
    assert str(tmp_path) not in capsys.readouterr().out


# -- the scheduled backup receipt ---------------------------------------------------------------


def test_the_receipt_reports_sidecars_only_when_configured(tmp_path):
    state, _root = setup(tmp_path)
    scheduled_pass(state, now=T0, deps=deps())
    assert "sidecar_state" not in receipts(state)[0]
    copies = tmp_path / "copies"
    copies.mkdir()
    (state / MONITORS_FILE).write_text(json.dumps({"sidecar_state": {"path": str(copies)}}))

    def section(minutes):
        now = T0 + timedelta(minutes=minutes)
        result = scheduled_pass(state, trigger="manual", force=True, now=now, deps=deps())
        assert result["status"] == "complete" and "research_data" not in result
        assert str(copies) not in json.dumps(result)
        return result["sidecar_state"]

    assert section(1)["state"] == "absent"
    database(tmp_path / "a.db", wal=False).close()
    good = SidecarSource(tmp_path / "a.db")
    made = ssb.backup([good], copies / "one", now=T0)
    assert section(2) == {
        "state": "ok",
        "manifest_sha256": made["manifest_sha256"],
        "age_seconds": 120.0,
        "entries": {"ok": 1, "missing": 0, "error": 0},
    }
    ssb.backup([good, SidecarSource(tmp_path / "gone.db")], copies / "two", now=T0 + timedelta(1))
    later = ssb.status(copies, max_age_seconds=3600, now=T0 + timedelta(days=1))
    assert later["state"] == "incomplete" and later["entries"]["missing"] == 1
    assert ssb.status(copies, max_age_seconds=3600, now=T0 + timedelta(days=9))["state"] == "stale"
    (copies / "two" / ssb.MANIFEST).write_text("{")
    (copies / "one" / ssb.MANIFEST).write_text("{")
    assert section(3)["state"] == "absent"


# -- storage retention status fields ------------------------------------------------------------


def test_schedule_status_has_the_quarantine_bytes(tmp_path):
    state, root = setup(tmp_path)
    assert schedule_status(state)["quarantine_bytes"] == 0
    held = root / ".quarantine" / "backup-x.12345678"
    held.mkdir(parents=True)
    (held / "snapshot.sqlite3").write_bytes(b"x" * 5000)
    assert schedule_status(state)["quarantine_bytes"] == 5000
    (state / POLICY_FILE).unlink()
    assert schedule_status(state)["quarantine_bytes"] == 0


def test_pressure_status_has_the_largest_untracked_directory(tmp_path):
    state, root = tmp_path / "state", tmp_path / "backups"
    state.mkdir()
    root.mkdir()
    policy = {
        "backup_root": str(root),
        "disk_free_min_bytes": 10**12,
        "disk_pressure_auto_apply": True,
    }
    (state / POLICY_FILE).write_text(json.dumps(policy))
    assert "largest_skipped" not in pressure_status(state)  # no receipt yet
    make_bundle(root, 1, 1)
    make_bundle(root, 2, 2)
    for name, size in (("small", 10), ("large", 9000)):
        (root / name).mkdir()
        (root / name / "file").write_bytes(b"x" * size)
    for minutes in (0, 5):
        pressure_pass(state, now=NOW + timedelta(minutes=minutes), free_bytes=lambda: 10)
    status = pressure_status(state)
    assert status["status"] == "refused" and status["repeat_count"] == 2
    assert status["largest_skipped"] == {
        "path": "large",
        "reason": "no manifest",
        "size_bytes": 9000,
    }
    assert status["untracked_bytes"] == 9010
    pressure_pass(state, now=NOW + timedelta(hours=1), free_bytes=lambda: 10**13)
    cleared = pressure_status(state)
    assert cleared["status"] == "cleared" and "largest_skipped" not in cleared
    assert json.dumps(cleared)
