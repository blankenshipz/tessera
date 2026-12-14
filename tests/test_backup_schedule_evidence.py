"""ADR 0311: failed scheduled backup evidence, one retry, deferral on database errors,
pre-write prune, and sqlite error names in loop logs."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from test_backup_schedule import GIB, T0, deps, make_bundle, names, receipts, setup

from tessera_control import backup_schedule, recovery, sqlite_diagnostics, storage_retention
from tessera_control.backup_schedule import Deps, due, scheduled_pass
from tessera_control.recovery import backup_state
from tessera_control.storage_retention_backups import CONTENT, _restore_refusal
from tessera_control.storage_retention_models import RetentionPolicy, receipt_dir
from tessera_control.storage_retention_pressure import pressure_pass
from tessera_control.storage_retention_quarantine import drop_failed_backups, failed_backup_entries
from tessera_control.storage_retention_status import schedule_status
from tessera_control.store import StoreError

INTEGRITY = "Backup database integrity validation failed."


def _integrity_error() -> StoreError:
    error = StoreError(INTEGRITY)
    error.details = {
        "integrity": ["row 7 missing from index ix_events", "x" * 500],
        "foreign_key": {"count": 1, "truncated": False, "first": [["runs", "projects"]]},
    }
    return error


def flaky(failures: int):
    """A backup dep that writes a snapshot, then fails ``failures`` times before working."""
    calls = {"n": 0}

    def backup(state_dir, output, *, max_bytes=None):
        calls["n"] += 1
        if calls["n"] <= failures:
            output.mkdir(mode=0o700)
            (output / recovery.BACKUP_DATABASE).write_bytes(b"partial snapshot")
            raise _integrity_error()
        return backup_state(state_dir, output, max_bytes=max_bytes, record_health=False)

    return backup, calls


def test_retry_succeeds_records_first_failure_and_keeps_evidence(tmp_path):
    state, root = setup(tmp_path)
    backup, calls = flaky(1)
    result = scheduled_pass(state, now=T0, deps=deps(backup=backup))
    assert result["status"] == "complete", result
    assert calls["n"] == 2
    assert result["backup"]["retried"] is True and result["backup"]["verified"] is True
    first = result["backup"]["first_attempt"]
    assert first["reason"] == f"backup_failed: {INTEGRITY}"
    failure = first["failure"]
    assert failure["stage"] == "backup_state" and failure["error_type"] == "StoreError"
    assert failure["integrity"][0] == "row 7 missing from index ix_events"
    assert len(failure["integrity"][1]) == 200
    assert failure["foreign_key"] == {
        "count": 1,
        "truncated": False,
        "first": [["runs", "projects"]],
    }
    assert "scheduled_backup_retried" in result["alerts"]
    assert "scheduled_backup_failed" not in result["alerts"]
    # The failed snapshot is quarantined with the diagnostic, not deleted.
    held = failed_backup_entries(root)
    assert len(held) == 1
    sidecar = json.loads((root / ".quarantine" / f"{held[0]['name']}.json").read_text())
    assert sidecar["reason"] == "fresh_backup_failed"
    assert sidecar["diagnostic"]["integrity"][0].startswith("row 7")
    # No path in the receipt.
    assert str(tmp_path) not in json.dumps(receipts(state))
    # Health: a retried success is not a failure.
    assert schedule_status(state, now=T0)["status"] == "complete"


def test_retry_failure_fails_with_alert_and_keeps_one_evidence(tmp_path):
    state, root = setup(tmp_path)
    backup, calls = flaky(5)
    result = scheduled_pass(state, now=T0, deps=deps(backup=backup))
    assert calls["n"] == 2
    assert result["status"] == "failed" and "scheduled_backup_failed" in result["alerts"]
    assert result["backup"]["retried"] is True
    assert result["backup"]["first_attempt"]["failure"]["stage"] == "backup_state"
    assert len(failed_backup_entries(root)) == 1  # bounded: the newer replaced the older
    assert [d["reason"] for d in result["evidence_dropped"]] == ["superseded"]
    # A later failing pass still leaves only one.
    scheduled_pass(state, now=T0 + timedelta(hours=2), deps=deps(backup=backup))
    assert len(failed_backup_entries(root)) == 1


def test_a_staging_dir_without_snapshot_is_removed(tmp_path):
    state, root = setup(tmp_path)

    def broken(_s, output, *, max_bytes=None):
        output.mkdir()
        raise StoreError("Backup output must be a new directory under a regular parent.")

    result = scheduled_pass(state, now=T0, deps=deps(backup=broken))
    assert result["status"] == "failed"
    assert result["backup"]["staging_removed"] is True
    assert names(root) == []


def test_fresh_verify_failure_records_detail_and_retries(tmp_path):
    state, root = setup(tmp_path)
    seen = {"n": 0}

    def verify(path):
        seen["n"] += 1
        if seen["n"] == 1:
            raise _integrity_error()
        return recovery.verify_restorable(path)

    result = scheduled_pass(state, now=T0, deps=deps(verify=verify))
    assert result["status"] == "complete" and result["backup"]["retried"] is True
    assert result["backup"]["first_attempt"]["failure"]["stage"] == "fresh_verify"
    assert len(failed_backup_entries(root)) == 1


def test_no_retry_when_the_retry_would_not_fit_and_evidence_is_dropped_for_room(tmp_path):
    state, root = setup(tmp_path)
    backup, calls = flaky(5)
    tight = {"on": False}

    def usage(_p):
        free = GIB if tight["on"] else 50 * GIB
        return 100 * GIB, 100 * GIB - free, free

    def backup_then_tight(*a, **k):
        tight["on"] = True
        return backup(*a, **k)

    result = scheduled_pass(state, now=T0, deps=Deps(usage=usage, backup=backup_then_tight))
    assert calls["n"] == 1
    assert result["status"] == "failed"
    assert result["backup"]["retry"]["status"] == "refused"
    assert result["backup"]["evidence_dropped_for_room"] is True
    assert failed_backup_entries(root) == []


def test_no_retry_on_room_refusal(tmp_path):
    state, root = setup(tmp_path)
    backup, calls = flaky(5)

    def small(_p):
        return 100 * GIB, 99 * GIB, GIB

    result = scheduled_pass(state, now=T0, deps=Deps(usage=small, backup=backup))
    assert result["status"] == "refused" and calls["n"] == 0


def test_real_foreign_key_damage_is_recorded_and_quarantined(tmp_path):
    state, root = setup(tmp_path)
    calls = {"n": 0}

    def damaged(state_dir, output, *, max_bytes=None):
        calls["n"] += 1
        manifest = backup_state(state_dir, output, max_bytes=max_bytes, record_health=False)
        if calls["n"] == 1:
            snapshot = output / recovery.BACKUP_DATABASE
            connection = sqlite3.connect(snapshot)
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("UPDATE principals SET org_id='missing-org'")
            connection.commit()
            connection.close()
            (output / "manifest.json").unlink()  # as if validation failed before the manifest
            recovery._validate_snapshot(snapshot)
        return manifest

    result = scheduled_pass(state, now=T0, deps=deps(backup=damaged))
    assert result["status"] == "complete" and calls["n"] == 2
    failure = result["backup"]["first_attempt"]["failure"]
    assert result["backup"]["first_attempt"]["verify_error"] == INTEGRITY
    assert failure["integrity"] == []
    assert failure["foreign_key"]["first"] == [["principals", "organizations"]]
    assert len(failed_backup_entries(root)) == 1


def test_deferred_on_recent_database_error_is_not_an_attempt(tmp_path):
    state, root = setup(tmp_path)
    calls = {"n": 0}

    def counting(*a, **k):
        calls["n"] += 1
        return backup_state(*a, **k, record_health=False)

    errors = deps(backup=counting, recent_db_errors=lambda: ["SQLITE_CORRUPT"])
    result = scheduled_pass(state, now=T0, deps=errors)
    assert (result["status"], result["reason"]) == ("skipped", "control_db_errors_recent")
    assert calls["n"] == 0 and len(receipts(state)) == 1
    assert "scheduled_backup_deferred" not in result["alerts"]
    policy = RetentionPolicy(backup_root=str(root), scheduled_backup=True)
    assert due(state, policy, T0 + timedelta(minutes=1))[0] is True
    # Repeated deferral folds into one receipt; past the bound it alerts.
    later = scheduled_pass(state, now=T0 + timedelta(hours=7), deps=errors)
    assert len(receipts(state)) == 1 and later["repeat_count"] == 2
    assert "scheduled_backup_deferred" in later["alerts"]
    status = schedule_status(state, now=T0 + timedelta(hours=7))
    assert status["deferred"]["alert"] is True
    # Errors gone: the backup runs.
    done = scheduled_pass(state, now=T0 + timedelta(hours=7, minutes=5), deps=deps())
    assert done["status"] == "complete"


def test_recorder_counts_corruption_not_busy():
    sqlite_diagnostics.reset_database_errors()
    busy = sqlite3.OperationalError("database is locked")
    busy.sqlite_errorcode, busy.sqlite_errorname = 5, "SQLITE_BUSY"
    assert sqlite_diagnostics.note_database_error(busy) is False
    assert sqlite_diagnostics.note_database_error(sqlite3.IntegrityError("x")) is False
    corrupt = sqlite3.DatabaseError("database disk image is malformed")
    corrupt.sqlite_errorcode, corrupt.sqlite_errorname = 11, "SQLITE_CORRUPT"
    wrapped = RuntimeError("tick")
    wrapped.__cause__ = corrupt
    assert sqlite_diagnostics.note_database_error(wrapped) is True
    assert sqlite_diagnostics.recent_database_errors(300) == ["SQLITE_CORRUPT"]
    assert sqlite_diagnostics.recent_database_errors(300, clock=lambda: 1e12) == []
    sqlite_diagnostics.reset_database_errors()


def test_loop_label_names_the_sqlite_error_without_message(caplog):
    sqlite_diagnostics.reset_database_errors()
    error = sqlite3.DatabaseError("file /secret/path is not a database")
    error.sqlite_errorcode, error.sqlite_errorname = 26, "SQLITE_NOTADB"
    label = sqlite_diagnostics.loop_error_label(error)
    assert label == "DatabaseError sqlite_errorname=SQLITE_NOTADB sqlite_errorcode=26"
    assert "secret" not in label
    assert sqlite_diagnostics.loop_error_label(ValueError("x")) == "ValueError"
    assert sqlite_diagnostics.recent_database_errors(300) == ["SQLITE_NOTADB"]
    sqlite_diagnostics.reset_database_errors()
    log = logging.getLogger("tessera_control.salad_settled_cleanup")
    with caplog.at_level(logging.ERROR):
        log.error("settled group cleanup of one attempt failed: %s", label)
    assert "sqlite_errorname=SQLITE_NOTADB" in caplog.text


def _pressure_setup(tmp_path, bundles: int):
    state, root = setup(tmp_path, scheduled_backup_prune=True, disk_free_min_bytes=45 * GIB)
    for n in range(bundles):
        make_bundle(root, f"backup-{n}", n + 1, age_days=1 + n)

    def usage(_path):
        count = len([n for n in os.listdir(root) if n.startswith("backup-")])
        free = 50 * GIB + (20 * GIB if count < bundles else 0)
        return 200 * GIB, 200 * GIB - free, free

    mark = backup_schedule.live_watermark(state)
    return (
        state,
        root,
        Deps(usage=usage, watermark=lambda _s: mark + 1, estimate=lambda _s: 10 * GIB),
    )


def test_pre_prune_runs_when_the_backup_would_land_below_the_threshold(tmp_path):
    state, root, deps_ = _pressure_setup(tmp_path, 3)
    result = scheduled_pass(state, now=T0, deps=deps_)
    assert result["status"] == "complete", result
    assert result["pre_prune"]["status"] == "complete"
    assert result["pre_prune"]["deleted"] == 1 and result["pre_prune"]["floor"] == 2
    assert len([n for n in names(root) if n.startswith("backup-")]) == 3  # 2 kept + new


def test_pre_prune_respects_the_two_verified_floor(tmp_path):
    state, root, deps_ = _pressure_setup(tmp_path, 2)
    result = scheduled_pass(state, now=T0, deps=deps_)
    assert result["status"] == "complete", result
    assert result["pre_prune"]["status"] == "refused"
    assert result["pre_prune"]["deleted"] == 0
    assert {"backup-0", "backup-1"} <= set(names(root))


def test_pre_prune_drops_failed_backup_evidence_first(tmp_path):
    state, root, deps_ = _pressure_setup(tmp_path, 3)
    held = root / ".quarantine"
    held.mkdir()
    (held / "backup-auto-old.abcdef12").mkdir()
    (held / "backup-auto-old.abcdef12.json").write_text(
        json.dumps({"reason": "fresh_backup_failed", "quarantined_at": T0.isoformat()})
    )
    assert len(failed_backup_entries(root)) == 1
    result = scheduled_pass(state, now=T0, deps=deps_)
    assert result["pre_prune"]["evidence_dropped"] == 1
    assert not (held / "backup-auto-old.abcdef12").exists()


def test_pressure_pass_drops_failed_backup_evidence_before_any_backup(tmp_path):
    state, root = setup(tmp_path, scheduled_backup_prune=True, disk_free_min_bytes=45 * GIB)
    for n in range(3):
        make_bundle(root, f"backup-{n}", n + 1, age_days=1 + n)
    held = root / ".quarantine"
    held.mkdir()
    (held / "backup-auto-x.abcdef12").mkdir()
    (held / "backup-auto-x.abcdef12.json").write_text(
        json.dumps({"reason": "fresh_backup_failed", "quarantined_at": T0.isoformat()})
    )

    def free() -> int:
        return 50 * GIB if (held / "backup-auto-x.abcdef12").exists() else 46 * GIB + 50 * GIB

    result = pressure_pass(state, now=T0, free_bytes=lambda: free() - 10 * GIB)
    assert (result["status"], result["reason"]) == ("complete", "failed_backup_evidence_removed")
    assert len([n for n in os.listdir(root) if n.startswith("backup-")]) == 3
    assert failed_backup_entries(root) == []


def _raises(path: Path) -> StoreError:
    with pytest.raises(StoreError) as caught:
        recovery._validate_snapshot(path)
    return caught.value


def test_validate_snapshot_messages_are_unchanged(tmp_path):
    empty = Path(tmp_path) / "x.sqlite3"
    sqlite3.connect(empty).close()
    assert str(_raises(empty)) == "Backup schema does not match supported control tables."

    # Not a database: the fixed validation text, still classified as content by retention.
    garbage = Path(tmp_path) / "garbage.sqlite3"
    garbage.write_bytes(b"not a sqlite database" * 512)
    try:
        recovery._validate_snapshot(garbage)
    except StoreError as error:
        assert str(error) == "Backup database validation failed."
        assert isinstance(error.__cause__, sqlite3.DatabaseError)
        assert error.details["sqlite_errorname"] == "SQLITE_NOTADB"
        assert _restore_refusal(error).category == CONTENT
    else:
        pytest.fail("a file that is not a database validated")

    # Foreign-key damage: the fixed integrity text, still classified as content.
    state, _root = setup(tmp_path)
    bundle = Path(tmp_path) / "bundle"
    backup_state(state, bundle, record_health=False)
    snapshot = bundle / recovery.BACKUP_DATABASE
    connection = sqlite3.connect(snapshot)
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("UPDATE principals SET org_id='missing-org'")
    connection.commit()
    connection.close()
    error = _raises(snapshot)
    assert str(error) == INTEGRITY
    assert error.details["foreign_key"]["count"] >= 1
    assert _restore_refusal(error).category == CONTENT


def test_size_limit_failure_is_not_retried_and_its_snapshot_not_kept(tmp_path):
    state, root = setup(tmp_path)
    calls = {"n": 0}

    def too_big(_s, output, *, max_bytes=None):
        calls["n"] += 1
        output.mkdir(mode=0o700)
        (output / recovery.BACKUP_DATABASE).write_bytes(b"large partial snapshot")
        raise recovery._size_error("Backup exceeds its total size limit")

    result = scheduled_pass(state, now=T0, deps=deps(backup=too_big))
    assert calls["n"] == 1
    assert result["status"] == "failed" and "scheduled_backup_failed" in result["alerts"]
    record = result["backup"]
    assert record["verify_error"].startswith("Backup exceeds its total size limit")
    assert record["retry"] == {"status": "skipped", "reason": "size_limit"}
    assert record["evidence"] is None and record["evidence_dropped"] == "size_limit"
    assert record["staging_removed"] is True and record["failure"]["stage"] == "backup_state"
    assert failed_backup_entries(root) == [] and names(root) == []


def _quarantine_entry(root: Path, name: str, reason: str) -> Path:
    held = root / ".quarantine"
    held.mkdir(exist_ok=True)
    (held / name).mkdir()
    (held / name / "backup.sqlite3").write_bytes(b"x")
    (held / f"{name}.json").write_text(
        json.dumps({"reason": reason, "quarantined_at": T0.isoformat()})
    )
    return held / name


def test_drop_failed_backups_leaves_other_quarantine_and_live_bundles_alone(tmp_path):
    _state, root = setup(tmp_path)
    live = make_bundle(root, "backup-live", 1, age_days=1)
    failed = _quarantine_entry(root, "backup-auto-a.abcdef12", "fresh_backup_failed")
    unverified = _quarantine_entry(root, "backup-auto-b.abcdef12", "fresh_backup_unverified")
    content = _quarantine_entry(root, "backup-c.abcdef12", "content")
    stale = _quarantine_entry(root, ".backup-auto-d.partial.abcdef12", "stale_staging")
    dropped = drop_failed_backups(root, keep=0, why="evidence_dropped_for_room", now=T0)
    assert sorted(d["name"] for d in dropped) == [
        ".quarantine/backup-auto-a.abcdef12",
        ".quarantine/backup-auto-b.abcdef12",
    ]
    assert not failed.exists() and not unverified.exists()
    assert content.exists() and stale.exists()
    assert (root / ".quarantine" / "backup-c.abcdef12.json").exists()
    assert (live / "manifest.json").exists()


def _error(kind, code: int | None, name: str | None):
    error = kind("x")
    if code is not None:
        error.sqlite_errorcode, error.sqlite_errorname = code, name
    return error


@pytest.mark.parametrize(
    ("kind", "code", "name", "counts"),
    [
        (sqlite3.DatabaseError, 11, "SQLITE_CORRUPT", True),
        (sqlite3.DatabaseError, 26, "SQLITE_NOTADB", True),
        (sqlite3.OperationalError, 266, "SQLITE_IOERR_READ", True),
        (sqlite3.OperationalError, 13, "SQLITE_FULL", True),
        (sqlite3.OperationalError, 14, "SQLITE_CANTOPEN", True),
        (sqlite3.DatabaseError, None, None, True),
        (sqlite3.OperationalError, 1, "SQLITE_ERROR", False),
        (sqlite3.DatabaseError, 1, "SQLITE_ERROR", False),
        (sqlite3.OperationalError, 5, "SQLITE_BUSY", False),
        (sqlite3.OperationalError, 517, "SQLITE_BUSY_SNAPSHOT", False),
        (sqlite3.OperationalError, 6, "SQLITE_LOCKED", False),
        (sqlite3.OperationalError, 9, "SQLITE_INTERRUPT", False),
        (sqlite3.OperationalError, None, None, False),
        (sqlite3.IntegrityError, 19, "SQLITE_CONSTRAINT", False),
        (sqlite3.IntegrityError, None, None, False),
        (sqlite3.ProgrammingError, None, None, False),
    ],
)
def test_only_unwell_database_codes_defer_backups(kind, code, name, counts):
    sqlite_diagnostics.reset_database_errors()
    wrapped = RuntimeError("tick")
    wrapped.__cause__ = _error(kind, code, name)
    assert sqlite_diagnostics.defers_backup(wrapped) is counts
    label = sqlite_diagnostics.loop_error_label(wrapped)
    if name is not None:
        assert f"sqlite_errorname={name}" in label  # logged either way
    assert bool(sqlite_diagnostics.recent_database_errors(300)) is counts
    sqlite_diagnostics.reset_database_errors()


def test_a_busy_skip_inside_a_deferral_streak_keeps_its_start(tmp_path):
    state, _root = setup(tmp_path)
    errors = deps(recent_db_errors=lambda: ["SQLITE_CORRUPT"])
    first = scheduled_pass(state, now=T0, deps=errors)
    assert first["reason"] == "control_db_errors_recent"
    busy_at = T0 + timedelta(hours=3)
    stamp = busy_at.strftime("%Y%m%dT%H%M%S%f")
    storage_retention._write_receipt(
        backup_schedule.receipt_dir(state),
        f"{stamp}Z-busy{backup_schedule.SCHEDULE_SUFFIX}",
        {
            "kind": "scheduled_backup",
            "mode": "apply",
            "status": "skipped",
            "reason": "pass_busy",
            "started_at": busy_at.isoformat(),
            "finished_at": busy_at.isoformat(),
            "alerts": [],
        },
    )
    later = scheduled_pass(state, now=T0 + timedelta(hours=7), deps=errors)
    assert later["reason"] == "control_db_errors_recent"
    assert later["deferred"]["since"] == T0.isoformat()
    assert "scheduled_backup_deferred" in later["alerts"]
    assert len(receipts(state)) == 3
    # The next deferral folds into the newest receipt and still carries the start.
    again = scheduled_pass(state, now=T0 + timedelta(hours=8), deps=errors)
    assert again["repeat_count"] == 2 and again["deferred"]["since"] == T0.isoformat()
    assert len(receipts(state)) == 3


def _room_setup(tmp_path: Path, backup=None):
    """Four old verified backups, ``backup_keep_last: 2`` with a one-day age rule, and room for
    the new backup only once at most two backups are left (the room check prunes, ADR 0285)."""
    state, root = setup(
        tmp_path, scheduled_backup_prune=True, backup_keep_last=2, backup_max_age_days=1
    )
    for n in range(4):
        make_bundle(root, f"backup-{n}", n + 1, age_days=2 + n)

    def usage(_path):
        count = len([n for n in os.listdir(root) if n.startswith("backup-")])
        free = 6 * GIB // 5 if count > 2 else 50 * GIB
        return 100 * GIB, 100 * GIB - free, free

    mark = backup_schedule.live_watermark(state)
    extra = {} if backup is None else {"backup": backup}
    return (
        state,
        root,
        Deps(
            usage=usage,
            watermark=lambda _s: mark + 1,
            estimate=lambda _s: 500 << 20,
            **extra,
        ),
    )


def _live_backups(root: Path) -> list[str]:
    return sorted(n for n in names(root) if n.startswith("backup-"))


def test_room_prune_then_backup_still_runs_the_post_backup_prune(tmp_path):
    state, root, deps_ = _room_setup(tmp_path)
    result = scheduled_pass(state, now=T0, deps=deps_)
    assert result["status"] == "complete", result
    assert result["room_prune"]["status"] == "complete"
    assert result["room_prune"]["deleted"] == 2  # backup-3, backup-2 (the oldest)
    assert result["retention"]["status"] == "complete"
    assert result["retention"]["deleted"] == 1  # backup-1: the new one is kept
    new = result["backup"]["name"]
    assert _live_backups(root) == sorted(["backup-0", new])  # keep_last verified fulls
    [saved] = receipts(state)
    assert saved["room_prune"]["deleted"] == 2 and saved["retention"]["deleted"] == 1


def test_room_prune_then_retried_backup_still_runs_the_post_backup_prune(tmp_path):
    backup, calls = flaky(1)
    state, root, deps_ = _room_setup(tmp_path, backup=backup)
    result = scheduled_pass(state, now=T0, deps=deps_)
    assert result["status"] == "complete", result
    assert calls["n"] == 2 and result["backup"]["retried"] is True
    assert result["backup"]["verified"] is True
    assert result["room_prune"]["deleted"] == 2
    assert result["retention"]["deleted"] == 1
    assert _live_backups(root) == sorted(["backup-0", result["backup"]["name"]])


def test_room_prune_then_failed_retry_prunes_nothing_after(tmp_path):
    backup, calls = flaky(2)
    state, root, deps_ = _room_setup(tmp_path, backup=backup)
    result = scheduled_pass(state, now=T0, deps=deps_)
    assert result["status"] == "failed", result
    assert calls["n"] == 2
    assert result["room_prune"]["deleted"] == 2
    assert result["retention"] is None  # no prune after a failed pass
    assert _live_backups(root) == ["backup-0", "backup-1"]


def test_no_room_prune_keeps_the_single_post_backup_prune(tmp_path):
    state, root = setup(
        tmp_path, scheduled_backup_prune=True, backup_keep_last=2, backup_max_age_days=1
    )
    for n in range(2):
        make_bundle(root, f"backup-{n}", n + 1, age_days=2 + n)
    mark = backup_schedule.live_watermark(state)
    result = scheduled_pass(state, now=T0, deps=deps(watermark=lambda _s: mark + 1))
    assert result["status"] == "complete", result
    assert result["room_prune"] is None
    assert result["retention"]["deleted"] == 1  # backup-1
    assert _live_backups(root) == sorted(["backup-0", result["backup"]["name"]])


def test_timer_tick_counts_a_room_prune_as_its_one_prune(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        backup_schedule,
        "scheduled_pass",
        lambda *_a, **_k: {"status": "refused", "room_prune": {"deleted": 1}, "retention": None},
    )

    def pressure(_state, _policy, *, stop=None, pruned_this_tick=False):
        seen["pruned"] = pruned_this_tick

    monkeypatch.setattr("tessera_control.storage_retention_pressure.pressure_pass", pressure)
    state, _root = setup(tmp_path)
    storage_retention.tick(state, None)
    assert seen["pruned"] is True


def test_a_real_refused_pass_after_a_room_prune_prunes_nothing_more_this_tick(
    tmp_path, monkeypatch
):
    """The room is still short after the room prune: the real ``_locked_pass`` refuses, runs no
    post-backup prune, and the tick's disk-pressure pass is told this tick already pruned."""
    state, root, deps_ = _room_setup(tmp_path)
    # A threshold above any real disk's free space: the pressure pass would prune if allowed.
    policy_file = state / storage_retention.POLICY_FILE
    knobs = json.loads(policy_file.read_text())
    policy_file.write_text(json.dumps({**knobs, "disk_free_min_bytes": 1 << 62}))

    def tight(_path):
        return 100 * GIB, 100 * GIB - GIB // 2, GIB // 2  # never room, whatever is pruned

    real = deps_
    monkeypatch.setattr(
        backup_schedule,
        "Deps",
        lambda: Deps(usage=tight, watermark=real.watermark, estimate=real.estimate),
    )
    seen: dict = {}
    from tessera_control import storage_retention_pressure

    real_pressure = storage_retention_pressure.pressure_pass

    def pressure(state_dir, policy, *, stop=None, pruned_this_tick=False):
        seen["pruned"] = pruned_this_tick
        seen["before"] = _live_backups(root)
        seen["result"] = real_pressure(
            state_dir, policy, stop=stop, pruned_this_tick=pruned_this_tick
        )

    monkeypatch.setattr(storage_retention_pressure, "pressure_pass", pressure)
    storage_retention.tick(state, None)
    [saved] = receipts(state)
    assert saved["status"] == "refused" and saved["trigger"] == "timer"
    assert saved["room_prune"]["status"] == "complete" and saved["room_prune"]["deleted"] == 2
    assert saved["retention"] is None  # no second prune after a refused pass
    assert seen["pruned"] is True
    assert seen["result"]["reason"] == "pruned_this_tick"
    assert _live_backups(root) == seen["before"] == ["backup-0", "backup-1"]


