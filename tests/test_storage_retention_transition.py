"""The migration transition floor (ADR 0311 amendment): right after a release migrates the
control database every backup is a schema behind. The platform must still make room for the
first current-schema backup and relieve disk pressure, keeping the newest two verified full
bundles (current schema first, then older) instead of refusing everything. A pre-migration
snapshot never counts toward those two (owner decision, B-S2); the newest is kept as an extra."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from test_storage_retention_backups import NOW, _template, make_bundle
from test_storage_retention_deploy_backups import make_snapshot

from tessera_control import backup_schedule, disk_guard, storage_retention
from tessera_control import storage_retention_backups as sb
from tessera_control.backup_schedule import RETRY_AFTER, Deps, due, scheduled_pass
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.storage_retention_models import POLICY_FILE, RECEIPT_DIR, receipt_dir
from tessera_control.storage_retention_pressure import pressure_pass
from tessera_control.storage_retention_verify_cache import (
    CACHE_DIR,
    CACHE_NAME,
    VerifyCache,
    fingerprint,
)
from tessera_control.store import initialize_state

OLD = LATEST_SCHEMA_VERSION - 1
THRESHOLD = 10**12
LOW = lambda: 10  # noqa: E731 - far below the threshold: never relieved
GIB = 1 << 30


def make_old(
    root: Path, name: str, n: int, created: datetime, *, schema: int = OLD, corrupt: bool = False
) -> Path:
    """A `tessera backup` bundle written at another schema version: a real bundle whose
    database and manifest say ``schema`` (digest and size recomputed, so it is intact)."""
    bundle = root / name
    shutil.copytree(_template(), bundle)
    database = bundle / "snapshot.sqlite3"
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA journal_mode=DELETE")
    connection.execute("UPDATE schema_meta SET schema_version=?", (schema,))
    connection.commit()
    connection.close()
    for extra in ("snapshot.sqlite3-wal", "snapshot.sqlite3-shm", "snapshot.sqlite3-journal"):
        (bundle / extra).unlink(missing_ok=True)
    import hashlib

    data = database.read_bytes()
    manifest = json.loads((bundle / "manifest.json").read_text())
    manifest.update(
        backup_id=f"{n:032x}",
        created_at=created.isoformat().replace("+00:00", "Z"),
        schema_version=schema,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
    )
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    if corrupt:
        with open(database, "r+b") as handle:
            handle.seek(len(data) // 2)
            byte = handle.read(1)
            handle.seek(len(data) // 2)
            handle.write(bytes([byte[0] ^ 0xFF]))
    return bundle


def setup(tmp_path: Path, **knobs) -> tuple[Path, Path]:
    state = tmp_path / "state"
    root = tmp_path / "backups"
    state.mkdir()
    root.mkdir()
    settings = {
        "backup_root": str(root),
        "scheduled_backup": False,
        "disk_free_min_bytes": THRESHOLD,
        "disk_pressure_auto_apply": True,
        **knobs,
    }
    (state / POLICY_FILE).write_text(json.dumps(settings))
    return state, root


def deployed(root: Path, *, full: int = 3) -> Path:
    """The incident's disk: ``full`` older-schema bundles plus the deploy's newer
    pre-migration snapshot (also the older schema)."""
    for i in range(full):
        make_old(root, f"backup-old-{i}", 100 + i, NOW - timedelta(days=4 - i))
    return make_snapshot(root, 0.5, schema=OLD, configs=False)


def names(root: Path) -> list[str]:
    return sorted(p.name for p in root.iterdir())


def pressure_receipt(state: Path) -> dict:
    (path,) = sorted((state / RECEIPT_DIR).glob("*.pressure.json"))
    return json.loads(path.read_text())


def test_after_a_schema_bump_pressure_keeps_the_two_newest_full_bundles_and_the_snapshot(
    tmp_path,
):
    state, root = setup(tmp_path)
    snapshot = deployed(root)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "complete", result
    assert names(root) == sorted(["backup-old-1", "backup-old-2", snapshot.name])
    receipt = pressure_receipt(state)
    assert receipt["floor_mode"] == "transition"
    kept = {k["name"]: k for k in receipt["transition_floor"]}
    assert set(kept) == {"backup-old-2", "backup-old-1"}  # full bundles only
    assert {k["schema_version"] for k in kept.values()} == {OLD}
    assert {k["kind"] for k in kept.values()} == {"bundle"}
    assert sorted(d["path"] for d in receipt["deleted"]) == ["backup-old-0"]
    assert str(tmp_path) not in json.dumps(receipt)


def test_pressure_stops_as_soon_as_free_space_is_back(tmp_path):
    state, root = setup(tmp_path)
    snapshot = deployed(root)
    result = pressure_pass(state, now=NOW, free_bytes=lambda: THRESHOLD - 1)
    assert result["status"] == "complete", result
    # one byte short: the oldest bundle alone is enough
    assert names(root) == sorted(["backup-old-1", "backup-old-2", snapshot.name])


def test_manual_apply_uses_the_transition_floor_and_is_not_refused(tmp_path):
    state, root = setup(tmp_path, backup_keep_last=1)
    snapshot = deployed(root)
    plan = storage_retention.run(state, mode="dry_run", trigger="manual", now=NOW, free_bytes=LOW)
    assert plan["floor_mode"] == "transition"
    result = storage_retention.run(
        state,
        mode="apply",
        trigger="manual",
        expect_plan_digest=plan["plan_digest"],
        now=NOW,
        free_bytes=LOW,
    )
    assert result["status"] == "complete", result
    assert names(root) == sorted(["backup-old-1", "backup-old-2", snapshot.name])


def test_refused_when_fewer_than_two_verified_bundles_would_remain(tmp_path):
    state, root = setup(tmp_path)
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=3))
    make_old(root, "backup-old-1", 101, NOW - timedelta(days=2), corrupt=True)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert (result["status"], result["reason"]) == ("refused", "nothing_removable_above_floor")
    assert names(root) == ["backup-old-0", "backup-old-1"]


def test_apply_guard_refuses_below_two_verified(tmp_path):
    root = tmp_path / "b"
    root.mkdir()
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=3))
    keep = sb.list_backups(root, verify=False)[0][0]
    keep = keep.__class__(**{**keep.as_dict(), "reasons": [sb.TRANSITION]})
    with pytest.raises(sb.BackupRetentionError, match="fewer than 2 verified full"):
        sb.require_transition_floor(root, [keep], 2)


def test_a_corrupt_older_bundle_is_not_counted_and_reads_as_corruption(tmp_path):
    state, root = setup(tmp_path)
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=4))
    make_old(root, "backup-old-1", 101, NOW - timedelta(days=3))
    make_old(root, "backup-old-2", 102, NOW - timedelta(days=2), corrupt=True)
    snapshot = make_snapshot(root, 0.5, schema=OLD, configs=False)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    # the corrupt newest full one is neither counted nor deleted; the floor moves down to the
    # two verified full bundles (the snapshot never fills it), so nothing is left to remove
    assert result["status"] == "refused", result
    assert names(root) == sorted(["backup-old-0", "backup-old-1", "backup-old-2", snapshot.name])
    manifest = json.loads((root / "backup-old-2" / "manifest.json").read_text())
    with pytest.raises(sb.BackupRetentionError) as error:
        sb._verify_by_mode(root / "backup-old-2", manifest, sb.ROLLBACK)
    assert error.value.category == sb.CONTENT and "schema mismatch" not in str(error.value)


def test_a_newer_schema_bundle_is_never_counted_nor_deleted(tmp_path):
    state, root = setup(tmp_path)
    make_old(root, "backup-new-0", 200, NOW - timedelta(days=5), schema=LATEST_SCHEMA_VERSION + 1)
    make_old(root, "backup-new-1", 201, NOW - timedelta(hours=1), schema=LATEST_SCHEMA_VERSION + 1)
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=3))
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    # one verified older bundle only: the floor of two is not met, nothing goes
    assert result["status"] == "refused"
    assert names(root) == ["backup-new-0", "backup-new-1", "backup-old-0"]
    manifest = json.loads((root / "backup-new-1" / "manifest.json").read_text())
    with pytest.raises(sb.BackupRetentionError, match="not an older-schema backup"):
        sb._verify_by_mode(root / "backup-new-1", manifest, sb.ROLLBACK)


def test_verify_cache_from_another_schema_is_not_honoured(tmp_path, monkeypatch):
    root = tmp_path / "b"
    root.mkdir()
    make_bundle(root, 1, 1)
    cache_path = tmp_path / "cache.json"
    cache = VerifyCache(cache_path, max_age_seconds=3600, now=NOW)
    (entry,) = sb.list_backups(root, verify=False)[0]
    sb.verify_candidate(root, entry, cache)
    cache.save()
    assert VerifyCache(cache_path, max_age_seconds=3600, now=NOW).entries
    # the next release migrated: the remembered strict verification no longer stands
    monkeypatch.setattr(sb, "LATEST_SCHEMA_VERSION", LATEST_SCHEMA_VERSION + 1)
    again = VerifyCache(cache_path, max_age_seconds=3600, now=NOW)
    with pytest.raises(sb.BackupRetentionError, match="schema mismatch"):
        sb.verify_candidate(root, entry, again)
    assert again.stats() == {"cache_hits": 0, "cache_misses": 1}
    assert sb.newest_verified_current(root, again) is None
    # the rollback check is a different kind of verification: hashed, then remembered apart
    sb.verify_candidate(root, entry, again, rollback=True)
    assert again.stats()["cache_hits"] == 0


def test_an_old_format_cache_file_is_ignored_without_crashing(tmp_path):
    state, root = setup(tmp_path)
    deployed(root, full=2)
    directory = state / RECEIPT_DIR / CACHE_DIR
    directory.mkdir(parents=True, mode=0o700)
    entries = {}
    for name in os.listdir(root):
        manifest = sb._manifest(root / name)
        entries[name] = {  # the v0.150.0 layout: no tag
            "fingerprint": fingerprint(root / name),
            "backup_id": manifest["backup_id"],
            "sha256": manifest["sha256"],
            "verified_at": NOW.isoformat(),
        }
    (directory / CACHE_NAME).write_text(json.dumps({"entries": entries}))
    os.chmod(directory / CACHE_NAME, 0o600)
    cache = storage_retention.verify_cache(state, storage_retention.load_policy(state), NOW)
    assert cache.entries and not any(
        cache.hit(n, e["fingerprint"], {"backup_id": e["backup_id"], "sha256": e["sha256"]}, tag=t)
        for n, e in entries.items()
        for t in (sb._cache_tag(sb.STRICT), sb._cache_tag(sb.ROLLBACK))
    )
    plan = storage_retention.build_plan(
        state, storage_retention.load_policy(state), now=NOW, backups_only=True, free_bytes=LOW
    )
    assert any(sb.TRANSITION in c.reasons for c in plan.candidates)
    (directory / CACHE_NAME).write_text("not json {")
    storage_retention.build_plan(
        state, storage_retention.load_policy(state), now=NOW, backups_only=True, free_bytes=LOW
    )


def test_once_current_backups_exist_the_strict_floor_applies_again(tmp_path):
    state, root = setup(tmp_path)
    snapshot = deployed(root)
    make_bundle(root, 1, 0.2)
    # one current-schema backup: still the transition, now with it first in the floor
    plan = storage_retention.build_plan(
        state,
        storage_retention.load_policy(state),
        now=NOW,
        backups_only=True,
        min_current_main=2,
        free_bytes=LOW,
    )
    floor = [c.path for c in plan.candidates if sb.TRANSITION in c.reasons]
    assert floor[0] == "backup-1" and len(floor) == 2
    make_bundle(root, 2, 0.1)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    receipt = pressure_receipt(state)
    assert "floor_mode" not in receipt
    # two current-schema backups: the normal floor. The older schema keeps its three newest
    # rollback points (the snapshot and two full bundles); the full bundle beyond them goes.
    assert result["status"] == "complete", result
    assert [d["path"] for d in receipt["deleted"]] == ["backup-old-0"]
    assert receipt["deleted"][0]["reasons"] == ["disk_pressure", sb.OLDER_BEYOND_PINS]
    kept = ["backup-1", "backup-2", "backup-old-1", "backup-old-2", snapshot.name]
    assert names(root) == sorted(kept)
    plan = storage_retention.build_plan(
        state,
        storage_retention.load_policy(state),
        now=NOW,
        backups_only=True,
        min_current_main=2,
        free_bytes=LOW,
    )
    assert not sb.is_transition_plan(plan.candidates)
    reasons = {c.path: c.reasons for c in plan.candidates}
    assert reasons["backup-1"] == ["min_keep"] or "min_restorable" in reasons["backup-1"]
    assert any("schema mismatch" in s["reason"] for s in plan.skipped)


# -- the scheduled backup pass -------------------------------------------------------------


def schedule_setup(tmp_path: Path, **policy) -> tuple[Path, Path]:
    state = tmp_path / "state"
    initialize_state(state)
    root = tmp_path / "backups"
    root.mkdir()
    knobs = {
        "backup_root": str(root),
        "scheduled_backup": True,
        "scheduled_backup_prune": True,
        "disk_free_min_bytes": GIB,
        "disk_pressure_auto_apply": True,
        **policy,
    }
    (state / POLICY_FILE).write_text(json.dumps(knobs))
    return state, root


def test_scheduled_pass_in_the_deadlock_prunes_for_room_then_backs_up(tmp_path):
    state, root = schedule_setup(tmp_path)
    now = datetime.now(NOW.tzinfo).replace(microsecond=0)
    for i in range(3):
        make_old(root, f"backup-old-{i}", 100 + i, now - timedelta(days=4 - i))
    estimate = 500 << 20
    policy = storage_retention.load_policy(state)
    required = disk_guard.backup_requirement(estimate, disk_guard.thresholds_from(policy))

    def usage(_path):
        old = len([n for n in os.listdir(root) if n.startswith("backup-old-")])
        free = required - 1 if old >= 3 else 50 * GIB  # one old bundle short of room
        return 100 * GIB, 100 * GIB - free, free

    mark = backup_schedule.live_watermark(state)
    result = scheduled_pass(
        state,
        now=now,
        deps=Deps(usage=usage, watermark=lambda _s: mark + 1, estimate=lambda _s: estimate),
    )
    assert result["status"] == "complete", result
    assert result["newest_verified"] is None
    assert result["room_prune"]["deleted"] == 1
    assert result["room_prune"]["floor_mode"] == "transition"
    assert result["backup"]["verified"] is True
    left = names(root)
    assert "backup-old-0" not in left and {"backup-old-1", "backup-old-2"} <= set(left)
    assert any(n.startswith("backup-auto-") for n in left)
    # the next pass sees a verified current-schema backup
    found = sb.newest_verified_current(root)
    assert found is not None and found[0].path.startswith("backup-auto-")


def _receipt(state: Path, finished: datetime, status: str, reason: str | None = None) -> None:
    directory = receipt_dir(state)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = finished.strftime("%Y%m%dT%H%M%S%f")
    (directory / f"{stamp}Z-x.backup.json").write_text(
        json.dumps(
            {
                "kind": "scheduled_backup",
                "mode": "apply",
                "status": status,
                "reason": reason,
                "started_at": finished.isoformat(),
                "finished_at": finished.isoformat(),
            }
        )
    )


def test_due_is_prompt_while_no_current_schema_backup_exists(tmp_path):
    state, root = schedule_setup(tmp_path)
    policy = storage_retention.load_policy(state)
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=1))
    _receipt(state, NOW, "skipped", "up_to_date")  # before the migrating deploy
    assert due(state, policy, NOW + RETRY_AFTER / 2) == (False, "not_due")
    assert due(state, policy, NOW + RETRY_AFTER) == (True, "no_current_backup")
    # an over-cap refusal fails the same way again: not retried early
    _receipt(state, NOW + timedelta(seconds=1), "refused", "over_cap")
    assert due(state, policy, NOW + 2 * RETRY_AFTER) == (False, "not_due")
    # a current-schema backup on disk: the normal interval again
    _receipt(state, NOW + timedelta(seconds=2), "complete")
    make_bundle(root, 1, 0)
    assert due(state, policy, NOW + 2 * RETRY_AFTER) == (False, "not_due")


# -- review follow-ups (S1-S5, N2, N3, N5) ---------------------------------------------------


def rot(bundle: Path) -> Path:
    """Flip one byte in the middle of a bundle's database: the manifest no longer matches."""
    database = bundle / "snapshot.sqlite3"
    size = database.stat().st_size
    with open(database, "r+b") as handle:
        handle.seek(size // 2)
        byte = handle.read(1)
        handle.seek(size // 2)
        handle.write(bytes([byte[0] ^ 0xFF]))
    return bundle


def snapshot_at(root: Path, when: datetime) -> Path:
    """An older-schema pre-migration snapshot taken at ``when``."""
    return make_snapshot(root, (NOW - when) / timedelta(days=1), schema=OLD, configs=False)


def test_the_incident_shape_keeps_two_full_bundles_and_releases_the_snapshot_last(tmp_path):
    """3 older full bundles + the deploy's snapshot; the room prune makes the first current
    backup, then disk pressure: the floor is the current backup and the newest older full
    bundle (the snapshot is an extra beside it, never part of the two)."""
    state, root = schedule_setup(tmp_path)
    now = datetime.now(NOW.tzinfo).replace(microsecond=0)
    for i in range(3):
        make_old(root, f"backup-old-{i}", 100 + i, now - timedelta(days=4 - i))
    snapshot = snapshot_at(root, now - timedelta(days=1))
    estimate = 500 << 20
    policy = storage_retention.load_policy(state)
    required = disk_guard.backup_requirement(estimate, disk_guard.thresholds_from(policy))

    def usage(_path):
        old = len([n for n in os.listdir(root) if n.startswith("backup-old-")])
        free = required - 1 if old >= 3 else 50 * GIB
        return 100 * GIB, 100 * GIB - free, free

    mark = backup_schedule.live_watermark(state)
    result = scheduled_pass(
        state,
        now=now,
        deps=Deps(usage=usage, watermark=lambda _s: mark + 1, estimate=lambda _s: estimate),
    )
    assert result["status"] == "complete", result
    assert result["room_prune"]["deleted"] == 1
    assert result["backup"]["verified"] is True
    (fresh,) = [n for n in names(root) if n.startswith("backup-auto-")]
    # disk pressure right after: one current-schema backup, the transition floor still applies
    pressed = pressure_pass(state, now=now + timedelta(hours=2), free_bytes=LOW, live=lambda: False)
    assert pressed["status"] in {"complete", "refused"}, pressed
    assert {fresh, snapshot.name, "backup-old-2"} <= set(names(root))
    assert "backup-old-0" not in names(root)
    receipt = pressure_receipt(state)
    assert receipt["floor_mode"] == "transition"
    assert {k["name"] for k in receipt["transition_floor"]} == {fresh, "backup-old-2"}
    # nothing else is left to remove: a further pass releases the snapshot, never a floor bundle
    pressure_pass(state, now=now + timedelta(hours=4), free_bytes=LOW, live=lambda: False)
    assert {fresh, "backup-old-2"} <= set(names(root))
    assert snapshot.name not in names(root)


def test_a_snapshot_never_stands_in_for_the_newest_older_full_bundle(tmp_path):
    state, root = setup(tmp_path)
    deployed(root)
    make_bundle(root, 1, 0.1)  # one current-schema backup: still the transition
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "complete", result
    left = set(names(root))
    assert {"backup-1", "backup-old-2"} <= left and len(left) == 3
    reasons = {d["path"] for d in pressure_receipt(state)["deleted"]}
    assert reasons == {"backup-old-0", "backup-old-1"}


def test_a_rotted_current_backup_keeps_the_strict_floor(tmp_path):
    state, root = setup(tmp_path)
    deployed(root)
    make_bundle(root, 1, 0.2)
    rot(make_bundle(root, 2, 0.1))  # steady state, then one current backup rots
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert (result["status"], result["reason"]) == ("refused", "nothing_removable_above_floor")
    assert {"backup-old-0", "backup-old-1", "backup-old-2"} <= set(names(root))
    receipt = pressure_receipt(state)
    assert "floor_mode" not in receipt
    assert receipt["transition_blocked"] == sb.TRANSITION_BLOCKED
    assert str(tmp_path) not in receipt["transition_blocked"]


def test_a_rotted_only_current_backup_also_keeps_the_strict_floor(tmp_path):
    state, root = setup(tmp_path)
    deployed(root)
    rot(make_bundle(root, 1, 0.1))
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "refused", result
    assert {"backup-old-0", "backup-old-1", "backup-old-2"} <= set(names(root))
    assert pressure_receipt(state)["transition_blocked"] == sb.TRANSITION_BLOCKED


def test_a_timestamp_tie_with_the_oldest_floor_bundle_is_kept_not_refused(tmp_path):
    state, root = setup(tmp_path)
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=4))
    make_old(root, "backup-old-1", 101, NOW - timedelta(days=3))
    make_old(root, "backup-old-2a", 102, NOW - timedelta(days=2))
    make_old(root, "backup-old-2b", 103, NOW - timedelta(days=2))  # same created_at
    snapshot = make_snapshot(root, 0.5, schema=OLD, configs=False)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "complete", result
    assert names(root) == sorted(["backup-old-2a", "backup-old-2b", snapshot.name])


