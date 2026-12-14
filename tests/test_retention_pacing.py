"""Retention passes that do not stall the control service (v0.149.0): verify each bundle at most
once per pass, paced cache-dropping reads, bounded deferral while work is live, stepwise delete
and a quiet start."""

from __future__ import annotations

import json
import os
import threading
import time
from collections import Counter
from datetime import timedelta
from pathlib import Path

import pytest
from test_live_db_raw_open import raw_opens_of
from test_storage_retention_backups import NOW, make_bundle
from test_storage_retention_fast import _rot, hashed  # noqa: F401 - the fixture
from test_storage_retention_pressure import (
    HIGH,
    LOW,
    THRESHOLD,
    names,
    pressure_files,
    read,
    setup,
)

from tessera_control import (
    backup_schedule,
    recovery,
    storage_retention,
    storage_retention_backups,
)
from tessera_control import storage_retention_pacing as pacing
from tessera_control.storage_retention_backups import (
    MIN_RESTORABLE_FOR_REMOVAL,
    BackupRetentionError,
    delete_backup,
    list_backups,
    verify_all,
    verify_candidate,
)
from tessera_control.storage_retention_models import POLICY_FILE, RetentionPolicy
from tessera_control.storage_retention_pressure import pressure_pass
from tessera_control.storage_retention_quarantine import plan_quarantine
from tessera_control.store import DATABASE_NAME, initialize_state

GIB = 1 << 30
MID = lambda: 10 * GIB  # noqa: E731 - below the prune threshold, above disk_warn_free_bytes
LIVE = lambda: True  # noqa: E731
IDLE = lambda: False  # noqa: E731
assert 5 * GIB < MID() < THRESHOLD


def _sub_setup(path: Path, **kwargs):
    path.mkdir(parents=True)
    return setup(path, **kwargs)


def _candidates(root: Path) -> dict[str, object]:
    entries, _ = list_backups(root, verify=False)
    return {c.path: c for c in entries}


# -- A: each bundle verified at most once per pass -------------------------------------------


def test_pressure_pass_verifies_each_bundle_at_most_once(tmp_path, hashed) -> None:  # noqa: F811
    state, root = setup(tmp_path)
    result = pressure_pass(state, now=NOW, free_bytes=LOW, live=IDLE)
    assert result["status"] == "complete"
    assert names(root) == ["backup-3", "backup-4"]
    counts = Counter(hashed)
    assert counts and max(counts.values()) == 1, counts


def test_pass_with_nothing_to_delete_hashes_nothing(tmp_path, hashed) -> None:  # noqa: F811
    state, root = setup(tmp_path, ages=((1, 3), (2, 1)))
    result = pressure_pass(state, now=NOW, free_bytes=LOW, live=IDLE)
    assert result["status"] == "refused" and result["reason"] == "nothing_removable_above_floor"
    assert hashed == []
    assert names(root) == ["backup-1", "backup-2"]


def test_kept_bundles_still_freshly_verified_before_any_delete(
    tmp_path,
    hashed,  # noqa: F811
    monkeypatch,
) -> None:
    state, root = setup(tmp_path)
    storage_retention.verify(state)  # warm the verify cache: planning then hashes nothing
    hashed.clear()
    real_hide = storage_retention_backups.hide
    monkeypatch.setattr(
        storage_retention_backups,
        "hide",
        lambda directory: (hashed.append(f"hide:{directory.name}"), real_hide(directory))[1],
    )
    result = pressure_pass(state, now=NOW, free_bytes=LOW, live=IDLE)
    assert result["status"] == "complete"
    first_delete = next(i for i, name in enumerate(hashed) if name.startswith("hide:"))
    # The kept floor was hashed in this pass (the cache is never enough), before any removal.
    assert {"backup-3", "backup-4"} <= set(hashed[:first_delete])
    assert max(Counter(n for n in hashed if not n.startswith("hide:")).values()) == 1

    # A kept bundle that rotted after the sweep refuses every deletion.
    state2, root2 = _sub_setup(tmp_path / "again")
    storage_retention.verify(state2)
    _rot(root2 / "backup-4")
    result = pressure_pass(state2, now=NOW, free_bytes=LOW, live=IDLE)
    assert len(names(root2)) >= 3 and "backup-4" in names(root2)
    assert result["status"] in {"complete", "refused"}
    if result["status"] == "complete":  # backup-4 dropped out; the next newest were kept
        assert "backup-3" in names(root2) and "backup-2" in names(root2)


