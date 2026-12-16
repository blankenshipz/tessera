"""Faster retention: remembered verifications, the backups-only plan, the per-series keep
floor, and the explicit removal of unrestorable backups."""

from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_storage_retention_backups import NOW, deleted, make_bundle

from tessera_control import cli, recovery, storage_retention
from tessera_control.storage_retention_backups import (
    BackupRetentionError,
    plan_backups,
    require_restorable_main,
    reverify_kept,
    select_backups,
    series_of,
)
from tessera_control.storage_retention_models import POLICY_FILE, Candidate, RetentionPolicy
from tessera_control.storage_retention_verify_cache import VerifyCache

LATER = datetime.now(UTC) + timedelta(days=2)  # past the unrestorable quiet period


@pytest.fixture
def hashed(monkeypatch) -> list[str]:
    """Names of the bundles restore's validation actually read."""
    calls: list[str] = []
    real = recovery.verify_restorable
    monkeypatch.setattr(
        recovery, "verify_restorable", lambda path: (calls.append(path.name), real(path))[1]
    )
    return calls


def _cache(tmp_path: Path, now: datetime = NOW, hours: int = 24) -> VerifyCache:
    return VerifyCache(tmp_path / "cache.json", max_age_seconds=hours * 3600, now=now)


def _rot(bundle: Path) -> None:
    """Flip one byte of the snapshot, keeping its size and modification time."""
    snapshot = bundle / "snapshot.sqlite3"
    before = snapshot.stat()
    data = bytearray(snapshot.read_bytes())
    data[len(data) // 2] ^= 0xFF
    snapshot.write_bytes(bytes(data))
    os.utime(snapshot, ns=(before.st_atime_ns, before.st_mtime_ns))


# -- remembered verifications --------------------------------------------------------------


def test_an_unchanged_backup_is_not_rehashed_and_a_changed_one_is(tmp_path, hashed) -> None:
    root = tmp_path / "backups"
    root.mkdir()
    for n, age in ((1, 90), (2, 60), (3, 1)):
        make_bundle(root, n, age)
    pol = RetentionPolicy(backup_keep_last=1, backup_max_age_days=30)
    cache = _cache(tmp_path)
    first, _ = plan_backups(root, pol, now=NOW, free_bytes=10**12, cache=cache)
    assert sorted(hashed) == ["backup-1", "backup-2", "backup-3"]
    cache.save()

    hashed.clear()
    again = _cache(tmp_path)
    second, _ = plan_backups(root, pol, now=NOW, free_bytes=10**12, cache=again)
    assert hashed == []  # nothing changed on disk: nothing re-read
    assert deleted(second) == deleted(first) == ["backup-2", "backup-1"]
    assert again.stats() == {"cache_hits": 3, "cache_misses": 0}

    # Rewriting a file (same size, same modification time) changes its change time.
    _rot(root / "backup-3")
    hashed.clear()
    third, skipped = plan_backups(root, pol, now=NOW, free_bytes=10**12, cache=_cache(tmp_path))
    assert hashed == ["backup-3"]  # only the changed bundle is read again, and it now fails
    assert [s["path"] for s in skipped] == ["backup-3"]
    assert deleted(third) == ["backup-1"]  # backup-2 is now the newest restorable: kept


def test_a_remembered_verification_expires(tmp_path, hashed) -> None:
    root = tmp_path / "backups"
    root.mkdir()
    make_bundle(root, 1, 1)
    pol = RetentionPolicy()
    cache = _cache(tmp_path)
    plan_backups(root, pol, now=NOW, free_bytes=10**12, cache=cache)
    cache.save()
    hashed.clear()
    plan_backups(
        root, pol, now=NOW, free_bytes=10**12, cache=_cache(tmp_path, NOW + timedelta(hours=1))
    )
    assert hashed == []
    plan_backups(
        root, pol, now=NOW, free_bytes=10**12, cache=_cache(tmp_path, NOW + timedelta(hours=25))
    )
    assert hashed == ["backup-1"]


def test_a_damaged_cache_file_only_means_hashing_again(tmp_path, hashed) -> None:
    root = tmp_path / "backups"
    root.mkdir()
    make_bundle(root, 1, 1)
    (tmp_path / "cache.json").write_text("{not json")
    plan_backups(root, RetentionPolicy(), now=NOW, free_bytes=10**12, cache=_cache(tmp_path))
    assert hashed == ["backup-1"]


def test_the_deletion_guard_never_reads_the_cache(tmp_path, hashed) -> None:
    root = tmp_path / "backups"
    root.mkdir()
    for n, age in ((1, 90), (2, 1)):
        make_bundle(root, n, age)
    pol = RetentionPolicy(backup_keep_last=1, backup_max_age_days=30)
    cache = _cache(tmp_path)
    result, _ = plan_backups(root, pol, now=NOW, free_bytes=10**12, cache=cache)
    hashed.clear()
    reverify_kept(root, result)
    assert hashed == ["backup-2"]  # re-hashed although the cache remembers it


def test_verify_sweep_remembers_and_full_rehashes(tmp_path, hashed) -> None:
    state = tmp_path / "state"
    root = tmp_path / "backups"
    state.mkdir()
    root.mkdir()
    for n, age in ((1, 9), (2, 1)):
        make_bundle(root, n, age)
    (state / POLICY_FILE).write_text(json.dumps({"backup_root": str(root)}))
    first = storage_retention.verify(state)
    assert first["restorable"] == 2 and first["cache_misses"] == 2
    hashed.clear()
    second = storage_retention.verify(state)
    assert second["restorable"] == 2 and second["cache_hits"] == 2 and hashed == []
    full = storage_retention.verify(state, full=True)
    assert full["full"] is True and sorted(hashed) == ["backup-1", "backup-2"]
    # the cache lives beside the receipts but is not one: status still reads them all
    from tessera_control.storage_retention_status import retention_status

    assert retention_status(state)["unreadable_receipts"] == 0


# -- backups-only plan ---------------------------------------------------------------------


def _fake_artifact() -> Candidate:
    return Candidate(
        kind="artifact",
        ref="a" * 32,
        path="objects/aa",
        size_bytes=10,
        sha256="b" * 64,
        created_at=NOW.isoformat(),
        decision="delete",
        reasons=["max_age"],
        project_id="p",
    )


def test_the_backups_only_plan_never_lists_an_artifact(tmp_path, monkeypatch) -> None:
    from tessera_control import storage_retention_artifacts, storage_retention_test_scratch

    state = tmp_path / "state"
    root = tmp_path / "backups"
    state.mkdir()
    root.mkdir()
    for n, age in ((1, 90), (2, 1)):
        make_bundle(root, n, age)
    (state / POLICY_FILE).write_text(
        json.dumps(
            {
                "backup_root": str(root),
                "backup_max_age_days": 30,
                "artifact_max_age_days": 1,
                "reclaim_orphaned_large_artifacts": True,
                "reclaim_test_scratch": True,
                "test_scratch_root": str(tmp_path / ".pytest-tmp"),
            }
        )
    )
    walked: list[str] = []
    monkeypatch.setattr(
        storage_retention_artifacts,
        "list_artifact_candidates",
        lambda *a, **k: (walked.append("artifacts"), ([_fake_artifact()], []))[1],
    )
    monkeypatch.setattr(
        storage_retention_test_scratch,
        "plan_test_scratch",
        lambda *a, **k: (walked.append("scratch"), ([], []))[1],
    )
    from tessera_control import storage_retention_large

    monkeypatch.setattr(
        storage_retention_large,
        "list_large_candidates",
        lambda *a, **k: (walked.append("large"), ([], []))[1],
    )
    only = storage_retention.run(
        state, mode="dry_run", trigger="manual", now=NOW, backups_only=True
    )
    assert walked == []
    kinds = {c["kind"] for c in only["plan"]["candidates"]}
    assert kinds == {"backup"} and only["scope"] == "backups"
    everything = storage_retention.run(state, mode="dry_run", trigger="manual", now=NOW)
    assert "artifact" in {c["kind"] for c in everything["plan"]["candidates"]}
    assert only["plan_digest"] != everything["plan_digest"]
    # an apply must carry the same option as its plan: the full plan's digest is refused here
    with pytest.raises(storage_retention.RetentionError):
        storage_retention.run(
            state,
            mode="apply",
            trigger="manual",
            now=NOW,
            backups_only=True,
            expect_plan_digest=everything["plan_digest"],
        )
    done = storage_retention.run(
        state,
        mode="apply",
        trigger="manual",
        now=NOW,
        backups_only=True,
        expect_plan_digest=only["plan_digest"],
    )
    assert [d["kind"] for d in done["deleted"]] == ["backup"]
    assert sorted(p.name for p in root.iterdir()) == ["backup-2"]


# -- keep floor per series -----------------------------------------------------------------


def _named(root: Path, n: int, age: float, name: str) -> Path:
    bundle = make_bundle(root, n, age)
    return bundle.rename(root / name)


def test_extra_state_backups_never_take_a_control_database_slot(tmp_path) -> None:
    root = tmp_path
    names = []
    for n, (series, age) in enumerate(
        [("", 90), ("extra0-", 90), ("", 60), ("extra0-", 60), ("", 40), ("extra0-", 40)], 1
    ):
        stamp = (NOW - timedelta(days=age)).strftime("%Y%m%dT%H%M%SZ")
        names.append(
            _named(root, n, age + (0.001 if series else 0), f"backup-{series}{stamp}").name
        )
    assert {series_of(n) for n in names} == {"control", "extra0"}
    from tessera_control.storage_retention_backups import list_backups

    entries, _ = list_backups(root)
    result = select_backups(
        entries, RetentionPolicy(backup_keep_last=2, backup_max_age_days=30), now=NOW, free_bytes=1
    )
    kept = sorted(c.path for c in result if c.decision == "keep")
    # two of each series, not the two newest overall (an extra and a control backup)
    assert sorted(series_of(n) for n in kept) == ["control", "control", "extra0", "extra0"]
    assert sorted(series_of(n) for n in deleted(result)) == ["control", "extra0"]


def test_disk_pressure_never_takes_a_series_floor(tmp_path) -> None:
    for n, (name, age) in enumerate(
        [("backup-20260101T000000Z", 150), ("backup-extra0-20260101T000000Z", 150)], 1
    ):
        _named(tmp_path, n, age, name)
    from tessera_control.storage_retention_backups import list_backups

    entries, _ = list_backups(tmp_path)
    result = select_backups(
        entries,
        RetentionPolicy(backup_keep_last=1, disk_free_min_bytes=10**15),
        now=NOW,
        free_bytes=0,
    )
    assert deleted(result) == []


# -- removing unrestorable backups ---------------------------------------------------------


def _state(tmp_path: Path, restorable: int) -> tuple[Path, Path]:
    state = tmp_path / "state"
    root = tmp_path / "backups"
    state.mkdir()
    root.mkdir()
    for n in range(1, restorable + 1):
        make_bundle(root, n, n)
    rotten = make_bundle(root, 50, 200)
    _rot(rotten)
    rotten.rename(root / "old-rotten")  # quiet for a day as seen from LATER (two days ahead)
    (state / POLICY_FILE).write_text(json.dumps({"backup_root": str(root)}))
    return state, root


def test_the_unrestorable_flag_refuses_with_fewer_than_two_restorable(tmp_path) -> None:
    state, root = _state(tmp_path, restorable=1)
    with pytest.raises(storage_retention.RetentionError, match="at least 2 restorable"):
        storage_retention.run(
            state, mode="dry_run", trigger="manual", now=LATER, remove_unrestorable=True
        )
    with pytest.raises(storage_retention.RetentionError, match="at least 2 restorable"):
        storage_retention.run(
            state,
            mode="apply",
            trigger="manual",
            now=LATER,
            remove_unrestorable=True,
            expect_plan_digest="0" * 64,
        )
    assert (root / "old-rotten").is_dir()
    receipts = [json.loads(p.read_text()) for p in (state / "storage-retention").glob("*.json")]
    assert [r["status"] for r in receipts] == ["refused", "refused"]


def test_unrestorable_backups_are_removed_only_on_request_and_by_digest(tmp_path) -> None:
    state, root = _state(tmp_path, restorable=2)
    (root / "no-manifest-yet").mkdir()  # something may still be writing it: never listed
    plain = storage_retention.run(state, mode="dry_run", trigger="manual", now=LATER)
    assert all(c["kind"] == "backup" for c in plain["plan"]["candidates"])
    listed = storage_retention.run(
        state, mode="dry_run", trigger="manual", now=LATER, remove_unrestorable=True
    )
    (removal,) = [c for c in listed["plan"]["candidates"] if c["kind"] == "unrestorable_backup"]
    assert removal["path"] == "old-rotten" and removal["reasons"][0] == "unrestorable"
    assert listed["plan_digest"] != plain["plan_digest"]
    # the digest of the flagged plan is refused without the flag, and vice versa
    with pytest.raises(storage_retention.RetentionError):
        storage_retention.run(
            state,
            mode="apply",
            trigger="manual",
            now=LATER,
            expect_plan_digest=listed["plan_digest"],
        )
    with pytest.raises(storage_retention.RetentionError):
        storage_retention.run(
            state,
            mode="apply",
            trigger="manual",
            now=LATER,
            remove_unrestorable=True,
            expect_plan_digest=plain["plan_digest"],
        )
    with pytest.raises(storage_retention.RetentionError, match="manual"):
        storage_retention.run(
            state, mode="dry_run", trigger="agent", now=LATER, remove_unrestorable=True
        )
    assert (root / "old-rotten").is_dir()
    done = storage_retention.run(
        state,
        mode="apply",
        trigger="manual",
        now=LATER,
        remove_unrestorable=True,
        expect_plan_digest=listed["plan_digest"],
    )
    assert done["status"] == "complete" and done["remove_unrestorable"] is True
    assert [d["path"] for d in done["deleted"]] == ["old-rotten"]
    assert sorted(p.name for p in root.iterdir()) == ["backup-1", "backup-2", "no-manifest-yet"]


def test_a_recently_changed_unrestorable_backup_is_not_listed(tmp_path) -> None:
    state, root = _state(tmp_path, restorable=2)
    listed = storage_retention.run(
        state, mode="dry_run", trigger="manual", now=datetime.now(UTC), remove_unrestorable=True
    )
    assert not [c for c in listed["plan"]["candidates"] if c["kind"] == "unrestorable_backup"]


def test_an_extra_state_backup_is_never_listed_as_unrestorable(tmp_path) -> None:
    state, root = _state(tmp_path, restorable=2)
    (root / "old-rotten").rename(root / "backup-extra0-20250101T000000Z")
    listed = storage_retention.run(
        state, mode="dry_run", trigger="manual", now=LATER, remove_unrestorable=True
    )
    assert not [c for c in listed["plan"]["candidates"] if c["kind"] == "unrestorable_backup"]


def test_apply_refuses_when_a_kept_backup_rotted_after_the_plan(tmp_path) -> None:
    state, root = _state(tmp_path, restorable=2)
    listed = storage_retention.run(
        state, mode="dry_run", trigger="manual", now=LATER, remove_unrestorable=True
    )
    _rot(root / "backup-1")
    with pytest.raises(storage_retention.RetentionError):
        storage_retention.run(
            state,
            mode="apply",
            trigger="manual",
            now=LATER,
            remove_unrestorable=True,
            expect_plan_digest=listed["plan_digest"],
        )
    assert (root / "old-rotten").is_dir()


def test_the_removal_guard_rehashes_two_kept_backups(tmp_path, hashed) -> None:
    root = tmp_path
    for n in (1, 2):
        make_bundle(root, n, n)
    pol = RetentionPolicy()
    result, _ = plan_backups(
        root,
        pol,
        now=NOW,
        free_bytes=10**12,
        cache=_cache(tmp_path / "c"),
        min_restorable_main=2,
    )
    hashed.clear()
    require_restorable_main(root, result, 2)
    assert sorted(hashed) == ["backup-1", "backup-2"]
    _rot(root / "backup-2")
    with pytest.raises(BackupRetentionError, match="fewer than 2"):
        require_restorable_main(root, result, 2)


def test_a_changed_unrestorable_backup_is_not_removed(tmp_path) -> None:
    state, root = _state(tmp_path, restorable=2)
    listed = storage_retention.run(
        state, mode="dry_run", trigger="manual", now=LATER, remove_unrestorable=True
    )
    (root / "old-rotten" / "late.bin").write_bytes(b"x")
    with pytest.raises(storage_retention.RetentionError):  # the plan digest no longer matches
        storage_retention.run(
            state,
            mode="apply",
            trigger="manual",
            now=LATER,
            remove_unrestorable=True,
            expect_plan_digest=listed["plan_digest"],
        )
    assert (root / "old-rotten").is_dir()


def test_cli_options(tmp_path, capsys) -> None:
    state, root = _state(tmp_path, restorable=1)
    assert cli.main(["retention", "plan", "--state-dir", str(state), "--full"]) == 2
    assert (
        cli.main(["retention", "verify", "--state-dir", str(state), "--remove-unrestorable"]) == 2
    )
    assert cli.main(["retention", "plan", "--state-dir", str(state), "--backups-only"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["scope"] == "backups"
    assert cli.main(["retention", "plan", "--state-dir", str(state), "--remove-unrestorable"]) == 1
    assert "at least 2 restorable" in capsys.readouterr().err
    assert cli.main(["retention", "verify", "--state-dir", str(state), "--full"]) == 0


# -- review round 1: only content failures are removable -----------------------------------


def _unrestorable(listed: dict) -> list[str]:
    return [c["path"] for c in listed["plan"]["candidates"] if c["kind"] == "unrestorable_backup"]


def _flagged_plan(state: Path) -> dict:
    return storage_retention.run(
        state, mode="dry_run", trigger="manual", now=LATER, remove_unrestorable=True
    )


def test_an_older_schema_backup_is_never_removed(tmp_path) -> None:
    from tessera_control.migrations import LATEST_SCHEMA_VERSION
    from tessera_control.storage_retention_status import retention_status

    state, root = _state(tmp_path, restorable=2)
    older = make_bundle(root, 60, 300)
    manifest = json.loads((older / "manifest.json").read_text())
    manifest["schema_version"] = LATEST_SCHEMA_VERSION - 1
    (older / "manifest.json").write_text(json.dumps(manifest))
    listed = _flagged_plan(state)
    assert _unrestorable(listed) == ["old-rotten"]  # the corrupt one only
    (reason,) = [s["reason"] for s in listed["plan"]["skipped"] if s["path"] == "backup-60"]
    assert "schema mismatch (not corruption)" in reason
    swept = storage_retention.verify(state, now=LATER)
    assert [s["path"] for s in swept["schema_mismatch"]] == ["backup-60"]
    assert [s["path"] for s in swept["unrestorable"]] == ["old-rotten"]
    assert retention_status(state)["backups"]["schema_mismatch"] == 1


def test_a_corrupt_backup_names_the_actual_cause(tmp_path) -> None:
    state, _root = _state(tmp_path, restorable=2)
    (candidate,) = [
        c for c in _flagged_plan(state)["plan"]["candidates"] if c["kind"] == "unrestorable_backup"
    ]
    assert candidate["reasons"] == [
        "unrestorable",
        "restore would reject it: Backup changed while it was being verified.",
    ]


@pytest.mark.parametrize(
    ("message", "cause", "category"),
    [
        ("Backup changed while it was being verified.", None, "content"),
        ("Backup database integrity validation failed.", None, "content"),
        ("Recovery artifact object checksum does not match its declaration.", None, "content"),
        ("Recovery artifact object is missing or unsafe.", FileNotFoundError(), "content"),
        ("Recovery artifact object is missing or unsafe.", PermissionError(), "unknown"),
        ("Backup manifest is invalid.", ValueError(), "content"),
        ("Backup manifest is invalid.", PermissionError(), "unknown"),
        ("Backup manifest is invalid.", None, "unknown"),  # a format or key set it does not know
        ("Backup database validation failed.", __import__("sqlite3").DatabaseError(), "content"),
        (
            "Backup database validation failed.",
            __import__("sqlite3").OperationalError("database is locked"),
            "unknown",
        ),
        ("Backup schema does not match supported control tables.", None, "schema"),
        ("Backup database schema or recovery state is unsupported.", None, "schema"),
        ("Recovery operation exceeded its time limit.", None, "unknown"),
        ("Backup contains unsupported files.", None, "unknown"),
    ],
)
def test_restore_refusals_are_classified(message, cause, category) -> None:
    from tessera_control.storage_retention_backups import _restore_refusal
    from tessera_control.store import StoreError

    error = StoreError(message)
    error.__cause__ = cause
    classified = _restore_refusal(error)
    assert classified.category == category
    assert message[:40] in str(classified)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-0 file")
def test_a_permission_denied_backup_is_never_removed(tmp_path) -> None:
    state, root = _state(tmp_path, restorable=2)
    locked = make_bundle(root, 60, 300)
    (locked / "snapshot.sqlite3").chmod(0)
    try:
        listed = _flagged_plan(state)
        assert _unrestorable(listed) == ["old-rotten"]
        assert locked.is_dir()
    finally:
        (locked / "snapshot.sqlite3").chmod(0o600)


def test_a_symlink_or_non_direct_child_is_never_removed(tmp_path) -> None:
    from dataclasses import replace

    from tessera_control.storage_retention_backups import delete_unrestorable

    state, root = _state(tmp_path, restorable=2)
    (root / "alias").symlink_to(root / "old-rotten", target_is_directory=True)
    listed = _flagged_plan(state)
    assert _unrestorable(listed) == ["old-rotten"]
    (raw,) = [c for c in listed["plan"]["candidates"] if c["kind"] == "unrestorable_backup"]
    candidate = Candidate(**raw)
    for path in ("alias", "../backups/old-rotten", "x/old-rotten", "..", ""):
        with pytest.raises(BackupRetentionError):
            delete_unrestorable(root, replace(candidate, ref=path, path=path), now=LATER)
    assert (root / "old-rotten").is_dir() and (root / "alias").is_symlink()


def test_delete_rechecks_the_fingerprint_itself(tmp_path, monkeypatch) -> None:
    from tessera_control import storage_retention_backups as backups

    state, root = _state(tmp_path, restorable=2)
    (raw,) = [
        c for c in _flagged_plan(state)["plan"]["candidates"] if c["kind"] == "unrestorable_backup"
    ]
    candidate = Candidate(**raw)
    # Changed content that is still corrupt and still quiet as seen from LATER: only the
    # fingerprint check can refuse it.
    snapshot = root / "old-rotten" / "snapshot.sqlite3"
    data = bytearray(snapshot.read_bytes())
    data[len(data) // 3] ^= 0xFF  # a different byte than the first rot: still corrupt
    snapshot.write_bytes(bytes(data))
    assert backups._unrestorable_verdict(root, "old-rotten", LATER) is not None
    with pytest.raises(BackupRetentionError, match="changed since planning"):
        backups.delete_unrestorable(root, candidate, now=LATER)
    assert (root / "old-rotten").is_dir()

    # A change between the verdict and the removal is caught by the second check.
    fresh = Candidate(**{**raw, "sha256": backups.fingerprint(root / "old-rotten")})
    real = backups._unrestorable_verdict

    def changing(*args, **kwargs):
        verdict = real(*args, **kwargs)
        (root / "old-rotten" / "late.bin").write_bytes(b"x")
        return verdict

    monkeypatch.setattr(backups, "_unrestorable_verdict", changing)
    with pytest.raises(BackupRetentionError, match="changed since planning"):
        backups.delete_unrestorable(root, fresh, now=LATER)
    assert (root / "old-rotten").is_dir()


def test_copies_of_one_backup_count_once_toward_two_restorable(tmp_path) -> None:
    state, root = _state(tmp_path, restorable=1)
    shutil.copytree(root / "backup-1", root / "backup-1-copy")
    with pytest.raises(storage_retention.RetentionError, match="at least 2 restorable"):
        _flagged_plan(state)
    with pytest.raises(BackupRetentionError, match="fewer than 2"):
        require_restorable_main(
            root,
            [
                Candidate("backup", f"{1:032x}", name, 1, "0" * 64, NOW.isoformat(), "keep")
                for name in ("backup-1", "backup-1-copy")
            ],
            2,
        )
    assert (root / "old-rotten").is_dir()


# -- review round 1: the digest binds the options and the policy ----------------------------


def test_the_digest_binds_the_options_and_the_policy(tmp_path) -> None:
    state, root = _state(tmp_path, restorable=2)
    (state / POLICY_FILE).write_text(
        json.dumps({"backup_root": str(root), "backup_max_age_days": 1})
    )
    only = storage_retention.run(state, mode="dry_run", trigger="manual", backups_only=True)
    full = storage_retention.run(state, mode="dry_run", trigger="manual")
    # the same deletions (backups only either way), yet different digests
    assert [c["ref"] for c in only["plan"]["candidates"] if c["decision"] == "delete"] == [
        c["ref"] for c in full["plan"]["candidates"] if c["decision"] == "delete"
    ]
    assert only["plan_digest"] != full["plan_digest"]
    with pytest.raises(storage_retention.RetentionError, match="plan changed"):
        storage_retention.run(
            state, mode="apply", trigger="manual", expect_plan_digest=only["plan_digest"]
        )
    (state / POLICY_FILE).write_text(
        json.dumps(
            {
                "backup_root": str(root),
                "backup_max_age_days": 1,
                "auto_apply": False,
                "timer_interval_seconds": 600,
            }
        )
    )
    with pytest.raises(storage_retention.RetentionError, match="plan changed"):
        storage_retention.run(
            state, mode="apply", trigger="manual", expect_plan_digest=full["plan_digest"]
        )
    assert sorted(p.name for p in root.iterdir()) == ["backup-1", "backup-2", "old-rotten"]


# -- review round 1: the cache file ------------------------------------------------------


def _cache_state(tmp_path: Path) -> tuple[Path, Path]:
    state = tmp_path / "state"
    root = tmp_path / "backups"
    state.mkdir()
    root.mkdir()
    for n, age in ((1, 90), (2, 1)):
        make_bundle(root, n, age)
    (state / POLICY_FILE).write_text(
        json.dumps({"backup_root": str(root), "backup_keep_last": 1, "backup_max_age_days": 30})
    )
    return state, root


def test_a_group_or_world_writable_cache_file_is_ignored(tmp_path, hashed) -> None:
    from tessera_control.storage_retention_models import receipt_dir

    state, _root = _cache_state(tmp_path)
    storage_retention.run(state, mode="dry_run", trigger="manual", now=NOW)
    cache_file = receipt_dir(state) / "cache" / "backup-verify.json"
    hashed.clear()
    storage_retention.run(state, mode="dry_run", trigger="manual", now=NOW)
    assert hashed == []
    cache_file.chmod(0o666)
    storage_retention.run(state, mode="dry_run", trigger="manual", now=NOW)
    assert sorted(hashed) == ["backup-1", "backup-2"]


def test_a_forged_cache_entry_cannot_cause_a_deletion(tmp_path) -> None:
    from tessera_control.storage_retention_backups import STRICT, _cache_tag, _manifest
    from tessera_control.storage_retention_models import receipt_dir
    from tessera_control.storage_retention_verify_cache import fingerprint

    state, root = _cache_state(tmp_path)
    _rot(root / "backup-2")  # the newest, the only one the keep floor would keep
    forged = VerifyCache.for_state(receipt_dir(state), max_age_seconds=86_400, now=NOW)
    forged.record(
        "backup-2",
        fingerprint(root / "backup-2"),
        _manifest(root / "backup-2"),
        tag=_cache_tag(STRICT),
    )
    forged.save()
    listed = storage_retention.run(state, mode="dry_run", trigger="manual", now=NOW)
    # the forged entry fools the plan into keeping the rotten bundle and deleting the good one
    assert [c["path"] for c in listed["plan"]["candidates"] if c["decision"] == "delete"] == [
        "backup-1"
    ]
    with pytest.raises(storage_retention.RetentionError, match="no longer verifies"):
        storage_retention.run(
            state, mode="apply", trigger="manual", now=NOW, expect_plan_digest=listed["plan_digest"]
        )
    assert (root / "backup-1").is_dir()


# -- review round 2: a manifest from a newer release is not corruption -----------------------


def _newer(root: Path, change) -> Path:
    bundle = make_bundle(root, 60, 300)
    manifest = json.loads((bundle / "manifest.json").read_text())
    change(manifest)
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    return bundle


@pytest.mark.parametrize(
    "change",
    [
        lambda m: m.__setitem__("format_version", recovery.BACKUP_FORMAT_VERSION + 1),
        lambda m: m.__setitem__("added_by_a_newer_release", {"anything": 1}),
    ],
    ids=["newer-format-version", "extra-manifest-key"],
)
def test_a_newer_release_manifest_is_never_removed(tmp_path, change) -> None:
    from tessera_control.storage_retention_status import retention_status

    state, root = _state(tmp_path, restorable=2)
    newer = _newer(root, change)
    listed = _flagged_plan(state)
    assert _unrestorable(listed) == ["old-rotten"]
    (reason,) = [s["reason"] for s in listed["plan"]["skipped"] if s["path"] == "backup-60"]
    assert "schema mismatch (not corruption)" in reason
    swept = storage_retention.verify(state, now=LATER)
    assert [s["path"] for s in swept["schema_mismatch"]] == ["backup-60"]
    assert [s["path"] for s in swept["unrestorable"]] == ["old-rotten"]
    assert retention_status(state)["backups"]["schema_mismatch"] == 1
    done = storage_retention.run(
        state,
        mode="apply",
        trigger="manual",
        now=LATER,
        remove_unrestorable=True,
        expect_plan_digest=listed["plan_digest"],
    )
    assert [d["path"] for d in done["deleted"]] == ["old-rotten"]
    assert newer.is_dir()


def test_a_manifest_that_does_not_parse_is_still_removable(tmp_path) -> None:
    state, root = _state(tmp_path, restorable=2)
    garbled = make_bundle(root, 60, 300)
    (garbled / "manifest.json").write_text("{not json")
    assert sorted(_unrestorable(_flagged_plan(state))) == ["backup-60", "old-rotten"]
