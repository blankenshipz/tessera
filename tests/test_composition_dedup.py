"""Copy-free composition: an external file is composed by reference, never by its bytes (S15)."""

from __future__ import annotations

from contextlib import closing

import pytest
from test_chunked_snapshots import _upload
from test_compose_zero_byte_files import _compose, _source
from test_external_chunks import BIG, CHUNK, FILES, SMALL, add_external, make_cut, sha
from test_snapshot_composition import _adopt

import tessera_control.snapshot_composition as composition
from tessera_control import snapshot_chunks
from tessera_control import snapshot_external_files as external_files
from tessera_control.snapshot_chunks import (
    ChunkedSnapshotStore,
    check_chunk_metadata,
    chunk_index,
    copy_file_chunks_batched,
    enforce_project_chunk_cap,
    read_chunk,
    verify_chunk_content,
)
from tessera_control.snapshot_composition import SnapshotCompositionStore
from tessera_control.snapshots import SnapshotStore
from tessera_control.store import Conflict, _connect

CODE = {"main.py": b"print(1)\n"}  # 9 bytes, two chunks
PARTS = [("code", CODE), ("cut", FILES)]


@pytest.fixture(autouse=True)
def tiny_chunks(monkeypatch):
    monkeypatch.setattr(snapshot_chunks, "CHUNK_BYTES", CHUNK)


@pytest.fixture
def cut(tmp_path):
    return make_cut(tmp_path)


@pytest.fixture
def db(cut):
    with closing(_connect(cut.database)) as connection:
        yield connection


