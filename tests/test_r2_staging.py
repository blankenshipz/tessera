"""Worker staging (ADR 0357): load, process, publish, unload, over the loopback stand-in."""

# ruff: noqa: F811
from __future__ import annotations

import copy
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

R2_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-storage-cloudflare-r2" / "src"
if str(R2_SRC) not in sys.path:
    sys.path.insert(0, str(R2_SRC))

from s3_standin import Fault, s3_standin  # noqa: E402, F401
from tessera_storage_cloudflare_r2 import (  # noqa: E402
    R2DatedDataStorage,
    R2StorageError,
    plans,
    staging,
)
from tessera_storage_cloudflare_r2.sigv4 import presign, presign_with_headers  # noqa: E402
from tessera_storage_cloudflare_r2.staging import StagingError, hydrate, staged  # noqa: E402
from test_r2_licensed_opt_in import (  # noqa: E402, F401
    AT,
    CUT,
    GHOST,
    LABEL,
    OPEN,
    OPT_IN,
    VENDOR,
    client,
    fill,
    labels,
    source,
    write_cut,
)

from tessera_control.dated_rows import CutSource, DatedRowLog, NewObservation  # noqa: E402
from tessera_control.dated_rows_segments import write_segmented_cut  # noqa: E402
from tessera_control.segment_store import SegmentStore  # noqa: E402

BIG = 10**9
FOR = {"issued_for": "a test worker"}


def left(scratch: Path) -> list[str]:
    """What is under the scratch root, but for the lock file that always stays there."""
    return [path.name for path in scratch.iterdir() if path.name != staging.ROOT_LOCK]


def sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


@pytest.fixture
def store(tmp_path, client):
    return R2DatedDataStorage(tmp_path / "host", client, "p", **OPT_IN)


@pytest.fixture
def scratch(tmp_path):
    root = tmp_path / "scratch"
    root.mkdir()
    return root


@pytest.fixture
def library(store, tmp_path):
    root = tmp_path / "library"
    contents = {"day/a.csv": b"a" * 1000, "day/b.csv": b"b" * 2000, "empty.csv": b""}
    for name, content in contents.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(content)
    files = {name: (sha(content), len(content)) for name, content in contents.items()}
    report = store.publish_library(VENDOR, root, files)
    return root, files, report


def document(plan) -> dict:
    return copy.deepcopy(dict(plan._document))


# -- plans ---------------------------------------------------------------------------------------


def test_presigning_with_the_host_alone_equals_the_core_signer():
    common = {
        "method": "GET",
        "path": "/b/a key",
        "access_key_id": "k",
        "secret_access_key": "s",
        "region": "auto",
        "service": "s3",
        "timestamp": "20260102T030405Z",
        "expires": 60,
    }
    mine = presign_with_headers(headers={"host": "h.example"}, **common)
    assert mine == presign(host="h.example", **common)


def test_a_plan_holds_no_secret_and_never_shows_a_url(store, library, s3_standin, tmp_path):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"], max_outputs=2)
    path = tmp_path / "plan.json"
    plan.write(path)
    assert path.stat().st_mode & 0o777 == 0o600
    text = path.read_text()
    assert s3_standin.secret not in text
    assert "secret" not in text.lower() and "credential-ref" not in text
    signatures = [url.split("X-Amz-Signature=")[1] for url in text.split('"') if "X-Amz-" in url]
    assert len(signatures) == 3 + 2 + 1
    shown = repr(plan) + str(plan) + repr(plan.files[0].parts[0].url) + str(plan.outputs)
    assert not any(signature in shown for signature in signatures)
    assert s3_standin.endpoint not in shown and "http" not in shown
    assert document(staging.load_plan(path)) == document(plan)
    with pytest.raises(FileExistsError):
        plan.write(path)


def test_a_plan_lists_only_the_objects_of_the_selected_slice(store, library, s3_standin):
    fileset_id = library[2]["fileset_id"]
    plan = store.staging_plan(**FOR, fileset_id=fileset_id, only=["day/"])
    assert [item.path for item in plan.files] == ["day/a.csv", "day/b.csv"]
    assert plan.total_bytes == 3000 and plan.outputs is None
    assert plan.licence_labels == (LABEL,)
    with pytest.raises(R2StorageError, match="not in the dataset"):
        store.staging_plan(**FOR, fileset_id=fileset_id, only=["day/a.csv", "day/c.csv"])
    with pytest.raises(ValueError, match="exactly one"):
        store.staging_plan(**FOR, fileset_id=fileset_id, cut_id=CUT)
    for expires in (59, 3601, True):
        with pytest.raises(ValueError, match="60 to 3600"):
            store.staging_plan(**FOR, fileset_id=fileset_id, expires=expires)
    with pytest.raises(R2StorageError, match="stays local"):
        store.staging_plan(**FOR, connector_id=GHOST)


