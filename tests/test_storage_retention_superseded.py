"""A superseded rollback point is released for room (ADR 0311 amendment, GB-74).

The garage disk on 17 December: a second migrating deploy (97 -> 98) arrived before the first
transition (96 -> 97) had ended. The transition floor was the two schema-97 full bundles, and
the plan also pinned the deploy's pre-migration snapshot and the schema-96 full bundle (the
newest of its schema). Nothing was removable, the only room release on offer (the snapshot) fell
short, so no schema-98 backup could ever be taken: a permanent deadlock.

The timer's room prune may now take an older full bundle of a schema older than every floor
bundle's (two verified full bundles of a newer schema remain). The first test replays the live
plan's six backups with their sizes and the live free space, tick by tick."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_storage_retention_transition import (
    LOW,
    OLD,
    OLDER,
    autos,
    garage,
    make_old,
    names,
    rot,
    setup,
    verified_full,
)

from tessera_control import backup_schedule, deploy_upgrade, disk_guard, storage_retention
from tessera_control import storage_retention_backups as sb
from tessera_control.backup_schedule import Deps, scheduled_pass
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.storage_retention_models import POLICY_FILE, RECEIPT_DIR
from tessera_control.storage_retention_pressure import pressure_pass
from tessera_control.store import initialize_state

NOW = datetime(2026, 6, 1, tzinfo=UTC)  # the transition helpers' clock
CUR = LATEST_SCHEMA_VERSION  # 98 on the live host; OLD is 97, OLDER is 96

# -- the live disk (ret-plan1.out, ret-sched-dry.out, policy.json) ----------------------------

SNAPSHOT = "backup-20261217T053012Z"  # the 97 -> 98 deploy's services-stopped backup
FLOOR_A = "backup-auto-20261216T174646Z"
FLOOR_B = "backup-20261216T172350Z"
SUPERSEDED = "backup-20261214T220703Z"  # schema 96: the rollback point two releases back
EXTRA_NEW = "backup-extra0-20261217T053331Z"
EXTRA_OLD = "backup-extra0-20261215T012519Z"
# name: (created_at, schema, bytes); the snapshot's time is its directory stamp
LIVE = {
    EXTRA_NEW: ("2026-12-17T05:33:31.694208Z", CUR, 3272867),
    SNAPSHOT: (None, OLD, 16171152656),
    FLOOR_A: ("2026-12-16T17:51:57.492543Z", OLD, 17408811371),
    FLOOR_B: ("2026-12-16T17:29:12.383024Z", OLD, 17408624084),
    # kept as keep_last live, so it passes this release's strict check: current schema here
    EXTRA_OLD: ("2026-12-15T01:25:19.497533Z", CUR, 3211427),
    SUPERSEDED: ("2026-12-14T22:11:25.774046Z", OLDER, 17357137024),
}
TOTAL = 248215199744
FREE = 6293291008
ESTIMATE = 17422511861
REQUIRED = 22791220981
THRESHOLD = 34359738368  # disk_free_min_bytes: 32 GiB
FIRST_TICK = datetime(2026, 12, 17, 7, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


def live_disk(tmp_path: Path) -> tuple[Path, Path]:
    state = tmp_path / "state"
    initialize_state(state)
    root = tmp_path / "backups"
    root.mkdir()
    (state / POLICY_FILE).write_text(
        json.dumps(
            {  # policy.json, with the temporary backup root
                "artifact_max_age_days": 1,
                "auto_apply": False,
                "reclaim_orphaned_large_artifacts": True,
                "backup_root": str(root),
                "backup_keep_last": 2,
                "disk_free_min_bytes": THRESHOLD,
                "scheduled_backup": True,
                "backup_keep_daily": 7,
            }
        )
    )
    for n, (name, (created, schema, _size)) in enumerate(LIVE.items()):
        if created is None:
            scratch = Path(tempfile.mkdtemp(prefix="tessera-deploy-state-"))
            initialize_state(scratch / "state")
            connection = sqlite3.connect(scratch / "state" / "tessera.sqlite3")
            connection.execute("UPDATE schema_meta SET schema_version=?", (schema,))
            connection.commit()
            connection.close()
            deploy_upgrade.take_backup(scratch / "state", root / name)
            shutil.rmtree(scratch)
        else:
            when = datetime.fromisoformat(created.replace("Z", "+00:00"))
            make_old(root, name, 500 + n, when, schema=schema)
    return state, root


def live_sizes(monkeypatch) -> None:
    """Plans and receipts see the live sizes; a new scheduled backup is the estimate's size."""
    real = sb._tree_bytes

    def size(directory: Path) -> int:
        name = directory.name
        if name in LIVE:
            return LIVE[name][2]
        return ESTIMATE if name.startswith("backup-auto-") else real(directory)

    monkeypatch.setattr(sb, "_tree_bytes", size)
    monkeypatch.setattr(backup_schedule, "_tree_bytes", size)


