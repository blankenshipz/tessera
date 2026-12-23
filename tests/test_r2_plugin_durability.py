"""The R2 plugin's local writes, malformed remote state, snapshots and segments (P2-15, P2-16,
P2-18, P2-19), against the in-memory R2 of ``fake_r2`` (no network)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import stat
import sys
import threading
from pathlib import Path

import httpx
import pytest

R2_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-storage-cloudflare-r2" / "src"
if str(R2_SRC) not in sys.path:
    sys.path.insert(0, str(R2_SRC))

from fake_r2 import ACCOUNT, BUCKET, KEY_ID, SECRET, FakeR2  # noqa: E402
from tessera_storage_cloudflare_r2 import (  # noqa: E402
    R2Client,
    R2Conflict,
    R2Credentials,
    R2DatedDataStorage,
    R2StorageError,
    segments,
    storage,
)

from tessera_control import platform_artifacts_storage  # noqa: E402
from tessera_control.connector_kit import (  # noqa: E402
    INGEST_JOURNAL,
    RAW_INDEX,
    Connector,
    Observation,
    RawPayload,
    ingest,
)
from tessera_control.dated_rows import DatedRowLog, NewObservation  # noqa: E402

CID = "open.feed"
LOG = f"p/v1/logs/{CID}/rows.jsonl"
CUSTODY = f"p/v1/custody/{CID}"
INDEX = f"{CUSTODY}/{RAW_INDEX}"
AT = "2026-01-02T22:00:00Z"


@pytest.fixture(autouse=True)
def unlicensed(monkeypatch):
    monkeypatch.setattr(platform_artifacts_storage, "declared_licence_label", lambda cid: "cc0")


@pytest.fixture
def server():
    return FakeR2()


def _client(server, handle=None) -> R2Client:
    return R2Client(
        R2Credentials(ACCOUNT, KEY_ID, SECRET),
        BUCKET,
        transport=httpx.MockTransport(handle) if handle else server.transport(),
        sleep=lambda seconds: None,
    )


def _open(root, server, handle=None, clock=None) -> R2DatedDataStorage:
    options = {} if clock is None else {"clock": clock}
    return R2DatedDataStorage(root, _client(server, handle), "p", **options)


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _put(server, key, content: bytes) -> None:
    """An object as the plugin would have written it."""
    server.objects[key] = (
        content,
        {"etag": f'"{_sha(content)[:32]}"', "x-amz-meta-tessera-sha256": _sha(content)},
    )


def _append(root, *entities) -> Path:
    path = root / "logs" / CID / "rows.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        NewObservation(
            entity=entity,
            field="close",
            event_time="2026-01-02T21:00:00Z",
            known_at=AT,
            source=CID,
            payload_sha256="a" * 64,
            value=1.0,
        )
        for entity in entities
    ]
    DatedRowLog(path).append(rows, recorded_at="2026-01-02T22:00:05Z")
    return path


def _keep(store, *contents: bytes) -> list[str]:
    custody = store.custody(CID)
    return [
        custody.keep(RawPayload(f"https://example.com/{i}", content, AT, "text/plain"), CID)
        for i, content in enumerate(contents)
    ]


def _requests(server, method) -> list[str]:
    prefix = f"/{BUCKET}/"
    return [r.url.path.removeprefix(prefix) for r in server.requests if r.method == method]


def _assembled(server, key) -> bytes:
    """The file as the manifest describes it, read straight from the fake's objects."""
    manifest = json.loads(server.objects[f"{key}.manifest.json"][0])
    parts = [server.objects[key][0]]
    for item in manifest["segments"][1:]:
        parts.append(server.objects[f"{key}.segments/{item['offset']:020d}-{item['sha256']}"][0])
    return b"".join(parts)


# -- local writes (P2-18) -----------------------------------------------------------------------