def test_an_expired_plan_is_refused_by_the_worker_and_by_the_store(
    store, library, scratch, s3_standin
):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"], expires=60)
    with pytest.raises(StagingError, match="plan_expired"):
        hydrate(plan, scratch, budget_bytes=BIG, now=lambda: time.time() + 61)
    s3_standin.clock = lambda: datetime.now(UTC) + timedelta(seconds=90)
    with pytest.raises(StagingError, match="load_failed.*HTTP 403.*expired") as caught:
        hydrate(plan, scratch, budget_bytes=BIG)
    assert "http://" not in str(caught.value) and "X-Amz" not in repr(caught.value)
    assert caught.value.__cause__ is None
    assert left(scratch) == []


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(secret_access_key="x"),
        lambda d: d["files"][0].update(path="../escape"),
        lambda d: d["files"][0].update(path="/etc/passwd"),
        lambda d: d["files"][0].update(path="day"),  # where day/b.csv needs a directory
        lambda d: d["files"][0].update(size=1),
        lambda d: d["files"].append(d["files"][0]),
        lambda d: d["files"][0]["parts"][0].update(url="http://storage.example.com/x"),
        lambda d: d["files"][0]["parts"][0].update(url="file:///etc/passwd"),
        lambda d: d["files"][0]["parts"][0].update(
            url=d["files"][0]["parts"][0]["url"].replace("Expires=900", "Expires=90000")
        ),
        lambda d: d.update(expires_at="2099-01-01T00:00:00Z"),
    ],
)
def test_a_malformed_plan_is_refused(store, library, change):
    given = document(store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"]))
    change(given)
    with pytest.raises(StagingError, match="plan_invalid|path_invalid") as caught:
        staging.parse_plan(given)
    assert "X-Amz" not in str(caught.value)


def lifetimes(plan) -> tuple[set[str], set[str]]:
    """What the URLs themselves say: the downloads' and the uploads' seconds."""

    def seconds(url) -> str:
        return url.reveal().split("X-Amz-Expires=")[1].split("&")[0]

    downloads = {seconds(part.url) for item in plan.files for part in item.parts}
    return downloads, {seconds(url) for url in (*plan.outputs.urls, plan.outputs.manifest_url)}


def test_uploads_can_outlive_the_downloads(store, library, s3_standin, tmp_path):
    options = {**FOR, "fileset_id": library[2]["fileset_id"], "max_outputs": 2}
    plan = store.staging_plan(**options, expires=3600, output_expires=86400, now=lambda: 1.8e9)
    plan.write(tmp_path / "plan.json")
    read = staging.load_plan(tmp_path / "plan.json")
    assert lifetimes(read) == ({"3600"}, {"86400"})
    assert (read.expired(1.8e9 + 3600), read.outputs_expired(1.8e9 + 86399)) == (True, False)
    assert read.outputs_expired(1.8e9 + 86400)
    record = json.loads(s3_standin.objects[f"p/v1/staging/{plan.session}/session.json"].body)
    assert record["outputs_expire_at"] == read.outputs.expires_at
    assert "X-Amz" not in json.dumps(record) and s3_standin.secret not in json.dumps(record)
    shown = repr(read) + str(read.outputs)
    assert "X-Amz" not in shown and "http" not in shown


def test_without_a_longer_upload_life_a_plan_is_as_before(store, library):
    options = {**FOR, "fileset_id": library[2]["fileset_id"], "max_outputs": 1}
    for given in ({}, {"expires": 3600}, {"expires": 3600, "output_expires": 3600}):
        plan = store.staging_plan(**options, **given)
        assert set(document(plan)["outputs"]) == {"urls", "manifest_url", "max_bytes"}
        seconds = str(given.get("expires", 900))
        assert lifetimes(plan) == ({seconds}, {seconds})
        assert plan.outputs.expires_at == plan.expires_at
        assert document(staging.parse_plan(document(plan))) == document(plan)


def test_the_life_of_uploads_is_bounded_when_issued(store, library, s3_standin):
    fileset_id = library[2]["fileset_id"]
    session = store.staging_plan(**FOR, fileset_id=fileset_id, max_outputs=1).session
    before = s3_standin.keys()
    for bad in (0, -1, 899, 86401, 604800, True, 3600.0, "3600"):
        with pytest.raises(ValueError, match="output_expires must be from expires"):
            store.staging_plan(**FOR, fileset_id=fileset_id, max_outputs=1, output_expires=bad)
        with pytest.raises(ValueError, match="output_expires must be from expires"):
            store.renew_outputs(session, output_expires=bad)
    with pytest.raises(ValueError, match="needs max_outputs"):
        store.staging_plan(**FOR, fileset_id=fileset_id, output_expires=7200)
    with pytest.raises(ValueError, match="60 to 3600"):  # the downloads keep their own limit
        store.staging_plan(
            **FOR, fileset_id=fileset_id, max_outputs=1, expires=7200, output_expires=7200
        )
    assert s3_standin.keys() == before


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["outputs"].pop("expires_at"),  # then the uploads may live an hour only
        lambda d: d["outputs"].update(expires_at="2027-01-15T08:59:59Z"),  # before the downloads
        lambda d: d["outputs"].update(expires_at="2027-01-15T09:30:00Z"),  # before its URLs end
        lambda d: d["outputs"].update(expires_at="2027-01-16T08:00:01Z"),  # over a day
        lambda d: d["outputs"].update(expires_at=86400),
        lambda d: d["outputs"].update(expires_at=None),
        lambda d: d["outputs"].update(token="x"),
        lambda d: d["outputs"].update(
            manifest_url=d["outputs"]["manifest_url"].replace("Expires=7200", "Expires=86401")
        ),
        lambda d: d["files"][0]["parts"][0].update(url=d["outputs"]["urls"][0]),
    ],
)
def test_a_malformed_upload_life_is_refused_by_the_worker(store, library, change):
    plan = store.staging_plan(
        **FOR,
        fileset_id=library[2]["fileset_id"],
        max_outputs=1,
        expires=3600,
        output_expires=7200,
        now=lambda: 1.8e9,
    )
    assert (plan.expires_at, plan.outputs.expires_at) == (
        "2027-01-15T09:00:00Z",
        "2027-01-15T10:00:00Z",
    )
    given = document(plan)
    change(given)
    with pytest.raises(StagingError, match="plan_invalid") as caught:
        staging.parse_plan(given)
    assert "X-Amz" not in str(caught.value)