def test_delete_refuses_when_manifest_or_identity_changed_since_verify(
    tmp_path,
    hashed,  # noqa: F811
) -> None:
    root = tmp_path / "backups"
    root.mkdir()
    for n in (1, 2, 3):
        make_bundle(root, n, n)
    listed = _candidates(root)
    with pacing.verification_pass():
        for name in ("backup-1", "backup-2", "backup-3"):
            verify_candidate(root, listed[name])
        assert sorted(hashed) == ["backup-1", "backup-2", "backup-3"]

        # Unchanged since this pass verified it: removed without another full hash.
        hashed.clear()
        delete_backup(root, listed["backup-1"])
        assert hashed == [] and not (root / "backup-1").exists()

        # Manifest changed: refused, nothing removed.
        manifest_path = root / "backup-2" / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["backup_id"] = "f" * 32
        manifest_path.write_text(json.dumps(manifest))
        with pytest.raises(BackupRetentionError, match="manifest changed"):
            delete_backup(root, listed["backup-2"])
        assert (root / "backup-2" / "manifest.json").exists()

        # Identity changed (bytes rewritten): fully hashed again, and it no longer verifies.
        _rot(root / "backup-3")
        with pytest.raises(BackupRetentionError):
            delete_backup(root, listed["backup-3"])
        assert hashed == ["backup-3"]
        assert (root / "backup-3" / "manifest.json").exists()


# -- C: bounded deferral while work is live ----------------------------------------------------


def test_prune_defers_while_live_and_writes_one_folded_receipt(tmp_path, hashed) -> None:  # noqa: F811
    state, root = setup(tmp_path)
    first = pressure_pass(state, now=NOW, free_bytes=MID, live=LIVE)
    second = pressure_pass(state, now=NOW + timedelta(minutes=10), free_bytes=MID, live=LIVE)
    assert first["status"] == second["status"] == "skipped"
    assert second["reason"] == pacing.REASON_DEFERRED_LIVE
    (path,) = pressure_files(state)
    receipt = read(path)
    assert receipt["reason"] == "deferred_live_work" and receipt["repeat_count"] == 2
    assert len(names(root)) == 4 and hashed == []


def test_prune_runs_when_free_space_below_warn_even_if_live(tmp_path) -> None:
    state, root = setup(tmp_path)
    result = pressure_pass(state, now=NOW, free_bytes=LOW, live=LIVE)
    assert result["status"] == "complete"
    assert names(root) == ["backup-3", "backup-4"]


def test_prune_runs_after_max_deferral(tmp_path) -> None:
    state, root = setup(tmp_path)
    assert pressure_pass(state, now=NOW, free_bytes=MID, live=LIVE)["status"] == "skipped"
    later = NOW + timedelta(minutes=119)
    assert pressure_pass(state, now=later, free_bytes=MID, live=LIVE)["status"] == "skipped"
    bound = NOW + timedelta(minutes=120)
    assert pressure_pass(state, now=bound, free_bytes=MID, live=LIVE)["status"] == "complete"
    assert names(root) == ["backup-3", "backup-4"]

    # 0 never defers; a set bound is honored.
    state0, root0 = _sub_setup(tmp_path / "never", pressure_defer_max_minutes=0)
    assert pressure_pass(state0, now=NOW, free_bytes=MID, live=LIVE)["status"] == "complete"
    state5, _ = _sub_setup(tmp_path / "five", pressure_defer_max_minutes=5)
    assert pressure_pass(state5, now=NOW, free_bytes=MID, live=LIVE)["status"] == "skipped"
    soon = NOW + timedelta(minutes=5)
    assert pressure_pass(state5, now=soon, free_bytes=MID, live=LIVE)["status"] == "complete"


