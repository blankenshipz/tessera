"""Directories that never became a backup, older-schema bundles beyond the rollback points and
quarantine content under disk pressure (ADR 0352: P0-01, P1-01, P1-02)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_storage_retention_backups import NOW, make_bundle
from test_storage_retention_deploy_backups import make_snapshot
from test_storage_retention_transition import LOW, OLD, THRESHOLD, make_old, names, setup

from tessera_control import storage_retention
from tessera_control import storage_retention_abandoned as sa
from tessera_control import storage_retention_backups as sb
from tessera_control.backup_schedule import Deps, scheduled_pass
from tessera_control.storage_retention_models import RetentionPolicy
from tessera_control.storage_retention_pressure import pressure_pass
from tessera_control.store import initialize_state

BARE = "backup-20260520T000000Z"
DAY = timedelta(days=1)
LATER = datetime.now(UTC) + 2 * DAY  # change times cannot be set back, so the clock moves on


def age(directory: Path, when: datetime) -> None:
    stamp = when.timestamp()
    for current, dirs, files in os.walk(directory):
        for name in (*dirs, *files):
            os.utime(os.path.join(current, name), (stamp, stamp))
    os.utime(directory, (stamp, stamp))


def bare(root: Path, name: str = BARE, *, when: datetime = NOW - DAY, extra=()) -> Path:
    directory = root / name
    directory.mkdir()
    (directory / "snapshot.sqlite3").write_bytes(b"x" * 4096)
    for item in extra:
        (directory / item).write_bytes(b"y")
    age(directory, when)
    return directory


def two_good(root: Path) -> None:
    make_bundle(root, 1, 2)
    make_bundle(root, 2, 1)


def test_a_bare_day_old_directory_goes_before_any_backup(tmp_path):
    state, root = setup(tmp_path)
    two_good(root)
    bare(root)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "complete", result
    assert names(root) == ["backup-1", "backup-2"]
    (item,) = result["deleted"]
    assert item["path"] == BARE and item["size_bytes"] == 4096
    assert item["reasons"] == ["disk_pressure", "abandoned_incomplete"]
    assert result["bytes_freed"] == 4096
    # the next tick has nothing left: refused, in its own receipt
    again = pressure_pass(state, now=NOW + timedelta(hours=1), free_bytes=LOW)
    assert (again["status"], again["reason"]) == ("refused", "nothing_removable_above_floor")


def test_real_backups_stay_when_the_bare_directory_was_enough(tmp_path):
    state, root = setup(tmp_path)
    for n in range(1, 5):
        make_bundle(root, n, 5 - n)
    directory = bare(root)

    def free() -> int:
        return THRESHOLD - 1 if directory.exists() else THRESHOLD

    result = pressure_pass(state, now=NOW, free_bytes=free)
    assert result["status"] == "complete" and [d["path"] for d in result["deleted"]] == [BARE]
    assert len(names(root)) == 4


@pytest.mark.parametrize("name", ["backup-extra0-20260520T000000Z", "backup-auto-20260520T000000Z"])
def test_every_series_and_sidecar_is_recognised(tmp_path, name):
    directory = bare(tmp_path, name, extra=["snapshot.sqlite3-journal", "snapshot.sqlite3-wal"])
    objects = directory / "objects" / ("a" * 64) / ("b" * 64)
    objects.mkdir(parents=True)
    (objects / "object").write_bytes(b"z")
    age(directory, NOW - DAY)
    assert [c.path for c in sa.plan_abandoned(tmp_path, now=NOW)] == [name]


def test_what_is_not_provably_abandoned_is_kept(tmp_path):
    fresh = bare(tmp_path, "backup-20260521T000000Z", when=NOW - DAY + timedelta(minutes=1))
    kept = [
        fresh,
        bare(tmp_path, "backup-20260522T000000Z", extra=["notes.txt"]),
        bare(tmp_path, "backup-20260523T000000Z", extra=["checkpoint-manifest.json"]),
        bare(tmp_path, "backup-20260524T000000Z", extra=["manifest.json"]),
        bare(tmp_path, "backup-20260525T000000Z", extra=["snapshot-manifest.json"]),
        bare(tmp_path, "my-copy"),
    ]
    odd = bare(tmp_path, "backup-20260526T000000Z")
    (odd / "objects").mkdir()
    (odd / "objects" / "readme").write_text("mine")
    age(odd, NOW - DAY)
    (tmp_path / "backup-20260527T000000Z").mkdir()  # empty: nothing to reclaim
    os.symlink(fresh, tmp_path / "backup-20260528T000000Z")
    assert sa.plan_abandoned(tmp_path, now=NOW) == []
    assert all(path.is_dir() for path in [*kept, odd])


def test_a_directory_that_changed_after_planning_is_kept(tmp_path):
    directory = bare(tmp_path)
    (candidate,) = sa.plan_abandoned(tmp_path, now=NOW)
    (directory / "snapshot.sqlite3").write_bytes(b"x" * 5000)
    age(directory, NOW - DAY)
    with pytest.raises(sb.BackupRetentionError, match="changed since planning"):
        sa.delete_abandoned(tmp_path, candidate, now=NOW)
    (directory / "manifest.json").write_text("{}")
    with pytest.raises(sb.BackupRetentionError, match="no longer an abandoned"):
        sa.delete_abandoned(tmp_path, candidate, now=NOW)
    assert directory.is_dir()


def test_stale_deploy_staging_goes_under_pressure_and_a_live_one_stays(tmp_path):
    state, root = setup(tmp_path)
    two_good(root)
    staging = bare(root, ".backup-snapshot-20260520T000000Z-0a1b2c3d.partial")
    assert sb.list_backups(root, verify=False)[1] == []  # in progress: not listed
    pressure_pass(state, now=datetime.now(UTC), free_bytes=LOW)
    assert staging.is_dir()  # its change time is fresh
    result = pressure_pass(state, now=LATER, free_bytes=LOW)
    assert result["status"] == "complete" and not staging.exists()
    assert result["deleted"][0]["reasons"] == ["disk_pressure", "stale_staging"]


def test_remove_unrestorable_lists_it_first_and_needs_no_floor(tmp_path):
    state, root = setup(tmp_path)
    make_bundle(root, 1, 1)
    bare(root)
    kwargs = {"trigger": "manual", "now": NOW, "remove_unrestorable": True, "backups_only": True}
    listed = storage_retention.run(state, mode="dry_run", **kwargs)
    first = listed["plan"]["candidates"][0]
    assert (first["kind"], first["path"]) == ("abandoned_incomplete", BARE)
    assert listed["plan"]["skipped"] == []
    done = storage_retention.run(
        state, mode="apply", expect_plan_digest=listed["plan_digest"], **kwargs
    )
    assert done["status"] == "complete" and names(root) == ["backup-1"]
    # without the option it is reported, with its size, and never planned
    bare(root)
    plain = storage_retention.run(state, mode="dry_run", trigger="manual", now=NOW)
    assert plain["plan"]["skipped"] == [{"path": BARE, "reason": "no manifest", "size_bytes": 4096}]


def test_a_refusal_names_what_no_rule_tracks(tmp_path):
    state, root = setup(tmp_path)
    two_good(root)
    bare(root, extra=["notes.txt"])
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "refused"
    assert result["skipped"] == [{"path": BARE, "reason": "no manifest", "size_bytes": 4097}]
    assert result["untracked_bytes"] == 4097 and result["quarantine_bytes"] == 0


@pytest.mark.parametrize("short", ["threshold", "room"])
def test_the_scheduled_pass_takes_it_before_a_real_backup(tmp_path, short):
    state, root = tmp_path / "state", tmp_path / "backups"
    initialize_state(state)
    root.mkdir()
    now = datetime.now(UTC)
    settings = {
        "backup_root": str(root),
        "scheduled_backup": True,
        "disk_free_min_bytes": 100 << 30,
    }
    (state / "storage-retention.json").write_text(json.dumps(settings))
    for n in (1, 2, 3):
        make_bundle(root, n, 0)
    directory = bare(root, when=now - 2 * DAY)
    before = (50 << 30) if short == "threshold" else 0

    def usage(_path):
        free = before if directory.exists() else 500 << 30
        return (1 << 40, (1 << 40) - free, free)

    deps = Deps(usage=usage, live=lambda: False)
    result = scheduled_pass(state, now=now, force=True, deps=deps)
    assert result["status"] == "complete", result
    why = "disk_pressure" if short == "threshold" else "disk_room"
    (removed,) = result["incomplete_removed"]
    assert removed["path"] == BARE and removed["reasons"] == [why, "abandoned_incomplete"]
    # no backup went to make room (the prune after the backup is the ordinary one)
    assert result["room_prune"] is None and result["pre_prune"]["deleted"] == 0
    assert result["quarantine_bytes"] == 0 and not directory.exists()


# -- P1-01: older-schema full bundles beyond the rollback points --------------------------------


def migrated(root: Path, *, old: int = 6) -> None:
    for i in range(old):
        make_old(root, f"backup-old-{i}", 100 + i, NOW - timedelta(days=20 - i))
    two_good(root)


def test_pressure_takes_older_full_bundles_beyond_the_three_pins(tmp_path):
    state, root = setup(tmp_path)
    migrated(root)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "complete", result
    assert sorted(d["path"] for d in result["deleted"]) == [f"backup-old-{i}" for i in range(3)]
    for item in result["deleted"]:
        assert item["reasons"] == ["disk_pressure", sb.OLDER_BEYOND_PINS]
    kept = ["backup-1", "backup-2", "backup-old-3", "backup-old-4", "backup-old-5"]
    assert names(root) == kept
    again = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert again["status"] == "refused" and names(root) == kept


def test_pressure_takes_only_as_many_as_it_needs_oldest_first(tmp_path):
    state, root = setup(tmp_path)
    migrated(root)
    result = pressure_pass(state, now=NOW, free_bytes=lambda: THRESHOLD - 1)
    assert [d["path"] for d in result["deleted"]] == ["backup-old-0"]


def test_each_schema_keeps_a_full_bundle_beside_its_snapshots(tmp_path):
    state, root = setup(tmp_path)
    for i in range(3):
        make_old(root, f"backup-old-{i}", 100 + i, NOW - timedelta(days=20 - i))
    make_old(root, "backup-older", 99, NOW - timedelta(days=30), schema=OLD - 1)
    snapshots = {make_snapshot(root, 5 + i, schema=OLD, configs=False).name for i in range(3)}
    two_good(root)
    pressure_pass(state, now=NOW, free_bytes=LOW)
    assert set(names(root)) == {"backup-1", "backup-2", "backup-old-2", "backup-older"} | snapshots


def test_a_corrupt_older_bundle_is_neither_a_pin_nor_deleted(tmp_path):
    state, root = setup(tmp_path)
    for i in range(5):
        make_old(root, f"backup-old-{i}", 100 + i, NOW - timedelta(days=20 - i), corrupt=i == 4)
    two_good(root)
    pressure_pass(state, now=NOW, free_bytes=LOW)
    assert names(root) == sorted(
        ["backup-1", "backup-2", *(f"backup-old-{i}" for i in (1, 2, 3, 4))]
    )


def test_a_high_keep_last_still_protects_older_bundles_and_lets_the_rest_go(tmp_path):
    state, root = setup(tmp_path, backup_keep_last=6)
    migrated(root)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "complete", result
    assert sorted(d["path"] for d in result["deleted"]) == ["backup-old-0", "backup-old-1"]


def test_outside_pressure_nothing_older_schema_is_planned(tmp_path):
    state, root = setup(tmp_path, backup_max_age_days=1, backup_keep_daily=1)
    migrated(root)
    plan = storage_retention.build_plan(
        state,
        storage_retention.load_policy(state),
        now=NOW,
        backups_only=True,
        min_current_main=2,
        free_bytes=LOW,
    )
    assert not [c for c in plan.deletions() if c.path.startswith("backup-old")]


# -- P1-02: the quarantine under pressure ------------------------------------------------------


def held(root: Path, name: str, reason: str | None, *, files=("snapshot.sqlite3",)) -> Path:
    directory = root / ".quarantine" / name
    directory.mkdir(parents=True)
    for file in files:
        (directory / file).write_bytes(b"q" * 100)
    if reason is not None:
        note = {"name": name, "reason": reason, "quarantined_at": NOW.isoformat()}
        (root / ".quarantine" / f"{name}.json").write_text(json.dumps(note))
    return directory


def test_quarantined_staging_goes_first_without_a_floor(tmp_path):
    state, root = setup(tmp_path)
    make_bundle(root, 1, 1)  # below the floor of two
    stale = held(root, "backup-auto-20260520T000000Z.partial.abcdef12", "stale_staging")
    content = held(root, "backup-9.abcdef12", "restore would reject it")
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert not stale.exists() and not Path(f"{stale}.json").exists()
    assert content.is_dir()  # the floor guard refused
    assert result["status"] == "complete"
    assert [d["path"] for d in result["deleted"]] == [f".quarantine/{stale.name}"]
    assert "fewer than 2" in result["quarantine_drop_refused"]
    assert result["quarantine_bytes"] > 0


def test_content_goes_when_the_floor_verifies_and_only_as_needed(tmp_path):
    state, root = setup(tmp_path)
    two_good(root)
    first = held(root, "backup-8.abcdef12", "restore would reject it")
    second = held(root, "backup-9.abcdef12", "restore would reject it")

    def free() -> int:
        return THRESHOLD if not first.exists() else 10

    result = pressure_pass(state, now=NOW, free_bytes=free)
    assert result["status"] == "complete", result
    assert not first.exists() and second.is_dir()
    assert {"backup-1", "backup-2"} <= set(names(root))


def test_a_directory_without_a_note_is_dated_by_its_newest_change(tmp_path):
    state, root = setup(tmp_path)
    make_bundle(root, 1, 1)
    staging = held(root, "backup-auto-20260520T000000Z.partial.abcdef12", None)
    unknown = held(root, "backup-9.abcdef12", None, files=("snapshot.sqlite3", "manifest.json"))
    pressure_pass(state, now=datetime.now(UTC), free_bytes=LOW)
    assert staging.is_dir() and unknown.is_dir()  # not quiet yet
    pressure_pass(state, now=LATER, free_bytes=LOW)
    assert not staging.exists()  # an unfinished backup: never restorable
    assert unknown.is_dir()  # may have been one: the floor guard keeps it
    make_bundle(root, 2, 0.5)
    pressure_pass(state, now=LATER, free_bytes=LOW)
    assert not unknown.exists()


def test_nothing_is_dropped_without_pressure(tmp_path):
    state, root = setup(tmp_path)
    two_good(root)
    stale = held(root, "backup-auto-20260520T000000Z.partial.abcdef12", "stale_staging")
    directory = bare(root)
    result = pressure_pass(state, now=NOW, free_bytes=lambda: THRESHOLD)
    assert result["status"] == "ok" and stale.is_dir() and directory.is_dir()


def test_relief_reports_a_failed_removal_and_goes_on(tmp_path, monkeypatch):
    bare(tmp_path)
    other = bare(tmp_path, "backup-20260521T000000Z")
    real = sa.remove_tree

    def flaky(directory, **kwargs):
        if directory.name == BARE:
            raise PermissionError(13, "denied")
        real(directory, **kwargs)

    monkeypatch.setattr(sa, "remove_tree", flaky)
    relief = sa.relieve(
        tmp_path, RetentionPolicy(), now=NOW, why="disk_pressure", enough=lambda: False
    )
    assert [f["path"] for f in relief.failed] == [BARE] and not other.exists()
    assert relief.bytes_freed == 4096