def test_the_record_says_who_a_plan_is_for_and_the_plan_does_not(store, library, s3_standin):
    fileset_id = library[2]["fileset_id"]
    worker = "rented host 0f8fad5b-d9cb-469f-a165-70867728950e, provider X"
    plan = store.staging_plan(fileset_id=fileset_id, issued_for=worker, issued_by="the operator")
    record = json.loads(s3_standin.objects[f"p/v1/staging/{plan.session}/session.json"].body)
    assert (record["issued_for"], record["issued_by"]) == (worker, "the operator")
    assert worker not in json.dumps(document(plan))
    before = s3_standin.keys()
    with pytest.raises(TypeError, match="issued_for"):
        store.staging_plan(fileset_id=fileset_id)
    secret = "ab" * 20  # long enough to look like a key
    for bad in ("", "  ", "x " * 101, "two\nlines", None, 7, f"key {secret}", "https://h/x"):
        with pytest.raises(ValueError, match="issued_for") as caught:
            store.staging_plan(fileset_id=fileset_id, issued_for=bad)
        assert secret not in str(caught.value)
        if bad is not None:
            with pytest.raises(ValueError, match="issued_by"):
                store.staging_plan(**FOR, fileset_id=fileset_id, issued_by=bad)
    assert s3_standin.keys() == before


# -- datasets ------------------------------------------------------------------------------------


def test_a_connector_is_loaded_as_a_data_root(store, scratch):
    first = fill(store, VENDOR)
    store.sync_connector(VENDOR)
    log = DatedRowLog(store.root / "logs" / VENDOR / "rows.jsonl")
    later = "2026-01-03T22:00:00Z"
    row = NewObservation("e1", "close", "2026-01-03T21:00:00Z", later, VENDOR, "b" * 64, 2.0)
    log.append([row], recorded_at=later)
    store.sync_connector(VENDOR)  # the remote log is two segments now
    plan = store.staging_plan(**FOR, connector_id=VENDOR)
    item = next(f for f in plan.files if f.path.endswith("rows.jsonl"))
    assert len(item.parts) == 2 and item.parts[0].size == len(first)
    with staged(plan, scratch, budget_bytes=BIG) as session:
        from tessera_control.dated_data_store import LocalDatedDataStorage

        local = LocalDatedDataStorage(session.data)
        assert len(local.log(VENDOR)) == 2
        digest = local.custody(VENDOR).index()[0]["sha256"]
        assert local.custody(VENDOR).read(digest) == b"raw " + VENDOR.encode()


def test_a_segmented_cut_is_loaded_whole_or_by_segment(store, scratch):
    fill(store, VENDOR)
    log = DatedRowLog(store.root / "logs" / VENDOR / "rows.jsonl")
    later = "2026-02-03T22:00:00Z"
    row = NewObservation("e1", "close", "2026-02-03T21:00:00Z", later, VENDOR, "b" * 64, 2.0)
    log.append([row], recorded_at=later)
    manifest = write_segmented_cut(
        log,
        store.root / "cuts" / CUT,
        store=SegmentStore(store.root),
        as_of="2026-03-01T00:00:00Z",
        sources=[CutSource(VENDOR, LABEL, "source")],
        mode="vintages",
    )
    store.publish_cut(CUT)
    paths = [entry["path"] for entry in manifest["segments"]]
    assert len(paths) == 2
    whole = store.staging_plan(**FOR, cut_id=CUT)
    assert {f.path for f in whole.files} == {
        f"cuts/{CUT}/{name}" for name in ["dated-rows.json", *paths]
    }
    one = store.staging_plan(**FOR, cut_id=CUT, only=[f"cuts/{CUT}/{paths[1]}"])
    with staged(one, scratch, budget_bytes=BIG) as session:
        found = sorted(p.name for p in session.data.rglob("*") if p.is_file())
        assert found == ["dated-rows.json", "part-0000.jsonl"]
        content = (session.data / "cuts" / CUT / paths[1]).read_bytes()
        assert sha(content) == manifest["segments"][1]["sha256"]


def test_an_unlicensed_cut_needs_no_opt_in(tmp_path, client, scratch):
    plain = R2DatedDataStorage(tmp_path / "host", client, "p")
    write_cut(plain, [source(OPEN, "cc0")])
    plain.publish_cut(CUT)
    plan = plain.staging_plan(**FOR, cut_id=CUT)
    assert plan.licence_labels == ()
    with staged(plan, scratch, budget_bytes=BIG) as session:
        assert (session.data / "cuts" / CUT / "dated-rows.jsonl").read_bytes() == b"{}\n"


def test_a_library_is_stored_once_and_its_changed_files_only(store, library):
    root, files, report = library
    assert report["objects_written"] == 3 and report["licence_labels"] == [LABEL]
    again = store.publish_library(VENDOR, root, files)
    assert again["objects_written"] == 0 and again["fileset_id"] == report["fileset_id"]
    (root / "day/a.csv").write_bytes(b"c" * 10)
    with pytest.raises(R2StorageError, match="not the one described"):
        store.publish_library(VENDOR, root, {**files, "day/a.csv": (sha(b"x"), 10)})
    newer = store.publish_library(VENDOR, root, {**files, "day/a.csv": (sha(b"c" * 10), 10)})
    assert newer["objects_written"] == 1 and newer["fileset_id"] != report["fileset_id"]
    (root / "link.csv").symlink_to("day/b.csv")
    with pytest.raises(R2StorageError, match="by a link"):
        store.publish_library(VENDOR, root, {"link.csv": files["day/b.csv"]})
    kinds = {entry.kind for entry in store.audit_replicas().licensed}
    assert kinds == {"file", "fileset"}


@pytest.mark.parametrize("line", [b"[]", b"7", b'{"sha256": "%s", "size": -1}' % (b"a" * 64)])
def test_a_malformed_raw_index_is_refused(store, monkeypatch, line):
    fill(store, VENDOR)
    store.sync_connector(VENDOR)
    monkeypatch.setattr(plans.segments, "read", lambda client, key: line + b"\n")
    with pytest.raises(R2StorageError, match="malformed raw index"):
        store.staging_plan(**FOR, connector_id=VENDOR)