def live_usage(root: Path, monkeypatch, free: int = FREE):
    """The 232 GiB disk: 6.29 GB free with the six backups; nothing else on it ever changes.
    Every reader of the backup filesystem sees it, the plans' own default reader included."""
    other = TOTAL - free - sum(size for _c, _s, size in LIVE.values())
    real = shutil.disk_usage

    def size(name: str) -> int:
        if name in LIVE:
            return LIVE[name][2]
        return ESTIMATE if name.startswith("backup-auto-") else 0

    def usage(_path):
        used = other + sum(size(n) for n in os.listdir(root))
        return shutil._ntuple_diskusage(TOTAL, used, TOTAL - used)

    def anywhere(path):
        return usage(path) if Path(path) == root or root in Path(path).parents else real(path)

    monkeypatch.setattr(shutil, "disk_usage", anywhere)
    return usage


def stamped_backup(at: datetime):
    """The real online backup, its manifest time set to the pass's clock (the test's time)."""

    def backup(state_dir: Path, output: Path, *, max_bytes: int):
        manifest = backup_schedule._backup_unrecorded(state_dir, output, max_bytes=max_bytes)
        path = output / "manifest.json"
        written = json.loads(path.read_text())
        written["created_at"] = at.isoformat().replace("+00:00", "Z")
        path.write_text(json.dumps(written))
        return {**manifest, "created_at": written["created_at"]}

    return backup


def tick(
    state: Path, root: Path, at: datetime, mark: int, usage, estimate: int = ESTIMATE
) -> tuple[dict, dict]:
    """One timer tick as ``storage_retention.tick`` runs it: the scheduled backup pass, then
    the disk-pressure pass (kept out when the scheduled pass already pruned)."""
    scheduled = scheduled_pass(
        state,
        trigger="timer",
        now=at,
        deps=Deps(
            usage=usage,
            watermark=lambda _s: mark,
            estimate=lambda _s: estimate,
            backup=stamped_backup(at),
            live=lambda: False,
        ),
    )
    pruned = any(
        (scheduled.get(key) or {}).get("deleted", 0) > 0 for key in ("retention", "room_prune")
    )
    pressed = pressure_pass(
        state,
        now=at,
        free_bytes=lambda: usage(root)[2],
        pruned_this_tick=pruned,
        live=lambda: False,
    )
    return scheduled, pressed


def main_series(root: Path) -> set[str]:
    return {n for n in names(root) if sb.series_of(n) == sb.MAIN_SERIES}


