"""Deploy checkpoints (ADR 0297) are listed as checkpoints, never as backups, and pruned."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_backup_schedule import T0, deps, setup
from test_storage_retention_backups import NOW, make_bundle

from tessera_control import deploy_upgrade, storage_retention
from tessera_control import storage_retention_backups as sb
from tessera_control.backup_schedule import scheduled_pass
from tessera_control.storage_retention_models import POLICY_FILE, RetentionPolicy
from tessera_control.storage_retention_pressure import pressure_pass
from tessera_control.store import initialize_state


def checkpoint(root: Path, age_days: float, *, configs: bool = True, name: str = "") -> Path:
    when = NOW - timedelta(days=age_days)
    directory = root / (name or "backup-" + when.strftime("%Y%m%dT%H%M%SZ"))
    directory.mkdir(mode=0o700)
    manifest = {"kind": sb.CHECKPOINT_MANIFEST_KIND, "schema_version": 102, "bytes": 4096}
    (directory / "checkpoint-manifest.json").write_text(json.dumps(manifest))
    if configs:
        companion = root / (directory.name + "-configs")
        companion.mkdir(mode=0o700)
        (companion / "config-0.json").write_text("{}")
    return directory


def listing(root: Path) -> list[str]:
    return sorted(p.name for p in root.iterdir())


def test_a_real_checkpoint_is_listed_as_one(tmp_path):
    assert sb.CHECKPOINT_MANIFEST_NAME == deploy_upgrade.CHECKPOINT_MANIFEST
    assert sb.CHECKPOINT_MANIFEST_KIND == deploy_upgrade.CHECKPOINT_KIND
    initialize_state(tmp_path / "state")
    root = tmp_path / "backups"
    root.mkdir()
    deploy_upgrade.take_checkpoint(tmp_path / "state", root / "backup-20260501T000000Z")
    make_bundle(root, 1, 1)
    entries, skipped = sb.list_backups(root)
    assert skipped == []
    assert {c.path: c.kind for c in entries} == {
        "backup-1": "backup",
        "backup-20260501T000000Z": "checkpoint",
    }
    found = next(c for c in entries if c.kind == "checkpoint")
    assert found.created_at == "2026-05-01T00:00:00Z" and found.size_bytes > 0
    swept = sb.verify_all(root)
    assert swept["restorable"] == 1 and swept["checkpoints"] == 1


def test_a_damaged_or_mixed_checkpoint_is_skipped_and_never_removed(tmp_path):
    extra = checkpoint(tmp_path, 1)
    (extra / "notes.txt").write_text("mine")
    broken = checkpoint(tmp_path, 2, configs=False)
    (broken / "checkpoint-manifest.json").write_text("{not json")
    entries, skipped = sb.list_backups(tmp_path)
    assert entries == [] and {s["path"] for s in skipped} == {extra.name, broken.name}
    policy = SimpleNamespace(backup_keep_checkpoints=1)
    assert sb.prune_checkpoints(tmp_path, policy, apply=True) is None


def test_checkpoints_never_fill_a_floor(tmp_path):
    state, root = tmp_path / "state", tmp_path / "backups"
    state.mkdir()
    root.mkdir()
    for n in (1, 2):
        make_bundle(root, n, 10 - n)
    for age in (1, 2, 3):
        checkpoint(root, age)
    policy = {
        "backup_root": str(root),
        "disk_free_min_bytes": 10**12,
        "disk_pressure_auto_apply": True,
        "backup_keep_last": 1,
    }
    (state / POLICY_FILE).write_text(json.dumps(policy))
    before = listing(root)
    result = pressure_pass(state, now=NOW, free_bytes=lambda: 10)
    # Three newer checkpoints do not stand in for either of the two backups the floor needs.
    assert (result["status"], result["reason"]) == ("refused", "nothing_removable_above_floor")
    assert listing(root) == before
    assert result["skipped"] == [] and result["untracked_bytes"] == 0  # not "no manifest" noise
    with pytest.raises(sb.BackupRetentionError, match="fewer than 3"):
        sb.require_current_restorable(root, sb.list_backups(root)[0], 3)


def test_a_plan_reports_checkpoints_and_deletes_none(tmp_path):
    make_bundle(tmp_path, 1, 1)
    for age in range(1, 8):
        checkpoint(tmp_path, age)
    plan, skipped = sb.plan_backups(
        tmp_path, RetentionPolicy(backup_keep_last=1), now=NOW, free_bytes=10**12
    )
    assert skipped == [] and not [c for c in plan if c.decision == "delete"]
    reasons = [c.reasons for c in plan if c.kind == "checkpoint"]
    assert reasons == [["keep_checkpoints"]] * 5 + [["beyond_keep_checkpoints"]] * 2


def test_only_the_newest_stay_and_config_copies_go_with_the_rest(tmp_path):
    made = [checkpoint(tmp_path, age) for age in range(1, 9)]
    renamed = checkpoint(tmp_path, 0, name="before-the-big-change", configs=False)
    dry = sb.prune_checkpoints(tmp_path, RetentionPolicy(), apply=False)
    assert dry["would_delete"] == 3 and all(p.is_dir() for p in made)
    done = sb.prune_checkpoints(tmp_path, RetentionPolicy(), apply=True)
    assert [d["path"] for d in done["deleted"]] == [p.name for p in made[5:]]
    assert done["failed"] == [] and done["bytes_freed"] > 0
    kept = [p.name for p in made[:5]]
    assert listing(tmp_path) == sorted([*kept, *(n + "-configs" for n in kept), renamed.name])
    assert sb.prune_checkpoints(tmp_path, RetentionPolicy(), apply=True) is None
    assert sb.checkpoint_keep(SimpleNamespace(backup_keep_checkpoints=2)) == 2


def test_an_unsafe_checkpoint_is_refused_and_the_others_still_go(tmp_path):
    keep = SimpleNamespace(backup_keep_checkpoints=1)
    checkpoint(tmp_path, 1)
    odd, plain = checkpoint(tmp_path, 2), checkpoint(tmp_path, 3)
    (tmp_path / (odd.name + "-configs") / "mine.txt").write_text("keep me")
    done = sb.prune_checkpoints(tmp_path, keep, apply=True)
    assert [d["path"] for d in done["deleted"]] == [plain.name]
    assert [f["path"] for f in done["failed"]] == [odd.name]
    assert (tmp_path / (odd.name + "-configs") / "mine.txt").exists() and odd.is_dir()


def test_deletion_needs_the_listed_checkpoint(tmp_path):
    checkpoint(tmp_path, 1)
    doomed = checkpoint(tmp_path, 2)
    entries, _ = sb.list_backups(tmp_path)
    candidate = next(c for c in sb.select_checkpoints(entries, 1) if c.decision == "delete")
    manifest = doomed / "checkpoint-manifest.json"
    manifest.write_text(manifest.read_text() + " ")
    with pytest.raises(sb.BackupRetentionError, match="changed since"):
        sb.delete_checkpoint(tmp_path, candidate)
    with pytest.raises(sb.BackupRetentionError, match="not a backup candidate"):
        sb.delete_backup(tmp_path, candidate)
    assert doomed.is_dir()


@pytest.mark.parametrize("prune", [True, False])
def test_the_scheduled_pass_prunes_only_when_it_may(tmp_path, prune):
    state, root = setup(tmp_path, scheduled_backup_prune=prune)
    for age in range(1, 8):
        checkpoint(root, age)
    result = scheduled_pass(state, now=T0, deps=deps())
    assert result["status"] == "complete"
    left = [c for c in sb.list_backups(root)[0] if c.kind == "checkpoint"]
    if prune:
        assert len(result["checkpoints_pruned"]["deleted"]) == 2 and len(left) == 5
    else:
        assert "checkpoints_pruned" not in result and len(left) == 7


def test_an_apply_with_checkpoints_present_completes(tmp_path):
    state, root = tmp_path / "state", tmp_path / "backups"
    state.mkdir()
    root.mkdir()
    for n in (1, 2, 3):
        make_bundle(root, n, 40 - n)
    for age in range(1, 8):
        checkpoint(root, age)
    policy = {"backup_root": str(root), "backup_keep_last": 2, "backup_max_age_days": 1}
    (state / POLICY_FILE).write_text(json.dumps(policy))
    listed = storage_retention.run(state, mode="dry_run", trigger="manual", now=NOW)
    done = storage_retention.run(
        state, mode="apply", trigger="manual", now=NOW, expect_plan_digest=listed["plan_digest"]
    )
    assert done["status"] == "complete"
    assert [d["path"] for d in done["deleted"]] == ["backup-1"]
