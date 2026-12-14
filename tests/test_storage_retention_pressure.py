"""The disk-pressure prune that runs on every storage retention timer tick (ADR 0289)."""

from __future__ import annotations

import json
import logging
import time
from datetime import timedelta
from pathlib import Path

import pytest
from test_storage_retention_backups import NOW, make_bundle

from tessera_control import observability, recovery, storage_retention
from tessera_control import storage_retention_status as status_mod
from tessera_control.storage_retention_models import POLICY_FILE, RECEIPT_DIR
from tessera_control.storage_retention_pressure import pressure_pass

THRESHOLD = 10**12  # larger than any test bundle, so one deletion never relieves it
LOW = lambda: 10  # noqa: E731 - below the threshold
HIGH = lambda: 10**13  # noqa: E731 - above the threshold
AGES = ((1, 4), (2, 3), (3, 2), (4, 1))


def setup(tmp_path: Path, ages=AGES, **knobs):
    state = tmp_path / "state"
    root = tmp_path / "backups"
    state.mkdir()
    root.mkdir()
    for n, age in ages:
        make_bundle(root, n, age)
    settings = {
        "backup_root": str(root),
        "scheduled_backup": False,
        "disk_free_min_bytes": THRESHOLD,
        "disk_pressure_auto_apply": True,  # explicit opt-in; unset follows prune_enabled
        **knobs,
    }
    (state / POLICY_FILE).write_text(json.dumps(settings))
    return state, root


def names(root: Path) -> list[str]:
    return sorted(p.name for p in root.iterdir())


def pressure_files(state: Path) -> list[Path]:
    return sorted((state / RECEIPT_DIR).glob("*.pressure.json"))


def retention_files(state: Path) -> list[Path]:
    directory = state / RECEIPT_DIR
    if not directory.exists():
        return []
    return sorted(
        p
        for p in directory.glob("*.json")
        if not p.name.endswith((".pressure.json", ".backup.json"))
    )


def read(path: Path) -> dict:
    return json.loads(path.read_text())


def test_below_threshold_prunes_the_oldest_beyond_the_floor(tmp_path):
    state, root = setup(tmp_path)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "complete"
    assert names(root) == ["backup-3", "backup-4"]
    (path,) = pressure_files(state)
    receipt = read(path)
    assert receipt["status"] == "complete" and receipt["kind"] == "disk_pressure_prune"
    assert receipt["plan_digest"] and receipt["retention_run_id"]
    assert sorted(d["path"] for d in receipt["deleted"]) == ["backup-1", "backup-2"]
    assert all("disk_pressure" in d["reasons"] for d in receipt["deleted"])
    (run_path,) = retention_files(state)
    run_receipt = read(run_path)
    assert run_receipt["run_id"] == receipt["retention_run_id"]
    assert run_receipt["disk_pressure"] is True
    assert run_receipt["trigger"] == "timer" and run_receipt["scope"] == "backups"


def test_above_threshold_deletes_nothing_and_writes_no_receipt(tmp_path):
    state, root = setup(tmp_path)
    result = pressure_pass(state, now=NOW, free_bytes=HIGH)
    assert result["status"] == "ok"
    assert len(names(root)) == 4
    assert pressure_files(state) == [] and retention_files(state) == []


def test_the_min_restorable_floor_is_never_breached(tmp_path):
    state, root = setup(tmp_path, ages=((1, 3), (2, 1)))
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "refused" and result["reason"] == "nothing_removable_above_floor"
    assert names(root) == ["backup-1", "backup-2"]
    _, alerts, _ = observability._scheduled_backup_health(state, NOW)
    assert "disk_pressure_prune_refused" in {a["code"] for a in alerts}


def test_a_raised_floor_protects_three_bundles(tmp_path):
    state, root = setup(tmp_path, ages=((1, 3), (2, 2), (3, 1)), backup_min_restorable=3)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "refused" and result["reason"] == "nothing_removable_above_floor"
    assert len(names(root)) == 3


def test_a_held_pass_lock_skips_the_prune(tmp_path):
    state, root = setup(tmp_path)
    with storage_retention.pass_lock(state):
        result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "skipped" and result["reason"] == "pass_busy"
    assert len(names(root)) == 4