def test_a_copy_of_a_floor_bundle_is_kept(tmp_path):
    state, root = setup(tmp_path)
    snapshot = deployed(root)
    shutil.copytree(root / "backup-old-2", root / "backup-old-2-copy")  # same id, same time
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "complete", result
    # the copy shares the newest bundle's id: the second distinct full bundle is backup-old-1
    assert names(root) == sorted(
        ["backup-old-1", "backup-old-2", "backup-old-2-copy", snapshot.name]
    )


def test_apply_refuses_a_deletion_as_new_as_the_oldest_kept_one(tmp_path):
    from dataclasses import replace

    root = tmp_path / "b"
    root.mkdir()
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=3))
    make_old(root, "backup-old-1", 101, NOW - timedelta(days=2))
    make_old(root, "backup-old-1b", 102, NOW - timedelta(days=2))
    make_old(root, "backup-old-2", 103, NOW - timedelta(days=1))
    listed = {c.path: c for c in sb.list_backups(root, verify=False)[0]}

    def keep(path):
        return replace(listed[path], decision="keep", reasons=[sb.TRANSITION])

    def drop(path):
        return replace(listed[path], decision="delete", reasons=["disk_pressure"])

    floor = [keep("backup-old-2"), keep("backup-old-1")]
    assert sb.require_transition_floor(root, [*floor, drop("backup-old-0")], 2) == 2
    with pytest.raises(sb.BackupRetentionError, match="as new as a kept verified one"):
        sb.require_transition_floor(root, [*floor, drop("backup-old-1b")], 2)


