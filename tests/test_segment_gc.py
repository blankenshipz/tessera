"""Segment garbage collection in the storage retention pass: what is referenced, young or not
fully known is kept; only an apply deletes. Synthetic rows only."""

from __future__ import annotations

import json
import os
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from tessera_control import snapshot_external_files as external_files
from tessera_control import storage_retention
from tessera_control.dated_rows import CUT_MANIFEST, CutSource, DatedRowLog, NewObservation
from tessera_control.dated_rows_segments import write_segmented_cut
from tessera_control.research_data_commands import RESEARCH_DATA_REQUESTS_TABLE_SQL
from tessera_control.research_data_config import CONFIG_FILE
from tessera_control.schema_103 import create_schema_103_tables
from tessera_control.segment_store import SegmentStore
from tessera_control.storage_retention_models import POLICY_FILE, RECEIPT_DIR
from tessera_control.store import _connect, _database_path

HOUR = 3600


@pytest.fixture
def env(tmp_path):
    """A state directory with the two tables the GC reads, a data root and an empty ``cuts``."""
    state, root = tmp_path / "state", tmp_path / "data"
    state.mkdir(mode=0o700)
    (root / "cuts").mkdir(parents=True)
    config = state / CONFIG_FILE
    config.write_text(json.dumps({"data_root": str(root)}))
    config.chmod(0o600)
    (state / POLICY_FILE).write_text("{}")
    with closing(_connect(_database_path(state))) as db:
        db.execute("PRAGMA foreign_keys=OFF")  # only these tables exist
        with db:
            create_schema_103_tables(db)
            db.execute(RESEARCH_DATA_REQUESTS_TABLE_SQL)
    return SimpleNamespace(state=state, root=root, store=SegmentStore(root))


def put(env, data: bytes, *, age: float = 2 * HOUR):
    path = env.store.path(env.store.put(data).sha256)
    os.utime(path, (time.time() - age,) * 2)
    return path


def write_cut(env, name="dreq_1"):
    """A real segmented cut; returns its manifest path and its (old) segment files."""
    log = DatedRowLog(env.root / "logs" / "tests.batch" / "rows.jsonl", use_index=False)
    log.append(
        [
            NewObservation(
                entity="a",
                field="close",
                event_time="2026-01-02T21:00:00Z",
                known_at="2026-01-02T22:00:00Z",
                source="tests.batch",
                payload_sha256="a" * 64,
                value=1,
            )
        ],
        recorded_at="2026-03-01T00:00:00Z",
    )
    directory = env.root / "cuts" / name
    manifest = write_segmented_cut(
        log,
        directory,
        store=env.store,
        as_of="2026-02-20T00:00:00Z",
        sources=[CutSource("tests.batch", "synthetic", "source")],
    )
    paths = [env.store.path(segment["sha256"]) for segment in manifest["segments"]]
    assert paths
    for path in paths:
        os.utime(path, (time.time() - 2 * HOUR,) * 2)
    return directory / CUT_MANIFEST, paths


def dry_run(env, **options):
    return storage_retention.run(env.state, mode="dry_run", trigger="manual", **options)


def apply(env):
    policy = storage_retention.load_policy(env.state)
    digest = storage_retention.build_plan(env.state, policy).digest()
    return storage_retention.run(
        env.state, mode="apply", trigger="manual", expect_plan_digest=digest
    )


def receipts(env):
    return [json.loads(p.read_text()) for p in sorted((env.state / RECEIPT_DIR).glob("*.json"))]


def test_unreferenced_old_segment_is_listed_by_a_dry_run_and_removed_by_an_apply(env):
    path = put(env, b"orphan")
    listed = dry_run(env)["segment_gc"]
    assert listed["unreferenced"] == [{"sha256": path.name, "size_bytes": 6}]
    assert listed["deleted"] == [] and path.exists()

    receipt = apply(env)
    assert not path.exists()
    assert receipt["segment_gc"]["deleted"] == [path.name]
    assert receipt["segment_gc"]["bytes_freed"] == 6
    assert receipt["deleted"] == [] and receipt["bytes_freed"] == 0  # existing fields unchanged
    assert receipts(env)[-1]["segment_gc"] == receipt["segment_gc"]


def test_segment_named_by_an_external_row_of_any_owner_is_kept(env):
    snapshot, staged = put(env, b"snapshot"), put(env, b"staged")
    with closing(_connect(_database_path(env.state))) as db, db:
        external_files.insert(db, "snap_1", "a.jsonl", snapshot.name, 8)
        external_files.insert(db, "upload_staged", "b.jsonl", staged.name, 6)
    assert apply(env)["segment_gc"]["unreferenced"] == []
    assert snapshot.exists() and staged.exists()