def test_a_bundle_held_by_a_restore_is_not_deleted(tmp_path):
    state, root = setup(tmp_path)
    with recovery.bundle_hold(root / "backup-1", exclusive=False):
        result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert (root / "backup-1").is_dir()
    assert result["status"] == "failed"
    (path,) = pressure_files(state)
    receipt = read(path)
    assert any(f["reason"] and "in use by a restore" in f["reason"] for f in receipt["failed"])
    assert "disk_pressure_prune_failed" in receipt["alerts"]


def test_unreadable_free_space_fails_closed(tmp_path):
    state, root = setup(tmp_path)

    def broken() -> int:
        raise OSError("no such device")

    result = pressure_pass(state, now=NOW, free_bytes=broken)
    assert result["status"] == "refused" and result["reason"] == "disk_unreadable"
    assert len(names(root)) == 4
    assert status_mod.pressure_status(state)["status"] == "refused"


def test_a_rerun_under_pressure_never_goes_below_the_floor(tmp_path):
    state, root = setup(tmp_path)
    assert pressure_pass(state, now=NOW, free_bytes=LOW)["status"] == "complete"
    assert pressure_pass(state, now=NOW, free_bytes=LOW)["status"] == "refused"
    assert names(root) == ["backup-3", "backup-4"]


def test_repeated_refusals_fold_and_recovery_clears_once(tmp_path):
    state, root = setup(tmp_path, ages=((1, 3), (2, 1)))
    pressure_pass(state, now=NOW, free_bytes=LOW)
    pressure_pass(state, now=NOW, free_bytes=LOW)
    (path,) = pressure_files(state)
    assert read(path)["repeat_count"] == 2 and read(path)["status"] == "refused"
    assert len(names(root)) == 2

    # receipts sort by their timestamped name, so later passes need later clocks
    later = NOW + timedelta(minutes=10)
    cleared = pressure_pass(state, now=later, free_bytes=HIGH)
    assert cleared["status"] == "cleared"
    assert len(pressure_files(state)) == 2
    assert status_mod.pressure_status(state)["status"] == "cleared"
    assert (
        pressure_pass(state, now=later + timedelta(minutes=10), free_bytes=HIGH)["status"] == "ok"
    )
    assert len(pressure_files(state)) == 2


def test_auto_apply_covers_pressure_and_the_step_stays_out(tmp_path):
    state, root = setup(tmp_path, auto_apply=True)
    assert pressure_pass(state, now=NOW, free_bytes=LOW)["status"] == "covered_by_auto_apply"
    assert len(names(root)) == 4 and pressure_files(state) == []


def assert_one_skipped(state: Path, reason: str) -> dict:
    [path] = pressure_files(state)
    receipt = read(path)
    assert receipt["status"] == "skipped" and receipt["reason"] == reason
    assert receipt["deleted"] == [] and receipt["alerts"] == []
    return receipt


def test_the_knob_turns_the_step_off(tmp_path):
    state, root = setup(tmp_path, disk_pressure_auto_apply=False)
    assert pressure_pass(state, now=NOW, free_bytes=LOW)["status"] == "disabled"
    assert len(names(root)) == 4
    assert_one_skipped(state, "disabled: disk_pressure_auto_apply_false")


def test_one_prune_per_tick(tmp_path):
    state, root = setup(tmp_path)
    result = pressure_pass(state, now=NOW, free_bytes=LOW, pruned_this_tick=True)
    assert result["status"] == "skipped" and result["reason"] == "pruned_this_tick"
    assert len(names(root)) == 4 and retention_files(state) == []
    assert assert_one_skipped(state, "pruned_this_tick")["free_bytes"] == 10


def test_run_with_disk_pressure_rechecks_free_space_and_is_timer_only(tmp_path):
    state, root = setup(tmp_path)
    common = {"mode": "apply", "now": NOW, "backups_only": True, "disk_pressure": True}
    plan = storage_retention.run(state, mode="dry_run", trigger="timer", now=NOW, backups_only=True)
    with pytest.raises(storage_retention.RetentionError, match="no longer below"):
        storage_retention.run(
            state,
            trigger="timer",
            expect_plan_digest=plan["plan_digest"],
            free_bytes=HIGH,
            **common,
        )
    with pytest.raises(storage_retention.RetentionError):
        storage_retention.run(
            state,
            trigger="manual",
            expect_plan_digest=plan["plan_digest"],
            free_bytes=LOW,
            **common,
        )
    assert len(names(root)) == 4