def _mutate_format_3(bundle: Path) -> None:
    _edit(bundle, format_version=3)


def _mutate_format_true(bundle: Path) -> None:
    _edit(bundle, format_version=True)


def _mutate_extra_key(bundle: Path) -> None:
    _edit(bundle, note="hello")


def _mutate_truncate(bundle: Path) -> None:
    database = bundle / "snapshot.sqlite3"
    with open(database, "r+b") as handle:
        handle.truncate(database.stat().st_size // 2)


def _edit(bundle: Path, **fields) -> None:
    manifest = json.loads((bundle / "manifest.json").read_text())
    manifest.update(fields)
    (bundle / "manifest.json").write_text(json.dumps(manifest))


@pytest.mark.parametrize(
    "mutate", [_mutate_format_3, _mutate_format_true, _mutate_extra_key, _mutate_truncate]
)
def test_an_unknown_or_damaged_older_bundle_is_neither_counted_nor_deleted(tmp_path, mutate):
    state, root = setup(tmp_path)
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=3))
    bad = make_old(root, "backup-old-1", 101, NOW - timedelta(days=2))
    mutate(bad)
    manifest = json.loads((bad / "manifest.json").read_text())
    with pytest.raises(sb.BackupRetentionError):
        sb._verify_by_mode(bad, manifest, sb.ROLLBACK)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "refused", result  # one verified bundle: below the floor of 2
    assert names(root) == ["backup-old-0", "backup-old-1"]


def test_format_version_true_is_not_an_older_bundle_format(tmp_path):
    bundle = make_old(tmp_path, "backup-old-0", 100, NOW - timedelta(days=1))
    _edit(bundle, format_version=True)
    manifest = json.loads((bundle / "manifest.json").read_text())
    with pytest.raises(sb.BackupRetentionError, match="backup format bool"):
        sb._verify_by_mode(bundle, manifest, sb.ROLLBACK)


def _count_hashes(monkeypatch) -> dict[str, int]:
    from tessera_control import recovery

    counts: dict[str, int] = {}
    real = recovery._hash_in_place

    def counting(path, start):
        counts[Path(path).parent.name] = counts.get(Path(path).parent.name, 0) + 1
        return real(path, start)

    monkeypatch.setattr(recovery, "_hash_in_place", counting)
    return counts


def test_a_corrupt_older_bundle_is_hashed_once_per_pass(tmp_path, monkeypatch):
    state, root = setup(tmp_path)
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=4))
    make_old(root, "backup-old-1", 101, NOW - timedelta(days=3))
    make_old(root, "backup-old-2", 102, NOW - timedelta(days=2), corrupt=True)
    snapshot = make_snapshot(root, 0.5, schema=OLD, configs=False)
    make_old(root, "backup-old-00", 99, NOW - timedelta(days=5))  # removable below the floor
    counts = _count_hashes(monkeypatch)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)  # plans twice, deletes once
    assert result["status"] == "complete", result
    assert names(root) == sorted(["backup-old-0", "backup-old-1", "backup-old-2", snapshot.name])
    assert counts["backup-old-2"] == 1
    assert counts["backup-old-1"] == 1  # the floor bundle too, plan and apply guard included


def test_a_corrupt_current_bundle_is_hashed_once_per_pass(tmp_path, monkeypatch):
    state, root = setup(tmp_path)
    deployed(root)
    make_bundle(root, 1, 0.2)
    rot(make_bundle(root, 2, 0.1))
    counts = _count_hashes(monkeypatch)
    pressure_pass(state, now=NOW, free_bytes=LOW)
    assert counts["backup-2"] == 1


def test_an_extra_series_older_bundle_is_not_deleted_in_the_transition(tmp_path):
    state, root = setup(tmp_path)
    snapshot = deployed(root)
    extra = make_old(root, "backup-extra1-20260101T000000Z", 300, NOW - timedelta(days=9))
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "complete", result
    assert names(root) == sorted(["backup-old-1", "backup-old-2", snapshot.name, extra.name])
    plan = storage_retention.build_plan(
        state, storage_retention.load_policy(state), now=NOW, backups_only=True, free_bytes=LOW
    )
    assert any(s["path"] == extra.name for s in plan.skipped)


def test_delete_backup_checks_an_older_bundle_strictly_unless_the_caller_says_transition(
    tmp_path,
):
    root = tmp_path / "b"
    root.mkdir()
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=3))
    (entry,) = sb.list_backups(root, verify=False)[0]
    with pytest.raises(sb.BackupRetentionError, match="schema mismatch"):
        sb.delete_backup(root, entry)
    assert names(root) == ["backup-old-0"]
    sb.delete_backup(root, entry, rollback=True)
    assert names(root) == []


def test_the_room_reader_is_read_only_by_a_transition_plan(tmp_path):
    state, root = setup(tmp_path, disk_free_min_bytes=1)
    deployed(root)
    for n, age in ((1, 0.1), (2, 0.2), (3, 5)):
        make_bundle(root, n, age)
    policy = storage_retention.load_policy(state)

    def plan(**extra):
        return storage_retention.build_plan(
            state, policy, now=NOW, backups_only=True, min_current_main=2, **extra
        )

    # three current-schema backups: the strict floor; the room reader is not read
    assert not sb.is_transition_plan(plan(transition_free_bytes=lambda: 0).candidates)
    assert plan(transition_free_bytes=lambda: 0).deletions() == []
    # the third one is removable under real pressure, so the reader really was ignored
    assert [c.path for c in plan(free_bytes=lambda: 0).deletions()] == ["backup-3"]
    for n in (1, 2, 3):
        shutil.rmtree(root / f"backup-{n}")
    transition = plan(transition_free_bytes=lambda: 0)
    assert sb.is_transition_plan(transition.candidates) and transition.deletions()


# -- re-review follow-ups (R1, R2, n1, n3) -----------------------------------------------------

# The garage-server disk, in GiB: two ~17 GiB older full bundles, the 16 GiB pre-migration
# snapshot, tiny extra-series bundles, 7.5 GiB free; a ~17 GiB backup needs ~22.7 GiB.
SIZES = {"full": 17.0, "snapshot": 16.0, "auto": 17.0, "extra": 0.01}


def garage(root: Path, now: datetime) -> Path:
    make_old(root, "backup-old-0", 100, now - timedelta(days=4))
    make_old(root, "backup-old-1", 101, now - timedelta(days=3))
    for i in range(3):
        stamp = (now - timedelta(days=5 - i)).strftime("%Y%m%dT%H%M%SZ")
        make_old(root, f"backup-extra{i}-{stamp}", 200 + i, now - timedelta(days=5 - i))
    return snapshot_at(root, now - timedelta(days=1))


