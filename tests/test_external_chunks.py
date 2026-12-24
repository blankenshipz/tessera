"""External snapshot files: chunk rows whose bytes live in a content-addressed segment (S15)."""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_chunked_snapshots import _begin, _expire, _inventory, _state, _upload

from tessera_control import (
    large_artifacts,
    salad_workload_admission,
    snapshot_chunks,
    snapshot_composition,
)
from tessera_control import snapshot_external_files as external_files
from tessera_control.large_artifacts import (
    LargeArtifactStore,
    PutLargeChunk,
    verify_artifact_bytes,
)
from tessera_control.research_data_config import CONFIG_FILE, write_private
from tessera_control.salad_workload_admission import _staged_file
from tessera_control.snapshot_chunks import (
    ChunkedSnapshotStore,
    check_chunk_metadata,
    chunk_plan,
    collect_expired_uploads,
    read_chunk,
    verify_chunk_content,
)
from tessera_control.snapshots import SnapshotStore
from tessera_control.store import Conflict, NotFound, _connect

CHUNK = 8
BIG = bytes(range(20))  # chunks of 8, 8 and 4 bytes: seq 0 to 2
SMALL = b"inline!"  # seq 3
FILES = {"big.bin": BIG, "small.txt": SMALL}
SHA_A, SHA_B = "a" * 64, "b" * 64


@pytest.fixture(autouse=True)
def tiny_chunks(monkeypatch):
    monkeypatch.setattr(snapshot_chunks, "CHUNK_BYTES", CHUNK)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_segment(root: Path, data: bytes) -> Path:
    path = external_files.external_file_path(root, sha(data))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def externalize(db, root: Path, owner_id: str, path: str, data: bytes) -> Path:
    """Move one uploaded file's bytes out of SQLite into its segment."""
    segment = write_segment(root, data)
    db.execute(
        "UPDATE snapshot_chunks SET content=x'' WHERE owner_id=? AND relative_path=?",
        (owner_id, path),
    )
    external_files.insert(db, owner_id, path, sha(data), len(data))
    return segment


def add_external(db, root: Path, owner_id: str, path: str, data: bytes) -> Path:
    """An owner holding one external file, written straight to the tables."""
    for item in chunk_plan([{"relative_path": path, "size": len(data)}]):
        part = data[item["offset"] : item["offset"] + item["size"]]
        db.execute(
            "INSERT INTO snapshot_chunks VALUES (?, ?, ?, ?, ?, ?, x'')",
            (owner_id, item["seq"], path, item["offset"], item["size"], sha(part)),
        )
    external_files.insert(db, owner_id, path, sha(data), len(data))
    return write_segment(root, data)


def make_cut(tmp_path: Path) -> SimpleNamespace:
    """A completed snapshot of ``FILES`` whose ``big.bin`` is external, and a configured root."""
    state, owner, project = _state(tmp_path)
    root = tmp_path / "data"
    root.mkdir()
    write_private(state / CONFIG_FILE, json.dumps({"data_root": str(root)}))
    snapshot, _ = _upload(ChunkedSnapshotStore(state), owner, project["id"], FILES, "cut")
    database = state / "tessera.sqlite3"
    with closing(_connect(database)) as db:
        segment = externalize(db, root, snapshot["id"], "big.bin", BIG)
    return SimpleNamespace(
        state=state,
        owner=owner,
        project_id=project["id"],
        root=root,
        database=database,
        snapshot=snapshot,
        id=snapshot["id"],
        entries=_inventory(FILES)[0]["entries"],
        segment=segment,
    )


@pytest.fixture
def cut(tmp_path):
    return make_cut(tmp_path)


@pytest.fixture
def db(cut):
    with closing(_connect(cut.database)) as connection:
        yield connection


def replace_row(db, owner_id: str, path: str, file_sha256: str, size: int) -> None:
    db.execute(
        "DELETE FROM snapshot_external_files WHERE owner_id=? AND relative_path=?", (owner_id, path)
    )
    external_files.insert(db, owner_id, path, file_sha256, size)


# -- rows and layout ------------------------------------------------------------------------


def test_row_helpers(db):
    external_files.insert(db, "own1", "b", SHA_A, 3)
    external_files.insert(db, "own1", "a", SHA_B, 5)
    external_files.insert(db, "own2", "c", SHA_A, 3)
    first = external_files.ExternalFile("own1", "b", SHA_A, 3)
    assert external_files.for_file(db, "own1", "b") == first
    assert external_files.for_file(db, "own1", "missing") is None
    owned = external_files.for_owner(db, "own1")
    assert list(owned) == ["a", "b"] and owned["b"] == first
    assert external_files.references(db, SHA_A) == [
        first,
        external_files.ExternalFile("own2", "c", SHA_A, 3),
    ]
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        db.execute("UPDATE snapshot_external_files SET owner_id='x' WHERE owner_id='own1'")
    assert external_files.delete_for_owner(db, "own1") == 2
    assert external_files.for_owner(db, "own1") == {}
    assert [r.owner_id for r in external_files.references(db, SHA_A)] == ["own2"]