@pytest.fixture
def no_segment_reads(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("composition read segment bytes")

    monkeypatch.setattr(external_files, "_open_segment", refuse)


def _copy(cut, source_id: str, dest: str, *, digest: str | None = None):
    return copy_file_chunks_batched(
        cut.database,
        source_id,
        "big.bin",
        dest,
        "cut/big.bin",
        len(BIG),
        digest or sha(BIG),
        5,
        "source changed",
    )


def _sources(cut, code) -> list[dict]:
    return [_source("code", code), _source("cut", cut.snapshot)]


def _external_owners(db) -> set[str]:
    return {row[0] for row in db.execute("SELECT owner_id FROM snapshot_external_files")}


def _chunk_owners(db) -> set[str]:
    return {row[0] for row in db.execute("SELECT DISTINCT owner_id FROM snapshot_chunks")}


# -- copy_file_chunks_batched ---------------------------------------------------------------


def test_an_external_copy_equals_an_inline_copy_without_reading_bytes(cut, db, no_segment_reads):
    twin, _ = _upload(ChunkedSnapshotStore(cut.state), cut.owner, cut.project_id, FILES, "twin")
    cut.segment.unlink()  # not even present
    by_reference = _copy(cut, cut.id, "dest_external")
    assert by_reference == _copy(cut, twin["id"], "dest_inline")
    assert by_reference[0] == 8  # three chunks from seq 5
    assert chunk_index(db, "dest_external") == chunk_index(db, "dest_inline")

    def stored(owner):
        rows = db.execute(
            "SELECT content FROM snapshot_chunks WHERE owner_id=? ORDER BY seq", (owner,)
        )
        return [row[0] for row in rows]

    assert stored("dest_external") == [b"", b"", b""]
    assert b"".join(stored("dest_inline")) == BIG
    assert external_files.for_owner(db, "dest_external") == {
        "cut/big.bin": external_files.ExternalFile(
            "dest_external", "cut/big.bin", sha(BIG), len(BIG)
        )
    }
    assert external_files.for_owner(db, "dest_inline") == {}


def test_an_external_copy_refuses_another_files_identity(cut, db):
    with pytest.raises(Conflict, match="source changed"):
        _copy(cut, cut.id, "dest", digest="0" * 64)
    assert "dest" not in _chunk_owners(db) | _external_owners(db)


def test_an_external_copy_refuses_a_source_with_stored_bytes(cut, db):
    db.execute(
        "UPDATE snapshot_chunks SET content=? WHERE owner_id=? AND seq=0", (BIG[:CHUNK], cut.id)
    )
    with pytest.raises(Conflict, match="source changed"):
        _copy(cut, cut.id, "dest")
    assert "dest" not in _chunk_owners(db) | _external_owners(db)


# -- the whole command ----------------------------------------------------------------------


def test_composing_external_and_inline_files(cut, db, monkeypatch):
    code = _adopt(cut.state, cut.owner, cut.project_id, CODE, "code")
    store = SnapshotCompositionStore(cut.state)

    def refuse(*_args, **_kwargs):
        raise AssertionError("composition read segment bytes")

    with monkeypatch.context() as patched:
        patched.setattr(external_files, "_open_segment", refuse)
        status, composed = _compose(
            store, cut.owner, cut.project_id, "fold", _sources(cut, code), PARTS
        )
    assert status == 201
    # Only the source and the final snapshot hold external rows; nothing is left staged.
    assert _external_owners(db) == {cut.id, composed["id"]}
    assert external_files.references(db, sha(BIG)) == sorted(
        [
            external_files.ExternalFile(cut.id, "big.bin", sha(BIG), len(BIG)),
            external_files.ExternalFile(composed["id"], "cut/big.bin", sha(BIG), len(BIG)),
        ],
        key=lambda row: row.owner_id,
    )
    uploading = "SELECT count(*) FROM snapshot_chunk_uploads WHERE status='uploading'"
    assert db.execute(uploading).fetchone()[0] == 0
    entries = composed["manifest"]["entries"]
    check_chunk_metadata(db, composed["id"], entries)
    verify_chunk_content(db, composed["id"], entries)
    read: dict[str, bytes] = {}
    for item in chunk_index(db, composed["id"]):
        meta, content = read_chunk(db, composed["id"], item["seq"])
        read[meta["relative_path"]] = read.get(meta["relative_path"], b"") + content
    assert read == {
        "code/main.py": CODE["main.py"],
        "cut/big.bin": BIG,
        "cut/small.txt": SMALL,
    }
    verified = SnapshotStore(cut.state).verify_snapshot(cut.owner, composed["id"])
    assert verified["integrity"] == "verified"


def test_an_external_source_composes_to_the_same_snapshot_as_an_inline_one(cut):
    """The digest, manifest and response shape do not show how the bytes are held."""
    code = _adopt(cut.state, cut.owner, cut.project_id, CODE, "code")
    twin, _ = _upload(ChunkedSnapshotStore(cut.state), cut.owner, cut.project_id, FILES, "twin")
    store = SnapshotCompositionStore(cut.state)
    _, external = _compose(store, cut.owner, cut.project_id, "x", _sources(cut, code), PARTS)
    inline_sources = [_source("code", code), _source("cut", twin)]
    _, inline = _compose(store, cut.owner, cut.project_id, "i", inline_sources, PARTS)
    assert external["digest"] == inline["digest"]
    assert external["manifest"] == inline["manifest"]
    assert external.keys() == inline.keys()
    assert external["composition"].keys() == inline["composition"].keys()


@pytest.mark.parametrize("step", ["copy", "bind"])
def test_a_failed_composition_discards_its_staged_rows(cut, db, monkeypatch, step):
    code = _adopt(cut.state, cut.owner, cut.project_id, CODE, "code")
    staged_owners = []

    if step == "copy":
        real_copy = composition.copy_file_chunks_batched

        def fail_copy(*args, **kwargs):
            real_copy(*args, **kwargs)
            staged_owners.append(_external_owners(db) - {cut.id})
            raise Conflict("injected failure")

        monkeypatch.setattr(composition, "copy_file_chunks_batched", fail_copy)
    else:
        real_bind = SnapshotCompositionStore._bind_staged

        def fail_bind(self, connection, *args):
            real_bind(self, connection, *args)
            staged_owners.append(_external_owners(connection) - {cut.id})
            raise Conflict("injected failure")

        monkeypatch.setattr(SnapshotCompositionStore, "_bind_staged", fail_bind)
    with pytest.raises(Conflict, match="injected failure"):
        _compose(
            SnapshotCompositionStore(cut.state),
            cut.owner,
            cut.project_id,
            "fails",
            _sources(cut, code),
            PARTS,
        )
    assert len(staged_owners) == 1 and len(staged_owners[0]) == 1  # it really was staged
    assert _external_owners(db) == {cut.id}
    assert _chunk_owners(db) == {cut.id}


def test_binding_refuses_a_staged_file_that_lost_its_external_row(cut, db, monkeypatch):
    code = _adopt(cut.state, cut.owner, cut.project_id, CODE, "code")
    real_bind = SnapshotCompositionStore._bind_staged

    def lose_row(self, connection, project_id, staged, *args):
        assert external_files.delete_for_owner(connection, staged["id"]) == 1
        real_bind(self, connection, project_id, staged, *args)

    monkeypatch.setattr(SnapshotCompositionStore, "_bind_staged", lose_row)
    with pytest.raises(Conflict, match="do not match their source"):
        _compose(
            SnapshotCompositionStore(cut.state),
            cut.owner,
            cut.project_id,
            "lost",
            _sources(cut, code),
            PARTS,
        )
    assert _external_owners(db) == {cut.id}


# -- project cap ----------------------------------------------------------------------------


def test_folds_over_one_external_file_count_only_their_inline_bytes(cut, db, monkeypatch):
    code = _adopt(cut.state, cut.owner, cut.project_id, CODE, "code")
    store = SnapshotCompositionStore(cut.state)
    # Held: the cut's 7 inline bytes. Each fold adds 7 + 9 inline and 20 external bytes.
    monkeypatch.setattr(snapshot_chunks, "MAX_PROJECT_CHUNK_BYTES", 40)
    for fold in ("fold-1", "fold-2"):  # 23, then 39
        status, _ = _compose(store, cut.owner, cut.project_id, fold, _sources(cut, code), PARTS)
        assert status == 201
    logical = db.execute(
        "SELECT sum(json_extract(manifest_json, '$.total_bytes')) FROM snapshot_chunk_uploads"
    ).fetchone()[0]
    assert logical == 99  # far over the cap
    with pytest.raises(Conflict, match="cap"):  # 55 inline bytes
        _compose(store, cut.owner, cut.project_id, "fold-3", _sources(cut, code), PARTS)


def test_the_cap_subtracts_only_each_uploads_own_external_bytes(cut, db, monkeypatch):
    monkeypatch.setattr(snapshot_chunks, "MAX_PROJECT_CHUNK_BYTES", 40)
    enforce_project_chunk_cap(db, cut.project_id, 33)  # 7 held
    with pytest.raises(Conflict, match="cap"):
        enforce_project_chunk_cap(db, cut.project_id, 34)
    # Rows of an owner that is no upload of this project give it no credit.
    add_external(db, cut.root, "elsewhere", "other.bin", BIG)
    with pytest.raises(Conflict, match="cap"):
        enforce_project_chunk_cap(db, cut.project_id, 34)
    # Nor can one owner's inconsistent row offset another owner's bytes.
    _upload(ChunkedSnapshotStore(cut.state), cut.owner, cut.project_id, FILES, "twin")  # +27
    external_files.insert(db, cut.id, "ghost.bin", "a" * 64, 1000)
    enforce_project_chunk_cap(db, cut.project_id, 13)  # the cut counts 0, the twin 27
    with pytest.raises(Conflict, match="cap"):
        enforce_project_chunk_cap(db, cut.project_id, 14)
