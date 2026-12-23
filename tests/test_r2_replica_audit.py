"""Listing, auditing and deleting R2 replicas (P2-21), over loopback HTTP against the local S3
stand-in. An audit never downloads an object, and nothing is deleted without one."""

# ruff: noqa: F811
from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path

import httpx
import pytest

R2_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-storage-cloudflare-r2" / "src"
if str(R2_SRC) not in sys.path:
    sys.path.insert(0, str(R2_SRC))

from s3_standin import STANDIN_ACCOUNT, Fault, s3_standin  # noqa: E402, F401
from tessera_storage_cloudflare_r2 import (  # noqa: E402
    R2Client,
    R2Credentials,
    R2DatedDataStorage,
    R2StorageError,
    ReplicaAuditReport,
)

from tessera_control import platform_artifacts_storage  # noqa: E402
from tessera_control.connector_kit import RawPayload  # noqa: E402

AT = "2026-01-02T22:00:00Z"
OPEN, OTHER = "open.feed", "other.feed"


@pytest.fixture
def labels(monkeypatch):
    declared = {OPEN: "cc0", OTHER: "cc0"}
    monkeypatch.setattr(
        platform_artifacts_storage, "declared_licence_label", lambda cid: declared[cid]
    )
    return declared


@pytest.fixture
def client(s3_standin):
    return R2Client(
        R2Credentials(STANDIN_ACCOUNT, s3_standin.access_key_id, s3_standin.secret),
        s3_standin.bucket,
        timeout=10.0,
        endpoint_override=f"http://{s3_standin.endpoint}",
        sleep=lambda seconds: None,
    )


def _store(root, client, prefix="garage") -> R2DatedDataStorage:
    return R2DatedDataStorage(root, client, prefix)


def _fill(store, cid, *contents: bytes) -> list[str]:
    """One connector's custody and log, synced; returns the blob keys."""
    keys = []
    for content in contents:
        payload = RawPayload("https://example.com/a", content, AT, "text/plain")
        digest = store.custody(cid).keep(payload, cid)
        keys.append(f"{store.prefix}/v1/custody/{cid}/raw/{digest[:2]}/{digest}")
    log = store.root / "logs" / cid / "rows.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(b'{"row":1}\n')
    store.sync_connector(cid)
    return keys


def _methods(standin) -> set[str]:
    return {seen.method for seen in standin.requests}


# -- the client's primitives --------------------------------------------------------------------


def test_list_pages_through_every_key_under_the_prefix(s3_standin, client):
    s3_standin.page_size = 2
    for number in range(5):
        client.put(f"a/{number} +&é", b"x" * number, create_only=True)
    client.put("b/other", b"y", create_only=True)
    s3_standin.requests.clear()
    assert list(client.list_objects("a/")) == [(f"a/{n} +&é", n) for n in range(5)]
    assert len(s3_standin.requests) == 3
    assert list(client.list("b/")) == [("b/other", 1)]
    assert list(client.list_objects("none/")) == []
    assert len(list(client.list_objects())) == 6


def test_a_listing_that_cannot_be_trusted_is_a_typed_error():
    def listing(inner: str) -> bytes:
        return f"<ListBucketResult>{inner}</ListBucketResult>".encode()

    bodies = [
        b"not xml",
        b"<Other/>",
        b'<!DOCTYPE x [<!ENTITY a "b">]><ListBucketResult/>',
        listing("<IsTruncated>true</IsTruncated>"),
        listing("<Contents><Key>a/1</Key><Size>many</Size></Contents>"),
        listing("<Contents><Key>elsewhere</Key><Size>1</Size></Contents>"),
    ]
    for body in bodies:
        client = R2Client(
            R2Credentials(STANDIN_ACCOUNT, "key", "secret"),
            "bucket",
            transport=httpx.MockTransport(lambda request, b=body: httpx.Response(200, content=b)),
        )
        with pytest.raises(R2StorageError, match="malformed listing"):
            list(client.list_objects("a/"))


