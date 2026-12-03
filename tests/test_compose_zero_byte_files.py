"""Zero-byte files in chunk-stored compositions (ADR 0037, ADR 0038).

A size-0 file has no chunk plan row, so it must carry only its manifest entry through
staging, the inline chunk insert, binding, the chunk-set check and worker materialization.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from provider_trust_fixture import DERIVED, install_trust
from test_chunked_snapshots import _state, _upload
from test_execution import _grant_payload, _task, _worker
from test_snapshot_composition import _adopt, _db, _expected

import tessera_control.snapshot_composition as composition
from tessera_control import snapshot_chunks
from tessera_control.execution import ExecutionStore
from tessera_control.input_delivery import InputDeliveryStore
from tessera_control.snapshot_chunks import (
    ChunkedSnapshotStore,
    check_chunk_metadata,
    chunk_index,
    is_chunked,
    verify_chunk_content,
)
from tessera_control.snapshot_composition import SnapshotCompositionStore, composed_inventory
from tessera_control.snapshot_releases import SnapshotReleaseStore
from tessera_control.snapshots import SnapshotStore
from tessera_control.store import Conflict, canonical_digest
from tessera_control.workspace import inventory_digest
from tessera_worker import chunked_inputs
from tessera_worker.chunked_inputs import materialize_chunked_snapshot

EMPTY_SHA = hashlib.sha256(b"").hexdigest()
CODE = {"pkg/__init__.py": b"", "pkg/train.py": b"print('fine-tune')\n"}
DATA = {"blank.txt": b"", "rows.jsonl": b'{"a": 1}\n{"a": 2}\n'}


@pytest.fixture(autouse=True)
def tiny_chunks(monkeypatch):
    # Same chunk size on both sides so the worker's plan check matches the control's.
    monkeypatch.setattr(snapshot_chunks, "CHUNK_BYTES", 8)
    monkeypatch.setattr(chunked_inputs, "CHUNK_BYTES", 8)


def _source(name: str, snapshot: dict) -> dict:
    return {
        "name": name,
        "kind": "snapshot",
        "snapshot_id": snapshot["id"],
        "expected_digest": snapshot["digest"],
    }


def _compose(store, owner, project_id, key, sources, parts):
    body = {"sources": sources, "expected_snapshot_digest": _expected(parts)}
    return store.compose(owner, project_id, key, canonical_digest(body), body)


def _assert_empty_entries(state, snapshot, paths):
    entries = {e["relative_path"]: e for e in snapshot["manifest"]["entries"]}
    for path in paths:
        assert entries[path]["size"] == 0 and entries[path]["sha256"] == EMPTY_SHA
    with _db(state) as db:
        assert is_chunked(db, snapshot["id"])
        indexed = {c["relative_path"] for c in chunk_index(db, snapshot["id"])}
        assert not indexed & set(paths)  # size-0 files have no chunk rows
        # The chunk set equals the plan (no rows for size-0 files) and re-hashes clean.
        check_chunk_metadata(db, snapshot["id"], snapshot["manifest"]["entries"])
        verify_chunk_content(db, snapshot["id"], snapshot["manifest"]["entries"])


def test_empty_inline_file_with_a_chunk_stored_source_composes(tmp_path):
    """Staged path: one upload-API chunk-stored source plus an inline source with an empty
    pkg/__init__.py; the chunk-stored source has its own empty file too."""
    state, owner, project = _state(tmp_path)
    project_id = project["id"]
    data, _ = _upload(ChunkedSnapshotStore(state), owner, project_id, DATA)
    code = _adopt(state, owner, project_id, CODE, "code")
    store = SnapshotCompositionStore(state)
    status, composed = _compose(
        store,
        owner,
        project_id,
        "mixed",
        [_source("code", code), _source("data", data)],
        [("code", CODE), ("data", DATA)],
    )
    assert status == 201
    _assert_empty_entries(state, composed, ["code/pkg/__init__.py", "data/blank.txt"])
    with _db(state) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM snapshot_chunk_uploads WHERE status='uploading'"
            ).fetchone()[0]
            == 0
        )
    # Digest parity: the same bytes composed only from inline sources (the non-chunked
    # path) give the same snapshot digest and manifest.
    plain_data = _adopt(state, owner, project_id, DATA, "plain-data")
    status, plain = _compose(
        store,
        owner,
        project_id,
        "plain",
        [_source("code", code), _source("data", plain_data)],
        [("code", CODE), ("data", DATA)],
    )
    assert status == 201
    with _db(state) as db:
        assert not is_chunked(db, plain["id"])
    assert plain["digest"] == composed["digest"]
    assert plain["manifest"]["entries"] == composed["manifest"]["entries"]
    assert SnapshotStore(state).verify_snapshot(owner, composed["id"])["integrity"] == "verified"


def test_empty_file_forced_chunked_by_file_count(tmp_path, monkeypatch):
    """Unstaged chunked path: inline-only sources above MAX_SNAPSHOT_FILES."""
    state, owner, project = _state(tmp_path)
    project_id = project["id"]
    code = _adopt(state, owner, project_id, CODE, "code")
    store = SnapshotCompositionStore(state)
    _, plain = _compose(
        store, owner, project_id, "plain", [_source("code", code)], [("code", CODE)]
    )
    monkeypatch.setattr(composition, "MAX_SNAPSHOT_FILES", 1)
    status, chunked = _compose(
        store, owner, project_id, "forced", [_source("code", code)], [("code", CODE)]
    )
    assert status == 201
    _assert_empty_entries(state, chunked, ["code/pkg/__init__.py"])
    assert chunked["digest"] == plain["digest"]
    # A chunked composition holding an empty file is itself a valid staged source.
    again = {"code/pkg/__init__.py": b"", "code/pkg/train.py": CODE["pkg/train.py"]}
    status, nested = _compose(
        store, owner, project_id, "nested", [_source("again", chunked)], [("again", again)]
    )
    assert status == 201
    _assert_empty_entries(state, nested, ["again/code/pkg/__init__.py"])


def test_released_chunked_composition_materializes_the_empty_file(tmp_path):
    state, owner, project = _state(tmp_path)
    project_id = project["id"]
    worker = _worker(state, owner, project_id, "worker-token")
    # A composition is private_derived (ADR 0039); bind the worker to a local provider
    # instance that admits that class (ADR 0040), as a local-docker stage is.
    install_trust({"local-docker": (DERIVED, [worker["id"]])})
    data, _ = _upload(ChunkedSnapshotStore(state), owner, project_id, DATA)
    code = _adopt(state, owner, project_id, CODE, "code")
    status, composed = _compose(
        SnapshotCompositionStore(state),
        owner,
        project_id,
        "mixed",
        [_source("code", code), _source("data", data)],
        [("code", CODE), ("data", DATA)],
    )
    assert status == 201
    release = {
        "expected_digest": composed["digest"],
        "worker_principal_id": worker["id"],
        "classification": "private_derived",  # a composition is never public (ADR 0039)
        "permits_worker_transfer": True,
        "rationale": "Composed input with an empty file.",
        "expires_at": (datetime.now(UTC) + timedelta(minutes=30)).isoformat(),
    }
    SnapshotReleaseStore(state).release_snapshot(
        owner, composed["id"], "release", canonical_digest(release), release
    )
    task = _task(state, owner, project_id, composed["digest"], "First")
    execution = ExecutionStore(state)
    limits = {
        "expected_revision": 0,
        "currency": "USD",
        "monetary_limit_cents": 100,
        "max_concurrency": 1,
    }
    execution.configure_project_execution(
        owner, project_id, "limits", canonical_digest(limits), limits
    )
    payload = _grant_payload(task, worker, {"id": composed["id"]})
    _, grant = execution.issue_execution_grant(
        owner, project_id, "grant", canonical_digest(payload), payload
    )
    _, lease = execution.acquire_execution_lease(worker, grant["id"], "lease", "lease")
    delivery = InputDeliveryStore(state)
    request = {"expected_epoch": lease["epoch"]}
    status, bundle = delivery.deliver_inputs(
        worker, lease["id"], "in", canonical_digest(request), lease["epoch"]
    )
    assert status == 201
    snapshot = bundle["snapshot"]
    assert snapshot["delivery"] == "chunked"

    def fetch(seq: int) -> dict:
        return delivery.read_input_chunk(worker, lease["id"], seq, lease["epoch"])

    parent = tmp_path / "inputs"
    parent.mkdir(mode=0o700)
    materialized = materialize_chunked_snapshot(
        snapshot, fetch, parent, expected_snapshot_digest=composed["digest"]
    )
    root = materialized.directory
    for path in ("code/pkg/__init__.py", "data/blank.txt"):
        assert (root / path).is_file() and (root / path).stat().st_size == 0
    assert (root / "code/pkg/train.py").read_bytes() == CODE["pkg/train.py"]
    assert (root / "data/rows.jsonl").read_bytes() == DATA["rows.jsonl"]


def test_empty_manifest_artifact_keeps_its_custody_check_on_the_chunked_path(tmp_path, monkeypatch):
    """A zero-byte released artifact whose retention is no longer active is refused on the
    chunked path exactly as on the non-chunked path: its custody read is not skipped."""
    import test_artifact_manifests
    from test_artifact_custody import _released_manifest

    original = test_artifact_manifests._payload
    monkeypatch.setattr(
        test_artifact_manifests, "_payload", lambda lease, _content: original(lease, b"")
    )
    state, owner, _worker, manifest, first, second, _custody = _released_manifest(tmp_path)
    assert first["size"] == 0 and first["sha256"] == EMPTY_SHA
    project_id = manifest["project_id"]
    source = {
        "name": "up",
        "kind": "manifest",
        "manifest_id": manifest["id"],
        "expected_manifest_digest": manifest["manifest_digest"],
    }
    entries = [
        (f"up/{a['relative_path']}", a["sha256"], a["size"], "imported_unverified")
        for a in (first, second)
    ]
    body = {
        "sources": [source],
        "expected_snapshot_digest": inventory_digest(composed_inventory(entries)),
    }
    store = SnapshotCompositionStore(state)
    with _db(state) as db:
        db.execute(
            "UPDATE project_artifact_retention SET state='tombstoned' WHERE artifact_id=?",
            (first["id"],),
        )
    for key, max_files in (("plain", 1000), ("chunked", 1)):
        monkeypatch.setattr(composition, "MAX_SNAPSHOT_FILES", max_files)
        with pytest.raises(Conflict, match="no active, matching project custody"):
            store.compose(owner, project_id, key, canonical_digest(body), body)
    # With retention active again both paths compose, to the same digest.
    with _db(state) as db:
        db.execute(
            "UPDATE project_artifact_retention SET state='active' WHERE artifact_id=?",
            (first["id"],),
        )
    status, chunked = store.compose(owner, project_id, "chunked-ok", canonical_digest(body), body)
    assert status == 201
    _assert_empty_entries(state, chunked, ["up/first.txt"])
    monkeypatch.setattr(composition, "MAX_SNAPSHOT_FILES", 1000)
    status, plain = store.compose(owner, project_id, "plain-ok", canonical_digest(body), body)
    assert status == 201 and plain["digest"] == chunked["digest"]