def garage_usage(root: Path, snapshot: str, capacity: float):
    def size(name: str) -> float:
        if name.startswith("backup-old-"):
            return SIZES["full"]
        if name == snapshot:
            return SIZES["snapshot"]
        if name.startswith("backup-auto-"):
            return SIZES["auto"]
        if name.startswith("backup-extra"):
            return SIZES["extra"]
        return 0.0

    def usage(_path):
        used = sum(size(n) for n in os.listdir(root))
        free = int((capacity - used) * GIB)
        return int(capacity * GIB), int(used * GIB), free

    return usage


def verified_distinct(root: Path) -> set[str]:
    """Distinct control database backups that verify now, uncached (older schema allowed)."""
    entries, _ = sb.list_backups(root, verify=False)
    passed: set[str] = set()
    for entry in entries:
        if sb.series_of(entry.path) != sb.MAIN_SERIES:
            continue
        try:
            sb.verify_candidate(root, entry, rollback=True)
        except (OSError, sb.BackupRetentionError):
            continue
        passed.add(entry.ref)
    return passed


def autos(root: Path) -> list[str]:
    return sorted(n for n in names(root) if n.startswith("backup-auto-"))


def verified_full(root: Path) -> set[str]:
    """Distinct full control database bundles that verify now, uncached (no snapshot)."""
    entries, _ = sb.list_backups(root, verify=False)
    passed: set[str] = set()
    for entry in entries:
        if sb.series_of(entry.path) != sb.MAIN_SERIES:
            continue
        if sb._manifest(root / entry.path).get("format") == "pre_migration_snapshot":
            continue
        try:
            sb.verify_candidate(root, entry, rollback=True)
        except (OSError, sb.BackupRetentionError):
            continue
        passed.add(entry.ref)
    return passed


OLDER = OLD - 1  # a schema two steps behind: its newest full bundle is pinned apart


def scaled(monkeypatch, snapshot: str) -> None:
    """Plans see the garage sizes (GiB per name, as ``garage_usage`` counts them)."""
    real = sb._tree_bytes

    def size(directory: Path) -> int:
        name = directory.name
        if name.startswith("backup-old-"):
            return int(SIZES["full"] * GIB)
        if name == snapshot:
            return int(SIZES["snapshot"] * GIB)
        if name.startswith("backup-auto-"):
            return int(SIZES["auto"] * GIB)
        return real(directory)

    monkeypatch.setattr(sb, "_tree_bytes", size)


GARAGE_ESTIMATE = int(17.4 * GIB)


def garage_pass(state: Path, at: datetime, mark: int, **deps):
    """One timer pass on the garage disk, writing a ~17.4 GiB (scaled) backup."""
    return scheduled_pass(
        state,
        now=at,
        deps=Deps(watermark=lambda _s: mark, estimate=lambda _s: GARAGE_ESTIMATE, **deps),
    )


GARAGE_CAPACITY = 2 * SIZES["full"] + SIZES["snapshot"] + 3 * SIZES["extra"] + 7.5


# The garage disk once the operator has freed the snapshot's size (16 GiB): 23.5 GiB free.
FREED_CAPACITY = GARAGE_CAPACITY + SIZES["snapshot"]


@pytest.mark.parametrize(
    "knobs", [{}, {"backup_keep_last": 2, "backup_keep_daily": 7}], ids=["default", "garage"]
)
def test_the_garage_disk_keeps_the_snapshot_until_a_current_backup_then_reaches_the_strict_floor(
    tmp_path, monkeypatch, knobs
):
    """GB-74 round 3 gate (supersedes the diskfix-1215 tick 1): two older full bundles + the
    16 GiB snapshot, room for no backup. Pass 1 refuses (``disk_insufficient``) and deletes
    nothing: the snapshot is never released before a verified current-schema full backup
    exists. Once the operator frees room, pass 2 writes A (the snapshot stays); pass 3 removes
    the oldest full bundle (older than the floor A + the newest older full) and writes B; pass
    4 (A, B: strict floor) may take the last older full bundle for room and writes C. At least
    two verified full bundles remain after every pass."""
    state, root = schedule_setup(tmp_path, **knobs)
    now = datetime.now(NOW.tzinfo).replace(microsecond=0)
    snapshot = garage(root, now).name
    scaled(monkeypatch, snapshot)
    usage = garage_usage(root, snapshot, GARAGE_CAPACITY)
    mark = backup_schedule.live_watermark(state)
    assert len(verified_full(root)) == 2
    before = set(names(root))

    first = garage_pass(state, now, mark + 1, usage=usage, live=lambda: False)
    assert (first["status"], first["reason"]) == ("refused", "disk_insufficient"), first
    prune = first["room_prune"] or {}
    assert prune.get("deleted", 0) == 0 and "pin_released" not in prune
    assert set(names(root)) == before and autos(root) == []
    assert snapshot in names(root)  # no current-schema full backup exists: the snapshot stays

    usage = garage_usage(root, snapshot, FREED_CAPACITY)  # the operator freed room
    at = now + timedelta(hours=25)
    second = garage_pass(state, at, mark + 2, usage=usage, live=lambda: False)
    assert second["status"] == "complete", second
    assert (second["room_prune"] or {}).get("deleted", 0) == 0
    (a,) = autos(root)
    assert snapshot in names(root) and len(verified_full(root)) == 3

    at += timedelta(hours=25)
    third = garage_pass(state, at, mark + 3, usage=usage, live=lambda: False)
    assert third["status"] == "complete", third
    prune = third["room_prune"]
    assert prune["deleted"] == 1 and prune["floor_mode"] == "transition"
    assert "pin_released" not in prune  # the oldest full bundle is older than the floor
    assert {k["name"] for k in prune["transition_floor"]} == {a, "backup-old-1"}
    assert "backup-old-0" not in names(root) and "backup-old-1" in names(root)
    assert snapshot in names(root)  # older full bundles make room first
    assert len(autos(root)) == 2 and len(verified_full(root)) == 3

    two = autos(root)
    at += timedelta(hours=25)
    fourth = garage_pass(state, at, mark + 4, usage=usage, live=lambda: False)
    assert fourth["status"] == "complete", fourth
    prune = fourth["room_prune"]
    assert "floor_mode" not in prune  # two current-schema backups: the strict floor
    assert prune["deleted"] == 1 and prune["pin_released"] == sb.PIN_RELEASED
    assert prune["pin_released_reason"] == sb.PIN_RELEASED_STRICT_REASON
    # n9: the strict release says what really remains: the two verified current backups
    assert [k["name"] for k in prune["kept_full"]] == list(reversed(two))
    assert {k["schema_version"] for k in prune["kept_full"]} == {LATEST_SCHEMA_VERSION}
    assert not any(n.startswith("backup-old-") for n in names(root))
    assert fourth["backup"]["verified"] is True and fourth["backup"]["name"] in autos(root)
    # the strict floor: at least the two newest current backups stay (keep-daily may thin A,
    # whose test stamp shares a day with the others)
    assert len(autos(root)) >= 2 and len(verified_full(root)) >= 2


def test_the_garage_pressure_pass_and_a_manual_pass_never_release_the_snapshot(
    tmp_path, monkeypatch
):
    state, root = schedule_setup(tmp_path)
    now = datetime.now(NOW.tzinfo).replace(microsecond=0)
    snapshot = garage(root, now).name
    scaled(monkeypatch, snapshot)
    usage = garage_usage(root, snapshot, GARAGE_CAPACITY)
    mark = backup_schedule.live_watermark(state)
    before = set(names(root))
    pressed = pressure_pass(state, now=now, free_bytes=LOW, live=lambda: False)
    assert pressed["status"] == "refused", pressed
    manual = scheduled_pass(
        state,
        trigger="manual",
        now=now,
        deps=Deps(
            usage=usage,
            watermark=lambda _s: mark + 1,
            estimate=lambda _s: GARAGE_ESTIMATE,
            live=lambda: False,
        ),
    )
    assert (manual["status"], manual["reason"]) == ("refused", "disk_insufficient"), manual
    assert "pin_released" not in (manual["room_prune"] or {})
    assert set(names(root)) == before
    # n6: the release flag is refused outside the timer's backups-only run
    for trigger in ("manual", "agent"):
        with pytest.raises(storage_retention.RetentionError, match="room prune"):
            storage_retention.run(
                state, mode="dry_run", trigger=trigger, backups_only=True, release_room_pin=True
            )
    assert set(names(root)) == before


def test_the_room_prune_releases_an_older_schema_pin_while_current_and_one_older_remain(tmp_path):
    """R1 kept under B-S2: a schema-OLDER full bundle (pinned as its schema's newest) is the
    one removed for room once the floor holds current backup A and the newest older full
    bundle; A, that bundle and the snapshot stay, and the second current backup is written."""
    state, root = schedule_setup(tmp_path)
    now = datetime.now(NOW.tzinfo).replace(microsecond=0)
    snapshot = garage(root, now).name
    shutil.rmtree(root / "backup-old-0")
    make_old(root, "backup-old-95", 95, now - timedelta(days=6), schema=OLDER)
    used = 2 * SIZES["full"] + SIZES["snapshot"] + 3 * SIZES["extra"]
    usage = garage_usage(root, snapshot, used + 7.5)
    estimate = int(17.4 * GIB)
    mark = backup_schedule.live_watermark(state)
    # A: the first current backup, as an earlier pass would have written it (room made apart)
    first = scheduled_pass(
        state,
        now=now,
        deps=Deps(
            usage=lambda _p: (100 * GIB, 0, 100 * GIB),
            watermark=lambda _s: mark + 1,
            estimate=lambda _s: 1,
        ),
    )
    assert first["status"] == "complete" and first["backup"]["verified"] is True, first
    (a,) = autos(root)
    used += SIZES["auto"]
    usage = garage_usage(root, snapshot, used + 7.5)
    second = scheduled_pass(
        state,
        now=now + timedelta(hours=25),
        deps=Deps(usage=usage, watermark=lambda _s: mark + 2, estimate=lambda _s: estimate),
    )
    assert second["status"] == "complete", second
    prune = second["room_prune"]
    assert prune["deleted"] == 1 and prune["floor_mode"] == "transition"
    assert prune["pin_released"] == sb.PIN_RELEASED
    assert prune["pin_released_reason"] == sb.PIN_RELEASED_REASON
    assert str(tmp_path) not in json.dumps(prune)
    assert {k["name"] for k in prune["transition_floor"]} == {a, "backup-old-1"}
    assert "backup-old-95" not in names(root)
    assert {a, "backup-old-1", snapshot} <= set(names(root))
    assert second["backup"]["verified"] is True and len(autos(root)) == 2