def test_tick_prunes_under_pressure(tmp_path, monkeypatch):
    state, root = setup(tmp_path)
    monkeypatch.setattr(storage_retention, "free_space_reader", lambda policy: LOW)
    storage_retention.tick(state, None)
    assert "backup-1" not in names(root) and "backup-4" in names(root)
    assert len(names(root)) >= 2
    receipt = read(pressure_files(state)[-1])
    assert receipt["status"] == "complete"


def _tick_under_pressure(state: Path, monkeypatch) -> None:
    monkeypatch.setattr(storage_retention, "free_space_reader", lambda policy: LOW)
    storage_retention.tick(state, None)


def test_explicit_prune_false_wins_over_the_knob(tmp_path, monkeypatch):
    state, root = setup(tmp_path, scheduled_backup_prune=False)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "disabled"
    assert result["reason"] == "scheduled_backup_prune_false"
    _tick_under_pressure(state, monkeypatch)
    assert len(names(root)) == 4
    # The direct pass (at NOW) and the tick (now) are months apart, so they do not fold.
    receipts = list(map(read, pressure_files(state)))
    assert len(receipts) == 2
    assert {(r["status"], r["reason"]) for r in receipts} == {
        ("skipped", "disabled: scheduled_backup_prune_false")
    }
    # The tick still only reports: every plan receipt it wrote is a dry run.
    reports = [r for r in map(read, retention_files(state)) if r.get("mode") != "verify"]
    assert all(r["mode"] == "dry_run" for r in reports)


def test_an_existing_policy_without_pruning_stays_report_only(tmp_path, monkeypatch):
    state, root = setup(tmp_path, disk_pressure_auto_apply=None)
    (state / POLICY_FILE).write_text(
        json.dumps(
            {
                k: v
                for k, v in read(state / POLICY_FILE).items()
                if k not in {"scheduled_backup", "disk_pressure_auto_apply"}
            }
        )
    )
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "disabled" and result["reason"] == "pruning_not_enabled"
    _tick_under_pressure(state, monkeypatch)
    assert len(names(root)) == 4
    receipts = list(map(read, pressure_files(state)))
    assert len(receipts) == 2 and all(r["deleted"] == [] for r in receipts)
    assert {(r["status"], r["reason"]) for r in receipts} == {
        ("skipped", "disabled: pruning_not_enabled")
    }
    reports = [r for r in map(read, retention_files(state)) if r.get("mode") != "verify"]
    assert all(r["mode"] == "dry_run" for r in reports)


def test_unset_knob_follows_scheduled_prune(tmp_path):
    state, root = setup(tmp_path, scheduled_backup=True, disk_pressure_auto_apply=None)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "complete"
    assert "backup-1" not in names(root) and len(names(root)) >= 2


def test_explicit_opt_in_deletes_without_other_authority(tmp_path, monkeypatch):
    state, root = setup(tmp_path, disk_pressure_auto_apply=True)
    _tick_under_pressure(state, monkeypatch)
    assert "backup-1" not in names(root) and "backup-4" in names(root)
    assert read(pressure_files(state)[-1])["status"] == "complete"


def _report_only(tmp_path: Path):
    return setup(tmp_path, disk_pressure_auto_apply=None, scheduled_backup=False)


def test_a_disabled_step_under_pressure_leaves_a_skipped_receipt_and_a_log_line(
    tmp_path, monkeypatch, caplog
):
    state, root = _report_only(tmp_path)
    monkeypatch.setattr(storage_retention, "free_space_reader", lambda policy: LOW)
    logger = "tessera_control.storage_retention_pressure"
    with caplog.at_level(logging.INFO, logger=logger):
        storage_retention.tick(state, None)
    receipt = assert_one_skipped(state, "disabled: pruning_not_enabled")
    assert receipt["free_bytes"] == 10 and receipt["repeat_count"] == 1
    assert len(names(root)) == 4
    warnings = [r for r in caplog.records if r.name == logger and r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "pruning_not_enabled" in warnings[0].getMessage()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=logger):
        storage_retention.tick(state, None)
    receipt = assert_one_skipped(state, "disabled: pruning_not_enabled")
    assert receipt["repeat_count"] == 2
    assert not [r for r in caplog.records if r.name == logger and r.levelno >= logging.WARNING]
    assert len(names(root)) == 4