def test_unreadable_live_state_defers_but_stays_bounded(tmp_path) -> None:
    def broken() -> bool:
        raise OSError("unreadable")

    state, root = setup(tmp_path)
    assert pressure_pass(state, now=NOW, free_bytes=MID, live=broken)["status"] == "skipped"
    bound = NOW + timedelta(minutes=120)
    assert pressure_pass(state, now=bound, free_bytes=MID, live=broken)["status"] == "complete"

    # The real probe: a damaged database counts as live, a missing one as idle.
    probe_state = tmp_path / "probe"
    probe_state.mkdir()
    assert pacing.live_work(probe_state) is False
    (probe_state / DATABASE_NAME).write_bytes(b"not a database" * 100)
    assert pacing.live_work(probe_state) is True


def test_live_probe_reads_through_sqlite_only(tmp_path) -> None:
    state = tmp_path / "state"
    initialize_state(state)
    with raw_opens_of(state / DATABASE_NAME) as seen:
        assert pacing.live_work(state) is False
        assert seen == []  # ADR 0314: no raw descriptor on the live database


def _backup_state(tmp_path: Path) -> tuple[Path, Path]:
    tmp_path.mkdir(mode=0o700, exist_ok=True)
    os.chmod(tmp_path, 0o700)
    state = tmp_path / "state"
    initialize_state(state)
    root = tmp_path / "backups"
    root.mkdir()
    policy = {"backup_root": str(root), "scheduled_backup": True}
    (state / POLICY_FILE).write_text(json.dumps(policy))
    return state, root


def test_backup_defers_while_live_then_runs_after_bound(tmp_path) -> None:
    state, root = _backup_state(tmp_path)
    deps = backup_schedule.Deps(live=LIVE, clock=lambda: NOW)
    first = backup_schedule.scheduled_pass(state, now=NOW, deps=deps)
    assert first["status"] == "skipped" and first["reason"] == "deferred_live_work"
    later = NOW + timedelta(hours=5)
    second = backup_schedule.scheduled_pass(state, now=later, deps=deps)
    assert second["reason"] == "deferred_live_work" and second["repeat_count"] == 2
    assert [p for p in root.iterdir()] == []
    bound = NOW + timedelta(hours=6)
    third = backup_schedule.scheduled_pass(state, now=bound, deps=deps)
    assert third["status"] == "complete", third.get("reason")
    assert any(p.name.startswith("backup-auto-") for p in root.iterdir())

    # A manual pass and --force never defer.
    state2, _ = _backup_state(tmp_path / "manual")
    manual = backup_schedule.scheduled_pass(state2, trigger="manual", now=NOW, deps=deps)
    assert manual["reason"] != "deferred_live_work"
    state3, _ = _backup_state(tmp_path / "force")
    forced = backup_schedule.scheduled_pass(state3, now=NOW, force=True, deps=deps)
    assert forced["reason"] != "deferred_live_work"


# -- D: stepwise delete ------------------------------------------------------------------------


def test_stepwise_delete_hides_bundle_first_and_frees_all_bytes(tmp_path, monkeypatch) -> None:
    state, root = setup(tmp_path)
    seen: list[str] = []
    real_remove = storage_retention_backups.remove_tree

    def checking(directory: Path, **kwargs):
        if directory.name.startswith("backup-") and not directory.name.endswith("-configs"):
            # Hidden before any byte goes: not listed, not restorable.
            assert not (directory / "manifest.json").exists()
            assert (directory / "manifest.json.deleting").exists()
            entries, skipped = list_backups(root, verify=False)
            assert directory.name not in {c.path for c in entries}
            assert directory.name not in {s["path"] for s in skipped}
            with pytest.raises(recovery.StoreError):
                recovery.verify_restorable(directory)
            seen.append(directory.name)
        return real_remove(directory, **kwargs)

    monkeypatch.setattr(storage_retention_backups, "remove_tree", checking)
    sizes = {c.path: c.size_bytes for c in _candidates(root).values()}
    result = pressure_pass(state, now=NOW, free_bytes=LOW, live=IDLE)
    assert result["status"] == "complete"
    assert sorted(seen) == ["backup-1", "backup-2"]
    assert result["bytes_freed"] == sizes["backup-1"] + sizes["backup-2"]
    assert names(root) == ["backup-3", "backup-4"]

    # Large files shrink in steps with a pause (longer while live) before the unlink.
    monkeypatch.setattr(pacing, "TRUNCATE_STEP", 4096)
    for live, pause in ((False, 0.2), (True, 2.0)):
        tree = tmp_path / f"tree-{live}"
        (tree / "sub").mkdir(parents=True)
        (tree / "sub" / "big").write_bytes(b"x" * (3 * 4096 + 1))
        (tree / "small").write_bytes(b"y")
        pauses: list[float] = []
        pacing.remove_tree(tree, live=live, sleep=pauses.append)
        assert pauses == [pause] * 3
        assert not tree.exists()


