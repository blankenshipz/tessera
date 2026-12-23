"""Backup and restore check of the research data root, and its line on the scheduled receipt."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import shutil
import subprocess
import sys
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from test_backup_schedule import T0, deps, receipts, setup
from test_connector_kit import HEADER, Clock

from tessera_control import research_data_backup as rdb
from tessera_control.backup_schedule import MONITORS_FILE, scheduled_pass
from tessera_control.connector_fixture import LocalFileConnector
from tessera_control.connector_kit import INGEST_JOURNAL, ingest
from tessera_control.dated_data_store import LocalDatedDataStorage
from tessera_control.dated_rows import write_cut
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.store import DATABASE_NAME, initialize_state

CONNECTOR = "local.files"
CUT = "dreq_" + "a" * 32


@pytest.fixture
def data(tmp_path) -> Path:
    """A data root written by the platform's own code: two ingests and a cut."""
    root = tmp_path / "data"
    storage = LocalDatedDataStorage(root)
    files = tmp_path / "files"
    files.mkdir()
    clock = Clock()
    for day in ("02", "03"):
        (files / "day.csv").write_text(HEADER + f"s1,close,2026-01-{day}T21:00:00Z,1{day}\n")
        report = ingest(
            LocalFileConnector(files, licence_label="synthetic"),
            {"paths": ["day.csv"]},
            log=storage.log(CONNECTOR),
            custody=storage.custody(CONNECTOR),
            clock=clock,
        )
        assert report.status == "appended", report.error
    write_cut(storage.log(CONNECTOR), storage.cut_directory(CUT), as_of="2026-02-01T00:00:00Z")
    return root


def log_of(root: Path) -> Path:
    return root / "logs" / CONNECTOR / "rows.jsonl"


def problems(result: dict) -> set[str]:
    found = {p["problem"] for p in result["problems"]}
    return found.union(*(c["problems"] for c in result["connectors"].values()))


def restamp(backup: Path, name: str) -> None:
    """Give a changed file its new digest, so only the deeper checks can object."""
    path = backup / rdb.MANIFEST
    document = json.loads(path.read_text())
    document["files"][name] = rdb.hash_file(backup / name)[0]
    path.write_text(json.dumps(document))