def test_a_fileset_with_a_malformed_licence_label_is_refused(store, library, scratch, s3_standin):
    plan = published(store, library, scratch, {"a": b"result"})
    store.accept_outputs(plan.session)
    stored = s3_standin.objects[f"p/v1/filesets/{plan.session}/manifest.json"]
    body = json.dumps({**json.loads(stored.body), "licence_labels": ["Not A Label"]}).encode()
    monkey = store.client.get
    store.client.get = lambda key, **options: body
    try:
        with pytest.raises(R2StorageError, match="malformed fileset manifest"):
            store.fileset(plan.session)
    finally:
        store.client.get = monkey


# -- load ----------------------------------------------------------------------------------------


def test_loaded_files_are_verified_and_removed_afterwards(store, library, scratch, s3_standin):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"])
    s3_standin.inject(Fault("GET", status=503))  # one transient failure is retried
    s3_standin.inject(Fault("GET", truncate=True))
    with staged(plan, scratch, budget_bytes=3000, sleep=lambda s: None) as session:
        assert (session.data / "day/b.csv").read_bytes() == b"b" * 2000
        assert (session.data / "empty.csv").read_bytes() == b""
        assert session.directory.stat().st_mode & 0o777 == 0o700
        with pytest.raises(StagingError, match="scratch_exists"):
            hydrate(plan, scratch, budget_bytes=BIG)
    assert left(scratch) == []


def test_tampered_bytes_are_refused_and_leave_nothing(store, library, scratch, s3_standin):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"])
    key = next(k for k in s3_standin.keys() if k.endswith(library[1]["day/b.csv"][0]))
    s3_standin.corrupt(key)
    with pytest.raises(StagingError, match="digest_mismatch: day/b.csv"):
        hydrate(plan, scratch, budget_bytes=BIG)
    s3_standin.objects[key].body += b"more"
    with pytest.raises(StagingError, match="digest_mismatch"):
        hydrate(plan, scratch, budget_bytes=BIG)
    assert left(scratch) == []


def test_a_slice_over_the_budget_or_the_disk_is_refused_before_a_request(
    store, library, scratch, s3_standin
):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"])
    s3_standin.requests.clear()
    with pytest.raises(StagingError, match="scratch_budget_exceeded: the slice is 3000 bytes"):
        hydrate(plan, scratch, budget_bytes=2999)
    with pytest.raises(StagingError, match="scratch_disk_full"):
        hydrate(plan, scratch, budget_bytes=BIG, reserve_bytes=10**18)
    assert s3_standin.requests == [] and left(scratch) == []
    other = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"])
    with staged(plan, scratch, budget_bytes=5000):  # what another session holds counts
        with pytest.raises(StagingError, match="other sessions hold 3000"):
            hydrate(other, scratch, budget_bytes=5000)


def test_the_work_allowance_counts_and_is_claimed_before_it_is_used(
    store, library, scratch, monkeypatch
):
    fileset_id = library[2]["fileset_id"]
    plan, other = (store.staging_plan(**FOR, fileset_id=fileset_id) for _ in range(2))
    with pytest.raises(StagingError, match="the work allowance 2001 and other"):
        hydrate(plan, scratch, budget_bytes=5000, work_bytes=2001)
    for bad in (-1, True, 1.5):
        with pytest.raises(StagingError, match="scratch_budget_invalid"):
            hydrate(plan, scratch, budget_bytes=BIG, work_bytes=bad)
    with staged(plan, scratch, budget_bytes=5000, work_bytes=2000) as session:
        with pytest.raises(StagingError, match="other sessions hold 5000"):
            hydrate(other, scratch, budget_bytes=7999)
        # The disk: 3000 wanted and 2000 that the first job may still write.
        monkeypatch.setattr(staging.shutil, "disk_usage", lambda path: SimpleNamespace(free=4999))
        with pytest.raises(StagingError, match="scratch_disk_full.*may still use 2000"):
            hydrate(other, scratch, budget_bytes=BIG, reserve_bytes=0)
        monkeypatch.undo()
        (session.out / "more").write_bytes(b"x" * 4000)  # more than it claimed
        with pytest.raises(StagingError, match="other sessions hold 7000"):
            hydrate(other, scratch, budget_bytes=9999)


def test_of_two_loads_at_once_only_one_gets_the_budget(store, library, scratch, monkeypatch):
    fileset_id = library[2]["fileset_id"]
    both = [store.staging_plan(**FOR, fileset_id=fileset_id) for _ in range(2)]
    checked = staging.check_budget

    def slow(*arguments, **options):
        checked(*arguments, **options)
        time.sleep(0.3)  # without the root lock the other load would pass its check here

    monkeypatch.setattr(staging, "check_budget", slow)

    def load(plan):
        try:
            return hydrate(plan, scratch, budget_bytes=5000)
        except StagingError as error:
            return error.code

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(load, both))
    assert results.count("scratch_budget_exceeded") == 1
    next(item for item in results if isinstance(item, staging.Session)).evict()
    assert left(scratch) == []


def test_a_load_whose_directory_another_process_took_is_refused(
    store, library, scratch, monkeypatch
):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"])
    monkeypatch.setattr(staging, "_lock", lambda directory: None)
    with pytest.raises(StagingError, match="scratch_in_use"):
        hydrate(plan, scratch, budget_bytes=BIG)
    assert left(scratch) == [staging.DIRECTORY_PREFIX + plan.session]  # not ours to remove


# -- unload --------------------------------------------------------------------------------------