def _pass_two_state(tmp_path: Path) -> tuple[Path, Path, str, datetime]:
    """Current backup A + the newest older full bundle + the snapshot + an older-schema full
    bundle (pinned as the newest of its schema)."""
    state, root = setup(tmp_path)
    now = NOW
    snapshot = garage(root, now).name
    shutil.rmtree(root / "backup-old-0")
    make_old(root, "backup-old-95", 95, now - timedelta(days=6), schema=OLDER)
    make_bundle(root, 1, 0.1)
    return state, root, snapshot, now


def _room_plan(state: Path, **extra):
    return storage_retention.build_plan(
        state,
        storage_retention.load_policy(state),
        now=NOW,
        backups_only=True,
        min_current_main=2,
        **{"transition_free_bytes": LOW, **extra},
    )


def test_the_pin_is_released_only_by_the_room_prune_flag(tmp_path):
    state, root, snapshot, _ = _pass_two_state(tmp_path)
    assert _room_plan(state).deletions() == []
    released = _room_plan(state, release_room_pin=True)
    (doomed,) = released.deletions()
    assert doomed.path == "backup-old-95" and sb.PIN_RELEASED in doomed.reasons
    assert sb.pin_released(released.candidates) == sb.PIN_RELEASED
    floor = {c.path for c in released.candidates if sb.TRANSITION in c.reasons}
    assert floor == {"backup-1", "backup-old-1"}
    # a manual or disk-pressure apply can never ask for it
    with pytest.raises(storage_retention.RetentionError, match="room prune"):
        storage_retention.run(
            state,
            mode="apply",
            trigger="timer",
            backups_only=True,
            disk_pressure=True,
            release_room_pin=True,
            free_bytes=LOW,
        )
    with pytest.raises(storage_retention.RetentionError, match="room prune"):
        storage_retention.run(
            state, mode="dry_run", trigger="manual", backups_only=False, release_room_pin=True
        )


def test_the_floor_full_bundle_is_never_released_for_a_snapshot(tmp_path):
    """Current A + one older full bundle + the snapshot: the older full bundle is the floor's
    second full bundle, so the room prune releases nothing (the snapshot never replaces it)."""
    state, root = setup(tmp_path)
    snapshot = garage(root, NOW).name
    shutil.rmtree(root / "backup-old-0")
    make_bundle(root, 1, 0.1)
    plan = _room_plan(state, release_room_pin=True)
    assert plan.deletions() == [] and sb.pin_released(plan.candidates) is None
    floor = {c.path for c in plan.candidates if sb.TRANSITION in c.reasons}
    assert floor == {"backup-1", "backup-old-1"} and snapshot not in floor


def test_a_rotted_snapshot_does_not_change_the_release(tmp_path):
    state, root, snapshot, _ = _pass_two_state(tmp_path)
    rot(root / snapshot)
    plan = _room_plan(state, release_room_pin=True)
    assert [c.path for c in plan.deletions()] == ["backup-old-95"]
    assert snapshot in names(root)


def test_the_pin_is_kept_when_no_current_backup_verifies(tmp_path):
    # No room to be made here (LOW). When removing it makes room it is now released as a
    # superseded rollback point: tests/test_storage_retention_superseded.py (GB-74).
    state, root = setup(tmp_path)
    garage(root, NOW)
    make_old(root, "backup-old-95", 95, NOW - timedelta(days=6), schema=OLDER)
    plan = _room_plan(state, release_room_pin=True)
    assert plan.deletions() == []
    assert sb.pin_released(plan.candidates) is None


def test_apply_refuses_a_released_pin_without_a_verified_current_and_full_floor(tmp_path):
    from dataclasses import replace

    state, root, snapshot, _ = _pass_two_state(tmp_path)
    plan = _room_plan(state, release_room_pin=True)
    assert sb.require_transition_floor(root, plan.candidates, 2) == 2
    # a floor of the current backup and the snapshot counts one full bundle: refused
    swapped = [
        replace(c, decision="keep", reasons=[sb.TRANSITION])
        if c.path == snapshot
        else replace(c, reasons=["rollback_point"])
        if c.path == "backup-old-1"
        else c
        for c in plan.candidates
    ]
    with pytest.raises(sb.BackupRetentionError, match="fewer than 2 verified full"):
        sb.require_transition_floor(root, swapped, 2)
    # a floor of two older full bundles, no current one: the released pin is refused
    no_current = [
        replace(c, decision="keep", reasons=[sb.TRANSITION])
        if c.path == "backup-old-1"
        else replace(c, reasons=["rollback_point"])
        if c.path == "backup-1"
        else c
        for c in plan.candidates
    ]
    make_old(root, "backup-old-1b", 104, NOW - timedelta(days=2))
    (extra,) = [e for e in sb.list_backups(root, verify=False)[0] if e.path == "backup-old-1b"]
    no_current.append(replace(extra, decision="keep", reasons=[sb.TRANSITION]))
    with pytest.raises(sb.BackupRetentionError, match="current-schema backup must remain"):
        sb.require_transition_floor(root, no_current, 2)
    rot(root / "backup-1")  # the current backup rots between plan and apply
    with pytest.raises(sb.BackupRetentionError):
        sb.require_transition_floor(root, plan.candidates, 2)


# -- B-S2: a pre-migration snapshot never counts toward the floor of two -----------------------


def test_snapshots_never_satisfy_the_floor(tmp_path):
    """One verified full bundle + two snapshots: the floor of two is not met, the transition
    does not apply, and the full bundle and both snapshots survive any pressure."""
    state, root = setup(tmp_path)
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=4))
    first = snapshot_at(root, NOW - timedelta(days=2))
    second = snapshot_at(root, NOW - timedelta(days=1))
    before = names(root)
    plan = storage_retention.build_plan(
        state,
        storage_retention.load_policy(state),
        now=NOW,
        backups_only=True,
        min_current_main=2,
        free_bytes=LOW,
    )
    assert not sb.is_transition_plan(plan.candidates) and plan.deletions() == []
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "refused", result
    assert names(root) == before and {first.name, second.name} <= set(before)
    # the apply guard never counts a snapshot either, whatever a plan says
    listed = {c.path: c for c in sb.list_backups(root, verify=False)[0]}
    from dataclasses import replace

    floor = [
        replace(listed[p], decision="keep", reasons=[sb.TRANSITION])
        for p in ("backup-old-0", first.name, second.name)
    ]
    with pytest.raises(sb.BackupRetentionError, match="fewer than 2 verified full"):
        sb.require_transition_floor(root, floor, 2)


def test_two_newer_snapshots_never_push_a_full_bundle_out(tmp_path):
    """The review's retried-deploy shape: two older full bundles, then two snapshots. The floor
    is the two full bundles; nothing older remains, so nothing is removed."""
    state, root = setup(tmp_path)
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=4))
    make_old(root, "backup-old-1", 101, NOW - timedelta(days=3))
    snapshot_at(root, NOW - timedelta(days=2))
    snapshot_at(root, NOW - timedelta(days=1))
    before = names(root)
    plan = storage_retention.build_plan(
        state, storage_retention.load_policy(state), now=NOW, backups_only=True, free_bytes=LOW
    )
    floor = {c.path for c in plan.candidates if sb.TRANSITION in c.reasons}
    assert floor == {"backup-old-0", "backup-old-1"}
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "refused", result
    assert names(root) == before


def test_with_two_full_bundles_the_older_snapshots_go_before_any_full_bundle(tmp_path):
    state, root = setup(tmp_path)
    s0 = snapshot_at(root, NOW - timedelta(days=6))
    s1 = snapshot_at(root, NOW - timedelta(days=5))
    make_old(root, "backup-old-0", 100, NOW - timedelta(days=4))
    make_old(root, "backup-old-1", 101, NOW - timedelta(days=3))
    s2 = snapshot_at(root, NOW - timedelta(days=1))
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "complete", result
    receipt = pressure_receipt(state)
    assert sorted(d["path"] for d in receipt["deleted"]) == sorted([s0.name, s1.name])
    assert names(root) == sorted(["backup-old-0", "backup-old-1", s2.name])
    assert len(verified_full(root)) == 2


@pytest.mark.parametrize("seed", range(8))
def test_seeded_shapes_never_go_below_two_verified_full_bundles(tmp_path, seed):
    """Invariant over random shapes (older full, snapshots, current, one corrupt): after a
    disk-pressure pass and a room-prune plan applied, at least min(2, before) verified full
    bundles remain, and the last one is never removed."""
    import random

    rng = random.Random(1501 + seed)
    state, root = setup(tmp_path)
    ages = rng.sample(range(2, 40), 8)
    n = 100
    for _ in range(rng.randint(0, 3)):
        n += 1
        make_old(root, f"backup-old-{n}", n, NOW - timedelta(hours=ages.pop()))
    for _ in range(rng.randint(0, 3)):
        snapshot_at(root, NOW - timedelta(hours=ages.pop()))
    for i in range(rng.randint(0, 1)):
        bundle = make_bundle(root, 1 + i, ages.pop() / 24)
        if rng.random() < 0.3:
            rot(bundle)
    if rng.random() < 0.3 and any(p.name.startswith("backup-old-") for p in root.iterdir()):
        rot(root / next(p for p in names(root) if p.startswith("backup-old-")))
    before = len(verified_full(root))
    pressure_pass(state, now=NOW, free_bytes=LOW)
    after = len(verified_full(root))
    assert after >= min(2, before), (seed, before, after, names(root))