def test_segment_named_only_by_a_cut_manifest_is_kept_until_the_cut_goes(env):
    manifest, paths = write_cut(env)
    orphan = put(env, b"orphan")
    assert apply(env)["segment_gc"]["deleted"] == [orphan.name]
    assert all(path.exists() for path in paths)
    manifest.unlink()
    apply(env)
    assert not any(path.exists() for path in paths)


def test_v1_manifest_and_an_unfinished_cut_name_no_segment(env):
    for name in ("dreq_1", "dreq_2"):
        (env.root / "cuts" / name).mkdir()
    (env.root / "cuts" / "dreq_1" / CUT_MANIFEST).write_text('{"version": "tessera-dated-rows-v1"}')
    path = put(env, b"orphan")
    assert apply(env)["segment_gc"]["deleted"] == [path.name]


def _not_json(env, manifest):
    manifest.write_text("{")


def _segments_missing(env, manifest):
    value = json.loads(manifest.read_text())
    value["segments"] = []  # no longer what segments_root covers
    manifest.write_text(json.dumps(value))


def _unknown_version(env, manifest):
    manifest.write_text('{"version": "tessera-dated-rows-v9"}')


def _linked_manifest(env, manifest):
    manifest.rename(env.root / "elsewhere.json")
    manifest.symlink_to(env.root / "elsewhere.json")


def _linked_cut(env, manifest):
    manifest.parent.rename(env.root / "elsewhere")
    manifest.parent.symlink_to(env.root / "elsewhere")


def _no_database(env, manifest):
    _database_path(env.state).unlink()


def _damaged_database(env, manifest):
    _database_path(env.state).write_bytes(b"not a database" * 100)


def _no_table(env, manifest):
    with closing(_connect(_database_path(env.state))) as db, db:
        db.execute("DROP TABLE snapshot_external_files")


@pytest.mark.parametrize(
    "damage",
    [
        _not_json,
        _segments_missing,
        _unknown_version,
        _linked_manifest,
        _linked_cut,
        _no_database,
        _damaged_database,
        _no_table,
    ],
)
def test_nothing_is_deleted_when_the_references_are_not_fully_known(env, damage):
    manifest, paths = write_cut(env)
    orphan = put(env, b"orphan")
    damage(env, manifest)
    assert apply(env)["segment_gc"]["status"] == "refused"
    assert orphan.exists() and all(path.exists() for path in paths)


def test_young_unreferenced_segment_is_kept(env):
    path = put(env, b"young", age=HOUR / 2)
    assert apply(env)["segment_gc"]["unreferenced"] == []
    assert path.exists()


def test_nothing_is_deleted_while_a_cut_runs(env):
    """A running cut may have reused an old segment, whose mtime stays old."""
    path = put(env, b"reused")
    with closing(_connect(_database_path(env.state))) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        with db:
            db.execute(
                "INSERT INTO research_data_requests (id, kind, connector_id, request_json, "
                "request_digest, status, org_id, created_at, created_by) "
                "VALUES ('dreq_1', 'cut', 'tests.batch', '{}', ?, 'running', 'o', 't', 'p')",
                ("a" * 64,),
            )
    assert apply(env)["segment_gc"] == {"status": "refused", "reason": "a data cut is running"}
    assert path.exists()


def test_symlinks_in_the_store_are_never_followed(env, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / ("ab" + "0" * 62)
    victim.write_bytes(b"victim")
    os.utime(victim, (time.time() - 2 * HOUR,) * 2)
    link = put(env, b"orphan")
    link.unlink()
    link.symlink_to(victim)
    assert apply(env)["segment_gc"]["unreferenced"] == [] and link.is_symlink()

    linked_prefix = env.root / "segments" / "ab"
    linked_prefix.symlink_to(outside)
    assert apply(env)["segment_gc"]["status"] == "refused"
    linked_prefix.unlink()

    path = put(env, b"second orphan")
    (env.root / "segments").rename(env.root / "moved")
    (env.root / "segments").symlink_to(env.root / "moved")
    assert apply(env)["segment_gc"]["status"] == "refused"
    assert victim.exists() and path.exists()


def test_section_is_omitted_when_nothing_ran(env):
    assert "segment_gc" not in dry_run(env)  # no segment store yet
    path = put(env, b"orphan")
    assert "segment_gc" not in dry_run(env, backups_only=True)
    (env.state / CONFIG_FILE).unlink()
    assert "segment_gc" not in dry_run(env) and path.exists()


def test_timer_collects_only_with_auto_apply(env):
    path = put(env, b"orphan")
    storage_retention.tick(env.state, None)
    assert path.exists()
    (env.state / POLICY_FILE).write_text('{"auto_apply": true}')
    storage_retention.tick(env.state, None)
    assert not path.exists()
    count = len(receipts(env))
    storage_retention.tick(env.state, None)  # nothing left: no new receipt
    assert len(receipts(env)) == count