def test_scratch_is_removed_after_an_exception_too(store, library, scratch):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"])
    with pytest.raises(RuntimeError, match="the job failed"):
        with staged(plan, scratch, budget_bytes=BIG) as session:
            sealed = session.out / "sealed"
            sealed.mkdir()
            (sealed / "x").write_bytes(b"x")
            sealed.chmod(0o500)
            raise RuntimeError("the job failed")
    assert left(scratch) == []


def test_evict_and_sweep_touch_only_idle_session_directories(store, library, scratch):
    fileset_id = library[2]["fileset_id"]
    bystanders = [scratch / "tessera-stage-notes", scratch / "other"]
    for path in bystanders:
        path.mkdir()
    (scratch / ("tessera-stage-stg_" + "0" * 32)).symlink_to(bystanders[1])
    held, idle, recent = (
        hydrate(store.staging_plan(**FOR, fileset_id=fileset_id), scratch, budget_bytes=BIG)
        for _ in range(3)
    )
    idle.release()
    recent.release()
    old = time.time() - 7200
    for session in (held, idle):
        os.utime(session.directory / ".lock", (old, old))
    with pytest.raises(StagingError, match="scratch_in_use"):
        staging.evict(scratch, held.plan.session)
    assert staging.sweep(scratch, older_than=3600) == [idle.plan.session]
    assert staging.evict(scratch, recent.plan.session) is True
    assert staging.evict(scratch, recent.plan.session) is False
    assert staging.evict(scratch, "stg_" + "0" * 32) is False  # a link is not a session
    with pytest.raises(StagingError, match="session_invalid"):
        staging.evict(scratch, "../other")
    assert held.evict() is True
    assert sorted(left(scratch)) == sorted(
        ["other", "tessera-stage-notes", "tessera-stage-stg_" + "0" * 32]
    )


def test_sigterm_does_not_interrupt_an_eviction(store, library, scratch, monkeypatch):
    remove = staging._remove

    def interrupted(directory):
        signal.raise_signal(signal.SIGTERM)
        remove(directory)

    previous = signal.signal(signal.SIGTERM, lambda *_: pytest.fail("not ignored"))
    try:
        monkeypatch.setattr(staging, "_remove", interrupted)
        handler = signal.getsignal(signal.SIGTERM)
        for release in (False, True):
            plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"])
            session = hydrate(plan, scratch, budget_bytes=BIG)
            if release:
                session.release()
            assert session.evict() is True
            assert signal.getsignal(signal.SIGTERM) is handler
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert left(scratch) == []


# -- publish and accept --------------------------------------------------------------------------


def published(store, library, scratch, files, **options):
    options = {"max_outputs": 3, "max_output_bytes": 100, **options}
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"], **options)
    with staged(plan, scratch, budget_bytes=BIG) as session:
        for name, content in files.items():
            (session.out / name).parent.mkdir(parents=True, exist_ok=True)
            (session.out / name).write_bytes(content)
        session.publish()
    return plan


def test_results_are_accepted_with_a_manifest_and_the_licence_of_their_inputs(
    store, library, scratch, s3_standin
):
    files = {"master.jsonl": b"rows\n", "cut/dated-rows.json": b"{}"}
    plan = published(store, library, scratch, files)
    report = store.accept_outputs(plan.session)
    assert report["files"] == [
        {"path": "cut/dated-rows.json", "sha256": sha(b"{}"), "size": 2},
        {"path": "master.jsonl", "sha256": sha(b"rows\n"), "size": 5},
    ]
    assert report["licence_labels"] == [LABEL] and report["uploads_removed"] == 3
    assert not any("/out/" in key for key in s3_standin.keys())
    found = store.fileset(plan.session)
    assert found.kind == "outputs" and found.connector_ids == (VENDOR,)
    assert found.source["dataset"] == {"kind": "fileset", "id": library[2]["fileset_id"]}
    assert store.accept_outputs(plan.session)["files"] == report["files"]  # idempotent
    # A later worker can load the result like any other dataset.
    with staged(
        store.staging_plan(**FOR, fileset_id=plan.session), scratch, budget_bytes=BIG
    ) as again:
        assert (again.data / "master.jsonl").read_bytes() == b"rows\n"
    assert list(store.root.glob(".staging-accept-*")) == []


def _wrong_bytes(standin, session):
    standin.corrupt(f"p/v1/staging/{session}/out/0000")


def _missing_upload(standin, session):
    del standin.objects[f"p/v1/staging/{session}/out/0000"]


def _forged(**changes):
    def change(standin, session):
        stored = standin.objects[f"p/v1/staging/{session}/out/manifest.json"]
        given = json.loads(stored.body)
        for name, value in changes.items():
            if name in given:
                given[name] = value
            else:
                given["files"][0][name] = value
        stored.body = json.dumps(given).encode()

    return change


@pytest.mark.parametrize(
    ("damage", "why"),
    [
        (_wrong_bytes, "sha256 is wrong"),
        (_missing_upload, "an output is missing"),
        (_forged(session="stg_" + "1" * 32), "another session"),
        (_forged(dataset_sha256="1" * 64), "another session"),
        (_forged(path="../../x"), "malformed file list"),
        (_forged(slot=7), "a slot"),
        (_forged(size=10**6), "larger than the session allows"),
    ],
)
def test_results_that_do_not_match_their_manifest_are_refused(
    store, library, scratch, s3_standin, damage, why
):
    plan = published(store, library, scratch, {"a": b"result"})
    damage(s3_standin, plan.session)
    with pytest.raises(R2StorageError, match=why):
        store.accept_outputs(plan.session)
    assert f"p/v1/filesets/{plan.session}/manifest.json" not in s3_standin.objects
    # Nothing refused lingers; the record and the inputs are not uploads and stay.
    mine = [key for key in s3_standin.keys() if f"/staging/{plan.session}/" in key]
    assert mine == [f"p/v1/staging/{plan.session}/session.json"]
    assert store.fileset(library[2]["fileset_id"]).paths
    assert store.renew_outputs(plan.session).session == plan.session  # the worker can try again