def test_the_room_prune_receipt_carries_transition_blocked(tmp_path):
    """R2: a blocked plan deletes nothing; the room prune's receipt still says why."""
    state, root = schedule_setup(tmp_path)
    now = datetime.now(NOW.tzinfo).replace(microsecond=0)
    for i in range(3):
        make_old(root, f"backup-old-{i}", 100 + i, now - timedelta(days=4 - i))
    snapshot_at(root, now - timedelta(days=1))
    rot(make_bundle(root, 1, 0.1))
    estimate = 500 << 20
    policy = storage_retention.load_policy(state)
    free = disk_guard.backup_requirement(estimate, disk_guard.thresholds_from(policy)) - 1

    def usage(_path):
        return 100 * GIB, 100 * GIB - free, free  # never quite room

    mark = backup_schedule.live_watermark(state)
    result = scheduled_pass(
        state,
        now=now,
        deps=Deps(usage=usage, watermark=lambda _s: mark + 1, estimate=lambda _s: estimate),
    )
    assert (result["status"], result["reason"]) == ("refused", "disk_insufficient"), result
    assert result["room_prune"]["deleted"] == 0
    assert result["room_prune"]["transition_blocked"] == sb.TRANSITION_BLOCKED
    assert {"backup-old-0", "backup-old-1", "backup-old-2"} <= set(names(root))


def _fail_current(monkeypatch, category: str) -> None:
    real = sb._verify_restorable

    def verify(directory, manifest):
        if directory.name == "backup-1":
            raise sb.BackupRetentionError("restore would reject it: TimeoutError", category)
        real(directory, manifest)

    monkeypatch.setattr(sb, "_verify_restorable", verify)


def test_a_read_or_time_limit_failure_of_a_current_backup_does_not_block(tmp_path, monkeypatch):
    """n1: only corruption blocks the transition; a read or time-limit failure is noted."""
    state, root = setup(tmp_path)
    snapshot = deployed(root)
    make_bundle(root, 1, 0.1)
    _fail_current(monkeypatch, sb.UNKNOWN)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "complete", result
    receipt = pressure_receipt(state)
    assert receipt["floor_mode"] == "transition" and "transition_blocked" not in receipt
    assert receipt["transition_unchecked"] == sb.TRANSITION_UNCHECKED
    assert {"backup-1", "backup-old-1", "backup-old-2", snapshot.name} <= set(names(root))
    assert {k["name"] for k in receipt["transition_floor"]} == {"backup-old-2", "backup-old-1"}


def test_a_content_failure_of_a_current_backup_blocks(tmp_path, monkeypatch):
    state, root = setup(tmp_path)
    deployed(root)
    make_bundle(root, 1, 0.1)
    _fail_current(monkeypatch, sb.CONTENT)
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "refused", result
    assert pressure_receipt(state)["transition_blocked"] == sb.TRANSITION_BLOCKED
    assert {"backup-old-0", "backup-old-1", "backup-old-2"} <= set(names(root))


def test_keep_last_three_pins_every_main_bundle_of_the_garage_disk(tmp_path, monkeypatch):
    """n3: with backup_keep_last >= 3 keep-last holds every full bundle of the garage disk;
    only the snapshot's last-resort release for room (diskfix-1215) can make room, and only
    once a verified current-schema full bundle is in the floor (GB-74 round 3)."""
    state, root = setup(tmp_path, backup_keep_last=3, disk_free_min_bytes=GIB)
    snapshot = garage(root, NOW).name
    assert _room_plan(state, release_room_pin=True).deletions() == []  # nothing can make room
    scaled(monkeypatch, snapshot)
    plan = _room_plan(state, release_room_pin=True, transition_free_bytes=lambda: 0)
    assert plan.deletions() == []  # no current-schema full backup yet: the snapshot stays
    make_bundle(root, 1, 0.1)  # A: the oldest full bundle is now older than the floor
    plan = _room_plan(state, release_room_pin=True, transition_free_bytes=lambda: 0)
    assert [c.path for c in plan.deletions()] == ["backup-old-0"]
    shutil.rmtree(root / "backup-old-0")  # A, the snapshot and backup-old-1 in keep-last
    plan = _room_plan(state, release_room_pin=True, transition_free_bytes=lambda: 0)
    assert [c.path for c in plan.deletions()] == [snapshot]
    shutil.rmtree(root / snapshot)
    plan = _room_plan(state, release_room_pin=True, transition_free_bytes=lambda: 0)
    assert plan.deletions() == []


# -- diskfix-1215: the room prune may release the pre-migration snapshot ---------------------


def _garage_room(state: Path, monkeypatch, root: Path, snapshot: str, short_gib: float):
    """A room plan on the scaled garage disk, ``short_gib`` short of room."""
    scaled(monkeypatch, snapshot)
    policy = storage_retention.load_policy(state)
    threshold = policy.disk_free_min_bytes
    reader = lambda: threshold - int(short_gib * GIB)  # noqa: E731
    plan = storage_retention.build_plan(
        state,
        policy,
        now=NOW,
        backups_only=True,
        min_current_main=2,
        transition_free_bytes=reader,
        release_room_pin=True,
    )
    return plan, reader


def _garage_state(tmp_path: Path, *, current: bool = False) -> tuple[Path, Path, str]:
    """The garage disk. With ``current`` it is pass 2's shape: a verified current-schema full
    bundle (``backup-1``) has been written and the older full bundle beyond the floor is gone,
    so the floor is ``backup-1`` + ``backup-old-1`` and the snapshot is the last resort."""
    state, root = setup(tmp_path, disk_free_min_bytes=GIB, auto_apply=True)
    snapshot = garage(root, NOW).name
    if current:
        shutil.rmtree(root / "backup-old-0")
        make_bundle(root, 1, 0.1)
    return state, root, snapshot


def test_the_snapshot_is_released_only_with_two_verified_full_bundles(tmp_path, monkeypatch):
    state, root, snapshot = _garage_state(tmp_path, current=True)
    plan, _ = _garage_room(state, monkeypatch, root, snapshot, 15)
    (doomed,) = plan.deletions()
    assert doomed.path == snapshot and sb.SNAPSHOT_RELEASED in doomed.reasons
    floor = {c.path for c in plan.candidates if sb.TRANSITION in c.reasons}
    assert floor == {"backup-1", "backup-old-1"}


def test_the_snapshot_is_never_released_before_a_current_schema_full_backup(tmp_path, monkeypatch):
    """GB-74 round 3 gate: two verified older-schema full bundles are not enough; the snapshot
    stays (noted) until a verified full backup of this release's schema is in the floor, and
    apply refuses a plan that would release it without one."""
    from dataclasses import replace

    state, root, snapshot = _garage_state(tmp_path)
    plan, _ = _garage_room(state, monkeypatch, root, snapshot, 15)
    assert plan.deletions() == [] and sb.snapshot_released(plan.candidates) is None
    assert sb.snapshot_kept(plan.skipped) == sb.SNAPSHOT_KEPT_NO_CURRENT_REASON
    forced = [
        replace(c, decision="delete", reasons=["disk_pressure", sb.SNAPSHOT_RELEASED])
        if c.path == snapshot
        else c
        for c in plan.candidates
    ]
    with pytest.raises(sb.BackupRetentionError, match="this release's schema"):
        sb.require_transition_floor(root, forced, 2)
    assert snapshot in names(root)


def test_one_full_bundle_and_the_snapshot_keep_the_snapshot(tmp_path, monkeypatch):
    state, root, snapshot = _garage_state(tmp_path)
    shutil.rmtree(root / "backup-old-0")
    plan, _ = _garage_room(state, monkeypatch, root, snapshot, 15)
    assert plan.deletions() == []
    assert sb.snapshot_kept(plan.skipped) == sb.SNAPSHOT_KEPT_REASON


@pytest.mark.parametrize("damage", ["corrupt", "newer", "format"])
def test_a_damaged_or_unknown_full_bundle_keeps_the_snapshot(tmp_path, monkeypatch, damage):
    state, root, snapshot = _garage_state(tmp_path)
    if damage == "corrupt":
        rot(root / "backup-old-0")
    elif damage == "newer":
        shutil.rmtree(root / "backup-old-0")
        make_old(root, "backup-old-0", 100, NOW - timedelta(days=4), schema=OLD + 2)
    else:
        _mutate_format_3(root / "backup-old-0")
    before = names(root)
    plan, _ = _garage_room(state, monkeypatch, root, snapshot, 15)
    assert plan.deletions() == [] and not sb.is_transition_plan(plan.candidates)
    assert sb.snapshot_kept(plan.skipped) == sb.SNAPSHOT_KEPT_REASON
    assert names(root) == before


def test_the_snapshot_is_not_released_when_other_deletions_make_room(tmp_path, monkeypatch):
    """n7: an older full bundle (older than the floor) or an older snapshot goes first; the
    newest snapshot is released only alone (GB-74 review S2): when the other releases do not
    make room they go this tick and the snapshot stays."""
    state, root, snapshot = _garage_state(tmp_path)
    make_old(root, "backup-old-00", 99, NOW - timedelta(days=6))  # older than the floor
    plan, _ = _garage_room(state, monkeypatch, root, snapshot, 10)  # one full bundle is enough
    assert [c.path for c in plan.deletions()] == ["backup-old-00"]
    assert sb.snapshot_released(plan.candidates) is None
    plan, _ = _garage_room(state, monkeypatch, root, snapshot, 20)  # it is not
    assert [c.path for c in plan.deletions()] == ["backup-old-00"]
    assert sb.snapshot_released(plan.candidates) is None
    # nothing helps enough: the snapshot is never released for nothing
    plan, _ = _garage_room(state, monkeypatch, root, snapshot, 40)
    assert [c.path for c in plan.deletions()] == ["backup-old-00"]