def test_write_atomic_fsyncs_the_file_then_the_directory(tmp_path, monkeypatch):
    events, names = [], []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        events.append("dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
        real_fsync(fd)

    def replace(source, target):
        events.append("replace")
        names.append(str(source))
        real_replace(source, target)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    for _ in range(2):
        storage._write_atomic(tmp_path / "file", b"content")
    assert events == ["file", "replace", "dir"] * 2
    assert len(set(names)) == 2 and {os.path.dirname(n) for n in names} == {str(tmp_path)}
    assert os.listdir(tmp_path) == ["file"]


def test_a_failed_write_atomic_removes_its_temporary_file(tmp_path, monkeypatch):
    storage._write_atomic(tmp_path / "file", b"old")

    def fail(*_args):
        raise OSError("no space")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="no space"):
        storage._write_atomic(tmp_path / "file", b"new")
    assert os.listdir(tmp_path) == ["file"] and (tmp_path / "file").read_bytes() == b"old"


def _short(content: bytes) -> bytes:
    return content[: content.index(b"\n") + 1]


@pytest.mark.parametrize("damage", ["empty", "short", "torn"])
def test_a_short_local_log_is_fetched_again(tmp_path, server, caplog, damage):
    path = _append(tmp_path, "a", "b", "c")
    _open(tmp_path, server).sync_connector(CID)
    whole = path.read_bytes()
    path.write_bytes({"empty": b"", "short": _short(whole), "torn": whole[:-20]}[damage])
    with caplog.at_level(logging.WARNING):
        log = _open(tmp_path, server).log(CID)
    assert len(log) == 3 and path.read_bytes() == whole
    assert "fetched again" in caplog.text


def test_a_damaged_local_log_is_fetched_again_and_its_bytes_are_kept(tmp_path, server):
    path = _append(tmp_path, "a", "b")
    _open(tmp_path, server).sync_connector(CID)
    whole = path.read_bytes()
    damaged = whole.replace(b'"a"', b'"x"', 1)
    path.write_bytes(damaged)
    assert len(_open(tmp_path, server).log(CID)) == 2 and path.read_bytes() == whole
    [kept] = path.parent.glob("rows.jsonl.damaged-*")
    assert kept.read_bytes() == damaged


def test_a_valid_local_log_that_differs_is_never_overwritten(tmp_path, server, caplog):
    path = _append(tmp_path / "a", "a", "b")
    _open(tmp_path / "a", server).sync_connector(CID)
    path = _append(tmp_path / "b", "other")
    mine = path.read_bytes()
    store = _open(tmp_path / "b", server)
    with caplog.at_level(logging.WARNING):
        assert len(store.log(CID)) == 1
    assert path.read_bytes() == mine and "diverged" in caplog.text
    with pytest.raises(R2StorageError, match="ahead|diverged"):
        store.sync_connector(CID)


def test_a_corrupt_replica_does_not_replace_a_short_local_log(tmp_path, server):
    path = _append(tmp_path, "a", "b")
    _open(tmp_path, server).sync_connector(CID)
    short = _short(path.read_bytes())
    path.write_bytes(short)
    server.corrupt(LOG, b"evil\n")
    assert len(_open(tmp_path, server).log(CID)) == 1
    assert path.read_bytes() == short


def test_a_local_log_with_unsynced_rows_or_no_replica_is_used_as_it_is(tmp_path, server):
    path = _append(tmp_path, "a")
    assert len(_open(tmp_path, server).log(CID)) == 1  # nothing remote yet
    _open(tmp_path, server).sync_connector(CID)
    _append(tmp_path, "b")
    ahead = path.read_bytes()
    assert len(_open(tmp_path, server).log(CID)) == 2 and path.read_bytes() == ahead


def test_an_outage_does_not_stop_reads_of_a_local_log_and_is_remembered(tmp_path, server):
    _append(tmp_path, "a")
    server.raise_transport = True
    now = {"t": 0.0}
    for _ in range(3):
        assert len(_open(tmp_path, server, clock=lambda: now["t"]).log(CID)) == 1
    assert len(server.requests) == 1  # one attempt, then the failure is remembered
    now["t"] = storage.PROBE_TTL
    _open(tmp_path, server, clock=lambda: now["t"]).log(CID)
    assert len(server.requests) == 2


