"""Scheduled backup pass: due logic, lock, disk guard, atomic bundle, quarantine, receipts."""

from __future__ import annotations

import errno
import json
import os
import shutil
import sqlite3
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tessera_control import (
    backup_schedule,
    cli,
    disk_guard,
    maintenance_lock,
    recovery,
    storage_retention,
    storage_retention_quarantine,
)
from tessera_control.backup_schedule import Deps, scheduled_pass
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.recovery import backup_state
from tessera_control.storage_retention_backups import list_backups
from tessera_control.storage_retention_models import POLICY_FILE, RetentionPolicy, receipt_dir
from tessera_control.storage_retention_quarantine import purge_quarantine
from tessera_control.store import DATABASE_NAME, StoreError, initialize_state

GIB = 1 << 30
T0 = datetime.now(UTC).replace(microsecond=0)
_TEMPLATE: list[Path] = []


def _template() -> Path:
    if not _TEMPLATE:
        scratch = Path(tempfile.mkdtemp(prefix="tessera-schedule-template-"))
        initialize_state(scratch / "state")
        backup_state(scratch / "state", scratch / "bundle")
        _TEMPLATE.append(scratch / "bundle")
    return _TEMPLATE[0]


def make_bundle(root: Path, name: str, n: int, age_days: float) -> Path:
    bundle = root / name
    shutil.copytree(_template(), bundle)
    manifest = json.loads((bundle / "manifest.json").read_text())
    manifest["backup_id"] = f"{n:032x}"
    created = T0 - timedelta(days=age_days)
    manifest["created_at"] = created.isoformat().replace("+00:00", "Z")
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    return bundle


def setup(tmp_path: Path, **policy) -> tuple[Path, Path]:
    state = tmp_path / "state"
    initialize_state(state)
    root = tmp_path / "backups"
    root.mkdir()
    knobs = {"backup_root": str(root), "scheduled_backup": True, **policy}
    (state / POLICY_FILE).write_text(json.dumps(knobs))
    return state, root


def roomy(_path: Path) -> tuple[int, int, int]:
    return 100 * GIB, 50 * GIB, 50 * GIB


def deps(**overrides) -> Deps:
    return Deps(usage=roomy, **overrides)


def receipts(state: Path) -> list[dict]:
    paths = sorted(receipt_dir(state).glob("*.backup.json"))
    return [json.loads(p.read_text()) for p in paths]


def names(root: Path) -> list[str]:
    return sorted(os.listdir(root))


def test_first_pass_makes_verified_bundle_and_receipt(tmp_path):
    state, root = setup(tmp_path)
    result = scheduled_pass(state, now=T0, deps=deps())
    assert result["status"] == "complete"
    stamp = T0.strftime("%Y%m%dT%H%M%SZ")
    assert names(root) == [f"backup-auto-{stamp}"]  # staging renamed, none left behind
    entries, skipped = list_backups(root)
    assert [c.path for c in entries] == [f"backup-auto-{stamp}"] and not skipped
    [saved] = receipts(state)
    assert saved["kind"] == "scheduled_backup" and saved["mode"] == "apply"
    assert saved["backup"]["verified"] is True and saved["backup"]["size_bytes"] > 0
    assert saved["backup"]["schema_version"] == LATEST_SCHEMA_VERSION
    assert saved["disk"]["before"]["level"] == "ok" and saved["disk"]["after"]["level"] == "ok"
    assert "/" not in saved["backup"]["name"] and str(tmp_path) not in json.dumps(saved)


def test_not_due_then_up_to_date_then_backup_after_new_event(tmp_path):
    state, root = setup(tmp_path)
    assert scheduled_pass(state, now=T0, deps=deps())["status"] == "complete"
    early = scheduled_pass(state, now=T0 + timedelta(hours=23), deps=deps())
    assert (early["status"], early["reason"]) == ("skipped", "not_due")
    assert len(receipts(state)) == 1  # not due leaves no receipt
    quiet = scheduled_pass(state, now=T0 + timedelta(hours=25), deps=deps())
    assert (quiet["status"], quiet["reason"]) == ("skipped", "up_to_date")
    assert len(receipts(state)) == 2 and len(names(root)) == 1
    mark = quiet["newest_verified"]["event_watermark"]
    moved = scheduled_pass(
        state,
        now=T0 + timedelta(hours=50),
        deps=deps(watermark=lambda _s: mark + 1),
    )
    assert moved["status"] == "complete" and len(names(root)) == 2