def test_a_rotted_snapshot_is_never_released_or_counted(tmp_path, monkeypatch):
    state, root, snapshot = _garage_state(tmp_path)
    rot(root / snapshot)
    plan, _ = _garage_room(state, monkeypatch, root, snapshot, 15)
    assert plan.deletions() == [] and sb.snapshot_released(plan.candidates) is None
    assert snapshot in names(root)


def test_plan_and_apply_agree_on_the_snapshot_release(tmp_path, monkeypatch):
    state, root, snapshot = _garage_state(tmp_path, current=True)
    plan, reader = _garage_room(state, monkeypatch, root, snapshot, 15)
    result = storage_retention.run(
        state,
        mode="apply",
        trigger="timer",
        expect_plan_digest=plan.digest(),
        now=NOW,
        backups_only=True,
        min_current_main=2,
        transition_free_bytes=reader,
        release_room_pin=True,
        live=lambda: False,
    )
    assert result["status"] == "complete", result
    assert [d["path"] for d in result["deleted"]] == [c.path for c in plan.deletions()]
    assert result["pin_released"] == sb.SNAPSHOT_RELEASED
    assert result["released_snapshot"]["name"] == snapshot
    assert {k["name"] for k in result["kept_full"]} == {"backup-1", "backup-old-1"}
    assert len(verified_full(root)) == 2


def test_a_snapshot_gone_before_its_deletion_is_not_recorded_as_released(tmp_path, monkeypatch):
    state, root, snapshot = _garage_state(tmp_path, current=True)
    plan, reader = _garage_room(state, monkeypatch, root, snapshot, 15)
    real = sb.delete_backup

    def vanish(backup_root, candidate, **kwargs):
        shutil.rmtree(backup_root / candidate.path)
        return real(backup_root, candidate, **kwargs)

    monkeypatch.setattr(sb, "delete_backup", vanish)
    result = storage_retention.run(
        state,
        mode="apply",
        trigger="timer",
        expect_plan_digest=plan.digest(),
        now=NOW,
        backups_only=True,
        min_current_main=2,
        transition_free_bytes=reader,
        release_room_pin=True,
        live=lambda: False,
    )
    assert result["status"] == "failed" and result["deleted"] == []
    assert "pin_released" not in result and "released_snapshot" not in result


@pytest.mark.parametrize("live", [lambda: True, lambda: 1 / 0], ids=["live", "unreadable"])
def test_the_snapshot_is_kept_while_work_is_live(tmp_path, monkeypatch, live):
    state, root, snapshot = _garage_state(tmp_path, current=True)
    plan, reader = _garage_room(state, monkeypatch, root, snapshot, 15)
    before = names(root)
    with pytest.raises(storage_retention.RetentionError, match=sb.SNAPSHOT_DEFERRED_LIVE):
        storage_retention.run(
            state,
            mode="apply",
            trigger="timer",
            expect_plan_digest=plan.digest(),
            now=NOW,
            backups_only=True,
            min_current_main=2,
            transition_free_bytes=reader,
            release_room_pin=True,
            live=live,
        )
    assert names(root) == before


def test_a_live_pass_keeps_the_snapshot_and_a_later_quiet_pass_releases_it(tmp_path, monkeypatch):
    """The timer pass runs while live work never ends its deferral (bound 0): the room prune
    keeps the snapshot (``snapshot_release_deferred_live``); the next quiet pass releases it.
    The shape is the garage disk after A was written and the oldest full bundle removed (the
    snapshot is released only once a current-schema full backup is in the floor)."""
    state, root = schedule_setup(
        tmp_path, scheduled_backup_defer_live_hours=0, scheduled_backup_recent_hours=0
    )
    now = datetime.now(NOW.tzinfo).replace(microsecond=0)
    snapshot = garage(root, now).name
    scaled(monkeypatch, snapshot)
    mark = backup_schedule.live_watermark(state)
    freed = garage_usage(root, snapshot, FREED_CAPACITY + SIZES["full"])
    made = forced_pass(state, now - timedelta(hours=48), mark + 1, freed)
    assert made["status"] == "complete" and len(autos(root)) == 1, made
    shutil.rmtree(root / "backup-old-0")
    mark += 1
    usage = garage_usage(root, snapshot, GARAGE_CAPACITY)
    before = set(names(root))
    busy = garage_pass(state, now, mark + 1, usage=usage, live=lambda: True)
    # n11: the refusal names the real cause, and no retention receipt is written for it
    assert (busy["status"], busy["reason"]) == (
        "refused",
        backup_schedule.REASON_ROOM_DEFERRED_LIVE,
    ), busy
    prune = busy["room_prune"]
    assert prune["deleted"] == 0 and prune["reason"] == sb.SNAPSHOT_DEFERRED_LIVE
    assert prune["snapshot_release_deferred"] == sb.SNAPSHOT_DEFERRED_LIVE_REASON
    assert prune["run_id"] is None and retention_receipts(state) == []
    assert set(names(root)) == before
    again = garage_pass(
        state, now + RETRY_AFTER + timedelta(minutes=1), mark + 1, usage=usage, live=lambda: True
    )
    assert again["reason"] == backup_schedule.REASON_ROOM_DEFERRED_LIVE
    assert retention_receipts(state) == [] and set(names(root)) == before
    now += RETRY_AFTER + timedelta(minutes=1)
    quiet = garage_pass(
        state, now + RETRY_AFTER + timedelta(minutes=1), mark + 1, usage=usage, live=lambda: False
    )
    assert quiet["status"] == "complete", quiet
    assert quiet["room_prune"]["pin_released"] == sb.SNAPSHOT_RELEASED
    assert snapshot not in names(root) and len(verified_full(root)) == 3


def retention_receipts(state: Path) -> list[str]:
    """Retention run receipts (not the scheduled backup's or the pressure pass's)."""
    return sorted(
        p.name
        for p in receipt_dir(state).glob("*.json")
        if not p.name.endswith(backup_schedule.SCHEDULE_SUFFIX) and ".pressure" not in p.name
    )


def test_the_apply_guard_keeps_the_snapshot_while_a_current_backup_fails(tmp_path, monkeypatch):
    from dataclasses import replace

    state, root, snapshot = _garage_state(tmp_path, current=True)
    plan, _ = _garage_room(state, monkeypatch, root, snapshot, 15)
    assert sb.require_transition_floor(root, plan.candidates, 2) == 2
    rot(make_bundle(root, 2, 0.01))  # another current-schema backup appears, and is corrupt
    with pytest.raises(sb.BackupRetentionError, match="snapshot is kept"):
        sb.require_transition_floor(root, plan.candidates, 2)
    shutil.rmtree(root / "backup-2")
    # a floor of one full bundle never lets the snapshot go
    thin = [
        replace(c, reasons=["rollback_point"]) if c.path == "backup-old-1" else c
        for c in plan.candidates
    ]
    with pytest.raises(sb.BackupRetentionError, match="fewer than 2 verified full"):
        sb.require_transition_floor(root, thin, 2)
    # a full bundle marked as the released snapshot is refused
    fake = [
        replace(c, decision="delete", reasons=["disk_pressure", sb.SNAPSHOT_RELEASED])
        if c.path == "backup-old-1"
        else replace(c, decision="keep", reasons=[])
        if c.path == snapshot
        else c
        for c in plan.candidates
    ]
    with pytest.raises(sb.BackupRetentionError):
        sb.require_transition_floor(root, fake, 2)


@pytest.mark.parametrize("damage", ["missing", "directory"])
def test_a_current_backup_without_its_database_blocks_the_transition(tmp_path, damage):
    """n5: an incomplete current-schema bundle (its database missing or not a readable file)
    counts as corrupt: the transition is blocked and no older full bundle is removed."""
    state, root = setup(tmp_path)
    deployed(root)
    bundle = make_bundle(root, 1, 0.1)
    (bundle / "snapshot.sqlite3").unlink()
    if damage == "directory":
        (bundle / "snapshot.sqlite3").mkdir()
    result = pressure_pass(state, now=NOW, free_bytes=LOW)
    assert result["status"] == "refused", result
    receipt = pressure_receipt(state)
    assert receipt["transition_blocked"] == sb.TRANSITION_BLOCKED
    assert "transition_unchecked" not in receipt
    assert {"backup-old-0", "backup-old-1", "backup-old-2"} <= set(names(root))


# -- diskfix-1215 S1: after the transition the room prune may take current backups beyond the
# strict floor, oldest first, so the default policy keeps backing up ------------------------

POLICIES = [{}, {"backup_keep_last": 2, "backup_keep_daily": 7}]
CADENCES = [timedelta(hours=1), timedelta(hours=25)]


def forced_pass(state: Path, at: datetime, mark: int, usage, *, estimate=GARAGE_ESTIMATE, **deps):
    """One timer pass at ``at`` (forced, so the test sets the cadence), as ``garage_pass``."""
    return scheduled_pass(
        state,
        now=at,
        force=True,
        deps=Deps(
            usage=usage,
            watermark=lambda _s: mark,
            estimate=lambda _s: estimate,
            live=deps.pop("live", lambda: False),
            **deps,
        ),
    )


def strict_garage(tmp_path: Path, monkeypatch, knobs: dict, step: timedelta):
    """The garage disk, room freed for the first backup, after three passes (A written, then
    both older full bundles released; the snapshot stays a rollback point): three current
    backups A, B, C fill it again, 6.5 GiB free."""
    state, root = schedule_setup(tmp_path, **knobs)
    now = datetime.now(NOW.tzinfo).replace(microsecond=0)
    snapshot = garage(root, now).name
    scaled(monkeypatch, snapshot)
    usage = garage_usage(root, snapshot, FREED_CAPACITY)
    mark = backup_schedule.live_watermark(state)
    for n in range(3):
        result = forced_pass(state, now + n * step, mark + 1 + n, usage)
        assert result["status"] == "complete", result
        assert len(verified_full(root)) >= 2
    assert not any(n.startswith("backup-old-") for n in names(root))
    return state, root, usage, mark + 3, now + 2 * step