def _pressure_receipts(state: Path) -> list[dict]:
    paths = sorted(receipt_dir(state).glob("*.pressure.json"))
    return [json.loads(p.read_text()) for p in paths]


@pytest.mark.parametrize(
    "retention",
    [
        {"status": "complete", "deleted": 0, "reason": "recent_verified_backup"},
        {"status": "complete", "deleted": 0, "reason": "up_to_date"},
        {"status": "refused", "deleted": 0, "reason": "RetentionError"},
    ],
    ids=["recent_verified_backup", "up_to_date", "refused"],
)
def test_a_skipped_pass_with_a_no_op_prune_does_not_stop_the_pressure_prune(
    tmp_path, monkeypatch, retention
):
    """The scheduled pass skips and its post-pass prune deletes nothing; free space is below
    the threshold: the tick's disk-pressure prune still runs (ADR 0289)."""
    state, root = setup(
        tmp_path,
        backup_keep_last=2,
        disk_free_min_bytes=1 << 62,
        disk_pressure_auto_apply=True,
    )
    for n in range(4):
        make_bundle(root, f"backup-{n}", n + 1, age_days=n)
    summary = {
        "status": "skipped",
        "reason": retention["reason"],
        "room_prune": None,
        "retention": {"run_id": None, "bytes_freed": 0, **retention},
    }
    monkeypatch.setattr(backup_schedule, "scheduled_pass", lambda *_a, **_k: summary)
    monkeypatch.setattr(storage_retention, "free_space_reader", lambda _policy: lambda: 10)
    storage_retention.tick(state, None)
    [receipt] = _pressure_receipts(state)
    assert receipt["status"] == "complete" and receipt["deleted"]
    assert len(_live_backups(root)) == 2  # pruned down to the floor, never below