def test_a_log_is_not_replaced_while_a_writer_holds_its_lock(tmp_path, server):
    path = _append(tmp_path, "a", "b")
    _open(tmp_path, server).sync_connector(CID)
    whole = path.read_bytes()
    path.write_bytes(_short(whole))
    with DatedRowLog(path).locked():
        assert len(_open(tmp_path, server).log(CID)) == 1  # and does not wait for the lock
    assert len(_open(tmp_path, server).log(CID)) == 2


def test_a_verified_local_log_is_hashed_again_only_after_a_change(tmp_path, server, monkeypatch):
    path = _append(tmp_path, "a")
    _open(tmp_path, server).sync_connector(CID)
    hashed = []
    real = R2DatedDataStorage._holds
    monkeypatch.setattr(
        R2DatedDataStorage,
        "_holds",
        staticmethod(lambda local, remote: (hashed.append(len(local)), real(local, remote))[1]),
    )
    for _ in range(3):  # the data API opens the storage again for every request
        assert len(_open(tmp_path, server).log(CID)) == 1
    assert len(hashed) == 1
    _append(tmp_path, "b")
    assert len(_open(tmp_path, server).log(CID)) == 2 and len(hashed) == 2
    _open(tmp_path, server).sync_connector(CID)  # the remote changed, the file did not
    hashed.clear()
    whole = path.read_bytes()
    assert len(_open(tmp_path, server).log(CID)) == 2 and len(hashed) == 1
    path.write_bytes(_short(whole))
    assert len(_open(tmp_path, server).log(CID)) == 2 and path.read_bytes() == whole


# -- a batch whose writer died (P1-1) -----------------------------------------------------------


class Feed(Connector):
    connector_id = CID
    licence_label = "cc0"

    def __init__(self, *entities):
        self.entities = entities

    def fetch(self, request, context):
        yield RawPayload("mem:feed", json.dumps(self.entities).encode(), context.now())

    def normalize(self, payload):
        for entity in json.loads(payload.content):
            if entity == "bad":
                raise ValueError("bad row")
            yield Observation(entity, "close", "2026-01-02T21:00:00Z", 1)


def _ingest(store, *entities, at=AT):
    return ingest(
        Feed(*entities), {}, log=store.log(CID), custody=store.custody(CID), clock=lambda: at
    )


def _entities(log) -> list[str]:
    return [row.entity for row in log.rows()]


def _kill_mid_batch(store, monkeypatch, *entities, rows: int) -> bytes:
    """An ingest of ``entities`` killed when ``rows`` whole rows were written; the log before."""
    path = store.root / "logs" / CID / "rows.jsonl"
    before = path.read_bytes() if path.exists() else b""

    def killed(self, result):
        lines, _head = self.encode(result)
        with self.path.open("ab") as handle:
            handle.write("".join(line.rstrip("\n") + "\n" for line in lines[:rows]).encode())
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(DatedRowLog, "write", killed)
        with pytest.raises(KeyboardInterrupt):
            _ingest(store, *entities, at="2026-01-03T22:00:00Z")
    left = path.read_bytes()
    assert left.startswith(before) and left.count(b"\n") == before.count(b"\n") + rows
    assert store.custody(CID).journal()[-1]["event"] == "started"
    return before


@pytest.mark.parametrize(
    ("following", "status"), [(["a"], "unchanged"), (["bad"], "halted")], ids=["same", "halted"]
)
def test_part_of_a_killed_batch_is_never_replicated_or_restored(
    tmp_path, server, monkeypatch, following, status
):
    store = _open(tmp_path, server)
    assert _ingest(store, "a").status == "appended"
    store.sync_connector(CID)
    path = tmp_path / "logs" / CID / "rows.jsonl"
    before = _kill_mid_batch(store, monkeypatch, "b", "c", "d", rows=2)

    _open(tmp_path, server).sync_connector(CID)  # before any other ingest
    assert _assembled(server, LOG) == before == path.read_bytes()
    assert store.custody(CID).repairs()[-1]["event"] == "partial_batch_rolled_back"
    assert b"partial_batch_rolled_back" in _assembled(server, f"{CUSTODY}/{INGEST_JOURNAL}")

    report = _ingest(_open(tmp_path, server), *following, at="2026-01-04T22:00:00Z")
    assert report.status == status
    assert _entities(_open(tmp_path, server).log(CID)) == ["a"]
    _open(tmp_path, server).sync_connector(CID)
    assert _entities(_open(tmp_path, server).log(CID)) == ["a"]
    assert _assembled(server, LOG) == before == path.read_bytes()
    assert _entities(_open(tmp_path / "fresh", server).log(CID)) == ["a"]