@pytest.mark.parametrize("tokens", [["a"], ["a", "b"]])
def test_a_listing_that_repeats_a_continuation_token_ends_in_an_error(tokens):
    requests = []

    def handle(request):
        token = tokens[len(requests) % len(tokens)]
        requests.append(request)
        assert len(requests) < 10, "the listing does not end"
        return httpx.Response(
            200,
            text="<ListBucketResult><IsTruncated>true</IsTruncated>"
            f"<NextContinuationToken>{token}</NextContinuationToken></ListBucketResult>",
        )

    client = R2Client(
        R2Credentials(STANDIN_ACCOUNT, "key", "secret"),
        "bucket",
        transport=httpx.MockTransport(handle),
    )
    with pytest.raises(R2StorageError, match="repeated continuation token"):
        list(client.list_objects("a/"))
    assert len(requests) == len(tokens) + 1


def test_a_refused_listing_and_deletion_are_typed_errors(s3_standin, client):
    client.put("k", b"x", create_only=True)
    s3_standin.inject(Fault("DELETE", status=403, code="AccessDenied"))
    with pytest.raises(R2StorageError, match="AccessDenied") as caught:
        client.delete("k")
    assert caught.value.op == "delete" and client.head("k") is not None


def test_client_delete_removes_one_object(client):
    client.put("a", b"1", create_only=True)
    client.put("ab", b"2", create_only=True)
    assert client.delete("a") is True
    assert client.head("a") is None and client.get("ab") == b"2"
    with pytest.raises(ValueError, match="object key"):
        client.delete("")


# -- the audit ------------------------------------------------------------------------------------


def test_an_audit_lists_everything_and_downloads_nothing(s3_standin, client, tmp_path, labels):
    store = _store(tmp_path, client)
    [blob] = _fill(store, OPEN, b"one")
    _fill(store, OTHER, b"two")
    client.put("elsewhere/x", b"not ours", create_only=True)
    s3_standin.requests.clear()
    report = store.audit_replicas()
    listings = [s for s in s3_standin.requests if s.method == "GET"]
    assert _methods(s3_standin) == {"GET", "HEAD"}
    assert len(listings) == 1  # the listing itself; no object was read
    assert len(s3_standin.requests) == 1 + len(report.entries)
    keys = {entry.key for entry in report.entries}
    assert keys == {key for key in s3_standin.keys() if key.startswith("garage/")}
    entry = report.entry(blob)
    assert (entry.kind, entry.connector_id, entry.licensed) == ("custody", OPEN, False)
    assert entry.intact and entry.size == 3 and entry.sha256 == blob.rpartition("/")[2]
    assert report.missing == () and report.licensed == ()
    assert json.loads(json.dumps(report.to_json()))["objects"] == len(keys)
    assert report.token and client.identity() not in json.dumps(report.to_json())


def test_an_audit_can_be_limited_to_one_connector(client, tmp_path, labels):
    store = _store(tmp_path, client)
    _fill(store, OPEN, b"one")
    _fill(store, OTHER, b"two")
    report = store.replica_audit(OTHER)
    assert {entry.connector_id for entry in report.entries} == {OTHER}
    assert {entry.kind for entry in report.entries} == {"log", "custody"}
    with pytest.raises(ValueError, match="connector_id"):
        store.audit_replicas("../x")


def test_an_audit_reports_missing_and_damaged_payloads(s3_standin, client, tmp_path, labels):
    store = _store(tmp_path, client)
    lost, wrong = _fill(store, OPEN, b"lost", b"wrong")
    client.delete(lost)
    client.delete(wrong)
    client.put(wrong, b"other bytes", create_only=True)
    report = store.audit_replicas()
    assert report.missing == (lost,)
    assert [entry.key for entry in report.entries if not entry.intact] == [wrong]


def test_the_store_lists_its_own_keys_only(client, tmp_path, labels):
    store = _store(tmp_path, client)
    _fill(store, OPEN, b"one")
    client.put("elsewhere/x", b"not ours", create_only=True)
    assert all(key.startswith("garage/v1/") for key, _size in store.list())
    assert [key for key, _ in store.list(f"garage/v1/logs/{OPEN}/")] == [
        f"garage/v1/logs/{OPEN}/rows.jsonl",
        f"garage/v1/logs/{OPEN}/rows.jsonl.manifest.json",
    ]
    with pytest.raises(R2StorageError, match="outside this storage"):
        store.list("elsewhere/")


# -- the audited deletion ----------------------------------------------------------------------