def test_a_real_recent_backup_skip_leaves_the_pressure_step_its_turn(tmp_path, monkeypatch):
    """Un-stubbed: a verified bundle minutes old makes the real ``_locked_pass`` take the
    ``recent_verified_backup`` skip; its post-pass prune deletes nothing, so the pressure step
    is not told this tick pruned and leaves its own receipt."""
    state, root = setup(
        tmp_path,
        scheduled_backup_prune=True,
        backup_keep_last=3,
        disk_free_min_bytes=1 << 62,  # above any real disk's free space
        disk_pressure_auto_apply=True,
    )
    for n in range(2):
        make_bundle(root, f"backup-{n}", n + 1, age_days=2 + n)
    fresh = make_bundle(root, "backup-deploy", 9, age_days=2 / 1440)
    mark = json.loads((fresh / "manifest.json").read_text())["event_watermark"]
    monkeypatch.setattr(
        backup_schedule,
        "Deps",
        lambda: Deps(
            usage=lambda _p: (100 * GIB, 50 * GIB, 50 * GIB), watermark=lambda _s: mark + 1
        ),
    )
    seen: dict = {}
    from tessera_control import storage_retention_pressure

    real_pressure = storage_retention_pressure.pressure_pass

    def pressure(state_dir, policy, *, stop=None, pruned_this_tick=False):
        seen["pruned"] = pruned_this_tick
        return real_pressure(state_dir, policy, stop=stop, pruned_this_tick=pruned_this_tick)

    monkeypatch.setattr(storage_retention_pressure, "pressure_pass", pressure)
    storage_retention.tick(state, None)
    [saved] = receipts(state)
    assert (saved["status"], saved["reason"]) == ("skipped", "recent_verified_backup")
    assert saved["retention"] is not None and saved["retention"]["deleted"] == 0
    assert seen["pruned"] is False
    [pressure_receipt] = _pressure_receipts(state)
    assert pressure_receipt["reason"] != "pruned_this_tick"
    assert pressure_receipt["status"] in {"complete", "refused"}
    assert len(_live_backups(root)) >= 2  # never below the floor