def test_the_live_shape_is_the_deadlock_without_the_release(tmp_path, monkeypatch):
    """What v0.150.2 planned: nothing removable by a manual plan, the pressure pass or a manual
    scheduled pass (none of them may use the release), and the backup refused for room."""
    state, root = live_disk(tmp_path)
    live_sizes(monkeypatch)
    usage = live_usage(root, monkeypatch)
    assert usage(root) == (TOTAL, TOTAL - FREE, FREE)
    policy = storage_retention.load_policy(state)
    assert disk_guard.backup_requirement(ESTIMATE, disk_guard.thresholds_from(policy)) == REQUIRED
    plan = storage_retention.build_plan(
        state, policy, now=FIRST_TICK, backups_only=True, free_bytes=lambda: FREE
    )
    assert plan.deletions() == []
    reasons = {c.path: c.reasons for c in plan.candidates}
    assert reasons == {  # ret-plan1.out
        EXTRA_NEW: ["keep_last"],
        SNAPSHOT: ["rollback_point"],
        FLOOR_A: [sb.TRANSITION],
        FLOOR_B: [sb.TRANSITION],
        EXTRA_OLD: ["keep_last"],
        SUPERSEDED: ["rollback_point"],
    }
    before = set(names(root))
    pressed = pressure_pass(state, now=FIRST_TICK, free_bytes=lambda: FREE, live=lambda: False)
    assert (pressed["status"], pressed["reason"]) == ("refused", "nothing_removable_above_floor")
    mark = backup_schedule.live_watermark(state)
    manual = scheduled_pass(
        state,
        trigger="manual",
        now=FIRST_TICK,
        deps=Deps(
            usage=usage,
            watermark=lambda _s: mark + 1,
            estimate=lambda _s: ESTIMATE,
            live=lambda: False,
        ),
    )
    assert (manual["status"], manual["reason"]) == ("refused", "disk_insufficient"), manual
    assert manual["disk"]["required_bytes"] == REQUIRED
    assert set(names(root)) == before