@pytest.mark.parametrize(
    ("path", "digest", "size"),
    [("a", "A" * 64, 1), ("a", SHA_A, 0), ("", SHA_A, 1), ("p" * 1025, SHA_A, 1)],
)
def test_insert_refuses_invalid_rows(db, path, digest, size):
    with pytest.raises(Conflict):
        external_files.insert(db, "own", path, digest, size)
    assert external_files.for_owner(db, "own") == {}


def test_the_segment_layout_is_frozen():
    digest = "ab" + "0" * 62
    assert external_files.external_file_path(Path("/data"), digest) == Path(
        f"/data/segments/ab/{digest}"
    )


@pytest.mark.parametrize(
    "digest", ["", "a" * 63, "a" * 65, "A" * 64, "g" * 64, "../" + "a" * 61, SHA_A + "\n", None]
)
def test_an_invalid_digest_never_becomes_a_path(digest):
    with pytest.raises(Conflict, match="sha256"):
        external_files.external_file_path(Path("/data"), digest)


# -- read_chunk -----------------------------------------------------------------------------


@pytest.mark.parametrize("explicit", [True, False])
def test_read_chunk_reads_every_external_chunk(cut, db, explicit):
    """The root is passed in, or found in research-data.json beside the database."""
    data_root = cut.root if explicit else None
    content = b""
    for seq in range(3):
        meta, part = read_chunk(db, cut.id, seq, data_root=data_root)
        assert meta == {
            "seq": seq,
            "relative_path": "big.bin",
            "offset": len(content),
            "size": len(part),
            "sha256": sha(part),
        }
        content += part
    assert content == BIG
    assert read_chunk(db, cut.id, 3, data_root=data_root)[1] == SMALL
    with pytest.raises(NotFound):
        read_chunk(db, cut.id, 4, data_root=data_root)


def test_read_chunk_works_without_a_row_factory(cut, db):
    db.row_factory = None
    assert read_chunk(db, cut.id, 0)[1] == BIG[:CHUNK]


@pytest.mark.parametrize("config", [None, "{", '{"data_root": "relative"}'])
def test_an_unresolvable_data_root_is_refused(cut, db, config):
    (cut.state / CONFIG_FILE).unlink()
    if config is not None:
        write_private(cut.state / CONFIG_FILE, config)
    with pytest.raises(Conflict, match="integrity"):
        read_chunk(db, cut.id, 0)
    assert read_chunk(db, cut.id, 0, data_root=cut.root)[1] == BIG[:CHUNK]
    assert read_chunk(db, cut.id, 3)[1] == SMALL  # an inline chunk needs no root


def _missing(cut):
    cut.segment.unlink()


def _leaf_symlink(cut):
    moved = cut.segment.rename(cut.root / "moved")
    cut.segment.symlink_to(moved)


def _prefix_symlink(cut):
    moved = cut.segment.parent.rename(cut.root / "moved")
    cut.segment.parent.symlink_to(moved, target_is_directory=True)


def _segments_symlink(cut):
    segments = cut.root / "segments"
    moved = segments.rename(cut.root / "moved")
    segments.symlink_to(moved, target_is_directory=True)


def _directory(cut):
    cut.segment.unlink()
    cut.segment.mkdir()


def _fifo(cut):
    cut.segment.unlink()
    os.mkfifo(cut.segment)


def _truncated(cut):
    cut.segment.write_bytes(BIG[:-1])


def _longer(cut):
    cut.segment.write_bytes(BIG + b"x")


def _tampered(cut):
    cut.segment.write_bytes(b"\xff" * len(BIG))


@pytest.mark.parametrize(
    "damage",
    [
        _missing,
        _leaf_symlink,
        _prefix_symlink,
        _segments_symlink,
        _directory,
        _fifo,
        _truncated,
        _longer,
        _tampered,
    ],
)
def test_a_damaged_segment_is_an_integrity_conflict(cut, db, damage):
    damage(cut)
    with pytest.raises(Conflict, match="Snapshot chunk integrity check failed"):
        read_chunk(db, cut.id, 0, data_root=cut.root)


