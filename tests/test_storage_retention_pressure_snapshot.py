"""The disk-pressure pass may release the deploy's pre-migration snapshot (ADR 0311 amendment).

The garage disk on 21 December: one current-schema full backup, one older full backup and the
newer pre-migration snapshot, free space below the threshold. The two full backups are the
transition floor and the snapshot was pinned beside them, so nothing could relieve the disk.
The floor never changes: at least two verified full restorable bundles remain after any pass."""

from __future__ import annotations

import json
import shutil
from datetime import timedelta
from pathlib import Path

import pytest
from test_storage_retention_backups import NOW, make_bundle
from test_storage_retention_deploy_backups import make_snapshot
from test_storage_retention_transition import (
    LOW,
    OLD,
    OLDER,
    THRESHOLD,
    make_old,
    names,
    rot,
    schedule_setup,
    setup,
    verified_full,
)

from tessera_control import backup_schedule, disk_guard, storage_retention
from tessera_control import storage_retention_backups as sb
from tessera_control.backup_schedule import Deps, scheduled_pass
from tessera_control.storage_retention_models import RECEIPT_DIR
from tessera_control.storage_retention_pressure import pressure_pass

CURRENT, OLDER_FULL = "backup-1", "backup-old-1"
HOUR = timedelta(hours=1)
QUIET = lambda: False  # noqa: E731


def shape(root: Path) -> str:
    """The 21 December disk; returns the snapshot's name (with a ``-configs`` companion)."""
    make_old(root, OLDER_FULL, 101, NOW - timedelta(days=2))
    snapshot = make_snapshot(root, 0.5, schema=OLD)
    make_bundle(root, 1, 0.1)
    return snapshot.name


def press(state: Path, at: int = 0, *, free=LOW, live=QUIET) -> dict:
    return pressure_pass(state, now=NOW + at * HOUR, free_bytes=free, live=live)


def pressure_receipts(state: Path) -> list[dict]:
    paths = sorted((state / RECEIPT_DIR).glob("*.pressure.json"))
    return [json.loads(p.read_text()) for p in paths]


def retention_receipts(state: Path) -> list[dict]:
    paths = sorted((state / RECEIPT_DIR).glob("*Z-*.json"))
    return [json.loads(p.read_text()) for p in paths if not p.name.endswith(".pressure.json")]


# -- the release ---------------------------------------------------------------------------


def test_the_garage_shape_releases_only_the_snapshot(tmp_path):
    state, root = setup(tmp_path)
    snapshot = shape(root)
    size = sum(p.stat().st_size for p in (root / snapshot).iterdir())

    def free() -> int:  # freeing the snapshot reaches the threshold
        return THRESHOLD - size // 2 if snapshot in names(root) else THRESHOLD + size // 2

    result = press(state, free=free)
    assert result["status"] == "complete", result
    assert names(root) == [CURRENT, OLDER_FULL]  # the ``-configs`` companion went as well
    assert len(verified_full(root)) == 2

    (receipt,) = pressure_receipts(state)
    assert receipt["floor_mode"] == "transition"
    (deleted,) = receipt["deleted"]
    assert deleted["path"] == snapshot
    assert deleted["reasons"] == ["disk_pressure", "snapshot_for_room"]
    assert receipt["released_snapshot"]["name"] == snapshot
    assert {k["name"] for k in receipt["kept_full"]} == {CURRENT, OLDER_FULL}
    assert receipt["pin_released"] == sb.SNAPSHOT_RELEASED

    (retention,) = retention_receipts(state)
    assert retention["disk_pressure"] is True
    for either in (receipt, retention):
        assert either["pin_released_reason"] == sb.SNAPSHOT_RELEASED_PRESSURE_REASON
    assert "under disk pressure" in sb.SNAPSHOT_RELEASED_PRESSURE_REASON
    assert "make room" not in sb.SNAPSHOT_RELEASED_PRESSURE_REASON
    assert str(tmp_path) not in json.dumps(receipt)


def test_partial_relief_is_taken_and_the_next_tick_is_refused(tmp_path):
    state, root = setup(tmp_path)
    shape(root)
    assert press(state)["status"] == "complete"  # LOW: never reaches the threshold
    assert names(root) == [CURRENT, OLDER_FULL]
    after = press(state, 1)
    assert (after["status"], after["reason"]) == ("refused", "nothing_removable_above_floor")
    assert names(root) == [CURRENT, OLDER_FULL] and len(verified_full(root)) == 2


def test_ordinary_deletions_go_first_and_the_snapshot_waits_a_tick(tmp_path):
    state, root = setup(tmp_path)
    snapshot = shape(root)
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=4))
    assert press(state)["status"] == "complete"
    assert set(names(root)) == {CURRENT, OLDER_FULL, snapshot, snapshot + "-configs"}
    assert "released_snapshot" not in pressure_receipts(state)[-1]
    assert press(state, 1)["status"] == "complete"
    assert names(root) == [CURRENT, OLDER_FULL]


