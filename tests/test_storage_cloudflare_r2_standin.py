"""The optional R2 plugin's client over real HTTP against the local stand-in.

Imports the plugin, so the module is skipped when the package is blocked
(``TESSERA_TEST_ABSENT_PACKAGES=tessera_storage_cloudflare_r2``)."""

# ruff: noqa: F811
from __future__ import annotations

import hashlib
import logging
import sys
from pathlib import Path

import pytest

R2_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-storage-cloudflare-r2" / "src"
if str(R2_SRC) not in sys.path:
    sys.path.insert(0, str(R2_SRC))

from s3_standin import LEAK_CANARY, STANDIN_ACCOUNT, Fault, s3_standin  # noqa: E402, F401
from tessera_storage_cloudflare_r2 import (  # noqa: E402
    R2Client,
    R2Credentials,
    R2DatedDataStorage,
    R2StorageError,
)

from tessera_control import platform_artifacts_storage  # noqa: E402
from tessera_control.dated_rows import DatedRowLog, NewObservation  # noqa: E402


def _client(standin, *, secret: str | None = None) -> R2Client:
    return R2Client(
        R2Credentials(STANDIN_ACCOUNT, standin.access_key_id, secret or standin.secret),
        standin.bucket,
        timeout=10.0,
        endpoint_override=f"http://{standin.endpoint}",
        sleep=lambda seconds: None,
    )


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def test_plugin_round_trip_over_real_http(s3_standin, tmp_path, monkeypatch):
    client = _client(s3_standin)
    assert client.put("p/v1/obj", b"hello", create_only=True)
    info = client.head("p/v1/obj")
    assert info.size == 5 and info.sha256 == _sha(b"hello") and info.etag
    assert client.get("p/v1/obj", expected_sha256=_sha(b"hello")) == b"hello"
    assert client.head("p/v1/missing") is None
    assert {seen.auth_mode for seen in s3_standin.requests} == {"header"}
    # the storage layer, too: sync an unlicensed connector and read it back through the cache
    monkeypatch.setattr(platform_artifacts_storage, "declared_licence_label", lambda cid: "cc0")
    storage = R2DatedDataStorage(tmp_path / "a", client, "garage")
    log = tmp_path / "a/logs/open.feed/rows.jsonl"
    log.parent.mkdir(parents=True)
    observation = NewObservation(
        entity="e1",
        field="close",
        event_time="2026-01-02T21:00:00Z",
        known_at="2026-01-02T22:00:00Z",
        source="open.feed",
        payload_sha256="a" * 64,
        value=1.0,
    )
    DatedRowLog(log).append([observation], recorded_at="2026-01-02T22:00:05Z")
    content = log.read_bytes()
    assert storage.sync_connector("open.feed")["objects_written"] == 1
    fresh = R2DatedDataStorage(tmp_path / "b", client, "garage")
    assert len(fresh.log("open.feed")) == 1
    assert (tmp_path / "b/logs/open.feed/rows.jsonl").read_bytes() == content


def test_plugin_write_once_and_conditional_replace_over_real_http(s3_standin):
    client = _client(s3_standin)
    etag = client.put("log", b"one\n", create_only=True)
    assert client.put("log", b"other", create_only=True) is None  # 412: kept the first
    with pytest.raises(R2StorageError, match="changed underneath"):
        client.put("log", b"one\ntwo\n", if_match='"stale"')
    assert client.put("log", b"one\ntwo\n", if_match=etag) is not None
    assert client.get("log") == b"one\ntwo\n"


@pytest.mark.parametrize(
    ("fault", "why"),
    [
        (Fault("GET", status=403, code="AccessDenied"), "HTTP 403 (AccessDenied)"),
        (Fault("GET", status=404, code="NoSuchKey"), "object not found"),
        (Fault("GET", status=500, code="InternalError", times=3), "HTTP 500 (InternalError)"),
        (Fault("GET", corrupt_body=True), "sha256 mismatch"),
        (Fault("GET", strip_meta=True), "object has no recorded sha256"),
        (Fault("GET", drop_connection=True, times=3), "transport error"),
    ],
)
def test_plugin_digest_mismatch_and_faults_fail_closed_and_redacted(s3_standin, caplog, fault, why):
    caplog.set_level(logging.DEBUG)
    client = _client(s3_standin)
    client.put("k", b"payload", create_only=True)
    s3_standin.inject(fault)
    with pytest.raises(R2StorageError) as caught:
        client.get("k")
    assert why in caught.value.why
    texts = [str(caught.value), repr(caught.value), repr(client)]
    texts += [record.getMessage() for record in caplog.records]
    for private in (
        s3_standin.secret,
        s3_standin.access_key_id,
        s3_standin.endpoint,
        s3_standin.bucket,
        STANDIN_ACCOUNT,
        LEAK_CANARY,
        "X-Amz-",
        *s3_standin.signatures_seen(),
    ):
        assert not any(private in text for text in texts), private


def test_a_wrong_secret_is_signature_does_not_match_over_real_http(s3_standin):
    with pytest.raises(R2StorageError) as caught:
        _client(s3_standin, secret="not-the-right-secret").put("k", b"x")
    assert caught.value.why == "HTTP 403 (SignatureDoesNotMatch)"
    assert s3_standin.objects == {}


@pytest.mark.parametrize("op", ["GET", "HEAD", "PUT"])
def test_one_transient_failure_is_retried_and_a_refusal_is_not(s3_standin, op):
    client = _client(s3_standin)
    client.put("k", b"payload", create_only=True)
    call = {
        "GET": lambda: client.get("k"),
        "HEAD": lambda: client.head("k"),
        "PUT": lambda: client.put("k", b"payload"),
    }[op]
    s3_standin.requests.clear()
    s3_standin.inject(Fault(op, status=503, times=1))
    assert call() and [seen.method for seen in s3_standin.requests] == [op, op]
    s3_standin.requests.clear()
    s3_standin.inject(Fault(op, status=403, code="AccessDenied"))
    with pytest.raises(R2StorageError) as refused:
        call()
    assert refused.value.retryable is False and len(s3_standin.requests) == 1


def test_a_lost_write_once_reply_is_recognised_on_retry(s3_standin):
    client = _client(s3_standin)
    s3_standin.inject(Fault("PUT", lose_response=True))
    assert client.put("k", b"payload", create_only=True)
    assert client.get("k") == b"payload"