def test_a_first_batch_that_was_killed_is_not_replicated(tmp_path, server, monkeypatch):
    store = _open(tmp_path, server)
    _kill_mid_batch(store, monkeypatch, "a", "b", rows=1)
    store.sync_connector(CID)
    assert _assembled(server, LOG) == b"" and len(_open(tmp_path, server).log(CID)) == 0


def test_a_damaged_log_with_a_journal_is_a_typed_sync_error(tmp_path, server):
    store = _open(tmp_path, server)
    _ingest(store, "a")
    path = tmp_path / "logs" / CID / "rows.jsonl"
    path.write_bytes(path.read_bytes().replace(b'"a"', b'"x"', 1))
    with pytest.raises(R2StorageError, match="local log cannot be verified"):
        store.sync_connector(CID)
    assert server.objects == {}


# -- malformed state (P2-19, P2-07) -------------------------------------------------------------

NOT_OBJECTS = [b"[]", b'"str"', b"123", b"null", b'{"sha256": "ab', b"\xff\xfe", b"{}"]


@pytest.mark.parametrize("line", NOT_OBJECTS)
def test_a_malformed_local_raw_index_is_a_typed_error(tmp_path, server, line):
    store = _open(tmp_path, server)
    _keep(store, b"one")
    with (tmp_path / "custody" / CID / RAW_INDEX).open("ab") as handle:
        handle.write(line)
    with pytest.raises(R2StorageError, match="malformed raw index") as caught:
        store.sync_connector(CID)
    assert caught.value.key == RAW_INDEX and caught.value.retryable is False


@pytest.mark.parametrize("line", NOT_OBJECTS)
def test_a_malformed_remote_raw_index_is_a_typed_error(tmp_path, server, line):
    _put(server, INDEX, line)
    with pytest.raises(R2StorageError, match="malformed raw index"):
        _open(tmp_path, server).custody(CID)
    assert not (tmp_path / "custody" / CID).exists()


SHA = "0" * 64
CUT = "dreq_" + "1" * 32


@pytest.mark.parametrize(
    "body",
    [
        *NOT_OBJECTS,
        b'{"files": null}',
        b'{"files": []}',
        b'{"files": [1]}',
        b'{"files": [{}]}',
        b'{"files": [{"name": "a"}]}',
        b'{"files": [{"name": "../a", "sha256": "%s"}]}' % SHA.encode(),
    ],
)
def test_a_malformed_cut_index_is_a_typed_error(tmp_path, server, body):
    _put(server, f"p/v1/cuts/{CUT}/_index.json", body)
    with pytest.raises(R2StorageError, match="malformed cut index"):
        _open(tmp_path, server).cut_directory(CUT)


def _segment(offset=0, size=1, sha=SHA):
    return {"offset": offset, "size": size, "sha256": sha}


def _manifest(**changes) -> bytes:
    body = {"format": segments.FORMAT, "size": 1, "sha256": SHA, "segments": [_segment()]}
    return json.dumps(body | changes).encode()