def test_a_short_read_is_refused(cut, db, monkeypatch):
    monkeypatch.setattr(external_files.os, "pread", lambda *_args: b"")
    with pytest.raises(Conflict, match="integrity"):
        read_chunk(db, cut.id, 0, data_root=cut.root)


@pytest.mark.parametrize(("offset", "size"), [(-1, 4), (0, -1), (0, 21), (16, 8), (21, 0)])
def test_a_range_outside_the_file_is_refused(cut, offset, size):
    external = external_files.ExternalFile(cut.id, "big.bin", sha(BIG), len(BIG))
    with pytest.raises(external_files.ExternalFileError, match="out of bounds"):
        external_files.read_external_range(cut.root, external, offset, size)


def test_a_chunk_row_past_the_end_of_its_file_is_refused(cut, db):
    db.execute("UPDATE snapshot_chunks SET offset=16 WHERE owner_id=? AND seq=1", (cut.id,))
    with pytest.raises(Conflict, match="integrity"):
        read_chunk(db, cut.id, 1, data_root=cut.root)


def test_empty_content_without_an_external_row_is_refused(cut, db):
    external_files.delete_for_owner(db, cut.id)
    with pytest.raises(Conflict, match="integrity"):
        read_chunk(db, cut.id, 0, data_root=cut.root)


def test_stored_content_with_an_external_row_is_refused(cut, db):
    db.execute(
        "UPDATE snapshot_chunks SET content=? WHERE owner_id=? AND seq=0", (BIG[:CHUNK], cut.id)
    )
    with pytest.raises(Conflict, match="integrity"):
        read_chunk(db, cut.id, 0, data_root=cut.root)


# -- metadata and full verification ---------------------------------------------------------


def test_a_valid_external_file_passes_both_checks(cut, db):
    check_chunk_metadata(db, cut.id, cut.entries)
    verify_chunk_content(db, cut.id, cut.entries)
    verify_chunk_content(db, cut.id, cut.entries, data_root=cut.root)
    verified = SnapshotStore(cut.state).verify_snapshot(cut.owner, cut.id)
    assert verified["integrity"] == "verified"


def test_metadata_check_never_opens_the_segment(cut, db):
    cut.segment.unlink()
    check_chunk_metadata(db, cut.id, cut.entries)
    with pytest.raises(Conflict, match="integrity"):
        verify_chunk_content(db, cut.id, cut.entries)


@pytest.mark.parametrize("size", [19, 21])
def test_an_external_size_unlike_its_chunks_is_refused(cut, db, size):
    replace_row(db, cut.id, "big.bin", sha(BIG), size)
    with pytest.raises(Conflict, match="chunk set integrity"):
        check_chunk_metadata(db, cut.id, cut.entries)


def test_an_external_sha256_unlike_the_manifest_is_refused(cut, db):
    replace_row(db, cut.id, "big.bin", SHA_A, len(BIG))
    with pytest.raises(Conflict, match="chunk set integrity"):
        check_chunk_metadata(db, cut.id, cut.entries)


def test_a_file_part_inline_and_part_external_is_refused(cut, db):
    db.execute(
        "UPDATE snapshot_chunks SET content=? WHERE owner_id=? AND seq=1", (BIG[8:16], cut.id)
    )
    with pytest.raises(Conflict, match="chunk set integrity"):
        check_chunk_metadata(db, cut.id, cut.entries)


@pytest.mark.parametrize("path", ["ghost.bin", "small.txt"])
def test_an_external_row_without_external_chunks_is_refused(cut, db, path):
    external_files.insert(db, cut.id, path, sha(SMALL), len(SMALL))
    with pytest.raises(Conflict, match="chunk set integrity"):
        check_chunk_metadata(db, cut.id, cut.entries)


def test_empty_content_of_an_inline_file_is_refused(cut, db):
    db.execute("UPDATE snapshot_chunks SET content=x'' WHERE owner_id=? AND seq=3", (cut.id,))
    with pytest.raises(Conflict, match="chunk set integrity"):
        check_chunk_metadata(db, cut.id, cut.entries)


def test_tampered_segment_bytes_fail_full_verification(cut, db):
    _tampered(cut)
    check_chunk_metadata(db, cut.id, cut.entries)
    with pytest.raises(Conflict, match="integrity"):
        verify_chunk_content(db, cut.id, cut.entries, data_root=cut.root)