def test_only_a_refusal_deletes_uploads(store, library, scratch, s3_standin, monkeypatch):
    plan = published(store, library, scratch, {"a": b"result"})
    other = published(store, library, scratch, {"a": b"other"})
    uploads = f"p/v1/staging/{plan.session}/out/"
    s3_standin.objects[uploads + "0000"].body += b"x" * 1000
    downloads = len([seen for seen in s3_standin.requests if seen.method == "GET"])
    with pytest.raises(plans.OutputsRefused, match="larger than allowed; .* were deleted"):
        store.accept_outputs(plan.session)
    bodies = [seen for seen in s3_standin.requests if seen.method == "GET"][downloads:]
    assert not any("0000" in seen.raw_path for seen in bodies)  # refused before the download
    assert not any(key.startswith(uploads) for key in s3_standin.keys())
    with pytest.raises(R2StorageError, match="has not published") as early:
        store.accept_outputs(plan.session)
    assert not isinstance(early.value, plans.OutputsRefused)

    with monkeypatch.context() as patch:
        patch.setattr(plans.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
        with pytest.raises(R2StorageError, match="no room on this host"):
            store.accept_outputs(other.session)
    assert store.accept_outputs(other.session)["files"][0]["sha256"] == sha(b"other")


def test_an_upload_without_a_manifest_waits_until_it_is_discarded(store, library, s3_standin):
    import httpx

    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"], max_outputs=1)
    httpx.put(plan.outputs.urls[0].reveal(), content=b"1", headers={"if-none-match": "*"})
    upload = f"p/v1/staging/{plan.session}/out/0000"
    with pytest.raises(R2StorageError, match="has not published"):
        store.accept_outputs(plan.session)
    assert upload in s3_standin.objects  # the worker may still be sending
    assert upload in [key for key, _ in store.list_objects(store.key("staging") + "/")]
    assert store.discard_outputs(plan.session) == 1 and upload not in s3_standin.objects


def test_an_upload_url_cannot_replace_an_object(store, library, s3_standin):
    import httpx

    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"], max_outputs=1)
    url = plan.outputs.urls[0].reveal()
    once = {"if-none-match": "*"}
    assert httpx.put(url, content=b"1", headers=once).status_code == 200
    assert httpx.put(url, content=b"2", headers=once).status_code == 412
    assert httpx.put(url, content=b"2").status_code == 403  # the condition is signed
    assert httpx.get(url).status_code == 403


def test_what_a_worker_may_not_publish(store, library, scratch):
    fileset_id = library[2]["fileset_id"]
    plan = store.staging_plan(**FOR, fileset_id=fileset_id, max_outputs=1, max_output_bytes=10)
    with staged(plan, scratch, budget_bytes=BIG) as session:
        with pytest.raises(StagingError, match="output_missing"):
            session.publish()
        (session.out / "a").write_bytes(b"x" * 11)
        with pytest.raises(StagingError, match="output_too_large"):
            session.publish()
        (session.out / "a").unlink()
        (session.out / "a").symlink_to("/etc/hostname")
        with pytest.raises(StagingError, match="output_invalid"):
            session.publish()
    with staged(
        store.staging_plan(**FOR, fileset_id=fileset_id), scratch, budget_bytes=BIG
    ) as session:
        with pytest.raises(StagingError, match="publish_not_planned"):
            session.publish()


def test_a_job_that_outlives_its_plan_publishes_with_renewed_urls(
    store, library, scratch, s3_standin
):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"], max_outputs=1)
    with staged(plan, scratch, budget_bytes=BIG) as session:
        (session.out / "a").write_bytes(b"late")
        with pytest.raises(StagingError, match="plan_expired"):
            session.publish(now=lambda: time.time() + 3600)
        s3_standin.inject(Fault("PUT", status=403))
        with pytest.raises(StagingError, match="publish_failed"):
            session.publish()
        fresh = store.renew_outputs(plan.session)
        assert fresh.files == () and fresh.session == plan.session
        staging.publish(fresh, session.out)
    with pytest.raises(R2StorageError, match="accept or discard"):
        store.renew_outputs(plan.session)
    assert store.accept_outputs(plan.session)["files"][0]["size"] == 4
    with pytest.raises(R2StorageError, match="accepted already"):
        store.renew_outputs(plan.session)


def test_a_long_job_publishes_after_the_downloads_ended(store, library, scratch, s3_standin):
    plan = store.staging_plan(
        **FOR, fileset_id=library[2]["fileset_id"], max_outputs=1, output_expires=7200
    )
    later = timedelta(seconds=7000)
    with staged(plan, scratch, budget_bytes=BIG) as session:
        (session.out / "a").write_bytes(b"late")
        # Both clocks: the worker's check, and the store that judges the signature.
        s3_standin.clock = lambda: datetime.now(UTC) + later
        session.publish(now=lambda: time.time() + later.total_seconds())
    with pytest.raises(StagingError, match="plan_expired"):  # the downloads are over
        hydrate(plan, scratch, budget_bytes=BIG, now=lambda: time.time() + 7000)
    with pytest.raises(StagingError, match="load_failed.*HTTP 403"):  # to the store too
        hydrate(plan, scratch, budget_bytes=BIG)
    s3_standin.clock = lambda: datetime.now(UTC)
    assert store.accept_outputs(plan.session)["files"][0]["sha256"] == sha(b"late")


def test_renewed_uploads_can_live_longer_too(store, library, scratch):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"], max_outputs=1)
    fresh = store.renew_outputs(plan.session, output_expires=86400)
    assert fresh.files == () and lifetimes(fresh) == (set(), {"86400"})
    with staged(plan, scratch, budget_bytes=BIG) as session:
        (session.out / "a").write_bytes(b"late")
        staging.publish(fresh, session.out, now=lambda: time.time() + 80000)
    assert store.accept_outputs(plan.session)["files"][0]["size"] == 4


def test_results_keep_their_licence_when_the_connector_is_relabelled(
    store, library, scratch, labels, tmp_path, client
):
    plan = published(store, library, scratch, {"a": b"derived"})
    labels[VENDOR] = "cc0"
    assert store.accept_outputs(plan.session)["licence_labels"] == [LABEL]
    closed = R2DatedDataStorage(tmp_path / "closed", client, "p")
    with pytest.raises(R2StorageError, match="stays local"):
        closed.staging_plan(**FOR, fileset_id=plan.session)


# -- the command on a worker ---------------------------------------------------------------------


def run(*arguments, module=True):
    """The command in a fresh process. As a plain file it must not need the package."""
    script = R2_SRC / "tessera_storage_cloudflare_r2" / "staging.py"
    entry = ["-m", "tessera_storage_cloudflare_r2.staging"] if module else ["-I", str(script)]
    return subprocess.run(
        [sys.executable, *entry, *map(str, arguments)], capture_output=True, text=True, timeout=60
    )


JOB = (
    "import os, pathlib, sys\n"
    "data = pathlib.Path(os.environ['TESSERA_STAGE_DATA'])\n"
    "out = pathlib.Path(os.environ['TESSERA_STAGE_OUT'])\n"
    "(out / 'size').write_text(str(len((data / 'day/a.csv').read_bytes())))\n"
    "sys.exit(int(sys.argv[1]))\n"
)


@pytest.mark.parametrize("module", [True, False])
def test_the_run_command_loads_publishes_and_unloads(store, library, scratch, tmp_path, module):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"], max_outputs=1)
    plan.write(tmp_path / "plan.json")
    common = ("--scratch-root", scratch, "--plan", tmp_path / "plan.json")
    load = (*common, "--budget-bytes", BIG)
    failed = run("run", *load, "--", sys.executable, "-c", JOB, "3", module=module)
    assert failed.returncode == 3 and "published" not in json.loads(failed.stdout)
    assert left(scratch) == []
    done = run("run", *load, "--", sys.executable, "-c", JOB, "0", module=module)
    assert done.returncode == 0, done.stderr
    assert done.stderr == "" and "X-Amz" not in done.stdout
    assert left(scratch) == []
    assert store.accept_outputs(plan.session)["files"][0]["sha256"] == sha(b"1000")


def test_the_separate_commands_and_their_errors(store, library, scratch, tmp_path):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"], max_outputs=1)
    plan.write(tmp_path / "plan.json")
    common = ("--scratch-root", scratch, "--plan", tmp_path / "plan.json")
    small = run("load", *common, "--budget-bytes", 1)
    assert small.returncode == 2
    assert json.loads(small.stderr)["error"] == "scratch_budget_exceeded"
    loaded = json.loads(run("load", *common, "--budget-bytes", BIG).stdout)
    assert (Path(loaded["data"]) / "day/a.csv").stat().st_size == 1000
    (Path(loaded["out"]) / "r").write_bytes(b"r")
    assert run("publish", *common).returncode == 0
    unload = run("unload", "--scratch-root", scratch, "--session", plan.session)
    assert json.loads(unload.stdout)["evicted"] is True and left(scratch) == []
    swept = run("sweep", "--scratch-root", scratch)
    assert json.loads(swept.stdout) == {"evicted": []}


def kept_run(scratch, plan_file, *job):
    return run(
        "run", "--scratch-root", scratch, "--plan", plan_file, "--budget-bytes", BIG,
        "--work-bytes", 1000, "--", sys.executable, "-c", *job,
    )  # fmt: skip


def test_results_that_could_not_be_published_are_kept_for_renewed_urls(
    store, library, scratch, tmp_path, s3_standin
):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"], max_outputs=1)
    plan.write(tmp_path / "plan.json")
    s3_standin.inject(Fault("PUT", status=403))
    failed = kept_run(scratch, tmp_path / "plan.json", JOB, "0")
    assert failed.returncode == 2, failed.stderr
    report = json.loads(failed.stdout)
    assert report["session"] == plan.session and report["evicted"] is False
    assert report["error"] == "publish_failed" and report["exit_code"] == 0
    assert "renew_outputs" in report["note"] and "X-Amz" not in failed.stdout + failed.stderr
    directory = scratch / (staging.DIRECTORY_PREFIX + plan.session)
    assert sorted(path.name for path in directory.iterdir()) == [".lock", "out"]
    assert Path(report["out"]) == directory / "out"
    # The claim on the budget is down to what is left, and the lock is free.
    staging.check_budget(0, scratch, 100)

    store.renew_outputs(plan.session).write(tmp_path / "renewed.json")
    common = ("--scratch-root", scratch, "--plan", tmp_path / "renewed.json")
    held = staging._lock(directory)
    assert json.loads(run("publish", *common).stderr)["error"] == "scratch_in_use"
    os.close(held)
    assert run("publish", *common).returncode == 0
    assert store.accept_outputs(plan.session)["files"][0]["sha256"] == sha(b"1000")
    unload = run("unload", "--scratch-root", scratch, "--session", plan.session)
    assert json.loads(unload.stdout)["evicted"] is True and left(scratch) == []


@pytest.mark.parametrize("interrupted", [False, True])
def test_an_expired_or_interrupted_publish_keeps_results(
    store, library, scratch, tmp_path, monkeypatch, capfd, interrupted
):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"], max_outputs=1)
    plan.write(tmp_path / "plan.json")
    publish = staging.publish

    def late(*arguments):
        if interrupted:
            signal.raise_signal(signal.SIGTERM)
        return publish(*arguments, now=lambda: time.time() + 3600)

    monkeypatch.setattr(staging, "publish", late)
    command = ["run", "--scratch-root", str(scratch), "--plan", str(tmp_path / "plan.json")]
    command += ["--budget-bytes", str(BIG), "--", sys.executable, "-c", JOB, "0"]
    if interrupted:
        with pytest.raises(SystemExit) as stopped:
            staging.main(command)
        assert stopped.value.code == 128 + signal.SIGTERM
    else:
        assert staging.main(command) == 2
    report = json.loads(capfd.readouterr().out)
    assert report["evicted"] is False and report["session"] == plan.session
    assert report["error"] == ("publish_failed" if interrupted else "plan_expired")
    assert (Path(report["out"]) / "size").read_text() == "1000"
    assert not (Path(report["out"]).parent / "data").exists()
    assert staging.evict(scratch, plan.session) is True  # the lock was released


@pytest.mark.parametrize(("seconds", "code"), [(7000, 0), (7200, 2)])
def test_the_run_command_goes_by_the_end_of_the_uploads(
    store, library, scratch, tmp_path, monkeypatch, capfd, seconds, code
):
    plan = store.staging_plan(
        **FOR, fileset_id=library[2]["fileset_id"], max_outputs=1, output_expires=7200
    )
    plan.write(tmp_path / "plan.json")
    publish = staging.publish
    monkeypatch.setattr(
        staging, "publish", lambda *given: publish(*given, now=lambda: time.time() + seconds)
    )
    command = ["run", "--scratch-root", str(scratch), "--plan", str(tmp_path / "plan.json")]
    command += ["--budget-bytes", str(BIG), "--", sys.executable, "-c", JOB, "0"]
    assert staging.main(command) == code
    shown = capfd.readouterr()
    report = json.loads(shown.out)
    assert "X-Amz" not in shown.out + shown.err
    if code == 0:
        assert report["evicted"] is True and left(scratch) == []
        assert store.accept_outputs(plan.session)["files"][0]["sha256"] == sha(b"1000")
    else:
        assert report["error"] == "plan_expired" and report["evicted"] is False
        assert (Path(report["out"]) / "size").read_text() == "1000"


def test_a_failed_job_and_an_empty_result_keep_nothing(store, library, scratch, tmp_path):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"], max_outputs=1)
    plan.write(tmp_path / "plan.json")
    failed = kept_run(scratch, tmp_path / "plan.json", JOB, "3")  # it wrote a file first
    assert failed.returncode == 3 and json.loads(failed.stdout)["evicted"] is True
    assert left(scratch) == []
    empty = kept_run(scratch, tmp_path / "plan.json", "pass")
    assert empty.returncode == 2 and json.loads(empty.stderr)["error"] == "output_missing"
    assert left(scratch) == []


def test_kept_results_are_swept_a_day_after_the_failed_publish(store, library, scratch):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"])
    session = hydrate(plan, scratch, budget_bytes=BIG)
    (session.out / "r").write_bytes(b"r")
    old = time.time() - 2 * staging.DEFAULT_STALE_SECONDS
    os.utime(session.directory / ".lock", (old, old))  # the job ran for two days
    session.keep_results()
    assert staging.sweep(scratch) == []
    later = time.time() + staging.DEFAULT_STALE_SECONDS + 60
    assert staging.sweep(scratch, now=lambda: later) == [plan.session]


def _gone(pid: int) -> bool:
    """Ended, if perhaps not yet collected by whoever adopted it."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] in "ZX"
    except (FileNotFoundError, ProcessLookupError):
        return True


@pytest.mark.parametrize("terminated", [False, True])
def test_the_processes_a_job_started_end_with_it(store, library, scratch, tmp_path, terminated):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"])
    plan.write(tmp_path / "plan.json")
    pid_file = tmp_path / "pid"
    job = (
        "import os, pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(50)'])\n"
        f"pathlib.Path({str(pid_file)!r} + '~').write_text(str(child.pid))\n"
        f"os.replace({str(pid_file)!r} + '~', {str(pid_file)!r})\n"
        f"time.sleep({50 if terminated else 0})\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "tessera_storage_cloudflare_r2.staging", "run", "--no-publish"]
        + ["--scratch-root", str(scratch), "--plan", str(tmp_path / "plan.json")]
        + ["--budget-bytes", str(BIG), "--", sys.executable, "-c", job],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        if terminated:
            process.terminate()
        assert process.wait(30) == (128 + signal.SIGTERM if terminated else 0)
    finally:
        process.kill()
        process.wait()
    deadline = time.monotonic() + 10
    while not _gone(int(pid_file.read_text())) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _gone(int(pid_file.read_text()))
    assert left(scratch) == []


def test_a_terminated_run_leaves_no_scratch(store, library, scratch, tmp_path):
    plan = store.staging_plan(**FOR, fileset_id=library[2]["fileset_id"])
    plan.write(tmp_path / "plan.json")
    started = tmp_path / "started"
    job = f"import pathlib, time; pathlib.Path({str(started)!r}).touch(); time.sleep(50)"
    process = subprocess.Popen(
        [sys.executable, "-m", "tessera_storage_cloudflare_r2.staging", "run", "--no-publish"]
        + ["--scratch-root", str(scratch), "--plan", str(tmp_path / "plan.json")]
        + ["--budget-bytes", str(BIG), "--", sys.executable, "-c", job],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 30
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.exists()
        process.terminate()
        assert process.wait(30) == 128 + 15
    finally:
        process.kill()
        process.communicate()
    assert left(scratch) == []
