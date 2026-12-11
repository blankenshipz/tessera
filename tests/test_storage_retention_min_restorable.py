"""The platform's retention floor: a timer or scheduled deletion always leaves the policy's
minimum number of restorable current-schema backups, whatever the other rules say."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_storage_retention_backups import NOW, make_bundle, policy
from test_storage_retention_deploy_backups import make_snapshot

from tessera_control import recovery, storage_retention
from tessera_control import storage_retention_backups as sb
from tessera_control.storage_retention_models import (
    AUTO_PREFIX,
    POLICY_FILE,
    QUARANTINE_DIR,
    RECEIPT_DIR,
    STAGING_RE,
    RetentionPolicy,
    is_reserved_backup_name,
    prune_enabled,
    retention_rule_set,
    scheduled_enabled,
)


def setup(tmp_path: Path, ages=((1, 90), (2, 60), (3, 1)), **knobs):
    state = tmp_path / "state"
    root = tmp_path / "backups"
    state.mkdir()
    root.mkdir()
    for n, age in ages:
        make_bundle(root, n, age)
    (state / POLICY_FILE).write_text(
        json.dumps({"backup_root": str(root), "scheduled_backup": False, **knobs})
    )
    return state, root


def receipts(state: Path):
    return [json.loads(p.read_text()) for p in sorted((state / RECEIPT_DIR).glob("*.json"))]


def names(root: Path) -> list[str]:
    return sorted(p.name for p in root.iterdir())


def deleted(result) -> list[str]:
    return sorted(c.path for c in result if c.decision == "delete")


def planned(root: Path, pol: RetentionPolicy, *, minimum: int, free: int = 10**12):
    result, _ = sb.plan_backups(root, pol, now=NOW, free_bytes=free, min_current_main=minimum)
    return result


def timer_apply(state: Path, **kwargs):
    plan = storage_retention.run(state, mode="dry_run", trigger="timer", now=NOW, **kwargs)
    return storage_retention.run(
        state,
        mode="apply",
        trigger="timer",
        expect_plan_digest=plan["plan_digest"],
        now=NOW,
        **kwargs,
    )


def test_timer_apply_keeps_two_current_backups_with_keep_last_one(tmp_path):
    state, root = setup(tmp_path, backup_keep_last=1, backup_max_age_days=30, auto_apply=True)
    receipt = timer_apply(state)
    assert names(root) == ["backup-2", "backup-3"]
    assert receipt["min_current_main"] == 2 and receipt["status"] == "complete"
    kept = {
        c["path"]: c["reasons"] for c in receipt["plan"]["candidates"] if c["decision"] == "keep"
    }
    assert kept == {"backup-3": ["keep_last"], "backup-2": ["min_restorable"]}


def test_manual_run_keeps_the_old_floor_semantics(tmp_path):
    state, root = setup(tmp_path, backup_keep_last=1, backup_max_age_days=30)
    plan = storage_retention.run(state, mode="dry_run", trigger="manual", now=NOW)
    receipt = storage_retention.run(
        state, mode="apply", trigger="manual", expect_plan_digest=plan["plan_digest"], now=NOW
    )
    assert names(root) == ["backup-3"] and receipt["min_current_main"] == 0


def test_explicit_floor_applies_to_a_manual_run(tmp_path):
    state, root = setup(tmp_path, backup_keep_last=1, backup_max_age_days=30)
    plan = storage_retention.run(
        state, mode="dry_run", trigger="manual", now=NOW, min_current_main=2
    )
    storage_retention.run(
        state,
        mode="apply",
        trigger="manual",
        expect_plan_digest=plan["plan_digest"],
        now=NOW,
        min_current_main=2,
    )
    assert names(root) == ["backup-2", "backup-3"]


def test_a_pre_migration_snapshot_is_not_counted_as_current(tmp_path):
    for n, age in ((1, 60), (2, 70), (3, 90)):
        make_bundle(tmp_path, n, age)
    snapshot = make_snapshot(tmp_path, 1, configs=False)
    pol = policy(backup_keep_last=1, backup_max_age_days=30)
    result = planned(tmp_path, pol, minimum=2)
    # the snapshot is protected as a newer entry, but two current bundles still survive
    assert deleted(result) == ["backup-3"]
    assert not sb.is_current_bundle(tmp_path, next(c for c in result if c.path == snapshot.name))
    assert sb.is_current_bundle(tmp_path, next(c for c in result if c.path == "backup-1"))


def test_the_newest_verified_bundle_is_never_selected(tmp_path):
    for n, age in ((1, 90), (2, 60), (3, 40)):
        make_bundle(tmp_path, n, age)
    result = planned(tmp_path, policy(backup_max_age_days=1), minimum=2)
    assert deleted(result) == ["backup-1"]
    assert {c.path for c in result if c.decision == "keep"} == {"backup-2", "backup-3"}


def test_a_corrupt_newest_bundle_does_not_count_toward_the_floor(tmp_path):
    for n, age in ((1, 90), (2, 60), (3, 40), (4, 1)):
        make_bundle(tmp_path, n, age)
    snapshot = tmp_path / "backup-4" / "snapshot.sqlite3"
    data = bytearray(snapshot.read_bytes())
    data[len(data) // 2] ^= 0xFF
    snapshot.write_bytes(bytes(data))
    result, skipped = sb.plan_backups(
        tmp_path,
        policy(backup_keep_last=1, backup_max_age_days=30),
        now=NOW,
        free_bytes=10**12,
        min_current_main=2,
    )
    assert [s["path"] for s in skipped] == ["backup-4"]
    assert deleted(result) == ["backup-1"]  # backup-3 and backup-2 are the two that remain


def test_apply_is_refused_when_a_protected_bundle_rots_after_planning(tmp_path, monkeypatch):
    state, root = setup(tmp_path, backup_keep_last=1, backup_max_age_days=30, auto_apply=True)
    plan = storage_retention.run(state, mode="dry_run", trigger="timer", now=NOW)
    real = storage_retention.build_plan

    def plan_then_rot(*args, **kwargs):
        result = real(*args, **kwargs)
        snapshot = root / "backup-2" / "snapshot.sqlite3"
        data = bytearray(snapshot.read_bytes())
        data[len(data) // 2] ^= 0xFF
        snapshot.write_bytes(bytes(data))
        return result

    monkeypatch.setattr(storage_retention, "build_plan", plan_then_rot)
    with pytest.raises(storage_retention.RetentionError, match="fewer than 2 restorable"):
        storage_retention.run(
            state,
            mode="apply",
            trigger="timer",
            expect_plan_digest=plan["plan_digest"],
            now=NOW,
        )
    assert names(root) == ["backup-1", "backup-2", "backup-3"]  # nothing was deleted
    refused = [r for r in receipts(state) if r["mode"] == "apply"][-1]
    assert refused["status"] == "refused" and refused["deleted"] == []


def test_the_guard_refuses_with_one_current_backup_or_a_newest_deletion(tmp_path):
    make_bundle(tmp_path, 1, 1)
    make_bundle(tmp_path, 2, 5)
    entries, _ = sb.list_backups(tmp_path)
    with pytest.raises(sb.BackupRetentionError, match="fewer than 2 restorable current-schema"):
        sb.require_current_restorable(tmp_path, entries[:1], 2)
    assert sb.require_current_restorable(tmp_path, entries, 2) == 2
    from dataclasses import replace

    older, newer = sorted(entries, key=lambda c: c.created_at)
    plan = [
        replace(newer, decision="delete"),
        older,
        older.__class__(**{**older.__dict__, "ref": "f" * 32, "path": "backup-2"}),
    ]
    with pytest.raises(sb.BackupRetentionError, match="newest verified backup would be deleted"):
        sb.require_current_restorable(tmp_path, plan, 1)


def test_newest_verified_current_skips_snapshots_and_corrupt_bundles(tmp_path):
    make_bundle(tmp_path, 1, 30)
    make_bundle(tmp_path, 2, 20)
    broken = make_bundle(tmp_path, 3, 10)
    make_snapshot(tmp_path, 1, configs=False)
    (broken / "extra.bin").write_bytes(b"x")
    found = sb.newest_verified_current(tmp_path, None)
    assert found is not None
    candidate, manifest = found
    assert candidate.path == "backup-2" and manifest["backup_id"] == f"{2:032x}"
    assert manifest["schema_version"] == recovery.LATEST_SCHEMA_VERSION
    assert sb.newest_verified_current(tmp_path / "missing", None) is None


def test_keep_daily_keeps_one_per_day_and_thins_only_after_a_day(tmp_path):
    for n, age in ((1, 0.1), (2, 0.2), (3, 1.5), (4, 1.7), (5, 3)):
        make_bundle(tmp_path, n, age)
    entries, _ = sb.list_backups(tmp_path)
    result = sb.select_backups(
        entries,
        policy(backup_keep_last=1, backup_keep_daily=2),
        now=NOW,
        free_bytes=10**12,
    )
    by_path = {c.path: (c.decision, c.reasons) for c in result}
    assert by_path["backup-1"] == ("keep", ["keep_last"])
    assert by_path["backup-2"] == ("keep", [])  # same day, but younger than 24 hours
    assert by_path["backup-3"] == ("keep", ["keep_daily"])
    assert by_path["backup-4"] == ("delete", ["beyond_daily"])
    assert by_path["backup-5"] == ("delete", ["beyond_daily"])  # a third day: beyond N


def test_max_age_wins_over_keep_daily_but_not_over_the_floor(tmp_path):
    for n, age in ((1, 0.1), (2, 40), (3, 41)):
        make_bundle(tmp_path, n, age)
    entries, _ = sb.list_backups(tmp_path)
    result = sb.select_backups(
        entries,
        policy(backup_keep_last=1, backup_keep_daily=10, backup_max_age_days=30),
        now=NOW,
        free_bytes=10**12,
    )
    assert [(c.path, c.reasons) for c in result if c.decision == "delete"] == [
        ("backup-2", ["max_age"]),
        ("backup-3", ["max_age"]),
    ]


def test_disk_pressure_never_takes_floor_or_protected_bundles(tmp_path):
    for n, age in ((1, 5), (2, 4), (3, 3), (4, 2)):
        make_bundle(tmp_path, n, age)
    pol = policy(backup_keep_last=1, disk_free_min_bytes=10**15)
    with_floor = planned(tmp_path, pol, minimum=2, free=0)
    assert deleted(with_floor) == ["backup-1", "backup-2"]
    without = planned(tmp_path, pol, minimum=0, free=0)
    assert deleted(without) == ["backup-1", "backup-2", "backup-3"]


def test_disk_pressure_may_take_a_keep_daily_bundle_oldest_first(tmp_path):
    for n, age in ((1, 5), (2, 4), (3, 3)):
        make_bundle(tmp_path, n, age)
    entries, _ = sb.list_backups(tmp_path)
    result = sb.select_backups(
        entries,
        policy(backup_keep_last=1, backup_keep_daily=5, disk_free_min_bytes=10**15),
        now=NOW,
        free_bytes=0,
    )
    assert deleted(result) == ["backup-1", "backup-2"]
    assert next(c for c in result if c.path == "backup-3").reasons == ["keep_last"]


def test_timer_apply_of_backups_needs_auto_apply_or_effective_scheduled_prune(tmp_path):
    state, root = setup(tmp_path, backup_keep_last=1, backup_max_age_days=30)
    plan = storage_retention.run(state, mode="dry_run", trigger="timer", now=NOW, backups_only=True)
    with pytest.raises(storage_retention.RetentionError, match="auto_apply is not enabled"):
        storage_retention.run(
            state,
            mode="apply",
            trigger="timer",
            expect_plan_digest=plan["plan_digest"],
            now=NOW,
            backups_only=True,
        )
    (tmp_path / "b").mkdir()
    state2, root2 = setup(
        tmp_path / "b",
        backup_keep_last=1,
        backup_max_age_days=30,
        scheduled_backup_prune=True,
    )
    plan = storage_retention.run(
        state2, mode="dry_run", trigger="timer", now=NOW, backups_only=True
    )
    storage_retention.run(
        state2,
        mode="apply",
        trigger="timer",
        expect_plan_digest=plan["plan_digest"],
        now=NOW,
        backups_only=True,
    )
    assert names(root2) == ["backup-2", "backup-3"] and len(names(root)) == 3
    # artifacts still need auto_apply: the same policy, full scope, is refused
    plan = storage_retention.run(state2, mode="dry_run", trigger="timer", now=NOW)
    with pytest.raises(storage_retention.RetentionError, match="auto_apply is not enabled"):
        storage_retention.run(
            state2, mode="apply", trigger="timer", expect_plan_digest=plan["plan_digest"], now=NOW
        )


def test_reserved_names_are_not_listed_nor_verified(tmp_path):
    make_bundle(tmp_path, 1, 1)
    (tmp_path / QUARANTINE_DIR).mkdir()
    (tmp_path / QUARANTINE_DIR / "backup-9.deadbeef").mkdir()
    staging = tmp_path / ".backup-auto-20260101T000000Z.partial"
    staging.mkdir()
    (staging / "snapshot.sqlite3").write_bytes(b"half")
    entries, skipped = sb.list_backups(tmp_path)
    assert [c.path for c in entries] == ["backup-1"] and skipped == []
    result = sb.verify_all(tmp_path)
    assert result["restorable"] == 1 and result["unrestorable"] == [] and result["skipped"] == 0
    assert is_reserved_backup_name(QUARANTINE_DIR) and is_reserved_backup_name(staging.name)
    assert not is_reserved_backup_name("backup-auto-20260101T000000Z")
    assert not is_reserved_backup_name(".backup-auto-x.partial")
    assert STAGING_RE.fullmatch(staging.name) and AUTO_PREFIX == "backup-auto-"
    assert sb.series_of("backup-auto-20260101T000000Z") == sb.MAIN_SERIES


def test_policy_validation_and_back_compat():
    old = RetentionPolicy.model_validate_json('{"backup_root": "/x", "backup_keep_last": 3}')
    assert old.backup_min_restorable == 2 and old.scheduled_backup is None
    # unset means off: a policy with only a backup root gains no scheduled backups on upgrade
    assert not scheduled_enabled(old) and not prune_enabled(old) and retention_rule_set(old)
    assert scheduled_enabled(RetentionPolicy(backup_root="/x", scheduled_backup=True))
    assert not scheduled_enabled(RetentionPolicy())
    assert not scheduled_enabled(RetentionPolicy(backup_root="/x", scheduled_backup=False))
    assert prune_enabled(RetentionPolicy(backup_root="/x", scheduled_backup=True))
    assert prune_enabled(RetentionPolicy(backup_root="/x", auto_apply=True))
    assert not prune_enabled(
        RetentionPolicy(backup_root="/x", auto_apply=True, scheduled_backup_prune=False)
    )
    assert prune_enabled(RetentionPolicy(backup_root="/x", scheduled_backup_prune=True))
    assert not retention_rule_set(RetentionPolicy(backup_root="/x"))
    assert retention_rule_set(RetentionPolicy(backup_root="/x", backup_keep_daily=7))
    bad = [
        {"scheduled_backup": True},
        {"disk_floor_free_bytes": 5 << 30},
        {"disk_floor_free_bytes": 6 << 30},
        {"backup_min_restorable": 1},
        {"scheduled_backup_interval_hours": 0},
        {"scheduled_backup_max_bytes": (64 << 30) + 1},
        {"scheduled_backup_max_bytes": 0},
        {"scheduled_backup_max_bytes": (1 << 30) - 1},
        {"backup_keep_daily": 0},
        {"backup_quarantine_delete_after_days": 0},
        {"disk_warn_free_bytes": 0},
        {"unknown_key": 1},
    ]
    for knobs in bad:
        with pytest.raises(ValidationError):
            RetentionPolicy(**knobs)
    ok = RetentionPolicy(
        backup_root="/x", scheduled_backup=True, scheduled_backup_max_bytes=64 << 30
    )
    assert ok.scheduled_backup_max_bytes == recovery.MAX_CONFIGURABLE_BACKUP_BYTES


def test_timer_min_current_follows_the_backup_root():
    assert storage_retention.timer_min_current(None) == 0
    assert storage_retention.timer_min_current(RetentionPolicy()) == 0
    assert storage_retention.timer_min_current(RetentionPolicy(backup_root="/x")) == 2
    assert (
        storage_retention.timer_min_current(
            RetentionPolicy(backup_root="/x", backup_min_restorable=5)
        )
        == 5
    )


def _fake_schedule(monkeypatch, behaviour):
    module = types.ModuleType("tessera_control.backup_schedule")
    module.scheduled_pass = behaviour
    monkeypatch.setitem(sys.modules, "tessera_control.backup_schedule", module)
    import tessera_control

    monkeypatch.delattr(tessera_control, "backup_schedule", raising=False)


def test_tick_runs_the_scheduled_pass_with_the_timer_trigger_and_stop(tmp_path, monkeypatch):
    state, _ = setup(tmp_path, scheduled_backup=True, backup_max_age_days=30)
    calls = []
    _fake_schedule(monkeypatch, lambda *a, **k: calls.append((a, k)))
    import threading

    stop = threading.Event()
    storage_retention.tick(state, None, stop)
    assert calls == [((state,), {"trigger": "timer", "stop": stop})]


def test_tick_survives_a_failing_or_missing_scheduled_pass(tmp_path, monkeypatch, caplog):
    state, root = setup(tmp_path, scheduled_backup=True, backup_max_age_days=30)

    def boom(*args, **kwargs):
        raise RuntimeError("secret detail")

    _fake_schedule(monkeypatch, boom)
    digest = storage_retention.tick(state, None)
    assert digest and len(names(root)) == 3
    assert "RuntimeError" in caplog.text and "secret detail" not in caplog.text
    monkeypatch.setitem(sys.modules, "tessera_control.backup_schedule", None)  # not importable
    assert storage_retention.tick(state, digest) == digest


def test_tick_skips_the_scheduled_pass_when_disabled(tmp_path, monkeypatch):
    state, _ = setup(tmp_path, scheduled_backup=False, backup_max_age_days=30)
    calls = []
    _fake_schedule(monkeypatch, lambda *a, **k: calls.append(1))
    storage_retention.tick(state, None)
    assert calls == []


def test_tick_digest_matches_the_timer_apply(tmp_path):
    state, root = setup(tmp_path, backup_keep_last=1, backup_max_age_days=30, auto_apply=True)
    storage_retention.tick(state, None)
    assert names(root) == ["backup-2", "backup-3"]
    assert receipts(state)[-1]["trigger"] == "timer"


def test_an_old_pre_migration_snapshot_is_a_rollback_point_for_platform_plans(tmp_path):
    for n, age in ((1, 3), (2, 2)):
        make_bundle(tmp_path, n, age)
    old = make_snapshot(tmp_path, 100, configs=False)
    pol = policy(backup_keep_last=1, backup_max_age_days=30, backup_keep_daily=1)
    result = planned(tmp_path, pol, minimum=2)
    entry = next(c for c in result if c.path == old.name)
    assert entry.decision == "keep" and entry.reasons == ["rollback_point"]
    # disk pressure cannot take it either
    result, _ = sb.plan_backups(
        tmp_path,
        policy(backup_keep_last=1, disk_free_min_bytes=10**15),
        now=NOW,
        free_bytes=0,
        min_current_main=2,
    )
    entry = next(c for c in result if c.path == old.name)
    assert entry.decision == "keep" and entry.reasons == ["rollback_point"]


def test_rollback_points_are_capped_to_the_newest_per_schema(tmp_path):
    for n, age in ((1, 3), (2, 2)):
        make_bundle(tmp_path, n, age)
    cap = sb.ROLLBACK_KEEP_PER_SCHEMA
    olds = [make_snapshot(tmp_path, 100 + i, configs=False) for i in range(cap + 2)]
    pol = policy(backup_keep_last=1, backup_max_age_days=30)
    result = planned(tmp_path, pol, minimum=2)
    kept = [c for c in result if c.path in {o.name for o in olds} and c.decision == "keep"]
    assert sum(c.reasons == ["rollback_point"] for c in kept) == cap


def test_an_older_schema_rollback_point_survives_newer_same_schema_snapshots(tmp_path):
    for n, age in ((1, 3), (2, 2)):
        make_bundle(tmp_path, n, age)
    cap = sb.ROLLBACK_KEEP_PER_SCHEMA
    newer = [make_snapshot(tmp_path, 50 + i, schema=70, configs=False) for i in range(cap + 1)]
    older = make_snapshot(tmp_path, 200, schema=60, configs=False)
    pol = policy(backup_keep_last=1, backup_max_age_days=30)
    result = planned(tmp_path, pol, minimum=2)
    by_path = {c.path: c for c in result}
    assert by_path[older.name].decision == "keep"
    assert by_path[older.name].reasons == ["rollback_point"]
    same = [by_path[n.name] for n in newer]
    assert sum(c.reasons == ["rollback_point"] for c in same) == cap
    assert sb._rollback_schema_key(tmp_path, by_path[older.name]) == "60"


def test_a_manual_plan_still_ages_out_an_old_snapshot(tmp_path):
    for n, age in ((1, 3), (2, 2)):
        make_bundle(tmp_path, n, age)
    old = make_snapshot(tmp_path, 100, configs=False)
    pol = policy(backup_keep_last=1, backup_max_age_days=30)
    result = planned(tmp_path, pol, minimum=0)
    assert deleted(result) == [old.name]
