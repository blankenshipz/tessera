"""``read_cut_manifest``: inline and chunked manifests read alike; a listed one never reads as
absent. ``store_cut`` is shared with ``test_cut_labels_fail_closed``."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid

import pytest
from campaign_fixture import Env

from tessera_control.cut_manifest_reader import (
    MAX_CUT_MANIFEST_BYTES,
    CutManifestUnreadable,
    read_cut_manifest,
)
from tessera_control.snapshot_chunks import chunk_plan, insert_chunked_snapshot_rows
from tessera_control.store import _connect

MANIFEST = b'{"version":"tessera-dated-rows-v1","sources":[]}'
AT = "2026-12-01T00:00:00Z"


def store_cut(env, files: dict[str, bytes], *, chunked: bool, entries=None) -> str:
    """A snapshot listing ``files``, its bytes inline or in chunks. ``entries`` overrides the
    listed ``(size, sha256)`` of a path."""
    listed = [
        {
            "relative_path": path,
            "size": (entries or {}).get(path, (len(data), ""))[0],
            "sha256": (entries or {}).get(path, (0, hashlib.sha256(data).hexdigest()))[1],
            "provenance": "imported_unverified",
            "classification": "unclassified",
        }
        for path, data in sorted(files.items())
    ]
    manifest = {
        "root": "synthetic",
        "entries": listed,
        "exclusions": [],
        "total_bytes": sum(entry["size"] for entry in listed),
    }
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    ident = "snapshot_" + uuid.uuid4().hex
    scope = (ident, env.project["id"], digest)
    with _connect(env.state / "tessera.sqlite3") as db:
        if not chunked:
            db.execute(
                "INSERT INTO source_snapshots VALUES (?,?,?,?,?,?)",
                (*scope, canonical, AT, env.owner["id"]),
            )
            db.executemany(
                "INSERT INTO snapshot_files VALUES (?,?,?)",
                [(ident, path, data) for path, data in files.items()],
            )
            return ident
        insert_chunked_snapshot_rows(db, *scope, manifest, env.owner["id"], AT)
        sizes = [{"relative_path": p, "size": len(d)} for p, d in sorted(files.items())]
        for part in chunk_plan(sizes):
            data = files[part["relative_path"]][part["offset"] : part["offset"] + part["size"]]
            db.execute(
                "INSERT INTO snapshot_chunks VALUES (?,?,?,?,?,?,?)",
                (ident, *part.values(), hashlib.sha256(data).hexdigest(), data),
            )
    return ident


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


@pytest.fixture
def db(env):
    connection = _connect(env.state / "tessera.sqlite3")
    yield connection
    connection.close()


def test_inline_and_chunked_manifests_return_identical_bytes(env, db, monkeypatch):
    from tessera_control import snapshot_chunks

    monkeypatch.setattr(snapshot_chunks, "CHUNK_BYTES", 16)  # the manifest spans chunks
    files = {"dated-rows.json": MANIFEST, "aaa.bin": b"x" * 40, "cut/dated-rows.json": b"{}"}
    for chunked in (False, True):
        snapshot = store_cut(env, files, chunked=chunked)
        assert read_cut_manifest(db, snapshot) == MANIFEST
        assert read_cut_manifest(db, snapshot, "cut/dated-rows.json") == b"{}"


def test_a_connection_without_a_row_factory_reads_a_chunked_manifest(env, db):
    snapshot = store_cut(env, {"dated-rows.json": MANIFEST}, chunked=True)
    db.row_factory = None
    assert read_cut_manifest(db, snapshot) == MANIFEST
    assert db.row_factory is None


@pytest.mark.parametrize("chunked", [False, True])
def test_a_snapshot_that_lists_no_manifest_returns_none(env, db, chunked):
    snapshot = store_cut(env, {"prices.csv": b"x"}, chunked=chunked)
    assert read_cut_manifest(db, snapshot) is None


@pytest.mark.parametrize("chunked", [False, True])
def test_listed_but_missing_raises(env, db, chunked):
    snapshot = store_cut(env, {"dated-rows.json": MANIFEST}, chunked=chunked)
    db.execute("DELETE FROM snapshot_files WHERE snapshot_id=?", (snapshot,))
    db.execute("DELETE FROM snapshot_chunks WHERE owner_id=?", (snapshot,))
    with pytest.raises(CutManifestUnreadable) as refused:
        read_cut_manifest(db, snapshot)
    assert refused.value.inventory is False


def test_a_flipped_chunk_raises(env, db):
    snapshot = store_cut(env, {"dated-rows.json": MANIFEST}, chunked=True)
    db.execute(
        "UPDATE snapshot_chunks SET content=? WHERE owner_id=?",
        (b"[" + MANIFEST[1:], snapshot),
    )
    with pytest.raises(CutManifestUnreadable, match="integrity"):
        read_cut_manifest(db, snapshot)


@pytest.mark.parametrize("chunked", [False, True])
@pytest.mark.parametrize(
    "entry",
    [(len(MANIFEST), "0" * 64), (len(MANIFEST) + 1, hashlib.sha256(MANIFEST).hexdigest())],
    ids=["sha256", "size"],
)
def test_a_wrong_inventory_entry_raises(env, db, chunked, entry):
    snapshot = store_cut(
        env, {"dated-rows.json": MANIFEST}, chunked=chunked, entries={"dated-rows.json": entry}
    )
    with pytest.raises(CutManifestUnreadable):
        read_cut_manifest(db, snapshot)


@pytest.mark.parametrize("chunked", [False, True])
def test_the_bound_is_four_mib(env, db, chunked):
    at_bound, over = b" " * MAX_CUT_MANIFEST_BYTES, b" " * (MAX_CUT_MANIFEST_BYTES + 1)
    fits = store_cut(env, {"dated-rows.json": at_bound}, chunked=chunked)
    assert read_cut_manifest(db, fits) == at_bound
    with pytest.raises(CutManifestUnreadable, match="4 MiB"):
        read_cut_manifest(db, store_cut(env, {"dated-rows.json": over}, chunked=chunked))


@pytest.mark.parametrize(
    "inventory", ["not json", "[]", '{"entries": 1}', '{"entries": [{"relative_path": "x"}, 7]}']
)
def test_an_unreadable_inventory_raises(env, db, inventory):
    snapshot = store_cut(env, {"dated-rows.json": MANIFEST}, chunked=False)
    db.execute("UPDATE source_snapshots SET manifest_json=? WHERE id=?", (inventory, snapshot))
    with pytest.raises(CutManifestUnreadable) as refused:
        read_cut_manifest(db, snapshot)
    assert refused.value.inventory is True
    with pytest.raises(CutManifestUnreadable):
        read_cut_manifest(db, "snapshot_unknown")


def test_an_unlisted_inline_manifest_is_returned_not_hidden(env, db):
    snapshot = store_cut(env, {"prices.csv": b"x"}, chunked=False)
    db.execute("INSERT INTO snapshot_files VALUES (?, 'dated-rows.json', ?)", (snapshot, MANIFEST))
    assert read_cut_manifest(db, snapshot) == MANIFEST


def test_a_locked_database_is_transient_not_unreadable(env, db):
    """A placement records an unreadable licence as a permanent refusal; a lock is a retry."""
    snapshot = store_cut(env, {"dated-rows.json": MANIFEST}, chunked=False)
    db.execute("PRAGMA journal_mode=DELETE")
    db.execute("PRAGMA locking_mode=NORMAL")
    db.execute("BEGIN EXCLUSIVE")
    other = sqlite3.connect(env.state / "tessera.sqlite3", timeout=0)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            read_cut_manifest(other, snapshot)
    finally:
        other.close()
        db.execute("ROLLBACK")