def test_the_live_shape_converges_on_the_timer_and_then_holds_still(tmp_path, monkeypatch):
    state, root = live_disk(tmp_path)
    live_sizes(monkeypatch)
    usage = live_usage(root, monkeypatch)
    mark = backup_schedule.live_watermark(state)
    assert len(verified_full(root)) == 3

    # Tick 1: the room prune releases the schema-96 bundle, and only it; the first
    # current-schema backup is written; the post-backup prune then thins the older floor
    # bundle (older than the new floor of the new backup and the newest schema-97 bundle).
    first, pressed = tick(state, root, FIRST_TICK, mark + 1, usage)
    assert first["status"] == "complete", first
    prune = first["room_prune"]
    assert prune["deleted"] == 1 and prune["floor_mode"] == "transition", prune
    assert prune["pin_released"] == sb.SUPERSEDED_RELEASED
    assert prune["pin_released_reason"] == sb.SUPERSEDED_RELEASED_REASON
    assert prune["released_superseded"] == [{"name": SUPERSEDED, "size_bytes": LIVE[SUPERSEDED][2]}]
    assert prune["kept_full"] == [
        {"name": FLOOR_A, "schema_version": OLD},
        {"name": FLOOR_B, "schema_version": OLD},
    ]
    assert "released_snapshot" not in prune
    assert str(tmp_path) not in json.dumps(prune)
    assert first["backup"]["verified"] is True
    assert first["backup"]["schema_version"] == CUR
    (a,) = [n for n in autos(root) if n != FLOOR_A]
    # Round 3 gate: the snapshot survives tick 1; it could go only once A (schema CUR) verifies.
    assert SNAPSHOT in names(root) and first["backup"]["verified"] is True
    assert first["retention"]["deleted"] == 1, first["retention"]
    assert main_series(root) == {SNAPSHOT, a, FLOOR_A}
    assert len(verified_full(root)) == 2
    assert usage(root)[2] == FREE + LIVE[SUPERSEDED][2] + LIVE[FLOOR_B][2] - ESTIMATE
    assert pressed["status"] == "skipped", pressed  # the tick already pruned

    # Hour 1: nothing is due (the new backup is recent). Real free space is below the threshold
    # and A verifies beside the newer schema-97 bundle, so the pressure pass releases the
    # snapshot, alone (ADR 0311 amendment); that brings free space above the threshold.
    assert usage(root)[2] < THRESHOLD
    scheduled, pressed = tick(state, root, FIRST_TICK + HOUR, mark + 2, usage)
    assert scheduled["status"] == "skipped", scheduled
    assert pressed["status"] == "complete", pressed
    assert [d["path"] for d in pressed["deleted"]] == [SNAPSHOT]
    assert {k["name"] for k in pressed["kept_full"]} == {a, FLOOR_A}
    assert main_series(root) == {a, FLOOR_A} and len(verified_full(root)) == 2
    assert usage(root)[2] >= THRESHOLD

    # The following hours: the disk does not change.
    settled = set(names(root))
    at = FIRST_TICK
    for hour in range(2, 24):
        at = FIRST_TICK + hour * HOUR
        scheduled, pressed = tick(state, root, at, mark + 1 + hour, usage)
        assert scheduled["status"] == "skipped", (hour, scheduled)
        assert pressed.get("deleted", []) == [], (hour, pressed)
        assert set(names(root)) == settled, hour

    # A day on: the second current-schema backup fits without any release; the strict floor
    # (two verified current-schema backups) then holds and the transition is over.
    at = FIRST_TICK + 24 * HOUR
    second, pressed = tick(state, root, at, mark + 100, usage)
    assert second["status"] == "complete", second
    assert second["room_prune"] is None and second["backup"]["verified"] is True
    b = second["backup"]["name"]
    assert main_series(root) == {a, b, FLOOR_A}
    assert pressed.get("deleted", []) == []

    # Day 3: the last schema-97 full bundle goes for room (the existing strict release); the
    # two current backups are the floor. From then on each daily backup is followed by the
    # removal of the oldest current one beyond the floor: a steady state.
    steady: set[int] = set()
    for day in range(2, 7):
        at = FIRST_TICK + day * 24 * HOUR
        before = set(autos(root)) - {FLOOR_A}
        result, pressed = tick(state, root, at, mark + 100 * day, usage)
        assert result["status"] == "complete", (day, result)
        assert result["backup"]["verified"] is True
        assert "released_snapshot" not in (result["room_prune"] or {})
        assert FLOOR_A not in names(root)
        current = set(autos(root))
        assert result["backup"]["name"] in current and max(before) in current
        assert len(verified_full(root)) >= 2
        steady.add(len(current))
        for hour in range(1, 4):  # no thrash between the daily backups
            quiet = set(names(root))
            scheduled, pressed = tick(state, root, at + hour * HOUR, mark + 100 * day + hour, usage)
            assert scheduled["status"] == "skipped", (day, hour, scheduled)
            assert pressed.get("deleted", []) == [] and set(names(root)) == quiet
    assert steady == {2}  # the two newest current-schema backups
    assert main_series(root) == set(autos(root))
    assert {EXTRA_NEW, EXTRA_OLD} <= set(names(root))
    # every deletion was made under a listed plan: each apply receipt's digest is its plan's
    for path in sorted((state / RECEIPT_DIR).glob("*.json")):
        receipt = json.loads(path.read_text())
        if "plan" in receipt:
            assert receipt["plan_digest"] == receipt["plan"]["plan_digest"]


def test_the_room_reader_aims_at_the_backup_requirement_not_the_whole_threshold(
    tmp_path, monkeypatch
):
    """``disk_free_min_bytes`` (32 GiB) is larger than the backup's requirement (22.8 GB): the
    room prune must stop once the backup fits, not chase the whole threshold."""
    state, root = live_disk(tmp_path)
    usage = live_usage(root, monkeypatch)
    policy = storage_retention.load_policy(state)
    reader = backup_schedule._room_reader(policy, root, REQUIRED, usage)
    headroom = backup_schedule.ROOM_HEADROOM_BYTES
    assert headroom == 512 * 1024 * 1024
    assert reader() == FREE - REQUIRED - headroom + THRESHOLD < THRESHOLD
    shutil.rmtree(root / SUPERSEDED)  # now the backup fits, with the headroom
    free = usage(root)[2]
    assert free >= REQUIRED + headroom
    # the shifted value at every free space (N2): continuous, never real free space
    assert reader() == free - REQUIRED - headroom + THRESHOLD >= THRESHOLD
    # a smaller threshold reads as before
    small = policy.model_copy(update={"disk_free_min_bytes": 1})
    assert backup_schedule._room_reader(small, root, 10**12, usage)() < 1