def test_a_backup_holds_everything_and_passes_the_check(tmp_path, data):
    out = tmp_path / "copy"
    result = rdb.backup(data, out)
    log = LocalDatedDataStorage(data).log(CONNECTOR)
    document = json.loads((out / rdb.MANIFEST).read_text())
    assert document["kind"] == rdb.KIND and document["format_version"] == 1
    assert document["control_schema_version"] == LATEST_SCHEMA_VERSION
    assert document["connectors"] == {
        CONNECTOR: {"head_digest": log.head_digest, "entry_count": 2, "ingest_journal": True}
    }
    names = set(document["files"])
    assert f"logs/{CONNECTOR}/rows.jsonl" in names
    assert {f"custody/{CONNECTOR}/{n}" for n in ("ingests.jsonl", "raw-index.jsonl")} <= names
    assert {f"cuts/{CUT}/dated-rows.json", f"cuts/{CUT}/dated-rows.jsonl"} <= names
    assert sum("/raw/" in n for n in names) == 2
    assert not any(n.endswith(".lock") for n in names) and "not_copied" not in document
    for name in names:
        assert (out / name).read_bytes() == (data / name).read_bytes()
    checked = rdb.restore_check(out)
    assert checked["ok"], checked
    assert checked["manifest_sha256"] == result["manifest_sha256"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["copy", "data", "files"]  # no staging


def test_the_log_copy_waits_for_the_writer_lock(tmp_path, data):
    done = threading.Event()

    def copy():
        rdb.backup(data, tmp_path / "copy")
        done.set()

    with open(str(log_of(data)) + ".lock", "a") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        thread = threading.Thread(target=copy)
        thread.start()
        assert not done.wait(0.3)
    thread.join(20)
    assert done.is_set() and rdb.restore_check(tmp_path / "copy")["ok"]


def test_a_lock_that_stays_busy_is_an_error_and_leaves_nothing(tmp_path, data, monkeypatch):
    monkeypatch.setattr(rdb, "LOCK_WAIT_SECONDS", 0.05)
    with open(str(log_of(data)) + ".lock", "a") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        with pytest.raises(rdb.DataBackupError, match="stayed busy"):
            rdb.backup(data, tmp_path / "copy")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["data", "files"]


@pytest.mark.parametrize("tail", ["torn", "unterminated"])
def test_a_killed_writers_last_line_is_settled_in_the_copy_only(tmp_path, data, tail):
    log = log_of(data)
    whole = log.read_bytes()
    log.write_bytes(whole + b'{"seq":3,"pr' if tail == "torn" else whole[:-1])
    before = log.read_bytes()
    rdb.backup(data, tmp_path / "copy")
    assert log.read_bytes() == before
    assert log_of(tmp_path / "copy").read_bytes() == whole
    assert rdb.restore_check(tmp_path / "copy")["ok"]


def test_a_long_torn_tail_is_found_across_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(rdb, "_CHUNK", 7)
    source = tmp_path / "a.jsonl"
    source.write_bytes(b'{"a":1}\n' + b'{"b":"' + b"x" * 50)
    assert rdb.copy_jsonl(source, tmp_path / "b.jsonl") == 56
    assert (tmp_path / "b.jsonl").read_bytes() == b'{"a":1}\n'


def test_segments_are_linked_and_copied_when_a_link_is_impossible(tmp_path, data, monkeypatch):
    paths = [data / "segments" / "s" / "0001.seg", log_of(data).parent / "segments" / "0002.seg"]
    for path in paths:
        path.parent.mkdir(parents=True)
        path.write_bytes(path.name.encode())
    rdb.backup(data, tmp_path / "linked")
    for path in paths:
        assert os.path.samefile(path, tmp_path / "linked" / path.relative_to(data))
    assert not os.path.samefile(log_of(data), log_of(tmp_path / "linked"))

    def cross_device(*_a, **_k):
        raise OSError(errno.EXDEV, "cross-device link")

    monkeypatch.setattr(os, "link", cross_device)
    rdb.backup(data, tmp_path / "copied")
    for path in paths:
        copy = tmp_path / "copied" / path.relative_to(data)
        assert not os.path.samefile(path, copy) and copy.read_bytes() == path.read_bytes()
    assert rdb.restore_check(tmp_path / "linked")["ok"]
    assert rdb.restore_check(tmp_path / "copied")["ok"]


def test_what_is_not_copied_is_named(tmp_path, data):
    (data / "notes.txt").write_text("mine")
    (data / "cuts" / "link").symlink_to("/etc/hostname")
    partial = next((data / "custody" / CONNECTOR / "raw").iterdir()) / "x.partial"
    partial.write_bytes(b"half")
    result = rdb.backup(data, tmp_path / "copy")
    assert result["not_copied"] == ["cuts/link", "notes.txt"]
    assert rdb.restore_check(tmp_path / "copy")["ok"]


def test_the_output_must_be_new_and_outside(tmp_path, data):
    (tmp_path / "there").mkdir()
    for out in (tmp_path / "there", data / "copy", tmp_path / "no" / "parent"):
        with pytest.raises(rdb.DataBackupError):
            rdb.backup(data, out)
    assert not (data / "copy").exists()


def test_a_changed_log_fails_even_with_a_matching_file_digest(tmp_path, data):
    out = tmp_path / "copy"
    rdb.backup(data, out)
    log = log_of(out)
    log.write_bytes(log.read_bytes().replace(b"102", b"999", 1))
    assert "sha256_mismatch" in problems(rdb.restore_check(out))
    restamp(out, f"logs/{CONNECTOR}/rows.jsonl")
    found = problems(rdb.restore_check(out))
    assert any(p.startswith("log_invalid") for p in found) and "sha256_mismatch" not in found


def test_a_truncated_log_disagrees_with_the_manifest(tmp_path, data):
    out = tmp_path / "copy"
    rdb.backup(data, out)
    log = log_of(out)
    log.write_bytes(log.read_bytes().splitlines(keepends=True)[0])
    restamp(out, f"logs/{CONNECTOR}/rows.jsonl")
    assert problems(rdb.restore_check(out)) == {"head_digest_mismatch", "entry_count_mismatch"}


def test_the_head_must_be_in_the_ingest_journal(tmp_path, data):
    journal = data / "custody" / CONNECTOR / INGEST_JOURNAL
    entries = journal.read_text().splitlines(keepends=True)
    journal.write_text("".join(entries[:2]))  # the first ingest only
    rdb.backup(data, tmp_path / "behind")
    assert problems(rdb.restore_check(tmp_path / "behind")) == {"head_not_in_ingest_journal"}
    journal.write_text("".join(entries[:3]))  # stopped after the second ``started`` entry
    rdb.backup(data, tmp_path / "started")
    assert rdb.restore_check(tmp_path / "started")["ok"]
    journal.unlink()
    rdb.backup(data, tmp_path / "none")
    assert problems(rdb.restore_check(tmp_path / "none")) == {"ingest_journal_missing"}


def test_missing_extra_and_damaged_files_are_each_named(tmp_path, data):
    out = tmp_path / "copy"
    rdb.backup(data, out)
    (out / "cuts" / CUT / "dated-rows.json").unlink()
    (out / "cuts" / CUT / "extra").write_text("x")
    (out / "link").symlink_to("/etc/hostname")
    with (out / "custody" / CONNECTOR / "raw-index.jsonl").open("a") as handle:
        handle.write("{}\n")
    result = rdb.restore_check(out)
    assert not result["ok"]
    assert {p["problem"] for p in result["problems"]} == {
        "file_missing", "not_in_manifest", "not_a_regular_file", "sha256_mismatch",
    }  # fmt: skip
    (out / rdb.MANIFEST).write_text("{")
    assert "manifest_unreadable" in rdb.restore_check(out)["problems"][0]["problem"]


def test_an_empty_data_root_backs_up_and_checks(tmp_path):
    (tmp_path / "data").mkdir()
    assert rdb.backup(tmp_path / "data", tmp_path / "copy")["connectors"] == {}
    assert rdb.restore_check(tmp_path / "copy")["ok"]


def test_the_command_line(tmp_path, data):
    initialize_state(tmp_path / "state")

    def call(*args):
        return subprocess.run(
            [sys.executable, "-m", "tessera_control.research_data_backup", *map(str, args)],
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
        )

    out = tmp_path / "copy"
    database = tmp_path / "state" / DATABASE_NAME
    made = call("backup", "--data-root", data, "--out", out, "--control-db", database)
    assert made.returncode == 0, made.stderr
    assert json.loads(made.stdout)["control_schema_version"] == LATEST_SCHEMA_VERSION
    assert json.loads(call("restore-check", out).stdout)["ok"] is True
    log_of(out).write_text("damaged\n")
    bad = call("restore-check", out)
    assert bad.returncode == 1 and json.loads(bad.stdout)["ok"] is False
    again = call("backup", "--data-root", data, "--out", out)
    assert again.returncode == 1 and str(tmp_path) not in again.stdout


# -- the scheduled backup receipt ---------------------------------------------------------------


def monitor(state: Path, **config) -> None:
    (state / MONITORS_FILE).write_text(json.dumps(config))


def test_the_receipt_says_nothing_until_it_is_configured(tmp_path):
    state, _root = setup(tmp_path)
    scheduled_pass(state, now=T0, deps=deps())
    [saved] = receipts(state)
    assert "research_data" not in saved and "sidecar_state" not in saved


def test_the_receipt_reports_ok_stale_and_absent(tmp_path, data):
    state, _root = setup(tmp_path)
    copies = tmp_path / "copies"
    copies.mkdir()
    monitor(state, research_data={"path": str(copies), "max_age_hours": 24})

    def section(now):
        result = scheduled_pass(state, trigger="manual", force=True, now=now, deps=deps())
        assert result["status"] == "complete" and "sidecar_state" not in result
        assert str(tmp_path) not in json.dumps(result)
        return result["research_data"]

    assert section(T0) == {"state": "absent", "manifest_sha256": None, "age_seconds": None}
    rdb.backup(data, copies / "old", now=T0 - timedelta(days=9))
    newest = rdb.backup(data, copies / "new", now=T0 - timedelta(hours=1))
    later = T0 + timedelta(minutes=1)
    assert section(later) == {
        "state": "ok",
        "manifest_sha256": newest["manifest_sha256"],
        "age_seconds": 3660.0,
    }
    assert section(T0 + timedelta(hours=30))["state"] == "stale"
    # The path may also be one backup itself.
    assert rdb.status(copies / "old", max_age_seconds=3600, now=T0)["state"] == "stale"
    # A backup from the future is not trusted as recent.
    assert rdb.status(copies, max_age_seconds=3600, now=T0 - timedelta(days=1))["state"] == "stale"
    shutil.rmtree(copies)
    assert section(T0 + timedelta(hours=31))["state"] == "absent"


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        '{"research_data": 1}',
        '{"research_data": {"path": "relative"}}',
        '{"research_data": {"path": "/x", "max_age_hours": "a"}}',
    ],
)
def test_a_bad_configuration_is_reported_and_never_fails_the_backup(tmp_path, text):
    state, _root = setup(tmp_path)
    (state / MONITORS_FILE).write_text(text)
    result = scheduled_pass(state, now=T0, deps=deps())
    assert result["status"] == "complete" and result["backup"]["verified"] is True
    assert result["research_data"]["state"] == "absent"
    assert result["research_data"]["error"] == "config_invalid"


def test_a_monitor_that_raises_never_fails_the_backup(tmp_path, monkeypatch):
    from tessera_control import backup_schedule

    def broken(*_a, **_k):
        raise RuntimeError("secret detail")

    monkeypatch.setitem(backup_schedule._MONITORS, "research_data", broken)
    state, _root = setup(tmp_path)
    monitor(state, research_data={"path": "/x"})
    result = scheduled_pass(state, now=T0, deps=deps())
    assert result["status"] == "complete"
    assert result["research_data"]["error"] == "RuntimeError"
    assert "secret detail" not in json.dumps(result)
