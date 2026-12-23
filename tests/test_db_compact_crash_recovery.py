"""A ``tessera db compact`` killed at any step: the next backup and compaction just work."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path

import pytest
from test_backup_schedule import roomy
from test_db_compact import DATABASE, bloated_state, counts, with_policy
from test_db_compact_window import leftovers, snapshot

from tessera_control import (
    backup_schedule,
    db_compact,
    db_compact_recovery,
    db_idempotency_trim,
    db_journal,
    db_table_sizes,
    maintenance_lock,
    storage_retention,
)
from tessera_control.recovery import backup_state, verify_restorable
from tessera_control.store import StoreError

LINK = db_compact.PREVIOUS_PREFIX + "0123456789abcdef"
COPY = db_compact.TEMP_PREFIX + "0123456789abcdef"

# Runs a real compaction and kills its own process, uncatchably, at the named step.
CHILD = """
import os, signal, sys
from pathlib import Path
from tessera_control import db_compact, recovery

def die():
    os.kill(os.getpid(), signal.SIGKILL)

def hook(owner, name, when, matches=lambda *a: True):
    real = getattr(owner, name)
    def wrapped(*args, **kwargs):
        hit = matches(*args)
        if hit and when == "before":
            die()
        result = real(*args, **kwargs)
        if hit:
            die()
        return result
    setattr(owner, name, wrapped)

def named(index, prefix):
    return lambda *args: Path(args[index]).name.startswith(prefix)