def test_force_backs_up_when_up_to_date(tmp_path):
    state, root = setup(tmp_path)
    scheduled_pass(state, now=T0, deps=deps())
    forced = scheduled_pass(
        state, trigger="manual", force=True, now=T0 + timedelta(minutes=5), deps=deps()
    )
    assert forced["status"] == "complete" and len(names(root)) == 2


def test_manual_ignores_interval_but_not_up_to_date(tmp_path):
    state, root = setup(tmp_path)
    scheduled_pass(state, now=T0, deps=deps())
    again = scheduled_pass(state, trigger="manual", now=T0 + timedelta(minutes=5), deps=deps())
    assert (again["status"], again["reason"]) == ("skipped", "up_to_date")


def test_failure_retries_after_one_hour(tmp_path):
    state, root = setup(tmp_path)

    def broken(*_a, **_k):
        raise StoreError("disk exploded")

    failed = scheduled_pass(state, now=T0, deps=deps(backup=broken))
    assert failed["status"] == "failed" and "scheduled_backup_failed" in failed["alerts"]
    assert names(root) == []  # a failed backup leaves no staging directory
    soon = scheduled_pass(state, now=T0 + timedelta(minutes=30), deps=deps())
    assert soon["reason"] == "not_due"
    retry = scheduled_pass(state, now=T0 + timedelta(minutes=61), deps=deps())
    assert retry["status"] == "complete"


def test_disabled_and_missing_root_leave_no_receipt(tmp_path):
    state, _ = setup(tmp_path, scheduled_backup=False)
    assert scheduled_pass(state, now=T0, deps=deps())["reason"] == "disabled"
    assert (
        not list(receipt_dir(state).glob("*.backup.json")) if receipt_dir(state).exists() else True
    )
    bare = tmp_path / "bare"
    initialize_state(bare)
    assert scheduled_pass(bare, now=T0, deps=deps())["reason"] == "no_backup_root"