def test_repeated_passes_never_take_a_floor_bundle(tmp_path):
    """Older full bundles of two schemas, two snapshots and one current backup, always short."""
    state, root = setup(tmp_path)
    shape(root)
    make_snapshot(root, 1.5, schema=OLD)
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=4))
    make_old(root, "backup-older", 99, NOW - timedelta(days=6), schema=OLDER)
    for at in range(6):
        press(state, at)
        assert {CURRENT, OLDER_FULL} <= set(names(root))
        assert len(verified_full(root)) >= 2
    # the full bundle pinned for an even older schema is the room prune's to release, not ours
    assert names(root) == [CURRENT, OLDER_FULL, "backup-older"]


def test_a_manifest_only_snapshot_directory_is_reported_and_left_alone(tmp_path):
    state, root = setup(tmp_path)
    snapshot = shape(root)
    broken = make_snapshot(root, 0.2, schema=OLD, configs=False)  # newer than the valid one
    (broken / "snapshot.sqlite3").unlink()
    assert press(state)["status"] == "complete"
    assert names(root) == sorted([CURRENT, OLDER_FULL, broken.name])
    assert pressure_receipts(state)[-1]["released_snapshot"]["name"] == snapshot
    (retention,) = retention_receipts(state)
    assert broken.name in {s["path"] for s in retention["plan"]["skipped"]}


# -- the floor holds -----------------------------------------------------------------------


def refused_and_untouched(state: Path, root: Path, before: list[str]) -> dict:
    result = press(state)
    assert result["status"] == "refused", result
    assert names(root) == before
    return pressure_receipts(state)[-1]


def test_no_release_before_a_current_schema_backup(tmp_path):
    state, root = setup(tmp_path)
    shape(root)
    shutil.rmtree(root / CURRENT)
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=4))
    receipt = refused_and_untouched(state, root, names(root))
    assert receipt["snapshot_release_refused"] == sb.SNAPSHOT_KEPT_NO_CURRENT_REASON


@pytest.mark.parametrize("left", [CURRENT, OLDER_FULL])
def test_no_release_beside_a_single_full_bundle(tmp_path, left):
    state, root = setup(tmp_path)
    shape(root)
    shutil.rmtree(root / ({CURRENT, OLDER_FULL} - {left}).pop())
    refused_and_untouched(state, root, names(root))


def test_no_release_when_the_second_full_bundle_is_corrupt(tmp_path):
    state, root = setup(tmp_path)
    shape(root)
    rot(root / OLDER_FULL)
    receipt = refused_and_untouched(state, root, names(root))
    assert receipt["snapshot_release_refused"] == sb.SNAPSHOT_KEPT_REASON


@pytest.mark.parametrize("victim", [CURRENT, OLDER_FULL])
def test_a_floor_bundle_corrupted_between_plan_and_apply_refuses(tmp_path, monkeypatch, victim):
    state, root = setup(tmp_path)
    shape(root)
    before = names(root)
    real = storage_retention._pressure_refusal

    def rotted_after_the_plan(policy, free_bytes):  # run() has planned; its re-hash is next
        rot(root / victim)
        return real(policy, free_bytes)

    monkeypatch.setattr(storage_retention, "_pressure_refusal", rotted_after_the_plan)
    receipt = refused_and_untouched(state, root, before)
    assert receipt["deleted"] == [] and "released_snapshot" not in receipt
    assert retention_receipts(state)[-1]["status"] == "refused"


def test_a_corrupt_current_schema_bundle_blocks_the_release(tmp_path):
    state, root = setup(tmp_path)
    shape(root)
    rot(make_bundle(root, 2, 0.05))
    receipt = refused_and_untouched(state, root, names(root))
    assert receipt["transition_blocked"] == sb.TRANSITION_BLOCKED


def test_an_unchecked_current_schema_bundle_keeps_the_snapshot(tmp_path, monkeypatch):
    state, root = setup(tmp_path)
    shape(root)
    make_bundle(root, 2, 0.05)
    real = sb.verify_candidate

    def unreadable(directory, candidate, *args, **kwargs):
        if candidate.path == "backup-2":
            raise sb.BackupRetentionError("restore would reject it: time limit", sb.UNKNOWN)
        return real(directory, candidate, *args, **kwargs)

    monkeypatch.setattr(sb, "verify_candidate", unreadable)
    receipt = refused_and_untouched(state, root, names(root))
    assert receipt["transition_unchecked"] == sb.TRANSITION_UNCHECKED
    assert "released_snapshot" not in receipt


# -- live work -----------------------------------------------------------------------------


def _unreadable_live() -> bool:
    raise OSError("live work unreadable")