TEMP, PREVIOUS = db_compact.TEMP_PREFIX, db_compact.PREVIOUS_PREFIX
STEPS = {
    "temp_created": (db_compact, "_file_identity", "before"),
    "vacuumed": (db_compact, "_verify_copy", "before"),
    "bundle_partial": (recovery, "_bundle_entries", "before"),
    "bundle_written": (recovery, "verify_restorable", "before"),
    "sidecars_cleared": (db_compact, "_clear_sidecars", "after"),
    "linked": (os, "link", "after", named(1, PREVIOUS)),
    "before_swap": (os, "replace", "before", named(0, TEMP)),
    "swapped": (os, "replace", "after", named(0, TEMP)),
    "swap_synced": (db_compact, "_release", "before"),
    "guard_released": (db_compact, "_release", "after"),
    "verified": (db_compact, "_post_verify", "after"),
    "previous_removed": (Path, "unlink", "after", named(0, PREVIOUS)),
    "before_receipt": (db_compact, "_write_compaction_receipt", "before"),
}
hook(*STEPS[sys.argv[2]])
db_compact.compact_state(Path(sys.argv[1]), min_free_bytes=0)
"""

# What each kill must leave, so that a test cannot pass because the kill came elsewhere.
STEPS = {
    "temp_created": {"unswapped_copy"},
    "vacuumed": {"unswapped_copy"},
    "bundle_partial": {"unswapped_copy"},
    "bundle_written": {"unswapped_copy"},
    "sidecars_cleared": {"unswapped_copy"},
    "linked": {"unswapped_copy", "live_link"},
    "before_swap": {"unswapped_copy", "live_link"},
    "swapped": {"previous_database"},
    "swap_synced": {"previous_database"},
    "guard_released": {"previous_database"},
    "verified": {"previous_database"},
    "previous_removed": set(),
    "before_receipt": set(),
}


_TEMPLATES: dict[bool, Path] = {}


@pytest.fixture(scope="module", autouse=True)
def templates(tmp_path_factory):
    """One bloated state per journal mode; every test works on its own copy."""
    for wal in (False, True):
        _TEMPLATES[wal] = bloated_state(tmp_path_factory.mktemp("template"), wal=wal)
    yield
    _TEMPLATES.clear()


def fresh_state(tmp_path: Path, *, wal: bool = False) -> Path:
    return Path(shutil.copytree(_TEMPLATES[wal], tmp_path / "state"))


def kill_at(state: Path, step: str) -> None:
    child = subprocess.run(
        [sys.executable, "-c", CHILD, str(state), step], capture_output=True, text=True, timeout=120
    )
    assert child.returncode == -signal.SIGKILL, (child.returncode, child.stderr)


def kinds(state: Path) -> set[str]:
    return {item.kind for item in db_compact_recovery.find_leftovers(state)}


def killed(tmp_path: Path, step: str, *, wal: bool = False) -> tuple[Path, Path, dict[str, int]]:
    state = fresh_state(tmp_path, wal=wal)
    root = with_policy(tmp_path, state)
    before = counts(state / DATABASE)
    kill_at(state, step)
    assert kinds(state) == STEPS[step]
    return state, root, before


def assert_whole(state: Path, expected: dict[str, int]) -> None:
    connection = sqlite3.connect(state / DATABASE)
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()
    assert counts(state / DATABASE) == expected


def compact_cleanly(state: Path, expected: dict[str, int]) -> dict:
    receipt = db_compact.compact_state(state, min_free_bytes=0)
    assert receipt["status"] == "compacted" and receipt["receipt_written"] is True
    assert leftovers(state) == []
    assert (state / DATABASE).stat().st_nlink == 1
    assert_whole(state, expected)
    return receipt


@pytest.mark.parametrize("wal", [False, True], ids=["rollback", "wal"])
@pytest.mark.parametrize("step", STEPS)
def test_backup_and_compaction_work_after_a_kill(tmp_path: Path, step: str, wal: bool) -> None:
    state, _root, before = killed(tmp_path, step, wal=wal)
    # The same wreck twice (hard links preserved): once compacted first, once backed up first.
    twin = tmp_path / "twin"
    subprocess.run(["cp", "-a", str(state), str(twin)], check=True)
    assert kinds(twin) == STEPS[step]

    receipt = compact_cleanly(twin, before)
    assert {item["kind"] for item in receipt["leftovers_removed"]} == STEPS[step]
    backup_state(twin, tmp_path / "after-compaction")
    verify_restorable(tmp_path / "after-compaction")

    backup_state(state, tmp_path / "first")
    verify_restorable(tmp_path / "first")
    assert counts(tmp_path / "first" / "snapshot.sqlite3") == before
    assert (state / DATABASE).stat().st_nlink == 1
    # A backup only takes the extra link away; the rest is the next compaction's.
    assert kinds(state) == STEPS[step] - {"live_link"}
    compact_cleanly(state, before)


@pytest.mark.parametrize("step", ["linked", "verified"])
def test_a_second_kill_during_the_cleanup_is_recovered_too(tmp_path: Path, step: str) -> None:
    state, _root, before = killed(tmp_path, step)
    kill_at(state, "previous_removed")  # the first such file removed is the leftover
    compact_cleanly(state, before)


@pytest.mark.parametrize("name", ["copy.sqlite3", LINK + "0", LINK.upper(), COPY])
def test_a_foreign_hard_link_is_still_refused(tmp_path: Path, name: str) -> None:
    state = fresh_state(tmp_path)
    root = with_policy(tmp_path, state)
    os.link(state / DATABASE, state / name)
    before = snapshot(state)
    with pytest.raises(StoreError, match="exactly one link"):
        db_compact.compact_state(state, min_free_bytes=0)
    with pytest.raises(StoreError, match="exactly one link"):
        db_compact.compact_state(state, min_free_bytes=0, dry_run=True)
    with pytest.raises(StoreError, match="regular file with one link"):
        backup_state(state, tmp_path / "bundle", record_health=False)
    assert snapshot(state) == before  # not even a lock file
    assert list(root.iterdir()) == []


def test_a_foreign_link_beside_a_leftover_keeps_both(tmp_path: Path) -> None:
    state, _root, before = killed(tmp_path, "linked")
    outside = tmp_path / "outside.sqlite3"
    os.link(state / DATABASE, outside)
    wreck = snapshot(state)
    with pytest.raises(StoreError, match="exactly one link"):
        db_compact.compact_state(state, min_free_bytes=0)
    with pytest.raises(StoreError, match="regular file with one link"):
        backup_state(state, tmp_path / "bundle", record_health=False)
    assert snapshot(state) == wreck
    outside.unlink()
    backup_state(state, tmp_path / "bundle")
    compact_cleanly(state, before)


# Holds the maintenance lock in another process until its standard input closes.
HOLDER = """
import sys
from pathlib import Path
from tessera_control import maintenance_lock
with getattr(maintenance_lock, sys.argv[2])(Path(sys.argv[1])):
    print("held", flush=True)
    sys.stdin.read()