def test_a_disabled_step_above_the_threshold_writes_nothing(tmp_path, monkeypatch, caplog):
    state, root = _report_only(tmp_path)
    monkeypatch.setattr(storage_retention, "free_space_reader", lambda policy: HIGH)
    logger = "tessera_control.storage_retention_pressure"
    with caplog.at_level(logging.DEBUG, logger=logger):
        result = pressure_pass(state, now=NOW)
        storage_retention.tick(state, None)
    assert result["status"] == "disabled" and "run_id" not in result
    assert pressure_files(state) == [] and len(names(root)) == 4
    assert not [r for r in caplog.records if r.name == logger]


def test_a_stay_out_receipt_does_not_hide_an_earlier_refusal(tmp_path):
    state, root = setup(tmp_path, backup_min_restorable=4)
    assert pressure_pass(state, now=NOW, free_bytes=LOW)["status"] == "refused"
    [refused] = pressure_files(state)
    policy = json.loads((state / POLICY_FILE).read_text())
    (state / POLICY_FILE).write_text(json.dumps({**policy, "disk_pressure_auto_apply": False}))
    later = NOW + timedelta(hours=1)
    assert pressure_pass(state, now=later, free_bytes=LOW)["status"] == "disabled"
    assert pressure_pass(state, now=later, free_bytes=LOW, pruned_this_tick=True)
    assert pressure_files(state) == [refused]
    assert read(refused)["status"] == "refused"
    # Once free space recovers, the refusal still ends in one cleared receipt.
    (state / POLICY_FILE).write_text(json.dumps(policy))
    assert pressure_pass(state, now=later, free_bytes=HIGH)["status"] == "cleared"
    assert len(names(root)) == 4


def _wait_for(condition, seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def _dry_runs(state: Path) -> list[dict]:
    return [r for r in map(read, retention_files(state)) if r.get("mode") == "dry_run"]


def _timer_setup(tmp_path: Path, monkeypatch):
    state, root = setup(
        tmp_path, disk_pressure_auto_apply=None, scheduled_backup=False, timer_interval_seconds=3600
    )
    monkeypatch.setattr(storage_retention, "free_space_reader", lambda policy: LOW)
    monkeypatch.setattr(storage_retention, "POLICY_POLL_SECONDS", 0.05)
    return state, root


def test_policy_enabled_during_a_tick_is_applied_without_waiting_the_interval(
    tmp_path, monkeypatch
):
    state, root = _timer_setup(tmp_path, monkeypatch)
    handle = storage_retention.start_background(state)
    try:
        assert _wait_for(lambda: _dry_runs(state))
        assert "backup-1" in names(root)
        policy = json.loads((state / POLICY_FILE).read_text())
        # Indented, so the size changes too: detection must not rest on mtime alone.
        edited = {**policy, "disk_pressure_auto_apply": True}
        (state / POLICY_FILE).write_text(json.dumps(edited, indent=2))
        assert _wait_for(
            lambda: any(read(p)["status"] == "complete" for p in pressure_files(state))
        )
        assert "backup-1" not in names(root) and len(names(root)) >= 2
    finally:
        handle.stop()
    assert not handle.thread.is_alive()


def test_unchanged_policy_does_not_tick_early(tmp_path, monkeypatch):
    state, _root = _timer_setup(tmp_path, monkeypatch)
    calls: list[int] = []
    real_tick = storage_retention.tick

    def counting(*args, **kwargs):
        calls.append(1)
        return real_tick(*args, **kwargs)

    monkeypatch.setattr(storage_retention, "tick", counting)
    handle = storage_retention.start_background(state)
    try:
        assert _wait_for(lambda: _dry_runs(state))
        time.sleep(0.5)  # ten poll periods
        assert len(calls) == 1
    finally:
        handle.stop()
    assert not handle.thread.is_alive()