@pytest.mark.parametrize("step", CADENCES, ids=["hourly", "daily"])
@pytest.mark.parametrize("knobs", POLICIES, ids=["default", "garage"])
def test_the_garage_disk_keeps_backing_up_after_the_three_recovery_backups(
    tmp_path, monkeypatch, knobs, step
):
    state, root, usage, mark, at = strict_garage(tmp_path, monkeypatch, knobs, step)
    for n in range(4):  # passes 4, 5, 6 and 7
        before = autos(root)
        newest = before[-1]
        at += step
        result = forced_pass(state, at, mark + 1 + n, usage)
        assert result["status"] == "complete", (n + 4, result)
        assert result["backup"]["verified"] is True
        assert result["backup"]["name"] in autos(root)
        assert newest in autos(root)  # the newest current backup is always kept
        assert len(verified_full(root)) >= 2
        prune = result["room_prune"]
        if prune is None:
            # Only the garage policy at a daily cadence: its post-backup prune thins the oldest
            # (beyond_daily) and so already leaves room; the release is not needed.
            assert knobs and step == CADENCES[1], result
            continue
        assert prune["deleted"] == 1, prune  # without the release this pass was refused
        assert prune["pin_released"] == sb.CURRENT_RELEASED
        assert prune["pin_released_reason"] == sb.CURRENT_RELEASED_REASON
        released = [r["name"] for r in prune["released_current"]]
        assert released == before[: len(released)]  # oldest first
        assert all(r["size_bytes"] == int(SIZES["auto"] * GIB) for r in prune["released_current"])
        kept = [k["name"] for k in prune["kept_full"]]
        assert kept == list(reversed(before))[:2]  # the floor: the two newest, re-hashed
        assert str(tmp_path) not in json.dumps(prune)


def test_the_default_policy_takes_only_as_much_as_the_new_backup_needs(tmp_path, monkeypatch):
    state, root, usage, mark, at = strict_garage(tmp_path, monkeypatch, {}, CADENCES[1])
    a, b, c = autos(root)
    result = forced_pass(state, at + CADENCES[1], mark + 1, usage)
    assert result["status"] == "complete", result
    assert result["room_prune"]["deleted"] == 1
    assert [r["name"] for r in result["room_prune"]["released_current"]] == [a]
    assert {b, c} <= set(autos(root)) and len(autos(root)) == 3


def test_beyond_floor_releases_that_would_not_make_room_are_not_taken(tmp_path, monkeypatch):
    state, root, usage, mark, at = strict_garage(tmp_path, monkeypatch, {}, CADENCES[1])
    before = names(root)
    big = int(30 * GIB)  # taking A (17 GiB) still leaves too little room
    result = forced_pass(state, at + CADENCES[1], mark + 1, usage, estimate=big)
    assert (result["status"], result["reason"]) == ("refused", "disk_insufficient"), result
    assert (result["room_prune"] or {}).get("deleted", 0) == 0
    assert "pin_released" not in (result["room_prune"] or {})
    assert names(root) == before


def test_the_pressure_pass_and_a_manual_pass_never_release_current_backups(tmp_path, monkeypatch):
    state, root, usage, mark, at = strict_garage(tmp_path, monkeypatch, {}, CADENCES[1])
    before = names(root)
    free = lambda: usage(root)[2]  # noqa: E731 - real free space, above the threshold
    pressure_pass(state, now=at + CADENCES[1], free_bytes=free, live=lambda: False)
    manual = scheduled_pass(
        state,
        trigger="manual",
        now=at + CADENCES[1],
        deps=Deps(
            usage=usage,
            watermark=lambda _s: mark + 1,
            estimate=lambda _s: GARAGE_ESTIMATE,
            live=lambda: False,
        ),
    )
    assert (manual["status"], manual["reason"]) == ("refused", "disk_insufficient"), manual
    assert "pin_released" not in (manual["room_prune"] or {})
    # without the room prune's flag no plan carries the release, whatever the reader says
    policy = storage_retention.load_policy(state)
    plan = storage_retention.build_plan(
        state,
        policy,
        now=at,
        backups_only=True,
        min_current_main=2,
        transition_free_bytes=lambda: 0,
    )
    assert not any(sb.CURRENT_RELEASED in c.reasons for c in plan.candidates)
    assert names(root) == before


def _strict_room_plan(state: Path, at: datetime):
    policy = storage_retention.load_policy(state)
    reader = lambda: 0  # noqa: E731 - short of room by the threshold
    plan = storage_retention.build_plan(
        state,
        policy,
        now=at,
        backups_only=True,
        min_current_main=2,
        transition_free_bytes=reader,
        release_room_pin=True,
    )
    return plan, reader


def _strict_apply(state: Path, at: datetime, plan, reader):
    return storage_retention.run(
        state,
        mode="apply",
        trigger="timer",
        expect_plan_digest=plan.digest(),
        now=at,
        backups_only=True,
        min_current_main=2,
        transition_free_bytes=reader,
        release_room_pin=True,
        live=lambda: True,  # plain strict semantics: live work does not hold this release
    )


def test_plan_and_apply_agree_on_the_current_release(tmp_path, monkeypatch):
    state, root, _usage, _mark, at = strict_garage(tmp_path, monkeypatch, {}, CADENCES[1])
    a, b, c = autos(root)
    plan, reader = _strict_room_plan(state, at)
    assert [d.path for d in plan.deletions()] == [a]
    assert sb.CURRENT_RELEASED in plan.deletions()[0].reasons  # so the digest covers it
    result = _strict_apply(state, at, plan, reader)
    assert result["status"] == "complete", result
    assert [d["path"] for d in result["deleted"]] == [a]
    assert result["pin_released"] == sb.CURRENT_RELEASED
    assert [k["name"] for k in result["kept_full"]] == [c, b]
    assert result["released_current"] == [{"name": a, "size_bytes": int(SIZES["auto"] * GIB)}]
    assert autos(root) == [b, c]


@pytest.mark.parametrize("which", [0, 2], ids=["oldest", "newest"])
def test_a_rotted_current_backup_blocks_the_current_release(tmp_path, monkeypatch, which):
    """A rotted current backup blocks the release (quarantine, which would move it away and so
    free its room, is off here to show the block itself)."""
    knobs = {"backup_quarantine": False}
    state, root, usage, mark, at = strict_garage(tmp_path, monkeypatch, knobs, CADENCES[1])
    rot(root / autos(root)[which])
    before = names(root)
    plan, _ = _strict_room_plan(state, at)
    assert plan.deletions() == []
    result = forced_pass(state, at + CADENCES[1], mark + 1, usage)
    assert (result["status"], result["reason"]) == ("refused", "disk_insufficient"), result
    assert names(root) == before


def test_a_floor_backup_rotting_after_the_plan_refuses_the_current_release(tmp_path, monkeypatch):
    state, root, _usage, _mark, at = strict_garage(tmp_path, monkeypatch, {}, CADENCES[1])
    a, b, c = autos(root)
    plan, reader = _strict_room_plan(state, at)
    assert [d.path for d in plan.deletions()] == [a]
    real = sb._verify_restorable

    def verify(directory, manifest):  # C rots after the plan: only the apply's re-hash sees it
        if directory.name == c:
            raise sb.BackupRetentionError("restore would reject it: rot", sb.CONTENT)
        real(directory, manifest)

    original = storage_retention.build_plan

    def planned(*args, **kwargs):
        built = original(*args, **kwargs)
        monkeypatch.setattr(sb, "_verify_restorable", verify)
        return built

    monkeypatch.setattr(storage_retention, "build_plan", planned)
    with pytest.raises(storage_retention.RetentionError, match="no longer verifies"):
        _strict_apply(state, at, plan, reader)
    assert autos(root) == [a, b, c]


def test_the_apply_guard_refuses_a_current_release_not_older_than_the_floor(tmp_path, monkeypatch):
    from dataclasses import replace

    state, root, _usage, _mark, at = strict_garage(tmp_path, monkeypatch, {}, CADENCES[1])
    a, b, c = autos(root)
    plan, _ = _strict_room_plan(state, at)
    assert len(sb.current_floor(root, plan.candidates, 2)) == 2
    fake = [
        replace(x, decision="keep", reasons=["keep_last"])
        if x.path == a
        else replace(x, decision="delete", reasons=["disk_pressure", sb.CURRENT_RELEASED])
        if x.path == b
        else x
        for x in plan.candidates
    ]
    with pytest.raises(sb.BackupRetentionError, match="not older than the floor"):
        sb.current_floor(root, fake, 2)


def test_a_snapshot_deferred_between_the_checks_goes_last(tmp_path, monkeypatch):
    """n13 / GB-74 review S1: with the S2 rule switched off the plan pairs an older full
    bundle with the snapshot; work goes live after the first check. The snapshot goes last
    (a failed co-deletion must not leave it gone with no room made), so the older full bundle
    is removed and the snapshot is deferred and kept. The real planner never pairs them."""
    state, root, snapshot = _garage_state(tmp_path, current=True)
    make_old(root, "backup-old-00", 99, NOW - timedelta(days=6))  # older than the floor
    monkeypatch.setattr(sb, "_snapshot_alone", lambda tokens, _others: [True] * len(tokens))
    plan, reader = _garage_room(state, monkeypatch, root, snapshot, 20)
    assert sorted(c.path for c in plan.deletions()) == sorted(["backup-old-00", snapshot])
    calls = iter([False, True])
    before = names(root)
    result = storage_retention.run(
        state,
        mode="apply",
        trigger="timer",
        expect_plan_digest=plan.digest(),
        now=NOW,
        backups_only=True,
        min_current_main=2,
        transition_free_bytes=reader,
        release_room_pin=True,
        live=lambda: next(calls),
    )
    assert result["status"] == "failed"
    assert [d["path"] for d in result["deleted"]] == ["backup-old-00"]
    assert [f["reason"] for f in result["failed"]] == [sb.SNAPSHOT_DEFERRED_LIVE]
    assert "released_snapshot" not in result
    assert names(root) == [n for n in before if n != "backup-old-00"]
    assert snapshot in names(root)