"""


@contextmanager
def held_elsewhere(state: Path, mode: str):
    with subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(state), mode],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        try:
            assert holder.stdout.readline() == "held\n"
            yield
            assert holder.poll() is None  # held throughout
        finally:
            holder.stdin.close()
            holder.wait(timeout=30)


def held_here(state: Path, mode: str):
    return getattr(maintenance_lock, mode)(state)


@pytest.fixture
def service_lock():
    """The lock as ``serve`` and the executor take it: for the life of the process."""
    yield maintenance_lock.hold_shared_for_process
    maintenance_lock._release_process_locks()


@pytest.mark.parametrize("wal", [False, True], ids=["rollback", "wal"])
@pytest.mark.parametrize("step", ["linked", "before_swap"])
def test_backup_works_beside_a_restarted_service(
    tmp_path: Path, step: str, wal: bool, service_lock
) -> None:
    state, _root, before = killed(tmp_path, step, wal=wal)
    service_lock(state)
    service = sqlite3.connect(state / DATABASE)  # which also has the database open
    try:
        assert service.execute("SELECT count(*) FROM events").fetchone()[0] == before["events"]
        for name in ("first", "second"):
            backup_state(state, tmp_path / name)
            verify_restorable(tmp_path / name)
            assert counts(tmp_path / name / "snapshot.sqlite3") == before
        assert (state / DATABASE).stat().st_nlink == 1
        assert kinds(state) == {"unswapped_copy"}  # the next compaction's to remove
        with pytest.raises(maintenance_lock.MaintenanceBusy):  # the service still has its lock
            db_compact.compact_state(state, min_free_bytes=0)
    finally:
        service.close()
    maintenance_lock._release_process_locks()
    compact_cleanly(state, before)


@pytest.mark.parametrize("hold", [held_here, held_elsewhere])
def test_backup_removes_the_link_under_a_shared_hold(tmp_path: Path, hold) -> None:
    state, _root, before = killed(tmp_path, "linked")
    with hold(state, "shared"):
        backup_state(state, tmp_path / "bundle")
        assert kinds(state) == {"unswapped_copy"}
    verify_restorable(tmp_path / "bundle")
    compact_cleanly(state, before)


@pytest.mark.parametrize("hold", [held_here, held_elsewhere])
def test_backup_leaves_the_link_alone_under_an_exclusive_hold(tmp_path: Path, hold) -> None:
    """The holder may be a running compaction, whose own link this would be."""
    state, _root, _before = killed(tmp_path, "linked")
    with hold(state, "exclusive"):
        with pytest.raises(StoreError, match="regular file with one link"):
            backup_state(state, tmp_path / "bundle")
        assert kinds(state) == STEPS["linked"]
    backup_state(state, tmp_path / "bundle")


def test_scheduled_backup_works_after_a_kill(tmp_path: Path, service_lock) -> None:
    """The real pass, which holds the lock shared itself, in a service that does too."""
    state, root, before = killed(tmp_path, "before_swap")
    policy = {"backup_root": str(root), "scheduled_backup": True}
    (state / storage_retention.POLICY_FILE).write_text(json.dumps(policy))
    service_lock(state)
    deps = backup_schedule.Deps(usage=roomy)
    # The killed run's own finished backup already holds every event, so a new one is forced.
    assert backup_schedule.scheduled_pass(state, deps=deps)["reason"] == "up_to_date"
    receipt = backup_schedule.scheduled_pass(state, force=True, deps=deps)
    assert receipt["status"] == "complete", receipt
    assert (state / DATABASE).stat().st_nlink == 1
    [bundle] = root.glob("backup-auto-*")
    verify_restorable(bundle)
    assert counts(bundle / "snapshot.sqlite3") == before


def test_foreign_link_is_refused_under_a_shared_hold_too(tmp_path: Path) -> None:
    state, _root, _before = killed(tmp_path, "linked")
    os.link(state / DATABASE, tmp_path / "outside.sqlite3")
    with maintenance_lock.shared(state):
        wreck = snapshot(state)
        with pytest.raises(StoreError, match="regular file with one link"):
            backup_state(state, tmp_path / "bundle", record_health=False)
        assert snapshot(state) == wreck


@pytest.mark.parametrize("shared", [False, True])
def test_the_links_are_checked_again_under_the_lock(
    tmp_path: Path, monkeypatch, shared: bool
) -> None:
    """A foreign link that appears between the first look and the lock keeps everything."""
    state, _root, _before = killed(tmp_path, "linked")
    mode = "shared" if shared else "exclusive"
    real = getattr(maintenance_lock, mode)

    @contextmanager
    def late(directory):
        with real(directory):
            os.link(state / DATABASE, tmp_path / "outside.sqlite3")
            yield

    with maintenance_lock.shared(state) if shared else nullcontext():
        monkeypatch.setattr(maintenance_lock, mode, late)
        with pytest.raises(StoreError, match="regular file with one link"):
            backup_state(state, tmp_path / "bundle", record_health=False)
    assert kinds(state) == STEPS["linked"]


def test_two_backups_may_remove_the_same_links(tmp_path: Path, monkeypatch) -> None:
    """Under shared holds two can work at once: a link the other one removed is no failure."""
    state, _root, _before = killed(tmp_path, "linked")
    os.link(state / DATABASE, state / LINK)
    real = db_compact_recovery._remove

    def beaten(directory, items):
        monkeypatch.setattr(db_compact_recovery, "_remove", real)
        items[0].path.unlink()
        real(directory, items)

    monkeypatch.setattr(db_compact_recovery, "_remove", beaten)
    with maintenance_lock.shared(state):
        backup_state(state, tmp_path / "bundle")
    assert kinds(state) == {"unswapped_copy"}


def test_a_link_that_cannot_be_removed_only_refuses_the_backup(tmp_path: Path, monkeypatch) -> None:
    state, _root, _before = killed(tmp_path, "linked")

    def denied(_directory, _items):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(db_compact_recovery, "_remove", denied)
    with pytest.raises(StoreError, match="regular file with one link"):
        backup_state(state, tmp_path / "bundle", record_health=False)
    assert kinds(state) == STEPS["linked"]


def test_other_maintenance_commands_still_refuse_the_extra_link(tmp_path: Path) -> None:
    state, _root, _before = killed(tmp_path, "linked")
    for readonly in (False, True):
        with pytest.raises(StoreError, match="exactly one link"):
            db_compact._check_state(state, readonly=readonly)
    with pytest.raises(StoreError, match="exactly one link"):
        db_table_sizes.table_sizes(state)
    with pytest.raises(StoreError, match="exactly one link"):
        db_idempotency_trim.trim_idempotency(state)
    for dry_run in (False, True):
        with pytest.raises(StoreError, match="exactly one link"):
            db_journal.switch_journal_mode(state, target="wal", dry_run=dry_run)
    assert kinds(state) == STEPS["linked"]


def test_backup_refuses_as_before_when_the_lock_file_is_unusable(tmp_path: Path) -> None:
    state, _root, _before = killed(tmp_path, "linked")
    lock = state / maintenance_lock.MAINTENANCE_LOCK_NAME
    lock.unlink()
    lock.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(StoreError, match="regular file with one link"):
        backup_state(state, tmp_path / "bundle")
    assert kinds(state) == STEPS["linked"]


def test_backup_of_a_single_link_database_takes_no_lock(tmp_path: Path) -> None:
    state = fresh_state(tmp_path)
    backup_state(state, tmp_path / "bundle")
    assert not (state / maintenance_lock.MAINTENANCE_LOCK_NAME).exists()


@pytest.mark.parametrize("step", ["linked", "verified"])
def test_dry_run_reports_leftovers_and_changes_nothing(tmp_path: Path, step: str) -> None:
    state, _root, _before = killed(tmp_path, step)
    (state / maintenance_lock.MAINTENANCE_LOCK_NAME).unlink()
    wreck = snapshot(state)
    plan = db_compact.compact_state(state, min_free_bytes=0, dry_run=True)
    assert plan["status"] == "dry_run"
    assert {item["kind"] for item in plan["leftovers"]} == STEPS[step]
    for item in plan["leftovers"]:
        assert item["bytes"] == (state / item["name"]).stat().st_size
    assert snapshot(state) == wreck


def test_dry_run_reports_no_leftovers_on_a_clean_state(tmp_path: Path) -> None:
    state = fresh_state(tmp_path)
    with_policy(tmp_path, state)
    plan = db_compact.compact_state(state, min_free_bytes=0, dry_run=True)
    assert plan["leftovers"] == []


def test_only_exact_regular_files_are_removed(tmp_path: Path) -> None:
    state = fresh_state(tmp_path)
    with_policy(tmp_path, state)
    before = counts(state / DATABASE)
    target = tmp_path / "target"
    target.write_text("precious")
    kept = [LINK[:-1], LINK + ".bak", LINK[:-1] + "G", COPY + "-old"]
    for name in kept:
        (state / name).write_text("not ours")
    symlinks = [LINK, COPY, COPY + "-shm"]
    for name in symlinks:
        (state / name).symlink_to(target)
    directory = COPY[:-1] + "0"
    (state / directory).mkdir()
    twice_linked = LINK[:-1] + "0"
    os.link(target, state / twice_linked)
    removable = [COPY[:-1] + "1", COPY[:-1] + "1-wal", COPY[:-1] + "2-journal"]
    for name in removable:
        (state / name).write_text("ours")

    receipt = db_compact.compact_state(state, min_free_bytes=0)
    assert sorted(item["name"] for item in receipt["leftovers_removed"]) == sorted(removable)
    assert sorted(leftovers(state)) == sorted([*kept, *symlinks, directory, twice_linked])
    assert target.read_text() == "precious"
    assert counts(state / DATABASE) == before


@pytest.mark.parametrize("step", ["linked", "verified"])
def test_files_of_another_owner_are_not_leftovers(tmp_path: Path, monkeypatch, step: str) -> None:
    state, _root, _before = killed(tmp_path, step)
    names = leftovers(state)
    user = os.geteuid()
    monkeypatch.setattr(db_compact_recovery.os, "geteuid", lambda: user + 1)
    if step == "linked":
        with pytest.raises(StoreError, match="exactly one link"):
            db_compact.compact_state(state, min_free_bytes=0)
        with pytest.raises(StoreError, match="regular file with one link"):
            backup_state(state, tmp_path / "bundle")
    else:
        assert db_compact.compact_state(state, min_free_bytes=0)["leftovers_removed"] == []
    assert leftovers(state) == names


@pytest.mark.parametrize("damage", ["events_page", "file_header"])
def test_previous_database_is_kept_while_the_live_file_is_corrupt(
    tmp_path: Path, damage: str
) -> None:
    state, _root, before = killed(tmp_path, "swapped")
    database = state / DATABASE
    [previous] = [name for name in leftovers(state) if name.startswith(db_compact.PREVIOUS_PREFIX)]
    connection = sqlite3.connect(database)
    page_size = connection.execute("PRAGMA page_size").fetchone()[0]
    page = connection.execute("SELECT rootpage FROM sqlite_schema WHERE name='events'").fetchone()
    connection.close()
    # An abandoned copy beside it: nothing at all may go while the live file is in doubt.
    (state / COPY).write_text("copy")
    with open(database, "r+b") as handle:
        handle.seek(0 if damage == "file_header" else (page[0] - 1) * page_size)
        handle.write(b"\xff" * 100)
    wreck = snapshot(state)
    with pytest.raises(StoreError, match=f"is kept as {previous}") as raised:
        db_compact.compact_state(state, min_free_bytes=0)
    assert ("unreadable" in str(raised.value)) is (damage == "file_header")
    assert snapshot(state) == wreck
    # Which is what makes the kept file useful.
    os.replace(state / previous, database)
    compact_cleanly(state, before)