def test_leftover_deleting_bundle_is_finished_and_never_listed(tmp_path, hashed) -> None:  # noqa: F811
    state, root = setup(tmp_path)
    leftover = make_bundle(root, 0, 10)
    os.rename(leftover / "manifest.json", leftover / "manifest.json.deleting")
    entries, skipped = list_backups(root)
    assert "backup-0" not in {c.path for c in entries} | {s["path"] for s in skipped}
    assert verify_all(root)["unrestorable"] == []
    assert plan_quarantine(root, now=NOW + timedelta(days=30)) == []
    hashed.clear()
    result = pressure_pass(state, now=NOW, free_bytes=LOW, live=IDLE)
    assert "backup-0" not in hashed
    assert not leftover.exists()
    (path,) = pressure_files(state)
    assert read(path)["unfinished_deletions_removed"] == ["backup-0"]
    assert result["status"] == "complete" and names(root) == ["backup-3", "backup-4"]


# -- E/F: a quiet start --------------------------------------------------------------------------


def test_first_tick_waits_after_start_unless_disk_low(tmp_path, monkeypatch) -> None:
    state, _root = setup(tmp_path)
    assert storage_retention.first_tick_delay(state, HIGH) == pacing.FIRST_TICK_DELAY_SECONDS
    assert storage_retention.first_tick_delay(state, LOW) == 0.0

    def unreadable() -> int:
        raise OSError("no disk")

    assert storage_retention.first_tick_delay(state, unreadable) == 0.0
    assert pacing.FIRST_TICK_DELAY_SECONDS == 300

    calls: list[int] = []
    monkeypatch.setattr(storage_retention, "tick", lambda *a, **k: calls.append(1))
    handle = storage_retention.start_background(state, free_bytes=HIGH)
    time.sleep(0.3)
    assert calls == []
    started = time.monotonic()
    handle.stop()
    assert not handle.thread.is_alive() and time.monotonic() - started < 2

    ran = threading.Event()
    monkeypatch.setattr(storage_retention, "tick", lambda *a, **k: ran.set())
    handle = storage_retention.start_background(state, free_bytes=LOW)
    try:
        assert ran.wait(5)
    finally:
        handle.stop()
    assert storage_retention.lower_thread_priority(0) in {True, False}  # never raises


# -- B: the paced reader -----------------------------------------------------------------------


def test_reader_drops_cache_and_respects_rate_limit(tmp_path, monkeypatch) -> None:
    advice: list[tuple[int, int, str]] = []
    monkeypatch.setattr(os, "POSIX_FADV_SEQUENTIAL", "seq", raising=False)
    monkeypatch.setattr(os, "POSIX_FADV_DONTNEED", "drop", raising=False)
    monkeypatch.setattr(
        os, "posix_fadvise", lambda fd, off, n, a: advice.append((off, n, a)), raising=False
    )
    mib = 1 << 20
    path = tmp_path / "blob"
    path.write_bytes(b"z" * (3 * mib + 1))

    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    def read_all(pacer) -> bytes:
        with pacing.pacing(pacer), path.open("rb") as handle:
            return b"".join(pacing.paced_chunks(handle))

    pacer = pacing.Pacer(1, LIVE, clock=lambda: now[0], sleep=sleep)
    assert len(read_all(pacer)) == 3 * mib + 1
    assert advice[0] == (0, 0, "seq")
    assert advice[1:] == [(0, mib, "drop"), (mib, mib, "drop"), (2 * mib, mib, "drop")] + [
        (3 * mib, 1, "drop")
    ]
    assert now[0] == pytest.approx((3 * mib + 1) / mib)  # 1 MiB/s while live

    for idle in (pacing.Pacer(1, IDLE, sleep=sleep), pacing.Pacer(0, LIVE, sleep=sleep)):
        sleeps.clear()
        read_all(idle)
        assert sleeps == []  # not live, or unlimited: no pause

    # The platform without fadvise still reads.
    monkeypatch.delattr(os, "posix_fadvise")
    assert len(read_all(None)) == 3 * mib + 1

    assert pacing.read_mib_per_second(RetentionPolicy()) == 64
    assert pacing.read_mib_per_second(RetentionPolicy(maintenance_read_mib_per_second=0)) == 0
    assert pacing.read_mib_per_second(RetentionPolicy(maintenance_read_mib_per_second=10)) == 48
    assert pacing.read_mib_per_second(RetentionPolicy(maintenance_read_mib_per_second=200)) == 200