@pytest.mark.parametrize(
    "body",
    [
        *NOT_OBJECTS,
        _manifest(format="other"),
        _manifest(segments=None),
        _manifest(segments=[]),
        _manifest(segments=["x"]),
        _manifest(segments=[_segment(size="1")]),
        _manifest(segments=[_segment(size=True)]),
        _manifest(segments=[_segment(size=-1)]),
        _manifest(segments=[_segment(sha="../../other")]),
        _manifest(segments=[_segment(), _segment(offset=5)], size=2),
        _manifest(size=2),
        _manifest(sha256=None),
    ],
)
def test_a_malformed_manifest_is_a_typed_error(tmp_path, server, body):
    _put(server, LOG, b"x")
    _put(server, f"{LOG}.manifest.json", body)
    with pytest.raises(R2StorageError, match="malformed segment manifest"):
        _open(tmp_path, server).log(CID)
    assert not (tmp_path / "logs" / CID / "rows.jsonl").exists()


# -- one snapshot, and blobs that are really there (P2-15) ----------------------------------------


def test_the_sync_reads_the_index_once_so_a_later_payload_waits_for_the_next(tmp_path, server):
    """A payload kept while blobs upload must not reach the remote index without its blob."""
    _append(tmp_path, "a")
    late: list[str] = []

    def handle(request):
        if request.method == "PUT" and "/raw/" in request.url.path and not late:
            late.extend(_keep(store, b"late"))
        return server.handle(request)

    store = _open(tmp_path, server, handle)
    [first] = _keep(store, b"first")
    store.sync_connector(CID)
    [digest] = late
    named = [json.loads(line)["sha256"] for line in server.objects[INDEX][0].splitlines()]
    assert named == [first]
    assert f"{CUSTODY}/raw/{digest[:2]}/{digest}" not in server.objects
    store.sync_connector(CID)
    assert digest.encode() in _assembled(server, INDEX)
    assert f"{CUSTODY}/raw/{digest[:2]}/{digest}" in server.objects


