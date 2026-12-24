"""Segmented (v2) cuts: stored by content, written in order, verified from bytes, admitted on
their verification record alone. Synthetic rows only."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sqlite3
import stat

import pytest
from campaign_fixture import Env
from test_cut_manifest_reader import store_cut

from tessera_control import (
    dated_rows,
    dated_rows_index,
    dated_rows_segments,
    segment_store,
    snapshot_chunks,
)
from tessera_control.availability import (
    DATED_ROWS_INVALID,
    AvailabilityRefused,
    snapshot_available_at,
)
from tessera_control.dated_data_store import LocalDatedDataStorage
from tessera_control.dated_rows import (
    CUT_MANIFEST,
    CutSource,
    DatedRowError,
    DatedRowLog,
    LogTampered,
    NewObservation,
    cut_event_coverage,
    cut_event_floor,
    cut_rows_bytes,
    write_cut,
)
from tessera_control.dated_rows_segments import (
    available_at,
    bare_cut_paths,
    record_verification,
    segment_path,
    segments_root,
    verify_segmented_cut,
    write_segmented_cut,
)
from tessera_control.segment_store import (
    ENV_MAX_SEGMENT_STORE,
    SegmentStore,
    SegmentStoreError,
    SegmentStoreFull,
    max_segment_store_bytes,
)
from tessera_control.store import _connect

CONNECTOR = "tests.batch"
SOURCE = CutSource(CONNECTOR, "synthetic", "source")
AS_OF = "2026-02-20T00:00:00Z"
RECORDED = "2026-03-01T00:00:00Z"
DEC, JAN = (segment_path(CONNECTOR, month, 0) for month in ("2025-12", "2026-01"))


def _obs(entity, value, event, known, **more):
    return NewObservation(
        **{
            "entity": entity,
            "field": "close",
            "event_time": f"{event}T21:00:00Z",
            "known_at": f"{known}T22:00:00Z",
            "source": CONNECTOR,
            "payload_sha256": "a" * 64,
            "value": value,
        }
        | more
    )


ROWS = (
    _obs("a", 1, "2026-01-02", "2026-01-02"),
    _obs("a", 2, "2026-01-02", "2026-01-05"),  # a restatement the cut may show
    _obs("a", 3, "2026-01-02", "2026-02-25"),  # planted: a restatement from after the cut
    _obs("b", 4, "2025-12-31", "2026-01-01"),
    _obs("b", 5, "2026-01-05", "2026-01-05"),
    _obs("b", 6, "2026-01-05", "2026-01-06", field="volume"),
    _obs("c", 7, "2026-02-19", "2026-02-21"),  # February holds nothing knowable
    _obs("d", 8, "2026-01-06", "2026-01-06"),
    _obs("d", None, "2026-01-06", "2026-01-07", retracted=True),
    _obs("a", 9, "2026-01-07", "2026-01-07", source="tests.other"),
)


@pytest.fixture(params=[False, True], ids=["in_memory", "indexed"])
def any_log(tmp_path, request):
    return _new_log(tmp_path, use_index=request.param)


@pytest.fixture
def log(tmp_path):
    return _new_log(tmp_path, use_index=False)


def _new_log(tmp_path, *, use_index):
    log = DatedRowLog(tmp_path / "logs" / "rows.jsonl", use_index=use_index)
    log.append(ROWS, recorded_at=RECORDED)
    return log


@pytest.fixture
def store(tmp_path):
    return SegmentStore(tmp_path / "data")


def _write(log, directory, store, **options):
    options = {"as_of": AS_OF, "sources": [SOURCE], "mode": "vintages"} | options
    return write_segmented_cut(log, directory, store=store, **options)


@pytest.fixture
def cut(log, store, tmp_path):
    """A bounded vintages cut: its manifest."""
    return _write(log, tmp_path / "cut", store, event_floor="2025-12-01", event_bound="2026-01-31")


def _segment(store, entry):
    with store.open(entry["sha256"]) as handle:
        return handle.read()


def _lines(store, manifest, path):
    [entry] = [entry for entry in manifest["segments"] if entry["path"] == path]
    return [json.loads(line) for line in _segment(store, entry).splitlines()]


def _shown(rows):
    return [(row["entity"], row["field"], row["value"], row["superseded_at"]) for row in rows]


def _bytes(manifest):
    return (dated_rows._canonical(manifest) + "\n").encode()


# -- the segment store -----------------------------------------------------------------------


def _files(root):
    return {
        str(path.relative_to(root))
        for path in root.rglob("*")
        if path.is_file() or path.is_symlink()
    } - {"segments/.lock"}


def test_a_segment_is_named_by_its_bytes_read_only_and_stored_once(store):
    sha = hashlib.sha256(b"one\n").hexdigest()
    assert store.used_bytes() == 0 and not store.data_root.exists()  # reading makes nothing
    first = store.put(b"one\n")
    path = store.data_root / "segments" / sha[:2] / sha
    assert (first.sha256, first.size, first.reused) == (sha, 4, False)
    assert store.path(sha) == path and path.read_bytes() == b"one\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o440
    inode = path.stat().st_ino
    assert store.put(b"one\n").reused and path.stat().st_ino == inode
    assert store.has(sha, 4) and not store.has(sha, 5) and store.used_bytes() == 4
    assert _files(store.data_root) == {f"segments/{sha[:2]}/{sha}"}


def test_an_uncommitted_or_abandoned_segment_does_not_stay(store):
    with pytest.raises(RuntimeError), store.staged() as segment:
        segment.write(b"half")
        raise RuntimeError
    assert _files(store.data_root) == set()
    (store.root / ".staging-dead").write_bytes(b"left by a killed writer")
    with store.staged():
        with store.staged():  # a live writer's file is not taken for an abandoned one
            assert len(list(store.root.glob(".staging-*"))) == 2
    assert _files(store.data_root) == set()


@pytest.mark.parametrize(
    "name", ["../../etc/passwd", "A" * 64, "a" * 63, "a" * 64 + "\n", "", None]
)
def test_only_a_sha256_names_a_segment(store, name):
    for call in (store.path, store.open, lambda sha: store.has(sha, 1)):
        with pytest.raises(SegmentStoreError, match="lowercase sha256"):
            call(name)


def test_links_are_never_followed(store, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    sha = hashlib.sha256(b"one\n").hexdigest()
    (outside / sha).write_bytes(b"one\n")
    store.root.mkdir(parents=True)

    store.path(sha).parent.symlink_to(outside)  # the directory is a link
    with pytest.raises(SegmentStoreError, match="not in the store"):
        store.open(sha)
    with pytest.raises(SegmentStoreError, match="not a directory"):
        store.put(b"one\n")
    store.path(sha).parent.unlink()

    store.path(sha).parent.mkdir()
    store.path(sha).symlink_to(outside / sha)  # the segment is a link
    assert not store.has(sha, 4) and store.used_bytes() == 0
    with pytest.raises(SegmentStoreError, match="not in the store"):
        store.open(sha)
    assert not store.put(b"one\n").reused and not store.path(sha).is_symlink()
    assert (outside / sha).read_bytes() == b"one\n"

    linked = SegmentStore(tmp_path / "linked")
    linked.data_root.mkdir()
    linked.root.symlink_to(outside)  # the store itself is a link
    with pytest.raises(SegmentStoreError, match="not a directory"):
        linked.put(b"two\n")
    assert _files(outside) == {sha}


def test_a_full_store_refuses_new_bytes_only(store, monkeypatch):
    monkeypatch.setenv(ENV_MAX_SEGMENT_STORE, "6")
    held = store.put(b"four")
    with pytest.raises(SegmentStoreFull, match="^segment_store_full") as refused:
        store.put(b"new")
    assert refused.value.code == segment_store.SEGMENT_STORE_FULL == "segment_store_full"
    assert store.put(b"four").reused and store.used_bytes() == 4
    assert len(_files(store.data_root)) == 1 and store.has(held.sha256, 4)
    assert not store.put(b"ok").reused  # exactly at the cap


def test_the_cap_is_never_silently_absent():
    assert max_segment_store_bytes({}) == max_segment_store_bytes({ENV_MAX_SEGMENT_STORE: ""})
    assert max_segment_store_bytes({}) == 64 * 1024**3
    assert max_segment_store_bytes({ENV_MAX_SEGMENT_STORE: "0"}) == 0
    for wrong in ("-1", "64GiB", "1.5"):
        with pytest.raises(SegmentStoreError, match=ENV_MAX_SEGMENT_STORE):
            max_segment_store_bytes({ENV_MAX_SEGMENT_STORE: wrong})


def test_the_data_root_gives_its_segment_store(tmp_path):
    storage = LocalDatedDataStorage(tmp_path / "data")
    stored = storage.segment_store().put(b"one\n")
    assert isinstance(storage.segment_store(), SegmentStore)
    assert storage.segment_store().has(stored.sha256, 4)
    assert storage.segment_store().root == tmp_path / "data" / "segments"


# -- writing ---------------------------------------------------------------------------------


def test_a_vintages_cut_shows_what_was_knowable_and_no_more(any_log, store, tmp_path):
    manifest = _write(any_log, tmp_path / "cut", store)
    assert [entry["path"] for entry in manifest["segments"]] == [DEC, JAN]  # February is empty
    assert _shown(_lines(store, manifest, DEC)) == [("b", "close", 4, None)]
    assert _shown(_lines(store, manifest, JAN)) == [
        ("a", "close", 1, "2026-01-05T22:00:00Z"),
        ("a", "close", 2, None),  # not closed by the restatement from after the cut
        ("b", "close", 5, None),
        ("b", "volume", 6, None),
        ("d", "close", 8, "2026-01-07T22:00:00Z"),
        ("d", "close", None, None),
    ]


def test_a_latest_cut_has_one_row_per_key_and_no_retracted_one(any_log, store, tmp_path):
    manifest = _write(any_log, tmp_path / "cut", store, mode="latest")
    assert _shown(_lines(store, manifest, JAN)) == [
        ("a", "close", 2, None),
        ("b", "close", 5, None),
        ("b", "volume", 6, None),
    ]
    assert manifest["row_count"] == 4 and verify_segmented_cut(_bytes(manifest), store)


@pytest.mark.parametrize("mode", ["latest", "vintages"])
def test_the_rows_are_those_of_a_v1_cut(any_log, store, tmp_path, mode):
    options = {"event_floor": "2026-01-02", "event_bound": "2026-01-05", "entities": ["a", "b"]}
    manifest = _write(any_log, tmp_path / "cut", store, mode=mode, fields=["close"], **options)
    view = any_log.as_of if mode == "latest" else any_log.vintages
    expected = [
        v
        for v in view(AS_OF, fields=["close"], entities=["a", "b"])
        if "2026-01-02" <= v.row.event_time[:10] <= "2026-01-05" and v.row.source == CONNECTOR
    ]
    assert expected
    assert b"".join(_segment(store, e) for e in manifest["segments"]) == cut_rows_bytes(expected)


def test_the_manifest_states_the_cut_and_is_its_only_file(cut, log, store, tmp_path):
    raw = (tmp_path / "cut" / CUT_MANIFEST).read_bytes()
    assert raw == _bytes(cut)
    assert os.listdir(tmp_path / "cut") == [CUT_MANIFEST]  # no dated-rows.jsonl, no partial
    december, january = (_segment(store, entry) for entry in cut["segments"])
    span = {"first": "2025-12-31T21:00:00Z", "last": "2026-01-06T21:00:00Z", "rows": 7}
    entries = [
        {
            "path": DEC,
            "sha256": hashlib.sha256(december).hexdigest(),
            "size": len(december),
            "rows": 1,
            "known_through": "2026-01-01T22:00:00Z",
            "event_first": "2025-12-31T21:00:00Z",
            "event_last": "2025-12-31T21:00:00Z",
        },
        {
            "path": JAN,
            "sha256": hashlib.sha256(january).hexdigest(),
            "size": len(january),
            "rows": 6,
            "known_through": "2026-01-07T22:00:00Z",
            "event_first": "2026-01-02T21:00:00Z",
            "event_last": "2026-01-06T21:00:00Z",
        },
    ]
    listed = [[e["path"], e["sha256"], e["size"], e["rows"]] for e in entries]
    root = json.dumps(listed, sort_keys=True, separators=(",", ":")).encode()
    assert cut == {
        "version": "tessera-dated-rows-v2",
        "kind": "as_of_cut",
        "mode": "vintages",
        "as_of": AS_OF,
        "recorded_by": None,
        "event_bound": "2026-01-31",
        "event_floor": "2025-12-01",
        "partition": "event_month",
        "segment_max_bytes": 64 * 1024 * 1024,
        "row_count": 7,
        "known_through": "2026-01-07T22:00:00Z",
        "log_heads": {CONNECTOR: {"log_head": log.head_digest, "log_entries": len(ROWS)}},
        "sources": [
            {"connector_id": CONNECTOR, "known_at_basis": "source", "licence_label": "synthetic"}
        ],
        "fields": {CONNECTOR: None},
        "row_date_coverage": {**span, "by_source": {CONNECTOR: span}},
        "segments": entries,
        "segments_root": hashlib.sha256(root).hexdigest(),
        "licence_verification": "declared-not-legally-verified",
    }


def test_a_bound_and_a_floor_are_days_or_instants_and_inclusive(any_log, store, tmp_path):
    def entities(name, floor, bound):
        manifest = _write(
            any_log, tmp_path / name, store, mode="latest", event_floor=floor, event_bound=bound
        )
        assert verify_segmented_cut(_bytes(manifest), store).row_count == manifest["row_count"]
        return [
            row["value"] for e in manifest["segments"] for row in _lines(store, manifest, e["path"])
        ]

    assert entities("days", "2025-12-31", "2026-01-02") == [4, 2]
    assert entities("instants", "2025-12-31T21:00:00Z", "2026-01-02T21:00:00Z") == [4, 2]
    assert entities("inside", "2025-12-31T21:00:01Z", "2026-01-02T20:59:59Z") == []


def test_an_empty_cut_has_no_segments_and_verifies(log, store, tmp_path):
    manifest = _write(log, tmp_path / "cut", store, fields=["volume", "none"], entities=["z"])
    assert manifest["segments"] == [] and manifest["row_count"] == 0
    assert manifest["fields"] == {CONNECTOR: ["none", "volume"]}  # sorted
    assert manifest["known_through"] is None
    assert manifest["row_date_coverage"] == {
        "first": None,
        "last": None,
        "rows": 0,
        "by_source": {},
    }
    assert verify_segmented_cut(_bytes(manifest), store).chunk_hashes == {}


def test_recorded_by_leaves_out_what_was_stored_later(any_log, store, tmp_path):
    late = _obs("e", 1, "2026-01-08", "2026-01-08")
    any_log.append([late], recorded_at="2026-03-05T00:00:00Z", late_arrival="keep_source")
    replay = _write(any_log, tmp_path / "replay", store, recorded_by=RECORDED)
    assert "e" not in {row["entity"] for row in _lines(store, replay, JAN)}
    assert verify_segmented_cut(_bytes(replay), store).row_count == 7


def test_a_large_month_splits_between_keys_the_same_way_every_time(any_log, store, tmp_path):
    whole = _write(any_log, tmp_path / "whole", store)
    rows = _segment(store, whole["segments"][1]).splitlines(keepends=True)
    limit = sum(map(len, rows[:3]))  # both releases of ``a`` and the first key of ``b``
    split = _write(any_log, tmp_path / "split", store, segment_max_bytes=limit)
    january = [entry for entry in split["segments"] if "/2026-01/" in entry["path"]]
    assert [e["path"].rsplit("/")[-1] for e in january][:2] == [
        "part-0000.jsonl",
        "part-0001.jsonl",
    ]
    assert _segment(store, january[0]) == b"".join(rows[:3])
    assert b"".join(_segment(store, entry) for entry in january) == b"".join(rows)
    assert _write(any_log, tmp_path / "again", store, segment_max_bytes=limit) == split
    assert verify_segmented_cut(_bytes(split), store).row_count == 7

    # A key is never split, even when it alone is over the limit.
    tiny = _write(any_log, tmp_path / "tiny", store, segment_max_bytes=1)
    assert [entry["rows"] for entry in tiny["segments"]] == [1, 2, 1, 1, 2]
    assert verify_segmented_cut(_bytes(tiny), store).row_count == 7


def test_cuts_share_the_segments_of_months_that_did_not_change(any_log, store, tmp_path):
    first = _write(any_log, tmp_path / "first", store)
    stored = _files(store.data_root)
    later = _write(any_log, tmp_path / "later", store, as_of="2026-02-26T00:00:00Z")
    assert later["segments"][0] == first["segments"][0]
    assert [e["path"][-23:-16] for e in later["segments"]] == ["2025-12", "2026-01", "2026-02"]
    assert len(_files(store.data_root) - stored) == 2  # January was restated; February is new


@pytest.mark.parametrize(
    "wrong",
    [
        {"sources": []},
        {"sources": [SOURCE, CutSource("tests.other", "synthetic", "source")]},
        {"sources": [CutSource(CONNECTOR, "Not A Label", "source")]},
        {"as_of": "2026-02-20"},
        {"mode": "newest"},
        {"event_floor": "2026-01-01"},
        {"event_floor": "2026-02-01", "event_bound": "2026-01-01"},
        {"event_bound": "2026-02-30"},
        {"recorded_by": "yesterday"},
        {"segment_max_bytes": 0},
        {"segment_max_bytes": True},
    ],
)
def test_a_malformed_request_writes_nothing(log, store, tmp_path, wrong):
    with pytest.raises(DatedRowError):
        _write(log, tmp_path / "cut", store, **wrong)
    assert not (tmp_path / "cut").exists() and not store.root.exists()


def test_a_failed_write_leaves_no_manifest_and_can_be_retried(log, tmp_path, monkeypatch):
    store = SegmentStore(tmp_path / "data", max_bytes=600)  # December fits, January does not
    with pytest.raises(SegmentStoreFull, match="segment_store_full"):
        _write(log, tmp_path / "cut", store)
    assert os.listdir(tmp_path / "cut") == [] and len(_files(store.data_root)) == 1

    store = SegmentStore(tmp_path / "data")
    with monkeypatch.context() as patch:

        def fail(source, target):
            if target.name == CUT_MANIFEST:
                raise OSError("synthetic")
            real(source, target)

        real = os.replace
        patch.setattr(os, "replace", fail)
        with pytest.raises(OSError, match="synthetic"):
            _write(log, tmp_path / "cut", store)
    assert os.listdir(tmp_path / "cut") == []
    manifest = _write(log, tmp_path / "cut", store)
    assert (tmp_path / "cut" / CUT_MANIFEST).read_bytes() == _bytes(manifest)
    with pytest.raises(DatedRowError, match="new or empty"):
        _write(log, tmp_path / "cut", store)


# -- verifying -------------------------------------------------------------------------------


def test_verification_re_derives_the_cut_without_the_writer(cut, store, monkeypatch):
    def unused(*args, **kwargs):
        raise AssertionError("the verifier used the writer")

    for name in ("write_segmented_cut", "_cut_rows", "_Span", "_segment_entry", "_known_through"):
        monkeypatch.setattr(dated_rows_segments, name, unused)
    monkeypatch.setattr(dated_rows, "_views", unused)
    found = verify_segmented_cut(_bytes(cut), store)
    assert found.manifest_sha256 == hashlib.sha256(_bytes(cut)).hexdigest()
    assert found.segments_root == cut["segments_root"] == segments_root(cut["segments"])
    assert (found.row_count, found.available_at) == (7, AS_OF)
    assert found.known_through == cut["known_through"]
    assert found.row_date_coverage == cut["row_date_coverage"]
    assert found.verifier_version == dated_rows_segments.VERIFIER_VERSION
    assert "chunk_hashes" not in found.summary() and found.summary()["segments"] == 2


@pytest.mark.parametrize("damage", ["deleted_row", "shifted_known", "hidden_by_event_time"])
def test_a_changed_log_index_fails_the_cut_and_its_verification(store, tmp_path, damage):
    log = _new_log(tmp_path, use_index=True)
    manifest = _write(log, tmp_path / "cut", store)
    logs = {CONNECTOR: log}
    assert verify_segmented_cut(_bytes(manifest), store, logs=logs).row_count == 7
    log.close()
    statement = {
        "deleted_row": "DELETE FROM rows WHERE seq=2",
        # The planted restatement from after the cut, moved to before it.
        "shifted_known": "UPDATE rows SET known_us=0 WHERE known_us="
        f"{dated_rows_index.utc_us('2026-02-25T22:00:00Z')}",
        "hidden_by_event_time": "UPDATE rows SET event_us=0 WHERE entity='b' "
        "AND event_time='2025-12-31T21:00:00Z'",
    }[damage]
    with sqlite3.connect(dated_rows_index.index_path(log.path)) as db:
        assert db.execute(statement).rowcount == 1
    if damage == "deleted_row":
        with pytest.raises(LogTampered):
            log.reload()
        # An object opened before the row went missing.
        log = _reopened(log, tmp_path)
    elif damage == "shifted_known":
        log.reload()
        with pytest.raises(LogTampered):
            _write(log, tmp_path / "again", store)
        assert not (tmp_path / "again" / CUT_MANIFEST).exists()
    else:
        # A floor above the changed time hides the row from the cut; only the log shows it.
        log.reload()
        days = {"event_floor": "2025-12-01", "event_bound": "2026-01-31"}
        manifest = _write(log, tmp_path / "again", store, **days)
        assert manifest["row_count"] == 6
    with pytest.raises(LogTampered, match="index"):
        verify_segmented_cut(_bytes(manifest), store, logs={CONNECTOR: log})
    # The segments alone cannot tell.
    assert verify_segmented_cut(_bytes(manifest), store).row_count == manifest["row_count"]


def _reopened(log, tmp_path):
    """The log as an object that was already open when its index lost row 2."""
    dated_rows_index.rebuild_index(log.path)
    opened = DatedRowLog(log.path, use_index=True)
    with sqlite3.connect(dated_rows_index.index_path(log.path)) as db:
        assert db.execute("DELETE FROM rows WHERE seq=2").rowcount == 1
    return opened


def test_verification_with_logs_needs_the_logs_the_cut_was_made_from(store, tmp_path):
    log = _new_log(tmp_path, use_index=True)
    manifest = _write(log, tmp_path / "cut", store)
    log.append([_obs("e", 1, "2026-03-02", "2026-03-02")], recorded_at="2026-03-03T00:00:00Z")
    raw = _bytes(manifest)
    assert verify_segmented_cut(raw, store, logs={CONNECTOR: log}).row_count == 7  # grown since
    for logs in ({}, {"tests.other": log}, {CONNECTOR: log, "tests.other": log}):
        with pytest.raises(DatedRowError, match="every source"):
            verify_segmented_cut(raw, store, logs=logs)
    other = DatedRowLog(tmp_path / "other" / "rows.jsonl", use_index=True)
    other.append(ROWS[:3], recorded_at=RECORDED)
    with pytest.raises(LogTampered, match="cut from"):
        verify_segmented_cut(raw, store, logs={CONNECTOR: other})


def test_chunk_hashes_are_those_of_the_chunk_plan(log, store, tmp_path, monkeypatch):
    assert snapshot_chunks.CHUNK_BYTES == 4 * 1024 * 1024
    big = [
        _obs(f"e{n:04d}", "x" * 4000, "2026-01-09", "2026-01-09", source="tests.big")
        for n in range(1100)
    ]
    log.append(big, recorded_at=RECORDED)
    source = CutSource("tests.big", "synthetic", "source")
    manifest = _write(log, tmp_path / "cut", store, sources=[source])
    [entry] = manifest["segments"]
    data, size = _segment(store, entry), 4 * 1024 * 1024
    assert size < len(data) < 2 * size  # a row lies across the chunk boundary
    assert data[size - 1 : size] != b"\n"
    assert verify_segmented_cut(_bytes(manifest), store).chunk_hashes == {
        entry["path"]: [
            {"offset": at, "size": len(part), "sha256": hashlib.sha256(part).hexdigest()}
            for at, part in ((0, data[:size]), (size, data[size:]))
        ]
    }


def _overwrite(store, entry, data):
    path = store.path(entry["sha256"])
    path.chmod(0o640)
    path.write_bytes(data)


def test_changed_segment_bytes_are_refused(cut, store):
    entry = cut["segments"][1]
    data = _segment(store, entry)
    changed = data.replace(b'"value":5', b'"value":7')
    assert len(changed) == len(data) and changed != data
    for wrong, reason in (
        (changed, "does not match its sha256"),
        (data[:-1], "listed size"),
        (data + b"\n", "listed size"),
    ):
        _overwrite(store, entry, wrong)
        with pytest.raises(DatedRowError, match=reason):
            verify_segmented_cut(_bytes(cut), store)
    store.path(entry["sha256"]).unlink()
    with pytest.raises(DatedRowError, match="not in the store"):
        verify_segmented_cut(_bytes(cut), store)


def _forged(cut, store, path, rows, **claims):
    """The cut with other rows in one segment, its digest, size and root made to agree."""
    data = b"".join((dated_rows._canonical(row) + "\n").encode() for row in rows)
    stored = store.put(data)
    segments = [
        {**e, "sha256": stored.sha256, "size": stored.size, "rows": len(rows)}
        if e["path"] == path
        else e
        for e in cut["segments"]
    ]
    return _bytes({**cut, "segments": segments, "segments_root": segments_root(segments), **claims})


def _edit(number, **changes):
    return lambda rows: [{**row, **changes} if n == number else row for n, row in enumerate(rows)]


# January holds, in order: a1, a2, b close, b volume, d1, d2 (retracted).
@pytest.mark.parametrize(
    ("change", "claims", "reason"),
    [
        (lambda rows: rows[2:4] + rows[:2] + rows[4:], {}, "not ordered by key"),
        (lambda rows: [rows[1], rows[0], *rows[2:]], {}, "not ordered by known_at"),
        (lambda rows: [rows[0], rows[0], *rows[1:]], {}, "not ordered by known_at"),
        (_edit(3, event_time="2026-02-03T21:00:00Z"), {}, "outside its segment's month"),
        (_edit(3, source="tests.other"), {}, "not its segment's connector"),
        (lambda rows: rows, {"event_bound": "2026-01-05"}, "after the event_bound"),
        (lambda rows: rows, {"event_floor": "2025-12-31T21:00:01Z"}, "before the event_floor"),
        (_edit(3, known_at="2026-02-20T00:00:01Z"), {}, "after the cut's as_of"),
        (_edit(3, superseded_at="2026-02-20T00:00:01Z"), {}, "after the cut's as_of"),
        (_edit(3, superseded_at="2026-02-01T00:00:00Z"), {}, "no successor"),
        (_edit(5, superseded_at="2026-01-07T22:00:00Z"), {}, "no successor"),
        (_edit(0, superseded_at=None), {}, "not the known_at of the next release"),
        (_edit(0, superseded_at="2026-01-04T22:00:00Z"), {}, "not the known_at of the next"),
        (lambda rows: rows, {"recorded_by": "2026-02-28T00:00:00Z"}, "after the cut's recorded_by"),
        (lambda rows: rows, {"fields": {CONNECTOR: ["close"]}}, "not one the cut lists"),
        (lambda rows: rows, {"mode": "latest"}, "superseded or retracted"),
        (lambda rows: rows, {"segment_max_bytes": 1000}, "could have been split"),
        (lambda rows: rows[:4], {}, "listed (known_through|event_last)"),
        (lambda rows: rows[:2] + rows[3:], {}, "row_count does not match"),
        (lambda rows: rows, {"row_count": 8}, "row_count does not match"),
        (lambda rows: rows, {"known_through": AS_OF}, "known_through does not match"),
    ],
)
def test_a_consistent_manifest_over_wrong_rows_is_refused(cut, store, change, claims, reason):
    rows = _lines(store, cut, JAN)
    assert verify_segmented_cut(_forged(cut, store, JAN, rows), store).row_count == 7
    with pytest.raises(DatedRowError, match=reason):
        verify_segmented_cut(_forged(cut, store, JAN, change(rows), **claims), store)


def test_wrong_totals_are_refused(cut, store):
    coverage = cut["row_date_coverage"]
    for wrong in (
        {**coverage, "rows": 6},
        {**coverage, "first": "2026-01-01T21:00:00Z"},
        {**coverage, "by_source": {}},
    ):
        with pytest.raises(DatedRowError, match="row_date_coverage does not match"):
            verify_segmented_cut(_bytes({**cut, "row_date_coverage": wrong}), store)
    for name, value in (("rows", 5), ("event_first", AS_OF), ("known_through", AS_OF)):
        segments = [cut["segments"][0], {**cut["segments"][1], name: value}]
        manifest = {**cut, "segments": segments, "segments_root": segments_root(segments)}
        with pytest.raises(DatedRowError, match=f"listed {name} does not match"):
            verify_segmented_cut(_bytes(manifest), store)


def _source(**changes):
    return {"connector_id": CONNECTOR, "known_at_basis": "source", "licence_label": "x"} | changes


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"segments_root": "0" * 64}, "segments_root"),
        ({"sources": []}, "at least one source"),
        ({"sources": None}, "at least one source"),
        ({"sources": [{"connector_id": CONNECTOR, "known_at_basis": "source"}]}, "licence_label"),
        ({"sources": [_source(licence_label=None)]}, "licence_label"),
        ({"sources": [_source(licence_label="")]}, "licence_label"),
        ({"sources": [_source(), _source()]}, "unique and sorted"),
        ({"fields": {}}, "one entry per source"),
        ({"log_heads": {}}, "one entry per source"),
        ({"extra": 1}, "exactly the v2 fields"),
        ({"version": "tessera-dated-rows-v1"}, "not a segmented cut"),
        ({"kind": "log"}, "kind or mode"),
        ({"partition": "event_year"}, "unknown partition"),
        ({"event_bound": None}, "event_bound"),
        ({"segments": {}}, "must be a list"),
    ],
)
def test_a_malformed_manifest_is_refused_before_any_segment_is_read(cut, store, changes, reason):
    store.root.rename(store.root.with_name("away"))
    with pytest.raises(DatedRowError, match=reason):
        verify_segmented_cut(_bytes({**cut, **changes}), store)


def test_a_manifest_without_sources_or_out_of_order_is_refused(cut, store):
    missing = {key: value for key, value in cut.items() if key != "sources"}
    with pytest.raises(DatedRowError, match="v2 fields"):
        verify_segmented_cut(_bytes(missing), store)
    first, second = cut["segments"]
    skipped = {**second, "path": segment_path(CONNECTOR, "2026-01", 1)}
    outside = {**second, "path": "segments/../2026-01/part-0000.jsonl"}
    foreign = {**second, "path": segment_path("tests.other", "2026-01", 0)}
    for segments, reason in (
        ([second, first], "in order"),
        ([first, first], "in order"),
        ([first, skipped], "in order"),
        ([first, outside], "segment path"),
        ([first, foreign], "not a source"),
    ):
        manifest = {**cut, "segments": segments, "segments_root": segments_root(segments)}
        with pytest.raises(DatedRowError, match=reason):
            verify_segmented_cut(_bytes(manifest), store)


# -- the event claims of both versions -------------------------------------------------------


def test_event_coverage_and_floor_read_both_versions(cut, log, store, tmp_path):
    options = {"as_of": AS_OF, "sources": [SOURCE], "event_bound": "2026-01-31"}
    v1 = write_cut(log, tmp_path / "v1", event_floor="2025-12-01", **options)
    for manifest in (v1, cut):
        assert cut_event_coverage(_bytes(manifest)) == ("2026-01-31", manifest["row_date_coverage"])
        assert cut_event_floor(_bytes(manifest)) == "2025-12-01"

    no_floor = _write(log, tmp_path / "no-floor", store, event_bound="2026-01-31")
    assert cut_event_coverage(_bytes(no_floor))[0] == "2026-01-31"
    assert cut_event_floor(_bytes(no_floor)) is None
    unbounded = _write(log, tmp_path / "unbounded", store)
    plain = write_cut(log, tmp_path / "plain", as_of=AS_OF)
    for manifest in (unbounded, plain):
        assert cut_event_coverage(_bytes(manifest)) is None
        assert cut_event_floor(_bytes(manifest)) is None
    for wrong in ({"event_bound": None}, {"event_floor": "2026-02-01"}, {"row_date_coverage": 1}):
        with pytest.raises(DatedRowError):
            cut_event_floor(_bytes({**cut, **wrong}))


# -- the record and admission ----------------------------------------------------------------


@pytest.fixture
def env(tmp_path):
    (tmp_path / "env").mkdir(mode=0o700)
    return Env(tmp_path / "env")


@pytest.fixture
def db(env):
    connection = _connect(env.state / "tessera.sqlite3")
    yield connection
    connection.close()


@pytest.fixture
def files(cut, store):
    return {CUT_MANIFEST: _bytes(cut)} | {e["path"]: _segment(store, e) for e in cut["segments"]}


def _record(db, snapshot, verification, **changes):
    verification = dataclasses.replace(verification, **changes)
    with db:
        record_verification(
            db, snapshot_id=snapshot, request_ids=["dreq_1"], verification=verification
        )


def _refused(db, snapshot, raw):
    with pytest.raises(AvailabilityRefused) as refused:
        available_at(db, snapshot, raw)
    assert refused.value.code == DATED_ROWS_INVALID
    assert bare_cut_paths(db, snapshot, raw) is None
    return str(refused.value)


def test_the_verification_record_is_append_only(env, db, cut, store, files):
    snapshot = store_cut(env, files, chunked=True)
    found = verify_segmented_cut(files[CUT_MANIFEST], store)
    with db:
        record_verification(
            db,
            snapshot_id=snapshot,
            request_ids=["dreq_1", "dreq_2"],
            verification=found,
            verified_at=RECORDED,
        )
    [row] = map(dict, db.execute("SELECT * FROM research_cut_verifications"))
    assert json.loads(row.pop("result_json")) == found.summary()
    assert row == {
        "snapshot_id": snapshot,
        "request_ids_json": '["dreq_1","dreq_2"]',
        "manifest_sha256": hashlib.sha256(files[CUT_MANIFEST]).hexdigest(),
        "segments_root": cut["segments_root"],
        "verifier_version": dated_rows_segments.VERIFIER_VERSION,
        "row_count": 7,
        "available_at": AS_OF,
        "verified_at": RECORDED,
    }
    for statement in (
        "UPDATE research_cut_verifications SET row_count=8",
        "DELETE FROM research_cut_verifications",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute(statement)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        _record(db, snapshot, found)
    assert db.execute("SELECT row_count FROM research_cut_verifications").fetchone()[0] == 7


def test_a_verified_cut_is_admitted_without_reading_a_row(env, db, store, files):
    raw = files[CUT_MANIFEST]
    snapshot = store_cut(env, files, chunked=True)
    assert "no verification record" in _refused(db, snapshot, raw)
    _record(db, snapshot, verify_segmented_cut(raw, store))
    assert snapshot_available_at(db, snapshot) == AS_OF  # through the seam

    store.root.rename(store.root.with_name("away"))
    read, statements = set(), []

    def authorize(action, table, *_):
        if action == sqlite3.SQLITE_READ:
            read.add(table)
        return sqlite3.SQLITE_OK

    db.set_authorizer(authorize)
    db.set_trace_callback(statements.append)
    assert available_at(db, snapshot, raw) == AS_OF
    db.set_trace_callback(None)
    db.set_authorizer(None)
    assert read == {"research_cut_verifications", "source_snapshots"} and len(statements) == 2
    assert bare_cut_paths(db, snapshot, raw) == {CUT_MANIFEST, DEC, JAN}


def test_only_a_v2_manifest_with_a_connection_is_answered(db, files, log, tmp_path):
    raw = files[CUT_MANIFEST]
    v1 = _bytes(write_cut(log, tmp_path / "v1", as_of=AS_OF))
    for connection, manifest in ((None, raw), (None, v1), (db, v1), (db, b"[]"), (db, b"{")):
        assert available_at(connection, "s", manifest) is None
        assert bare_cut_paths(connection, "s", manifest) is None


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"manifest_sha256": "0" * 64}, "another manifest"),
        ({"verifier_version": "0"}, "another verifier version"),
        ({"segments_root": "0" * 64}, "does not match the manifest"),
        ({"row_count": 8}, "does not match the manifest"),
        ({"available_at": "2026-01-01T00:00:00Z"}, "does not match the manifest"),
    ],
)
def test_a_record_that_is_not_this_cuts_is_refused(env, db, store, files, changes, reason):
    raw = files[CUT_MANIFEST]
    snapshot = store_cut(env, files, chunked=True)
    _record(db, snapshot, verify_segmented_cut(raw, store), **changes)
    assert reason in _refused(db, snapshot, raw)


@pytest.mark.parametrize(
    ("change", "entries", "reason"),
    [
        (lambda files: files | {"notes.txt": b"x"}, None, "exactly the cut's files"),
        (lambda files: files | {"dated-rows.jsonl": b"x"}, None, "exactly the cut's files"),
        (lambda files: {k: v for k, v in files.items() if k != JAN}, None, "exactly the cut's"),
        (lambda files: files | {JAN: files[DEC]}, None, "not the segments"),
        (lambda files: files, {DEC: (1, None)}, "not the segments"),
    ],
)
def test_a_snapshot_that_is_not_exactly_the_cut_is_refused(
    env, db, store, files, change, entries, reason
):
    raw = files[CUT_MANIFEST]
    if entries is not None:  # the right digest beside another size
        entries = {DEC: (1, hashlib.sha256(files[DEC]).hexdigest())}
    snapshot = store_cut(env, change(files), chunked=entries is None, entries=entries)
    _record(db, snapshot, verify_segmented_cut(raw, store))
    assert reason in _refused(db, snapshot, raw)