# -- the rule itself ---------------------------------------------------------------------------


def _shape(tmp_path: Path) -> tuple[Path, Path, str]:
    """Two OLD full bundles (the floor), the deploy's snapshot and an OLDER full bundle."""
    state, root = setup(tmp_path)
    snapshot = garage(root, NOW).name
    make_old(root, "backup-old-95", 95, NOW - timedelta(days=6), schema=OLDER)
    return state, root, snapshot


def _plan(state: Path, free: int, **extra):
    return storage_retention.build_plan(
        state,
        storage_retention.load_policy(state),
        now=NOW,
        backups_only=True,
        min_current_main=2,
        **{"transition_free_bytes": lambda: free, **extra},
    )


def _short(root: Path, name: str, by: int = 1) -> int:
    """A room reading that exactly this bundle's bytes (less ``by``) would bring to the
    threshold of ``setup`` (10**12)."""
    (entry,) = [e for e in sb.list_backups(root, verify=False)[0] if e.path == name]
    return 10**12 - entry.size_bytes + by - 1


def test_a_superseded_bundle_is_released_only_by_the_room_prune_and_only_for_room(tmp_path):
    state, root, snapshot = _shape(tmp_path)
    free = _short(root, "backup-old-95")
    assert _plan(state, free).deletions() == []  # pressure pass, manual plan: still pinned
    plan = _plan(state, free, release_room_pin=True)
    (doomed,) = plan.deletions()
    assert doomed.path == "backup-old-95"
    assert doomed.reasons == ["disk_pressure", sb.SUPERSEDED_RELEASED]
    assert sb.pin_released(plan.candidates) == sb.SUPERSEDED_RELEASED
    assert sb.snapshot_released(plan.candidates) is None
    floor = {c.path for c in plan.candidates if sb.TRANSITION in c.reasons}
    assert floor == {"backup-old-0", "backup-old-1"}
    assert sb.require_transition_floor(root, plan.candidates, 2) == 2
    # room already there: nothing is released; no room even with it: nothing is released
    assert _plan(state, 10**12, release_room_pin=True).deletions() == []
    assert _plan(state, LOW(), release_room_pin=True).deletions() == []


def test_a_bundle_of_the_floor_schema_or_inside_the_floor_is_never_superseded(tmp_path):
    state, root = setup(tmp_path)
    garage(root, NOW)  # two OLD full bundles and the snapshot: nothing is of an older schema
    plan = _plan(state, 10**12 - 1, release_room_pin=True)
    assert not any(sb.SUPERSEDED_RELEASED in c.reasons for c in plan.candidates)
    # a floor of one OLD and one OLDER bundle: the OLDER one is the floor, not superseded
    shutil.rmtree(root / "backup-old-0")
    make_old(root, "backup-old-95", 95, NOW - timedelta(days=6), schema=OLDER)
    make_old(root, "backup-old-94", 94, NOW - timedelta(days=7), schema=OLDER - 1)
    plan = _plan(state, _short(root, "backup-old-94"), release_room_pin=True)
    floor = {c.path for c in plan.candidates if sb.TRANSITION in c.reasons}
    assert floor == {"backup-old-1", "backup-old-95"}
    assert [c.path for c in plan.deletions()] == ["backup-old-94"]  # older than both schemas


