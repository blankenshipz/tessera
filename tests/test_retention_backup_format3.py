"""Retention reads backup format 3 (storage references by aggregate) like formats 1 and 2."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import time
from datetime import timedelta
from pathlib import Path

import pytest
from test_recovery_artifact_bundle import _placed_object
from test_storage_backup_refs import _insert, _ref_row
from test_storage_retention_backups import NOW, make_bundle
from test_storage_retention_transition import OLD, make_old

from tessera_control import recovery, storage_retention
from tessera_control import storage_retention_backups as sb
from tessera_control import storage_retention_rollback as rollback
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.recovery import _hash_in_place
from tessera_control.storage_refs import new_ref_id
from tessera_control.storage_retention_models import POLICY_FILE, RetentionPolicy
from tessera_control.storage_retention_pressure import pressure_pass
from tessera_control.store import initialize_state

_TEMPLATES: dict[int, Path] = {}


def _template(version: int) -> Path:
    """One real bundle of the format, made by ``backup_state`` itself, once."""
    if version not in _TEMPLATES:
        scratch = Path(tempfile.mkdtemp(prefix=f"tessera-format{version}-"))
        if version == 2:
            state, _artifact, _placement = _placed_object(scratch)
        else:
            state = scratch / "state"
            initialize_state(state)
            _insert(state, [_ref_row(new_ref_id()), _ref_row(new_ref_id(), size=10)])
        manifest = recovery.backup_state(state, scratch / "bundle")
        assert manifest["format_version"] == version
        _TEMPLATES[version] = scratch / "bundle"
    return _TEMPLATES[version]


def make(root: Path, n: int, age_days: float, version: int = 3) -> Path:
    if version == 1:
        return make_bundle(root, n, age_days)
    bundle = root / f"backup-{n}"
    shutil.copytree(_template(version), bundle)
    created = (NOW - timedelta(days=age_days)).isoformat().replace("+00:00", "Z")
    rewrite(bundle, backup_id=f"{n:032x}", created_at=created)
    return bundle


def rewrite(bundle: Path, **fields) -> dict:
    path = bundle / "manifest.json"
    manifest = json.loads(path.read_text()) | fields
    path.write_text(json.dumps(manifest))
    return manifest


def make_old_refs(root: Path, n: int, age_days: float) -> Path:
    """An intact format 3 bundle a release with an older schema wrote."""
    bundle = make(root, n, age_days)
    database = bundle / "snapshot.sqlite3"
    connection = sqlite3.connect(database)
    connection.execute("UPDATE schema_meta SET schema_version=?", (OLD,))
    connection.commit()
    connection.close()
    digest, size = _hash_in_place(database, time.monotonic())
    rewrite(bundle, schema_version=OLD, sha256=digest, size=size)
    return bundle


def deletions(plan) -> list[str]:
    return sorted(c.path for c in plan if c.decision == "delete")


def pressure_state(tmp_path: Path) -> tuple[Path, Path]:
    state, root = tmp_path / "state", tmp_path / "backups"
    state.mkdir()
    root.mkdir()
    (state / POLICY_FILE).write_text(
        json.dumps(
            {
                "backup_root": str(root),
                "disk_free_min_bytes": 10**12,
                "disk_pressure_auto_apply": True,
            }
        )
    )
    return state, root


def test_every_format_is_listed_and_verified(tmp_path):
    for version in (1, 2, 3):
        make(tmp_path, version, version, version)
    entries, skipped = sb.list_backups(tmp_path)
    assert skipped == []
    assert sorted(c.path for c in entries) == ["backup-1", "backup-2", "backup-3"]
    assert sb.verify_all(tmp_path)["restorable"] == 3
    assert sb.readable_formats() == (1, 2, 3)


@pytest.mark.parametrize(
    "change",
    [
        lambda refs: {},
        lambda refs: {"unknown-kind": refs["s3-compatible-v1"]},
        lambda refs: {"s3-compatible-v1": refs["s3-compatible-v1"] | {"count": 3}},
        lambda refs: {"s3-compatible-v1": refs["s3-compatible-v1"] | {"count": "2"}},
        lambda refs: {"s3-compatible-v1": refs["s3-compatible-v1"] | {"refs_sha256": "0" * 64}},
    ],
    ids=["empty", "unknown-kind", "wrong-count", "count-type", "wrong-digest"],
)
def test_a_wrong_reference_declaration_does_not_verify(tmp_path, change):
    bundle = make(tmp_path, 1, 1)
    refs = json.loads((bundle / "manifest.json").read_text())["remote_refs"]
    rewrite(bundle, remote_refs=change(refs))
    entries, (skip,) = sb.list_backups(tmp_path)
    assert entries == [] and "restore would reject it" in skip["reason"]


def test_missing_references_and_changed_bytes_are_told_apart(tmp_path):
    keys = make(tmp_path, 1, 1)
    manifest = json.loads((keys / "manifest.json").read_text())
    del manifest["remote_refs"]
    (keys / "manifest.json").write_text(json.dumps(manifest))
    rotted = make(tmp_path, 2, 2)
    with (rotted / "snapshot.sqlite3").open("ab") as handle:
        handle.write(b"x")
    entries, skipped = sb.list_backups(tmp_path)
    reasons = {s["path"]: s["reason"] for s in skipped}
    assert entries == []
    assert "schema mismatch (not corruption)" in reasons["backup-1"]
    assert "changed while it was being verified" in reasons["backup-2"]


def test_an_unknown_format_names_every_readable_one(tmp_path):
    rewrite(make(tmp_path, 1, 1), format_version=4)
    _, (skip,) = sb.list_backups(tmp_path)
    assert "backup format 4, this release reads 1, 2 and 3" in skip["reason"]


def test_mixed_formats_share_one_floor_and_are_pruned_together(tmp_path):
    for n, version in enumerate((3, 1, 2, 3, 3), start=1):  # backup-1 is the oldest
        make(tmp_path, n, 60 - n, version)
    plan, skipped = sb.plan_backups(
        tmp_path,
        RetentionPolicy(backup_keep_last=2, backup_max_age_days=1),
        now=NOW,
        free_bytes=10**12,
        min_current_main=2,
    )
    assert skipped == [] and deletions(plan) == ["backup-1", "backup-2", "backup-3"]
    doomed = next(c for c in plan if c.path == "backup-1")
    assert sb.delete_backup(tmp_path, doomed)["path"] == "backup-1"
    assert not (tmp_path / "backup-1").exists()


def test_pressure_prunes_format_3_above_the_floor_and_not_below(tmp_path):
    state, root = pressure_state(tmp_path)
    for n in range(1, 5):
        make(root, n, 10 - n)
    result = pressure_pass(state, now=NOW, free_bytes=lambda: 10)
    assert result["status"] == "complete"
    assert sorted(p.name for p in root.iterdir()) == ["backup-3", "backup-4"]
    again = pressure_pass(state, now=NOW + timedelta(hours=1), free_bytes=lambda: 10)
    assert (again["status"], again["reason"]) == ("refused", "nothing_removable_above_floor")
    assert len(list(root.iterdir())) == 2


def test_an_older_schema_format_3_bundle_is_a_rollback_point(tmp_path):
    bundle = make_old_refs(tmp_path, 1, 5)
    manifest = sb._manifest(bundle)
    rollback.verify_older_schema(bundle, manifest, LATEST_SCHEMA_VERSION)
    wrong = {"s3-compatible-v1": manifest["remote_refs"]["s3-compatible-v1"] | {"count": 9}}
    for refs in (wrong, {"nope": 1}):
        changed = rewrite(bundle, remote_refs=refs)
        with pytest.raises(sb.BackupRetentionError, match="restore would reject it"):
            rollback.verify_older_schema(bundle, changed, LATEST_SCHEMA_VERSION)


def test_format_3_rollback_points_hold_the_transition_floor(tmp_path):
    """Right after a migration every bundle is a schema behind: the two newest full ones stay,
    whatever their format, and pressure takes only the oldest."""
    state, root = pressure_state(tmp_path)
    make_old(root, "backup-0", 50, NOW - timedelta(days=9))
    make_old_refs(root, 1, 8)
    make_old_refs(root, 2, 7)
    plan = storage_retention.build_plan(
        state,
        storage_retention.load_policy(state),
        now=NOW,
        backups_only=True,
        min_current_main=2,
        free_bytes=lambda: 10,
    )
    kept = {c.path: c.reasons for c in plan.candidates if c.decision == "keep"}
    assert kept == {"backup-1": [sb.TRANSITION], "backup-2": [sb.TRANSITION]}
    assert [c.path for c in plan.deletions()] == ["backup-0"]
