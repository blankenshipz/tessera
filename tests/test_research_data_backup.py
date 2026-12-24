"""Backup and restore check of the research data root, and its line on the scheduled receipt."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import shutil
import sqlite3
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
from tessera_control.dated_rows import CutSource, write_cut
from tessera_control.dated_rows_index import index_path
from tessera_control.dated_rows_segments import write_segmented_cut
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.research_data_config import CONFIG_FILE, write_private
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


# -- the owner's local verbs --------------------------------------------------------------------

SEGMENTED_CUT = "dreq_" + "b" * 32


def owner(capsys, *argv) -> tuple[int, dict]:
    """``tessera data ...``; a transport would be an error, since these verbs are local."""
    from tessera_control.cli import parser
    from tessera_control.research_owner_cli import run_research_owner

    def no_transport(*_a):
        raise AssertionError("a local verb asked for a transport")

    arguments = parser().parse_args(["data", *map(str, argv)])
    code = run_research_owner(arguments, transport_factory=no_transport)
    out, err = capsys.readouterr()
    return code, json.loads(err if code == 2 else out)


@pytest.fixture
def segmented(data) -> tuple[Path, str]:
    """The data root with a segmented cut too, and the digest of its one segment."""
    storage = LocalDatedDataStorage(data)
    manifest = write_segmented_cut(
        storage.log(CONNECTOR),
        storage.cut_directory(SEGMENTED_CUT),
        store=storage.segment_store(),
        as_of="2026-02-01T00:00:00Z",
        sources=[CutSource(CONNECTOR, "synthetic", "source")],
    )
    [entry] = manifest["segments"]
    return data, entry["sha256"]


def forget(backup: Path, name: str) -> None:
    """Drop a file and its manifest line, as if the backup had never held it."""
    (backup / name).unlink()
    path = backup / rdb.MANIFEST
    document = json.loads(path.read_text())
    del document["files"][name]
    path.write_text(json.dumps(document))


def test_owner_backup_delete_restore_and_check(tmp_path, segmented, capsys):
    data, sha256 = segmented
    before = {n: (data / n).read_bytes() for n in rdb.tree_files(data)[0] if ".lock" not in n}
    code, made = owner(capsys, "backup", "--out", tmp_path / "copy", "--data-root", data)
    assert code == 0 and made["ok"], made
    shutil.rmtree(data)
    code, checked = owner(capsys, "restore-check", tmp_path / "copy")
    assert code == 0 and checked["segments"] == {"referenced": 1, "verified": 1}, checked
    shutil.copytree(tmp_path / "copy", data)
    code, checked = owner(capsys, "restore-check", data)
    assert code == 0 and checked["ok"], checked
    assert {n: (data / n).read_bytes() for n in before} == before
    assert LocalDatedDataStorage(data).segment_store().path(sha256).is_file()


def test_owner_restore_check_fails_a_tampered_log(tmp_path, segmented, capsys):
    out = tmp_path / "copy"
    rdb.backup(segmented[0], out)
    log = log_of(out)
    log.write_bytes(log.read_bytes().replace(b"102", b"999", 1))
    restamp(out, f"logs/{CONNECTOR}/rows.jsonl")
    code, checked = owner(capsys, "restore-check", out)
    assert code == 1 and any(p.startswith("log_invalid") for p in problems(checked))


def test_owner_restore_check_needs_every_segment_a_cut_lists(tmp_path, segmented, capsys):
    data, sha256 = segmented
    out, name = tmp_path / "copy", f"segments/{sha256[:2]}/{sha256}"
    rdb.backup(data, out)
    content = (out / name).read_bytes()
    forget(out, name)
    assert rdb.restore_check(out)["ok"]  # only the reference shows the loss
    code, checked = owner(capsys, "restore-check", out)
    assert code == 1 and checked["ok"] is False
    named = {"path": name, "referenced_by": f"cuts/{SEGMENTED_CUT}/dated-rows.json"}
    assert checked["problems"] == [{**named, "problem": "segment_missing"}]
    (out / name).write_bytes(content[:-2] + b"!\n")
    restamp(out, name)
    code, checked = owner(capsys, "restore-check", out)
    assert code == 1 and checked["problems"] == [{**named, "problem": "segment_altered"}]


@pytest.mark.parametrize("damage", ["not_json", "unknown_version", "a_segment_dropped"])
def test_owner_restore_check_fails_an_unreadable_cut_manifest(tmp_path, segmented, capsys, damage):
    out, name = tmp_path / "copy", f"cuts/{SEGMENTED_CUT}/dated-rows.json"
    rdb.backup(segmented[0], out)
    manifest = json.loads((out / name).read_text())
    changed = {
        "not_json": "{",
        "unknown_version": json.dumps(manifest | {"version": "tessera-dated-rows-v9"}),
        "a_segment_dropped": json.dumps(manifest | {"segments": []}),
    }
    (out / name).write_text(changed[damage])
    restamp(out, name)
    code, checked = owner(capsys, "restore-check", out)
    [problem] = checked["problems"]
    assert code == 1 and problem["path"] == name
    assert problem["problem"].startswith("cut_manifest_unreadable")


def test_owner_restore_check_needs_every_segment_the_control_db_names(tmp_path, segmented, capsys):
    data, sha256 = segmented
    out = tmp_path / "copy"
    rdb.backup(data, out)
    initialize_state(tmp_path / "state")
    database = tmp_path / "state" / DATABASE_NAME

    def snapshot_file(digest):
        with sqlite3.connect(database) as connection:
            connection.execute(
                "INSERT INTO snapshot_external_files VALUES (?, 'a', ?, 1)", (digest[:8], digest)
            )
        connection.close()

    snapshot_file(sha256)
    code, checked = owner(capsys, "restore-check", out, "--control-db", database)
    assert code == 0 and checked["segments"]["verified"] == 1, checked
    snapshot_file("c" * 64)
    code, checked = owner(capsys, "restore-check", out, "--control-db", database)
    assert code == 1 and checked["problems"] == [
        {
            "path": f"segments/cc/{'c' * 64}",
            "problem": "segment_missing",
            "referenced_by": "control_db",
        }
    ]
    code, checked = owner(capsys, "restore-check", out, "--control-db", tmp_path / "none.sqlite3")
    assert code == 1 and "control_db_unreadable" in checked["problems"][0]["problem"]


def test_owner_reindex_rebuilds_a_lost_or_damaged_index(data, capsys):
    index = index_path(log_of(data))
    assert not index.exists()
    head = LocalDatedDataStorage(data).log(CONNECTOR).head_digest
    for _ in range(2):
        code, done = owner(capsys, "reindex", "--data-root", data)
        assert code == 0 and done["connectors"][CONNECTOR]["head_digest"] == head, done
        assert done["connectors"][CONNECTOR]["entry_count"] == 2
        with sqlite3.connect(index) as connection:
            assert connection.execute("SELECT count(*) FROM rows").fetchone() == (2,)
        connection.close()
        index.write_bytes(b"not a database")
    code, done = owner(capsys, "reindex", "--data-root", data, "tests.none")
    assert code == 1 and done["connectors"] == {
        "tests.none": {"ok": False, "problems": ["log_missing"]}
    }


@pytest.mark.parametrize("damage", ["edited", "cut_back"])
def test_owner_reindex_reports_a_tampered_log_and_keeps_its_index(data, capsys, damage):
    assert owner(capsys, "reindex", "--data-root", data, CONNECTOR)[0] == 0
    log, index = log_of(data), index_path(log_of(data))
    before, whole = index.read_bytes(), log.read_bytes()
    log.write_bytes(
        whole.replace(b"102", b"999", 1)
        if damage == "edited"
        else whole.splitlines(keepends=True)[0]
    )
    code, done = owner(capsys, "reindex", "--data-root", data)
    [problem] = done["connectors"][CONNECTOR]["problems"]
    expected = "log_invalid" if damage == "edited" else "log_lacks_the_ingest_journal_head"
    assert code == 1 and done["ok"] is False and problem.startswith(expected)
    assert index.read_bytes() == before


def test_owner_data_root_comes_from_the_config_or_the_flag(tmp_path, data, capsys, monkeypatch):
    monkeypatch.delenv("TESSERA_CONTROL_STATE_DIR", raising=False)
    code, refused = owner(capsys, "backup", "--out", tmp_path / "copy")
    assert code == 2 and "pass --data-root" in refused["error"]
    assert owner(capsys, "reindex")[0] == 2
    assert owner(capsys, "reindex", "--data-root", data, "../logs")[0] == 2

    initialize_state(tmp_path / "state")
    config = {"data_root": str(data)}
    write_private(tmp_path / "state" / CONFIG_FILE, json.dumps(config))
    database = tmp_path / "state" / DATABASE_NAME
    code, made = owner(capsys, "backup", "--out", tmp_path / "copy", "--control-db", database)
    assert code == 0 and set(made["connectors"]) == {CONNECTOR}, made
    monkeypatch.setenv("TESSERA_CONTROL_STATE_DIR", str(tmp_path / "state"))
    assert owner(capsys, "reindex")[0] == 0
    # Two configs that disagree are refused, never picked from.
    write_private(tmp_path / "other" / CONFIG_FILE, json.dumps({"data_root": "/elsewhere"}))
    monkeypatch.setenv("TESSERA_CONTROL_STATE_DIR", str(tmp_path / "other"))
    code, refused = owner(capsys, "backup", "--out", tmp_path / "2", "--control-db", database)
    assert code == 2 and "different data roots" in refused["error"]
    # A backup that cannot be made is a failure, not a bad argument.
    code, failed = owner(capsys, "backup", "--out", tmp_path / "copy", "--data-root", data)
    assert code == 1 and failed["ok"] is False and str(tmp_path) not in failed["error"]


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


@pytest.mark.parametrize("names", [("a", "b"), ("b", "a")])
def test_the_newest_backup_is_found_when_the_manifests_share_an_mtime(tmp_path, data, names):
    copies = tmp_path / "copies"
    copies.mkdir()
    old, new = names
    rdb.backup(data, copies / old, now=T0 - timedelta(days=9))
    newest = rdb.backup(data, copies / new, now=T0 - timedelta(hours=1))
    written = (copies / new / rdb.MANIFEST).stat().st_mtime_ns
    for name in names:
        os.utime(copies / name / rdb.MANIFEST, ns=(written, written))
    found = rdb.status(copies, max_age_seconds=86400, now=T0)
    assert (found["state"], found["manifest_sha256"]) == ("ok", newest["manifest_sha256"])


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