def test_the_snapshot_stays_when_the_superseded_bundle_makes_room(tmp_path):
    """Oldest first: the superseded bundle is taken when it alone makes room. When it does not,
    the snapshot is no help: with no verified current-schema full backup in the floor it is
    never offered (GB-74 round 3 gate), so nothing is deleted and the backup is refused."""
    state, root, snapshot = _shape(tmp_path)
    plan = _plan(state, _short(root, "backup-old-95"), release_room_pin=True)
    assert [c.path for c in plan.deletions()] == ["backup-old-95"]
    both = _plan(state, _short(root, "backup-old-95", by=0), release_room_pin=True)
    assert both.deletions() == []
    assert {"path": snapshot, "reason": sb.SNAPSHOT_KEPT_NO_CURRENT_REASON} in both.skipped
    assert {c.path for c in both.candidates if sb.TRANSITION in c.reasons} == {
        "backup-old-0",
        "backup-old-1",
    }


def test_a_rotted_floor_bundle_keeps_the_superseded_one(tmp_path):
    """With one of the two newer full bundles corrupt the floor is refilled by the OLDER
    bundle itself: it is then a floor member and nothing is released."""
    state, root, snapshot = _shape(tmp_path)
    rot(root / "backup-old-0")
    plan = _plan(state, _short(root, "backup-old-95"), release_room_pin=True)
    assert plan.deletions() == []
    floor = {c.path for c in plan.candidates if sb.TRANSITION in c.reasons}
    assert floor == {"backup-old-1", "backup-old-95"}


def test_apply_refuses_a_snapshot_release_without_a_current_schema_floor_bundle(tmp_path):
    """Round 3 gate at apply: a plan releasing the snapshot while the verified floor holds no
    current-schema full bundle is refused before anything is deleted."""
    state, root, snapshot = _shape(tmp_path)
    plan = _plan(state, _short(root, "backup-old-95", by=0), release_room_pin=True)
    forged = [
        replace(c, decision="delete", reasons=["disk_pressure", sb.SNAPSHOT_RELEASED])
        if c.path == snapshot
        else c
        for c in plan.candidates
    ]
    with pytest.raises(sb.BackupRetentionError, match="this release's schema"):
        sb.require_transition_floor(root, forged, 2)
    assert snapshot in names(root)


def test_apply_refuses_a_superseded_release_the_floor_no_longer_supports(tmp_path):
    state, root, snapshot = _shape(tmp_path)
    plan = _plan(state, _short(root, "backup-old-95"), release_room_pin=True)
    assert sb.require_transition_floor(root, plan.candidates, 2) == 2
    # the token on a bundle of the floor's own schema: refused
    make_old(root, "backup-old-same", 96, NOW - timedelta(days=8))
    (same,) = [e for e in sb.list_backups(root, verify=False)[0] if e.path == "backup-old-same"]
    forged = [
        *(replace(c, decision="keep", reasons=["rollback_point"]) for c in plan.deletions()),
        *(c for c in plan.candidates if c.decision == "keep"),
        replace(same, decision="delete", reasons=["disk_pressure", sb.SUPERSEDED_RELEASED]),
    ]
    with pytest.raises(sb.BackupRetentionError, match="superseded only while"):
        sb.require_transition_floor(root, forged, 2)
    # a floor bundle rots between plan and apply: fewer than two verified full bundles
    rot(root / "backup-old-1")
    with pytest.raises(sb.BackupRetentionError, match="fewer than 2 verified full"):
        sb.require_transition_floor(root, plan.candidates, 2)
    before = set(names(root))
    with pytest.raises(storage_retention.RetentionError):
        storage_retention.run(
            state,
            mode="apply",
            trigger="timer",
            expect_plan_digest=plan.digest(),
            now=NOW,
            backups_only=True,
            min_current_main=2,
            transition_free_bytes=lambda: _short(root, "backup-old-95"),
            release_room_pin=True,
            live=lambda: False,
        )
    assert set(names(root)) == before