def test_a_policy_with_only_a_backup_root_takes_no_scheduled_backup(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    root = tmp_path / "backups"
    root.mkdir()
    (state / POLICY_FILE).write_text(json.dumps({"backup_root": str(root)}))
    result = scheduled_pass(state, now=T0, deps=deps())
    assert (result["status"], result["reason"]) == ("skipped", "disabled")
    assert names(root) == []
    assert not receipt_dir(state).exists() or not list(receipt_dir(state).glob("*.backup.json"))


def test_maintenance_exclusive_holder_skips_and_writes_nothing(tmp_path):
    state, root = setup(tmp_path)
    with maintenance_lock.exclusive(state):
        result = scheduled_pass(state, now=T0, deps=deps())
    assert (result["status"], result["reason"]) == ("skipped", "maintenance_busy")
    assert names(root) == []
    # busy is not an attempt: the next pass is due at once
    assert scheduled_pass(state, now=T0 + timedelta(minutes=1), deps=deps())["status"] == "complete"


def test_service_shared_hold_does_not_block(tmp_path):
    state, root = setup(tmp_path)
    maintenance_lock.hold_shared_for_process(state)
    assert scheduled_pass(state, now=T0, deps=deps())["status"] == "complete"


def test_disk_insufficient_refuses_before_creating_anything(tmp_path):
    state, root = setup(tmp_path)

    def tight(_path):
        return 100 * GIB, 99 * GIB, 6 * GIB // 5  # above the floor, below estimate + margin

    result = scheduled_pass(state, now=T0, deps=Deps(usage=tight, estimate=lambda _s: 500 << 20))
    assert (result["status"], result["reason"]) == ("refused", "disk_insufficient")
    assert names(root) == []
    assert result["disk"]["required_bytes"] > 6 * GIB // 5


def test_disk_floor_refuses(tmp_path):
    state, root = setup(tmp_path)

    def full(_path):
        return 100 * GIB, 100 * GIB - GIB // 2, GIB // 2

    result = scheduled_pass(state, now=T0, deps=Deps(usage=full))
    assert (result["status"], result["reason"]) == ("refused", "disk_floor")
    assert names(root) == [] and "disk_space_floor" in result["alerts"]


def test_prune_for_room_then_backup(tmp_path):
    state, root = setup(tmp_path, scheduled_backup_prune=True, backup_max_age_days=30)
    for n in range(3):
        make_bundle(root, f"backup-{n}", n + 1, age_days=1 + n)

    def usage(_path):
        count = len([n for n in os.listdir(root) if n.startswith("backup-")])
        free = 6 * GIB // 5 if count > 2 else 50 * GIB
        return 100 * GIB, 100 * GIB - free, free

    mark = backup_schedule.live_watermark(state)
    result = scheduled_pass(
        state,
        now=T0 + timedelta(days=400),
        deps=Deps(usage=usage, watermark=lambda _s: mark + 1, estimate=lambda _s: 500 << 20),
    )
    assert result["status"] == "complete", result
    assert result["room_prune"]["deleted"] == 1
    # The post-backup prune still runs after the room prune and applies the age rule again,
    # under the floor of two verified backups (the new one among them).
    assert result["retention"]["deleted"] == 1
    assert len([n for n in names(root) if n.startswith("backup-")]) == 2  # 1 kept + new


def test_over_cap_refused(tmp_path):
    state, root = setup(tmp_path, scheduled_backup_max_bytes=GIB)
    result = scheduled_pass(state, now=T0, deps=deps(estimate=lambda _s: 2 * GIB))
    assert (result["status"], result["reason"]) == ("refused", "over_cap")
    assert names(root) == []
    # over_cap is not retried hourly
    assert scheduled_pass(state, now=T0 + timedelta(hours=2), deps=deps())["reason"] == "not_due"


def test_default_cap_is_the_largest_configurable(tmp_path):
    state, root = setup(tmp_path)
    seen = {}

    def spy(state_dir, output, *, max_bytes=None):
        seen["max_bytes"] = max_bytes
        return backup_state(state_dir, output, max_bytes=max_bytes)

    scheduled_pass(state, now=T0, deps=deps(backup=spy))
    assert seen["max_bytes"] == 64 * GIB


def test_fresh_bundle_failing_verify_is_quarantined(tmp_path):
    state, root = setup(tmp_path)

    def reject(_path):
        raise StoreError("Backup database validation failed.")

    result = scheduled_pass(state, now=T0, deps=deps(verify=reject))
    assert result["status"] == "failed" and result["reason"].startswith("fresh_backup_unverified")
    assert names(root) == [".quarantine"]
    held = os.listdir(root / ".quarantine")
    assert len(held) == 2 and any(n.endswith(".json") for n in held)
    assert result["quarantined"][0]["reason"] == "fresh_backup_unverified"
    assert result["backup"]["verified"] is False
    assert "backup_quarantined" in result["alerts"]


def test_stale_partial_quarantined_and_fresh_partial_untouched(tmp_path):
    state, root = setup(tmp_path)
    partial = root / ".backup-auto-20200101T000000Z.partial"
    partial.mkdir()
    (partial / "snapshot.sqlite3").write_bytes(b"half")
    fresh = scheduled_pass(state, now=T0, deps=deps())
    assert partial.exists() and fresh["quarantined"] == []
    stale = scheduled_pass(
        state, trigger="manual", force=True, now=T0 + timedelta(days=2), deps=deps()
    )
    assert not partial.exists()
    [moved] = stale["quarantined"]
    assert moved["reason"] == "stale_staging" and moved["moved_to"].startswith(".quarantine/")
    assert (root / moved["moved_to"]).is_dir()
    sidecar = json.loads((root / f"{moved['moved_to']}.json").read_text())
    assert sidecar["name"] == ".backup-auto-20200101T000000Z.partial"


def test_content_corrupt_quarantined_schema_mismatch_untouched(tmp_path):
    state, root = setup(tmp_path)
    make_bundle(root, "backup-1", 1, 5)
    make_bundle(root, "backup-2", 2, 4)
    broken = make_bundle(root, "backup-3", 3, 3)
    with (broken / "snapshot.sqlite3").open("ab") as handle:
        handle.write(b"rot")
    other = make_bundle(root, "backup-4", 4, 2)
    manifest = json.loads((other / "manifest.json").read_text())
    manifest["schema_version"] = LATEST_SCHEMA_VERSION - 1
    (other / "manifest.json").write_text(json.dumps(manifest))
    result = scheduled_pass(state, now=T0 + timedelta(days=3), deps=deps())
    assert [q["name"] for q in result["quarantined"]] == ["backup-3"]
    assert not broken.exists() and other.exists()
    assert (root / "backup-1").exists() and (root / "backup-2").exists()


def test_quarantine_can_be_switched_off(tmp_path):
    state, root = setup(tmp_path, backup_quarantine=False)
    partial = root / ".backup-auto-20200101T000000Z.partial"
    partial.mkdir()
    (partial / "x").write_bytes(b"x")
    result = scheduled_pass(state, now=T0 + timedelta(days=2), deps=deps())
    assert partial.exists() and result["quarantined"] == []


def _quarantined(root: Path, name: str, when: datetime) -> None:
    held = root / ".quarantine"
    held.mkdir(exist_ok=True)
    (held / name).mkdir()
    (held / name / "f").write_bytes(b"x")
    (held / f"{name}.json").write_text(
        json.dumps({"name": name, "quarantined_at": when.isoformat()})
    )


def test_purge_needs_the_setting(tmp_path):
    state, root = setup(tmp_path)
    _quarantined(root, "old.abcd1234", T0 - timedelta(days=100))
    policy = storage_retention.load_policy(state)
    assert purge_quarantine(root, policy, now=T0) == []
    assert (root / ".quarantine" / "old.abcd1234").exists()


def test_purge_refused_below_two_current_and_allowed_with_two(tmp_path):
    state, root = setup(tmp_path, backup_quarantine_delete_after_days=7)
    policy = storage_retention.load_policy(state)
    _quarantined(root, "old.abcd1234", T0 - timedelta(days=100))
    _quarantined(root, "new.abcd1234", T0 - timedelta(days=1))
    make_bundle(root, "backup-1", 1, 3)
    [refusal] = purge_quarantine(root, policy, now=T0)
    assert refusal["status"] == "refused"
    assert (root / ".quarantine" / "old.abcd1234").exists()
    make_bundle(root, "backup-2", 2, 2)
    [purged] = purge_quarantine(root, policy, now=T0)
    assert purged["status"] == "purged" and purged["name"] == ".quarantine/old.abcd1234"
    assert not (root / ".quarantine" / "old.abcd1234").exists()
    assert not (root / ".quarantine" / "old.abcd1234.json").exists()
    assert (root / ".quarantine" / "new.abcd1234").exists()


def test_receipts_rotate_at_ninety(tmp_path):
    state, root = setup(tmp_path)
    directory = receipt_dir(state)
    directory.mkdir(parents=True, exist_ok=True)
    for index in range(95):
        (directory / f"2000{index:04d}T000000000000Z-{index:032x}.backup.json").write_text("{}")
    scheduled_pass(state, now=T0, deps=deps())
    kept = sorted(directory.glob("*.backup.json"))
    assert len(kept) == 90 and kept[-1].name.startswith(T0.strftime("%Y%m%dT%H%M%S"))
    # other receipts are not touched by the rotation
    other = directory / "20200101T000000000000Z-abc.json"
    other.write_text("{}")
    scheduled_pass(state, trigger="manual", force=True, now=T0, deps=deps())
    assert other.exists()


def test_dry_run_changes_nothing(tmp_path):
    state, root = setup(tmp_path)
    partial = root / ".backup-auto-20200101T000000Z.partial"
    partial.mkdir()
    (partial / "x").write_bytes(b"x")
    result = scheduled_pass(
        state, trigger="manual", apply=False, now=T0 + timedelta(days=2), deps=deps()
    )
    assert result["mode"] == "dry_run" and result["status"] == "skipped"
    assert result["reason"] == "dry_run_would_back_up"
    assert [q["name"] for q in result["quarantined"]] == [".backup-auto-20200101T000000Z.partial"]
    assert result["quarantined"][0]["moved_to"] is None
    assert names(root) == [".backup-auto-20200101T000000Z.partial"]
    assert not list(receipt_dir(state).glob("*.backup.json"))


def test_regressed_watermark_is_flagged_and_backed_up(tmp_path):
    state, root = setup(tmp_path)
    scheduled_pass(state, now=T0, deps=deps())
    result = scheduled_pass(
        state,
        trigger="manual",
        now=T0 + timedelta(hours=1),
        deps=deps(watermark=lambda _s: -1),
    )
    assert result["watermark_regressed"] is True and result["status"] == "complete"


def test_stop_event_prevents_a_backup(tmp_path):
    state, root = setup(tmp_path)
    stop = threading.Event()
    stop.set()
    result = scheduled_pass(state, now=T0, stop=stop, deps=deps())
    assert (result["status"], result["reason"]) == ("skipped", "stopping")
    assert names(root) == []


def test_pass_never_raises(tmp_path):
    state, root = setup(tmp_path)

    def boom(_state):
        raise RuntimeError("/secret/path exploded")

    result = scheduled_pass(state, now=T0, deps=deps(watermark=boom))
    assert result["status"] == "failed" and result["reason"] == "RuntimeError"
    (state / POLICY_FILE).write_text("{not json")
    assert scheduled_pass(state, now=T0, deps=deps())["status"] == "failed"
    gone = scheduled_pass(tmp_path / "missing", now=T0, deps=deps())
    assert gone["status"] in {"failed", "skipped"}


def test_cli_dry_run_then_apply(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(shutil, "disk_usage", roomy)
    state, root = setup(tmp_path)
    assert cli.main(["retention", "scheduled", "--state-dir", str(state)]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "dry_run"
    assert names(root) == []
    assert cli.main(["retention", "scheduled", "--state-dir", str(state), "--apply"]) in {0, 1}
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "apply"
    assert cli.main(["retention", "plan", "--state-dir", str(state), "--apply"]) == 2
    assert cli.main(["retention", "scheduled", "--state-dir", str(state), "--full"]) == 2


def test_policy_defaults_resolve(tmp_path):
    state, _ = setup(tmp_path)
    policy = storage_retention.load_policy(state)
    assert isinstance(policy, RetentionPolicy) and policy.scheduled_backup_max_bytes is None


def test_repeated_passes_stop_before_free_space_reaches_the_warn_band(tmp_path):
    state, root = setup(tmp_path, scheduled_backup_prune=False)
    estimate = GIB
    warn = disk_guard.DEFAULT_WARN
    free_now = [9 * GIB]
    count = [0]

    def usage(_path):
        made = len([n for n in os.listdir(root) if n.startswith("backup-auto-")])
        free = free_now[0] - made * estimate
        return 100 * GIB, 100 * GIB - free, free

    def mark(_state):
        count[0] += 1
        return count[0]

    d = Deps(usage=usage, watermark=mark, estimate=lambda _s: estimate)
    results = []
    for step in range(8):
        results.append(scheduled_pass(state, now=T0 + timedelta(hours=25 * step), deps=d))
        assert usage(root)[2] >= warn, results[-1]
    statuses = [r["status"] for r in results]
    assert statuses[:4] == ["complete"] * 4 and statuses[4:] == ["refused"] * 4
    assert results[-1]["reason"] == "disk_insufficient"
    assert len(names(root)) == 4


def test_a_second_pass_while_one_holds_the_pass_lock_is_skipped(tmp_path):
    state, root = setup(tmp_path)
    with backup_schedule._pass_lock(state):
        lock = receipt_dir(state) / backup_schedule.PASS_LOCK
        assert oct(lock.stat().st_mode & 0o777) == "0o600"
        result = scheduled_pass(state, now=T0, deps=deps())
        assert (result["status"], result["reason"]) == ("skipped", "pass_busy")
        assert names(root) == []
    assert [r["reason"] for r in receipts(state)] == ["pass_busy"]
    # busy is not an attempt, and the lock is free again afterwards
    assert scheduled_pass(state, now=T0 + timedelta(minutes=1), deps=deps())["status"] == (
        "complete"
    )


def test_quarantine_reports_the_move_when_the_sidecar_cannot_be_written(tmp_path, monkeypatch):
    state, root = setup(tmp_path)
    partial = root / ".backup-auto-20200101T000000Z.partial"
    partial.mkdir()
    (partial / "snapshot.sqlite3").write_bytes(b"half")
    now = T0 + timedelta(days=2)
    [item] = [i for i in storage_retention_quarantine.plan_quarantine(root, now=now) if i["name"]]
    real_open = os.open

    def failing_open(path, flags, *args, **kwargs):
        if str(path).endswith(".json"):
            raise OSError(errno.ENOSPC, "no space")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(storage_retention_quarantine.os, "open", failing_open)
    record = storage_retention_quarantine.quarantine(root, item, now=now, run_id="r" * 32)
    monkeypatch.undo()
    assert record["moved_to"].startswith(".quarantine/") and record["sidecar_error"] == "OSError"
    assert not partial.exists() and (root / record["moved_to"]).is_dir()
    assert not (root / f"{record['moved_to']}.json").exists()
    # without a sidecar its newest change is its age: kept while young, purged once old enough
    pol = RetentionPolicy(backup_quarantine_delete_after_days=1)
    make_bundle(root, "backup-1", 1, 3)
    make_bundle(root, "backup-2", 2, 2)
    assert purge_quarantine(root, pol, now=datetime.now(UTC) + timedelta(hours=23)) == []
    assert (root / record["moved_to"]).is_dir()
    [purged] = purge_quarantine(root, pol, now=datetime.now(UTC) + timedelta(hours=25))
    assert purged["status"] == "purged" and not (root / record["moved_to"]).exists()


def _health_row(state: Path) -> dict:
    connection = sqlite3.connect(state / DATABASE_NAME)
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute(
            "SELECT last_success_at, last_backup_id, last_failure_at, last_failure_code "
            "FROM operator_backup_health WHERE singleton=1"
        ).fetchone()
    finally:
        connection.close()
    return dict(row)


def test_backup_health_records_success_only_after_the_bundle_verifies(tmp_path):
    state, root = setup(tmp_path)
    seen: list[dict] = []

    def verify(path):
        seen.append(_health_row(state))  # what health said before verification finished
        return recovery.verify_restorable(path)

    result = scheduled_pass(state, now=T0, deps=deps(verify=verify))
    assert result["status"] == "complete"
    assert seen[0]["last_success_at"] is None and seen[0]["last_backup_id"] is None
    after = _health_row(state)
    assert after["last_success_at"] is not None
    assert after["last_backup_id"] == result["backup"]["backup_id"]


def test_backup_health_records_a_failure_when_the_fresh_bundle_does_not_verify(tmp_path):
    state, root = setup(tmp_path)

    def broken(_path):
        raise StoreError("snapshot digest does not match")

    result = scheduled_pass(state, now=T0, deps=deps(verify=broken))
    assert result["status"] == "failed"
    row = _health_row(state)
    assert row["last_success_at"] is None
    assert row["last_failure_at"] is not None and row["last_failure_code"] == "backup_failed"


def test_a_manual_retention_apply_is_refused_while_a_pass_holds_the_lock(tmp_path):
    state, root = setup(tmp_path, backup_max_age_days=1)
    plan = storage_retention.build_plan(
        state, storage_retention.load_policy(state), backups_only=True
    )
    with backup_schedule._pass_lock(state):
        with pytest.raises(storage_retention.RetentionError, match="another retention pass"):
            storage_retention.run(
                state,
                mode="apply",
                trigger="manual",
                expect_plan_digest=plan.digest(),
                backups_only=True,
            )
    refused = [
        json.loads(p.read_text())
        for p in receipt_dir(state).glob("*.json")
        if not p.name.endswith((".backup.json", ".verify.json"))
    ]
    assert [r["status"] for r in refused] == ["refused"]
    assert "another retention pass" in refused[0]["reason"]
    # once the lock is free the same apply goes ahead
    result = storage_retention.run(
        state, mode="apply", trigger="manual", expect_plan_digest=plan.digest(), backups_only=True
    )
    assert result["status"] == "complete"


def test_a_dry_run_does_not_need_the_pass_lock(tmp_path):
    state, _ = setup(tmp_path)
    with backup_schedule._pass_lock(state):
        result = storage_retention.run(state, mode="dry_run", trigger="manual")
    assert result["status"] == "complete"
