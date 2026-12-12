"""The disk-pressure prune that runs on every storage retention timer tick (ADR 0289)."""

from __future__ import annotations

import json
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


def test_the_knob_turns_the_step_off(tmp_path):
    state, root = setup(tmp_path, disk_pressure_auto_apply=False)
    assert pressure_pass(state, now=NOW, free_bytes=LOW)["status"] == "disabled"
    assert len(names(root)) == 4 and pressure_files(state) == []


def test_one_prune_per_tick(tmp_path):
    state, root = setup(tmp_path)
    result = pressure_pass(state, now=NOW, free_bytes=LOW, pruned_this_tick=True)
    assert result["status"] == "skipped" and result["reason"] == "pruned_this_tick"
    assert len(names(root)) == 4
    assert pressure_files(state) == [] and retention_files(state) == []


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
    assert len(names(root)) == 4 and pressure_files(state) == []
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
    assert len(names(root)) == 4 and pressure_files(state) == []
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