def test_the_room_target_carries_a_fixed_headroom(tmp_path, monkeypatch):
    """N1: the room prune stops at the requirement plus ``ROOM_HEADROOM_BYTES``, not exactly at
    the requirement, so a deletion freeing a little less than its size still leaves room."""
    state, root = live_disk(tmp_path)
    headroom = backup_schedule.ROOM_HEADROOM_BYTES
    policy = storage_retention.load_policy(state)
    for free, below in (
        (REQUIRED, True),
        (REQUIRED + headroom - 1, True),
        (REQUIRED + headroom, False),
    ):
        usage = lambda _p, free=free: shutil._ntuple_diskusage(TOTAL, TOTAL - free, free)  # noqa: E731
        reading = backup_schedule._room_reader(policy, root, REQUIRED, usage)()
        assert (reading < THRESHOLD) is below, free
        assert reading == free - REQUIRED - headroom + THRESHOLD


def _short_tick(tmp_path, monkeypatch, free: int):
    state, root = live_disk(tmp_path)
    live_sizes(monkeypatch)
    usage = live_usage(root, monkeypatch, free)
    mark = backup_schedule.live_watermark(state)
    first, _pressed = tick(state, root, FIRST_TICK, mark + 1, usage)
    return state, root, usage, mark, first


@pytest.mark.parametrize(
    "free",
    [
        REQUIRED - LIVE[SUPERSEDED][2] - 1,  # the superseded bundle alone is 1 byte short
        FREE - 900_000_000,  # 0.9 GB less free than the live disk
    ],
    ids=["one-byte-short", "0.9GB-short"],
)
def test_a_short_first_tick_refuses_and_keeps_the_snapshot(tmp_path, monkeypatch, free):
    """GB-74 round 3 (owner decision): the superseded bundle alone does not make room and no
    current-schema backup exists yet, so the snapshot may not go. Tick 1 deletes nothing and
    the backup is refused for room; later ticks do the same until the operator frees room.
    The snapshot is never released before a current-schema full backup verifies."""
    state, root, usage, mark, first = _short_tick(tmp_path, monkeypatch, free)
    for at, result in ((0, first), (1, None), (2, None)):
        if result is None:
            result, _pressed = tick(state, root, FIRST_TICK + at * HOUR, mark + 1 + at, usage)
        prune = result["room_prune"]
        assert prune["deleted"] == 0 and "released_snapshot" not in prune, (at, prune)
        assert (result["status"], result["reason"]) == ("refused", "disk_insufficient"), result
        assert main_series(root) == {SNAPSHOT, SUPERSEDED, FLOOR_A, FLOOR_B}, at
    assert not [n for n in autos(root) if n != FLOOR_A]


def test_day_two_with_a_larger_estimate_releases_the_snapshot_alone(tmp_path, monkeypatch):
    """S2, documented: day 2 is still the transition (snapshot, A, the newer schema-97 bundle;
    the floor is A and that bundle). With the estimate 0.9 GB higher the backup does not fit,
    and the snapshot is the only room release left: it alone makes room, nothing else is
    deleted, so it is released (the owner-approved last resort) and B is written. Two verified
    full bundles remain throughout."""
    state, root = live_disk(tmp_path)
    live_sizes(monkeypatch)
    usage = live_usage(root, monkeypatch)
    mark = backup_schedule.live_watermark(state)
    first, _pressed = tick(state, root, FIRST_TICK, mark + 1, usage)
    assert first["status"] == "complete" and SNAPSHOT in names(root), first
    (a,) = [n for n in autos(root) if n != FLOOR_A]
    second, _pressed = tick(
        state, root, FIRST_TICK + 24 * HOUR, mark + 100, usage, ESTIMATE + 900_000_000
    )
    prune = second["room_prune"]
    assert prune["deleted"] == 1 and prune["released_snapshot"]["name"] == SNAPSHOT, prune
    assert "released_superseded" not in prune and "released_current" not in prune
    assert second["status"] == "complete" and second["backup"]["verified"] is True, second
    b = second["backup"]["name"]
    assert main_series(root) == {a, b, FLOOR_A}
    assert len(verified_full(root)) >= 2