def _refused(standin, store, key, audit, why):
    before = standin.keys()
    standin.requests.clear()
    with pytest.raises(R2StorageError, match=why):
        store.delete(key, audit=audit)
    assert standin.keys() == before and "DELETE" not in _methods(standin)


def test_delete_without_a_valid_audit_is_refused(s3_standin, client, tmp_path, labels):
    store = _store(tmp_path, client)
    [blob] = _fill(store, OPEN, b"one")
    report = store.audit_replicas()
    entry = report.entry(blob)
    forged = [
        None,
        True,
        report.token,
        report.to_json(),
        ReplicaAuditReport("garage/v1/", AT, (entry,), ()),  # no token
        dataclasses.replace(report, entries=(entry,)),  # changed after the audit
        dataclasses.replace(report, audited_at=AT),
        _store(tmp_path, client, "elsewhere").audit_replicas(),  # another storage's
    ]
    for audit in forged:
        _refused(s3_standin, store, blob, audit, "no replica audit of this storage")
    with pytest.raises(R2StorageError, match="no replica audit"):
        store.delete(blob)


def test_delete_of_an_unaudited_key_is_refused(s3_standin, client, tmp_path, labels):
    store = _store(tmp_path, client)
    _fill(store, OPEN, b"one")
    [other] = _fill(store, OTHER, b"two")
    client.put("elsewhere/x", b"not ours", create_only=True)
    report = store.audit_replicas(OPEN)
    for key in (other, "elsewhere/x", "garage/v1/none", ""):
        _refused(s3_standin, store, key, report, "does not list the key")


def test_delete_of_an_object_that_changed_since_the_audit_is_refused(
    s3_standin, client, tmp_path, labels
):
    store = _store(tmp_path, client)
    _fill(store, OPEN, b"one")
    report = store.audit_replicas()
    key = f"garage/v1/logs/{OPEN}/rows.jsonl.manifest.json"
    with (tmp_path / "logs" / OPEN / "rows.jsonl").open("ab") as handle:
        handle.write(b'{"row":2}\n')
    store.sync_connector(OPEN)
    _refused(s3_standin, store, key, report, "changed since the audit")


def test_an_audited_object_is_deleted_and_only_it(s3_standin, client, tmp_path, labels):
    store = _store(tmp_path, client)
    one, two = _fill(store, OPEN, b"one", b"two")
    # the audit and the deletion can come from different openings of the same storage
    report = store.audit_replicas()
    before = set(s3_standin.keys())
    assert _store(tmp_path, client).delete(one, audit=report) is True
    assert before - set(s3_standin.keys()) == {one}
    assert store.delete(one, audit=report) is False  # already gone
    digest = one.rpartition("/")[2]
    assert store.custody(OPEN).read(digest) == b"one"  # the local copy stays
    assert store.audit_replicas().missing == (one,)


def test_copies_of_a_connector_that_became_licensed_can_be_removed(
    s3_standin, client, tmp_path, labels
):
    store = _store(tmp_path, client)
    _fill(store, OPEN, b"one", b"two")
    _fill(store, OTHER, b"three")
    labels[OPEN] = "vendor-terms"
    assert store.sync_connector(OPEN) == {"skipped": "licensed_local_only"}
    report = store.audit_replicas()
    assert {entry.connector_id for entry in report.licensed} == {OPEN}
    for entry in report.licensed:
        assert store.delete(entry.key, audit=report) is True
    left = s3_standin.keys()
    assert left and not any(f"/{OPEN}/" in key for key in left)
    assert store.audit_replicas().licensed == ()
    assert (tmp_path / "logs" / OPEN / "rows.jsonl").exists()


def test_an_unknown_connector_counts_as_licensed(client, tmp_path, labels):
    store = _store(tmp_path, client)
    _fill(store, OPEN, b"one")
    del labels[OPEN]
    assert all(entry.licensed for entry in store.audit_replicas().entries)


def test_a_deleted_log_is_forgotten_by_has_log(client, tmp_path, labels):
    store = _store(tmp_path, client)
    _fill(store, OPEN, b"one")
    fresh = _store(tmp_path / "fresh", client)
    assert fresh.has_log(OPEN) is True
    report = fresh.audit_replicas(OPEN)
    assert fresh.delete(f"garage/v1/logs/{OPEN}/rows.jsonl", audit=report) is True
    assert fresh.has_log(OPEN) is False