@pytest.mark.parametrize("live", [lambda: True, _unreadable_live], ids=["live", "unreadable"])
@pytest.mark.parametrize("above_warn", [True, False], ids=["above_warn", "below_warn"])
def test_the_snapshot_is_never_released_while_work_is_live(tmp_path, live, above_warn):
    # Above the warn level only with the deferral off does the step reach the plan while live;
    # below it (LOW is 10 bytes, the default is 5 GiB) nothing is ever deferred.
    knobs = {"disk_warn_free_bytes": 2, "disk_floor_free_bytes": 1, "pressure_defer_max_minutes": 0}
    state, root = setup(tmp_path, **(knobs if above_warn else {}))
    shape(root)
    before = names(root)
    for at in (0, 1):
        result = press(state, at, live=live)
        assert (result["status"], result["reason"]) == ("refused", sb.SNAPSHOT_DEFERRED_LIVE)
    (receipt,) = pressure_receipts(state)  # the repeat folded
    assert receipt["repeat_count"] == 2
    assert receipt["snapshot_release_deferred"] == sb.SNAPSHOT_DEFERRED_LIVE_REASON
    assert receipt["alerts"] == ["disk_pressure_prune_refused"]
    assert retention_receipts(state) == [] and names(root) == before
    assert press(state, 2)["status"] == "complete"  # quiet again
    assert names(root) == [CURRENT, OLDER_FULL]


@pytest.mark.parametrize("calls", [1, 2], ids=["before_the_apply", "before_the_deletion"])
def test_work_that_starts_after_the_first_check_keeps_the_snapshot(tmp_path, calls):
    """Live is read by the step, then twice by the apply: any of them keeps the snapshot."""
    state, root = setup(tmp_path, pressure_defer_max_minutes=0, maintenance_read_mib_per_second=0)
    shape(root)
    before, seen = names(root), []

    def live() -> bool:
        seen.append(1)
        return len(seen) > calls

    result = press(state, live=live)
    assert result["status"] in {"refused", "failed"}, result
    assert result["snapshot_release_deferred"] == sb.SNAPSHOT_DEFERRED_LIVE_REASON
    assert names(root) == before


# -- who may ask for it --------------------------------------------------------------------


def test_only_a_disk_pressure_run_accepts_the_flag(tmp_path):
    state, root = setup(tmp_path)
    shape(root)
    before = names(root)
    for options in (
        {"mode": "apply", "trigger": "timer"},
        {"mode": "dry_run", "trigger": "manual"},
        {"mode": "dry_run", "trigger": "timer", "release_room_pin": True},
    ):
        with pytest.raises(storage_retention.RetentionError, match="disk-pressure prune"):
            storage_retention.run(
                state, backups_only=True, free_bytes=LOW, pressure_snapshot_release=True, **options
            )
    for extra in ({}, {"pressure_snapshot_release": True}):
        with pytest.raises(storage_retention.RetentionError, match="room prune"):
            storage_retention.run(
                state,
                mode="apply",
                trigger="timer",
                backups_only=True,
                disk_pressure=True,
                release_room_pin=True,
                free_bytes=LOW,
                **extra,
            )
    assert names(root) == before


def test_a_manual_apply_does_not_release_the_snapshot(tmp_path):
    state, root = setup(tmp_path)
    shape(root)
    before = names(root)
    plan = storage_retention.run(
        state, mode="dry_run", trigger="manual", now=NOW, backups_only=True, free_bytes=LOW
    )
    result = storage_retention.run(
        state,
        mode="apply",
        trigger="manual",
        expect_plan_digest=plan["plan_digest"],
        now=NOW,
        backups_only=True,
        free_bytes=LOW,
    )
    assert result["status"] == "complete" and result["deleted"] == []
    assert names(root) == before


@pytest.mark.parametrize("trigger", ["timer", "manual"])
def test_a_scheduled_pass_does_not_release_the_snapshot_under_pressure(
    tmp_path, monkeypatch, trigger
):
    """The backup fits but lands below the threshold: the pre-write prune (timer) and the
    prune after the backup run under pressure and leave the snapshot."""
    gib = 1 << 30
    state, root = schedule_setup(tmp_path, disk_free_min_bytes=THRESHOLD)
    snapshot = shape(root)
    total = shutil._ntuple_diskusage(200 * gib, 150 * gib, 50 * gib)
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: total)
    policy = storage_retention.load_policy(state)
    estimate = 500 << 20
    assert disk_guard.backup_requirement(estimate, disk_guard.thresholds_from(policy)) < 50 * gib
    mark = backup_schedule.live_watermark(state)
    result = scheduled_pass(
        state,
        trigger=trigger,
        now=NOW,
        force=True,  # the current backup is recent
        deps=Deps(
            usage=lambda _p: tuple(total),
            watermark=lambda _s: mark + 1,
            estimate=lambda _s: estimate,
            live=QUIET,
        ),
    )
    assert result["trigger"] == trigger
    if trigger == "timer":
        assert result["pre_prune"]["deleted"] == 0, result
    assert result["retention"]["deleted"] == 0, result
    assert {CURRENT, OLDER_FULL, snapshot} <= set(names(root))