# -- must not change -------------------------------------------------------------------------


def test_min_restorable_floor_unchanged(tmp_path) -> None:
    assert MIN_RESTORABLE_FOR_REMOVAL == 2
    assert RetentionPolicy().backup_min_restorable == 2
    state, root = setup(tmp_path, ages=((1, 3), (2, 1)))
    result = pressure_pass(state, now=NOW, free_bytes=LOW, live=LIVE)
    assert result["status"] == "refused" and result["reason"] == "nothing_removable_above_floor"
    assert names(root) == ["backup-1", "backup-2"]
    state3, root3 = _sub_setup(
        tmp_path / "three", ages=((1, 3), (2, 2), (3, 1)), backup_min_restorable=3
    )
    result = pressure_pass(state3, now=NOW, free_bytes=LOW, live=IDLE)
    assert result["status"] == "refused" and len(names(root3)) == 3


def test_new_policy_keys_stay_out_of_an_existing_digest() -> None:
    import hashlib

    policy = RetentionPolicy(backup_root="/b", disk_free_min_bytes=10)
    old = {
        k: v
        for k, v in policy.model_dump(mode="json").items()
        if k
        not in {
            "maintenance_read_mib_per_second",
            "pressure_defer_max_minutes",
            "scheduled_backup_defer_live_hours",
        }
    }
    body = json.dumps(old, sort_keys=True, separators=(",", ":"))
    assert storage_retention.policy_digest(policy) == hashlib.sha256(body.encode()).hexdigest()
    changed = RetentionPolicy(
        backup_root="/b", disk_free_min_bytes=10, pressure_defer_max_minutes=5
    )
    assert storage_retention.policy_digest(changed) != storage_retention.policy_digest(policy)


def test_stepwise_delete_never_truncates_a_hard_linked_file(tmp_path, monkeypatch) -> None:
    # An operator's hard-linked copy shares the data: the bundle's name is only unlinked.
    monkeypatch.setattr(pacing, "TRUNCATE_STEP", 4096)
    tree = tmp_path / "tree"
    tree.mkdir()
    data = b"x" * (3 * 4096 + 1)
    (tree / "big").write_bytes(data)
    copy = tmp_path / "operator-copy"
    os.link(tree / "big", copy)
    pauses: list[float] = []
    pacing.remove_tree(tree, sleep=pauses.append)
    assert not tree.exists()
    assert pauses == []
    assert copy.read_bytes() == data


def test_ordinary_tick_finishes_a_leftover_deleting_bundle(tmp_path, monkeypatch) -> None:
    # No pressure pass and no apply: the ordinary tick still finishes the leftover.
    from tessera_control import storage_retention_pressure

    state, root = setup(tmp_path)
    leftover = make_bundle(root, 0, 10)
    os.rename(leftover / "manifest.json", leftover / "manifest.json.deleting")
    monkeypatch.setattr(storage_retention_pressure, "pressure_pass", lambda *a, **k: None)
    monkeypatch.setattr(storage_retention, "_verify_due", lambda *a: False)
    storage_retention.tick(state, None)
    assert not leftover.exists()
    assert names(root) == ["backup-1", "backup-2", "backup-3", "backup-4"]


def test_leftover_finish_is_skipped_while_a_pass_holds_the_lock(tmp_path) -> None:
    state, root = setup(tmp_path)
    leftover = make_bundle(root, 0, 10)
    os.rename(leftover / "manifest.json", leftover / "manifest.json.deleting")
    policy = storage_retention.load_policy(state)
    with storage_retention.pass_lock(state):
        assert storage_retention.finish_leftover_deletions(state, policy) == []
    assert leftover.exists()
    assert storage_retention.finish_leftover_deletions(state, policy) == ["backup-0"]
    assert not leftover.exists()