def test_the_snapshot_waits_for_the_writer_of_the_log(tmp_path, server):
    path = _append(tmp_path, "a")
    store = _open(tmp_path, server)
    done = threading.Event()

    def sync():
        store.sync_connector(CID)
        done.set()

    with path.with_name("rows.jsonl.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        thread = threading.Thread(target=sync)
        thread.start()
        assert not done.wait(0.2) and server.requests == []
    thread.join(10)
    assert done.is_set() and server.objects[LOG][0] == path.read_bytes()


def test_the_lock_is_not_held_while_uploading(tmp_path, server):
    path = _append(tmp_path, "a")
    held = []

    def handle(request):
        with path.with_name("rows.jsonl.lock").open("a") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(request.url.path)
        return server.handle(request)

    _open(tmp_path, server, handle).sync_connector(CID)
    assert held == [] and LOG in server.objects


def test_an_already_pushed_blob_is_checked_and_sent_again_when_missing(tmp_path, server):
    store = _open(tmp_path, server)
    kept, lost = _keep(store, b"kept", b"lost")
    store.sync_connector(CID)
    keys = [f"{CUSTODY}/raw/{digest[:2]}/{digest}" for digest in (kept, lost)]
    del server.objects[keys[1]]
    server.requests.clear()
    stats = store.sync_connector(CID)
    assert set(keys) <= set(_requests(server, "HEAD"))
    assert _requests(server, "PUT") == [keys[1]] and stats["objects_written"] == 1
    assert server.objects[keys[1]][0] == b"lost"


def test_a_missing_local_payload_is_a_typed_error(tmp_path, server):
    store = _open(tmp_path, server)
    [digest] = _keep(store, b"one")
    (tmp_path / "custody" / CID / "raw" / digest[:2] / digest).unlink()
    with pytest.raises(R2StorageError, match="local raw payload is missing"):
        store.sync_connector(CID)
    assert server.objects == {}


# -- segments and the manifest (P2-16) ------------------------------------------------------------


def test_each_sync_sends_only_the_new_bytes(tmp_path, server):
    path, sizes = _append(tmp_path, "a", "b"), []
    for more in ([], ["c"], ["d", "e"], []):
        if more:
            _append(tmp_path, *more)
        sizes.append(path.stat().st_size)
        server.requests.clear()
        stats = _open(tmp_path, server).sync_connector(CID)
        new = sizes[-1] - (sizes[-2] if len(sizes) > 1 else 0)
        assert stats["bytes_written"] == new
        assert (stats["objects_written"], stats["manifests_written"]) == ((1, 1) if new else (0, 0))
        written = [r for r in server.requests if r.method == "PUT"]
        assert len(written) == (2 if new else 0)
        if new:
            data, manifest = written
            assert data.headers["if-none-match"] == "*" and len(data.content) == new
            conditions = {"if-match", "if-none-match"} & set(manifest.headers)
            assert conditions == {"if-match" if len(sizes) > 1 else "if-none-match"}
            assert manifest.url.path.endswith("/rows.jsonl.manifest.json")
    assert _assembled(server, LOG) == path.read_bytes()
    fresh = _open(tmp_path / "fresh", server)
    assert len(fresh.log(CID)) == 5
    assert (tmp_path / "fresh/logs" / CID / "rows.jsonl").read_bytes() == path.read_bytes()
    verified = _open(tmp_path, server).verify_connector(CID)
    assert verified["remote_sha256"] == _sha(path.read_bytes())
    assert verified["remote_is_prefix_of_local"] is True


def test_custody_journals_are_segmented_and_pulled_back(tmp_path, server):
    store = _open(tmp_path, server)
    digests = _keep(store, b"one")
    store.sync_connector(CID)
    digests += _keep(store, b"two")
    store.sync_connector(CID)
    fresh = _open(tmp_path / "fresh", server).custody(CID)
    assert [entry["sha256"] for entry in fresh.index()] == digests
    assert [fresh.read(digest) for digest in digests] == [b"one", b"two"]


def test_a_legacy_single_object_is_read_and_then_extended_in_place(tmp_path, server):
    path = _append(tmp_path, "a", "b")
    legacy = path.read_bytes()
    _put(server, LOG, legacy)  # what plugin 0.1 wrote: the whole log, no manifest
    assert len(_open(tmp_path / "reader", server).log(CID)) == 2
    assert _open(tmp_path, server).sync_connector(CID)["objects_written"] == 0
    assert list(server.objects) == [LOG]  # nothing new: no manifest needed yet
    _append(tmp_path, "c")
    stats = _open(tmp_path, server).sync_connector(CID)
    assert stats["bytes_written"] == path.stat().st_size - len(legacy)
    assert server.objects[LOG][0] == legacy  # adopted as the first segment, not sent again
    assert _assembled(server, LOG) == path.read_bytes()


def test_a_segment_left_by_a_failed_sync_is_reused(tmp_path, server):
    path = _append(tmp_path, "a")
    _open(tmp_path, server).sync_connector(CID)
    _append(tmp_path, "b")

    def no_manifest(request):
        if request.method == "PUT" and request.url.path.endswith(".manifest.json"):
            return httpx.Response(503)
        return server.handle(request)

    with pytest.raises(R2StorageError, match="503"):
        _open(tmp_path, server, no_manifest).sync_connector(CID)
    # the segment is there but not published: readers still see the old, whole log
    assert len([key for key in server.objects if ".segments/" in key]) == 1
    assert len(_open(tmp_path / "reader", server).log(CID)) == 1
    stats = _open(tmp_path, server).sync_connector(CID)
    assert (stats["objects_written"], stats["manifests_written"]) == (0, 1)
    assert _assembled(server, LOG) == path.read_bytes()


def _racing(server, race):
    """Runs ``race`` once, right before the first conditional manifest replacement."""
    pending = [race]

    def handle(request):
        if request.method == "PUT" and "if-match" in request.headers and pending:
            pending.pop()()
        return server.handle(request)

    return handle


def test_a_lost_race_against_the_same_history_is_planned_again(tmp_path, server):
    path = _append(tmp_path / "a", "a")
    _open(tmp_path / "a", server).sync_connector(CID)
    _append(tmp_path / "a", "b")
    behind = path.read_bytes()
    other = tmp_path / "b" / "logs" / CID / "rows.jsonl"
    other.parent.mkdir(parents=True)
    other.write_bytes(behind)
    _append(tmp_path / "a", "c")
    race = _racing(server, lambda: _open(tmp_path / "b", server).sync_connector(CID))
    stats = _open(tmp_path / "a", server, race).sync_connector(CID)
    assert stats["manifests_written"] == 1
    manifest = json.loads(server.objects[f"{LOG}.manifest.json"][0])
    assert len(manifest["segments"]) == 3  # a, then the racer's b, then c
    assert _assembled(server, LOG) == path.read_bytes()


def test_a_lost_race_against_another_history_fails_closed(tmp_path, server):
    path = _append(tmp_path / "a", "a")
    _open(tmp_path / "a", server).sync_connector(CID)
    other = tmp_path / "b" / "logs" / CID / "rows.jsonl"
    other.parent.mkdir(parents=True)
    other.write_bytes(path.read_bytes())
    _append(tmp_path / "a", "mine")
    _append(tmp_path / "b", "them")
    race = _racing(server, lambda: _open(tmp_path / "b", server).sync_connector(CID))
    with pytest.raises(R2StorageError, match="diverged"):
        _open(tmp_path / "a", server, race).sync_connector(CID)
    assert _assembled(server, LOG) == other.read_bytes()


def test_a_manifest_that_keeps_changing_is_a_conflict_after_bounded_tries(tmp_path, server):
    _append(tmp_path, "a")
    _open(tmp_path, server).sync_connector(CID)
    _append(tmp_path, "b")
    refused = []

    def handle(request):
        if request.method == "PUT" and "if-match" in request.headers:
            refused.append(request)
            return httpx.Response(412)
        return server.handle(request)

    with pytest.raises(R2Conflict, match="kept changing"):
        _open(tmp_path, server, handle).sync_connector(CID)
    assert len(refused) == segments.SYNC_ATTEMPTS


def test_an_old_plugin_that_replaced_the_first_segment_is_noticed(tmp_path, server):
    path = _append(tmp_path, "a")
    _open(tmp_path, server).sync_connector(CID)
    _append(tmp_path, "b")
    _put(server, LOG, path.read_bytes())  # plugin 0.1 rewrote the whole object
    with pytest.raises(R2StorageError, match="diverged from its own manifest"):
        _open(tmp_path, server).sync_connector(CID)
    with pytest.raises(R2StorageError, match="sha256 mismatch"):
        _open(tmp_path / "fresh", server).log(CID)


def test_a_missing_or_damaged_segment_is_never_written_locally(tmp_path, server):
    _append(tmp_path, "a")
    _open(tmp_path, server).sync_connector(CID)
    _append(tmp_path, "b")
    _open(tmp_path, server).sync_connector(CID)
    [key] = [key for key in server.objects if ".segments/" in key]
    saved = server.objects[key]
    server.corrupt(key, b"evil")
    with pytest.raises(R2StorageError, match="sha256 mismatch"):
        _open(tmp_path / "fresh", server).log(CID)
    del server.objects[key]
    with pytest.raises(R2StorageError, match="object not found"):
        _open(tmp_path / "fresh", server).log(CID)
    assert not (tmp_path / "fresh" / "logs").exists()
    server.objects[key] = saved
    assert len(_open(tmp_path / "fresh", server).log(CID)) == 2


def test_a_large_file_is_cut_at_line_ends(server, monkeypatch):
    monkeypatch.setattr(segments, "MAX_SEGMENT_BYTES", 10)
    content = b"12345\n789\nabcdefghijklmnop\nx\n"
    stats = {"objects_written": 0, "bytes_written": 0}
    client = _client(server)
    segments.append(client, "k", content, stats)
    manifest = json.loads(server.objects["k.manifest.json"][0])
    assert [item["size"] for item in manifest["segments"]] == [10, 17, 2]
    assert segments.read(client, "k") == content and stats["objects_written"] == 3


def test_an_unfinished_last_log_line_is_not_replicated(tmp_path, server):
    path = _append(tmp_path, "a")
    whole = path.read_bytes()
    path.write_bytes(whole + b'{"torn')
    assert _open(tmp_path, server).sync_connector(CID)["log_sha256"] == _sha(whole)
    assert server.objects[LOG][0] == whole