def test_a_snapshot_without_external_rows_never_needs_a_data_root(cut, db, monkeypatch):
    files = {"empty.txt": b"", "plain.bin": BIG}
    plain, _ = _upload(ChunkedSnapshotStore(cut.state), cut.owner, cut.project_id, files, "plain")

    def refuse(*_args):
        raise AssertionError("an inline chunk touched the external path")

    monkeypatch.setattr(external_files, "resolve_data_root", refuse)
    monkeypatch.setattr(external_files, "read_external_range", refuse)
    entries = _inventory(files)[0]["entries"]
    check_chunk_metadata(db, plain["id"], entries)
    verify_chunk_content(db, plain["id"], entries)
    assert b"".join(read_chunk(db, plain["id"], seq)[1] for seq in range(3)) == BIG


def test_collecting_an_expired_upload_deletes_its_external_rows(cut, db):
    _, begun = _begin(
        ChunkedSnapshotStore(cut.state), cut.owner, cut.project_id, {"new.bin": BIG}, "stale"
    )
    add_external(db, cut.root, begun["upload_id"], "new.bin", BIG)
    _expire(cut.state, begun["upload_id"])
    assert collect_expired_uploads(db, cut.project_id) == (1, 3)
    assert external_files.for_owner(db, begun["upload_id"]) == {}
    assert set(external_files.for_owner(db, cut.id)) == {"big.bin"}


# -- one read path --------------------------------------------------------------------------


def test_only_read_chunk_selects_chunk_content():
    statement = re.compile(r"SELECT\b(?:(?!SELECT|FROM).)*FROM snapshot_chunks\b", re.DOTALL)

    def content_reads(source: str) -> int:
        found = (text.replace("length(content)", "") for text in statement.findall(source))
        return sum(re.search(r"\bcontent\b", text) is not None for text in found)

    assert content_reads(inspect.getsource(read_chunk)) == 1
    assert content_reads(inspect.getsource(snapshot_chunks)) == 1
    for module in (large_artifacts, salad_workload_admission, snapshot_composition):
        assert content_reads(inspect.getsource(module)) == 0, module.__name__


def test_large_artifact_verification_reads_the_segment(cut, db):
    segment = add_external(db, cut.root, "artifact_x", "out.bin", BIG)
    verify_artifact_bytes(db, "artifact_x", "out.bin", len(BIG), sha(BIG))
    segment.write_bytes(b"\xff" * len(BIG))
    with pytest.raises(Conflict, match="integrity"):
        verify_artifact_bytes(db, "artifact_x", "out.bin", len(BIG), sha(BIG))


def _part(content: bytes, whole: bytes, offset: int | None = None) -> PutLargeChunk:
    return PutLargeChunk(
        content_base64=base64.b64encode(content).decode(), sha256=sha(whole), part_offset=offset
    )


def test_a_repeated_large_artifact_chunk_compares_with_the_segment(cut, db):
    segment = add_external(db, cut.root, "artifact_x", "out.bin", BIG)
    planned = chunk_plan([{"relative_path": "out.bin", "size": len(BIG)}])[0]
    whole = BIG[:CHUNK]
    body = _part(whole, whole)
    store_part = LargeArtifactStore._store_part
    assert store_part(db, "artifact_x", planned, 0, body, whole) == (200, CHUNK)
    segment.unlink()
    with pytest.raises(Conflict, match="integrity"):
        store_part(db, "artifact_x", planned, 0, body, whole)


def test_a_partial_chunk_is_readable_only_by_the_upload_that_plans_it(db):
    """An unfinished chunk's sha256 describes the whole chunk, so ordinary reads refuse it."""
    whole = BIG[:CHUNK]
    planned = {"seq": 0, "relative_path": "out.bin", "offset": 0, "size": CHUNK}
    store_part = LargeArtifactStore._store_part
    first = store_part(db, "upload_x", planned, 0, _part(whole[:4], whole, 0), whole[:4])
    assert first == (201, 4)
    with pytest.raises(Conflict, match="integrity"):
        read_chunk(db, "upload_x", 0)
    assert read_chunk(db, "upload_x", 0, planned_size=CHUNK)[1] == whole[:4]
    last = store_part(db, "upload_x", planned, 0, _part(whole[4:], whole, 4), whole[4:])
    assert last == (201, CHUNK)
    assert read_chunk(db, "upload_x", 0)[1] == whole


def test_workload_admission_reads_the_segment(cut, db):
    entry = next(e for e in cut.entries if e["relative_path"] == "big.bin")
    inline = next(e for e in cut.entries if e["relative_path"] == "small.txt")
    assert _staged_file(db, cut.id, entry, 1024) == BIG
    assert _staged_file(db, cut.id, inline, 1024) == SMALL
    _tampered(cut)
    with pytest.raises(ValueError, match="integrity check"):
        _staged_file(db, cut.id, entry, 1024)