def test_concurrent_deferrals_keep_one_receipt_and_its_since(tmp_path, monkeypatch):
    """Two deferral passes at once (the timer and a manual pass, say): the in-process lock
    serializes the fold, so there is one receipt, no lost count and the streak start holds."""
    import threading

    state, _root = setup(tmp_path)
    errors = deps(recent_db_errors=lambda: ["SQLITE_CORRUPT"])
    start = scheduled_pass(state, now=T0, deps=errors)
    assert start["reason"] == "control_db_errors_recent"
    real_start = backup_schedule._streak_start
    inside = {"now": 0, "most": 0}
    guard = threading.Lock()

    def slow_start(*args, **kwargs):
        with guard:
            inside["now"] += 1
            inside["most"] = max(inside["most"], inside["now"])
        try:
            threading.Event().wait(0.2)  # widen the read-modify-write window
            return real_start(*args, **kwargs)
        finally:
            with guard:
                inside["now"] -= 1

    monkeypatch.setattr(backup_schedule, "_streak_start", slow_start)
    barrier = threading.Barrier(2)
    results: list = []

    def run(offset: int) -> None:
        barrier.wait()
        results.append(scheduled_pass(state, now=T0 + timedelta(hours=offset), deps=errors))

    threads = [threading.Thread(target=run, args=(hours,)) for hours in (1, 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(results) == 2 and inside["most"] == 1
    [saved] = receipts(state)
    assert saved["reason"] == "control_db_errors_recent"
    assert saved["deferred"]["since"] == T0.isoformat()
    assert saved["repeat_count"] == 3
    assert all(r["deferred"]["since"] == T0.isoformat() for r in results)


def test_concurrent_first_deferrals_start_one_streak(tmp_path, monkeypatch):
    import threading

    state, _root = setup(tmp_path)
    errors = deps(recent_db_errors=lambda: ["SQLITE_CORRUPT"])
    real_start = backup_schedule._streak_start

    def slow_start(*args, **kwargs):
        threading.Event().wait(0.2)
        return real_start(*args, **kwargs)

    monkeypatch.setattr(backup_schedule, "_streak_start", slow_start)
    barrier = threading.Barrier(2)
    results: list = []

    def run(offset: int) -> None:
        barrier.wait()
        results.append(scheduled_pass(state, now=T0 + timedelta(minutes=offset), deps=errors))

    threads = [threading.Thread(target=run, args=(m,)) for m in (0, 1)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    [saved] = receipts(state)
    assert saved["repeat_count"] == 2
    assert {r["deferred"]["since"] for r in results} == {saved["deferred"]["since"]}
