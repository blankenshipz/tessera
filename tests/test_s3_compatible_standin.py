"""The core ``s3-compatible-v1`` client over real HTTP against the local S3 stand-in.

The stand-in verifies SigV4 with its own implementation over the raw request line, so a
divergence between what the client signs and what it sends fails here (the in-memory fakes
verify with the signer under test and cannot catch that)."""

# ruff: noqa: F811
from __future__ import annotations

import hashlib
import io
import logging
import os

import httpx
import pytest
from platform_storage_fixture import R2_PROFILE, r2_state, standin_registry
from s3_standin import LEAK_CANARY, Fault, S3StandIn, s3_standin  # noqa: F401

from tessera_control.project_artifacts import ProjectArtifactStorageError
from tessera_control.s3_compatible import (
    S3BackendError,
    S3CompatibleClient,
    S3Credentials,
    UploadProgress,
    put_stream,
)


def _client(standin: S3StandIn, *, secret: str | None = None) -> S3CompatibleClient:
    return S3CompatibleClient(
        endpoint_host=standin.endpoint,
        bucket=standin.bucket,
        region="auto",
        credentials=S3Credentials(standin.access_key_id, secret or standin.secret),
        profile_id=R2_PROFILE,
        scheme="http",
        timeout=10.0,
    )


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _key(name: str = "obj") -> str:
    return "garage/v1/" + _sha(name.encode())


def test_put_head_get_delete_round_trip_over_http_with_header_auth(s3_standin):
    client = _client(s3_standin)
    key, content = _key(), os.urandom(3000)
    assert client.put(key, content, sha256=_sha(content)) is not None
    info = client.head(key)
    assert info.size == len(content) and info.sha256 == _sha(content) and info.etag
    assert client.get(key, expected_sha256=_sha(content)) == content
    assert client.get_range(key, 10, 19) == content[10:20]
    assert client.head_bucket() is True
    assert client.delete(key) is True
    assert client.head(key) is None
    assert {seen.auth_mode for seen in s3_standin.requests} == {"header"}
    stored = [seen for seen in s3_standin.requests if seen.method == "PUT"][0]
    assert stored.headers["x-amz-content-sha256"] == _sha(content)
    assert stored.headers["if-none-match"] == "*" and "content-md5" in stored.headers


def test_wire_path_and_query_match_what_was_signed():
    """Multipart (``?uploads``, ``partNumber``/``uploadId``) and a paged listing whose
    continuation token needs URL encoding: every request must pass the stand-in's own
    signature check over the raw request line."""
    with S3StandIn(page_size=2) as standin:
        client = _client(standin)
        content = os.urandom(10_000)
        key = "garage/v1/odd name+chars~ok/" + _sha(content)
        assert (
            put_stream(
                client,
                key,
                io.BytesIO(content),
                sha256=_sha(content),
                size=len(content),
                part_size=4096,
                min_part_size=1,
            )
            == "created"
        )
        assert client.get(key) == content
        for index in range(5):
            client.put(f"garage/v1/list/{index}", b"x", sha256=_sha(b"x"))
        listed = dict(client.list_objects("garage/v1/list/"))
        assert sorted(listed) == [f"garage/v1/list/{index}" for index in range(5)]
        queries = [seen.raw_query for seen in standin.requests if "list-type" in seen.raw_query]
        assert len(queries) == 3 and any("continuation-token" in q for q in queries)
        assert {seen.auth_mode for seen in standin.requests} == {"header"}
        assert any("partNumber=" in seen.raw_query for seen in standin.requests)


def test_multipart_upload_resumes_after_an_injected_500_on_a_part(s3_standin):
    client = _client(s3_standin)
    content = os.urandom(9000)
    progress = UploadProgress()
    parts: list[dict] = []
    s3_standin.inject(Fault("PUT?partNumber&uploadId", status=500))
    with pytest.raises(S3BackendError) as failed:
        put_stream(
            client,
            _key(),
            io.BytesIO(content),
            sha256=_sha(content),
            size=len(content),
            part_size=4096,
            min_part_size=1,
            on_create=lambda upload_id: setattr(progress, "upload_id", upload_id),
            on_part=parts.append,
            keep_on_error=True,
        )
    assert failed.value.kind == "server" and failed.value.retryable
    assert failed.value.s3_code == "InternalError" and "HTTP 500 (InternalError)" in str(
        failed.value
    )
    progress.parts = parts
    resumed = put_stream(
        client,
        _key(),
        io.BytesIO(content),
        sha256=_sha(content),
        size=len(content),
        part_size=4096,
        min_part_size=1,
        resume=progress,
    )
    assert resumed == "created" and client.get(_key(), expected_sha256=_sha(content)) == content


def test_create_only_put_returns_existing_on_412(s3_standin):
    client = _client(s3_standin)
    content = b"write once"
    assert client.put(_key(), content, sha256=_sha(content)) is not None
    assert client.put(_key(), content, sha256=_sha(content)) is None  # 412: kept the first
    again = put_stream(client, _key(), io.BytesIO(content), sha256=_sha(content), size=10)
    assert again == "existing"


def test_create_only_put_of_different_bytes_is_refused(s3_standin):
    client = _client(s3_standin)
    client.put(_key(), b"first", sha256=_sha(b"first"))
    with pytest.raises(S3BackendError, match="a different object already exists"):
        put_stream(client, _key(), io.BytesIO(b"other"), sha256=_sha(b"other"), size=5)
    assert s3_standin.objects[_key()].body == b"first"


def test_a_corrupted_body_fails_closed_as_integrity(s3_standin):
    client = _client(s3_standin)
    client.put(_key(), b"good bytes", sha256=_sha(b"good bytes"))
    s3_standin.inject(Fault("GET", corrupt_body=True))
    with pytest.raises(S3BackendError) as failed:
        client.get(_key())
    assert failed.value.kind == "integrity" and failed.value.why == "sha256 mismatch"
    s3_standin.corrupt(_key())
    with pytest.raises(S3BackendError, match="sha256 mismatch"):
        client.get(_key())


def test_a_truncated_body_is_transport(s3_standin):
    client = _client(s3_standin)
    content = os.urandom(4000)
    client.put(_key(), content, sha256=_sha(content))
    s3_standin.inject(Fault("GET", truncate=True))
    with pytest.raises(S3BackendError) as failed:
        client.get(_key())
    assert failed.value.kind == "transport" and failed.value.retryable


def test_missing_recorded_sha256_metadata_fails_closed(s3_standin):
    client = _client(s3_standin)
    client.put(_key(), b"meta", sha256=_sha(b"meta"))
    s3_standin.inject(Fault("GET", strip_meta=True))
    with pytest.raises(S3BackendError) as failed:
        client.get(_key())
    assert failed.value.kind == "integrity" and failed.value.why == "object has no recorded sha256"


@pytest.mark.parametrize(
    ("status", "code", "kind"),
    [
        (403, "AccessDenied", "client"),
        (404, "NoSuchKey", "not_found"),
        (500, "InternalError", "server"),
        (503, "SlowDown", "server"),
    ],
)
def test_403_404_500_map_to_client_not_found_server_with_codes(s3_standin, status, code, kind):
    client = _client(s3_standin)
    s3_standin.inject(Fault("PUT", status=status, code=code))
    with pytest.raises(S3BackendError) as failed:
        client.put(_key(), b"x", sha256=_sha(b"x"))
    assert failed.value.kind == kind and failed.value.status == status
    assert failed.value.s3_code == code and failed.value.why == f"HTTP {status} ({code})"
    s3_standin.inject(Fault("HEAD", status=status))
    if status == 404:
        assert client.head(_key()) is None
    else:
        with pytest.raises(S3BackendError) as head:
            client.head(_key())
        assert head.value.why == f"HTTP {status}" and head.value.s3_code is None  # no body


def test_wrong_secret_is_refused_by_the_server_and_classified_client(s3_standin):
    client = _client(s3_standin, secret="a-different-secret-value")
    with pytest.raises(S3BackendError) as failed:
        client.put(_key(), b"x", sha256=_sha(b"x"))
    assert failed.value.kind == "client" and not failed.value.retryable
    assert failed.value.s3_code == "SignatureDoesNotMatch"
    assert str(failed.value).endswith("HTTP 403 (SignatureDoesNotMatch)")
    assert s3_standin.objects == {}


def test_presigned_urls_from_the_client_work_for_put_get_head_delete(s3_standin):
    client = _client(s3_standin)
    key, content = _key("presigned"), os.urandom(512)
    with httpx.Client(timeout=10.0) as http:
        put = http.put(client._presigned_url("PUT", key, expires=60).reveal(), content=content)
        assert put.status_code == 200
        head = http.head(client._presigned_url("HEAD", key).reveal())
        assert head.status_code == 200 and head.headers["content-length"] == "512"
        get = http.get(client._presigned_url("GET", key).reveal())
        assert get.status_code == 200 and get.content == content
        assert http.delete(client._presigned_url("DELETE", key).reveal()).status_code == 204
        assert http.get(client._presigned_url("GET", key).reveal()).status_code == 404
        pinned = client._presigned_url("PUT", key, content_type="application/octet-stream")
        wrong = http.put(pinned.reveal(), content=b"x", headers={"content-type": "text/plain"})
        assert wrong.status_code == 403
    assert {seen.auth_mode for seen in s3_standin.requests} == {"query"}


def test_r2_binding_check_sends_no_unimplemented_probe(tmp_path, s3_standin):
    state = r2_state(tmp_path, s3_standin)
    registry = standin_registry(state, s3_standin)
    assert registry.check_binding(R2_PROFILE) == {
        "profile_id": R2_PROFILE,
        "public": None,
        "lock_mode": None,
        "probes": "not_available_on_provider",
    }
    assert s3_standin.requests == []
    # The probes really are unimplemented on the r2-mode stand-in (as R2 documents).
    client = registry.backend(R2_PROFILE).client
    assert client.is_public() is None and client.object_lock_mode() is None


# -- T-L: no diagnostic leaks a secret, signature, presign token, endpoint or provider text ------

FAULTS = [
    {"status": 403, "code": "AccessDenied"},
    {"status": 403, "code": "SignatureDoesNotMatch"},
    {"status": 404, "code": "NoSuchKey"},
    {"status": 500, "code": "InternalError"},
    {"status": 503, "code": "ServiceUnavailable"},
    {"status": 412, "code": "PreconditionFailed"},
    {"corrupt_body": True},
    {"truncate": True},
    {"drop_connection": True},
    {"strip_meta": True},
    {"lose_response": True},
]
SMALL = b"small object for leak checks"
LARGE = os.urandom(9000)


def _operations(client: S3CompatibleClient, key: str):
    """(op string the fault targets, callable) for every client operation."""
    return [
        ("PUT", lambda: client.put(key, SMALL, sha256=_sha(SMALL))),
        ("HEAD", lambda: client.head(key)),
        ("GET", lambda: client.get(key)),
        ("GET", lambda: client.get_range(key, 0, 3)),
        ("DELETE", lambda: client.delete(key)),
        ("HEAD", client.head_bucket),
        ("GET?list-type&prefix", lambda: list(client.list_objects("garage/"))),
        (
            "POST?uploads",
            lambda: put_stream(
                client,
                key + "-mp",
                io.BytesIO(LARGE),
                sha256=_sha(LARGE),
                size=len(LARGE),
                part_size=4096,
                min_part_size=1,
            ),
        ),
        (
            "PUT?partNumber&uploadId",
            lambda: put_stream(
                client,
                key + "-mp2",
                io.BytesIO(LARGE),
                sha256=_sha(LARGE),
                size=len(LARGE),
                part_size=4096,
                min_part_size=1,
            ),
        ),
        (
            "POST?uploadId",
            lambda: put_stream(
                client,
                key + "-mp3",
                io.BytesIO(LARGE),
                sha256=_sha(LARGE),
                size=len(LARGE),
                part_size=4096,
                min_part_size=1,
            ),
        ),
    ]


def _clear_faults(standin: S3StandIn) -> None:
    standin.clear_faults()


def _texts(error: BaseException) -> list[str]:
    texts, seen = [], set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        texts += [str(error), repr(error)]
        texts += (
            [str(value) for value in vars(error).values()] if hasattr(error, "__dict__") else []
        )
        error = error.__cause__ or error.__context__
    return texts


def test_no_diagnostic_leaks_secret_signature_presign_token_endpoint_or_canary(caplog):
    caplog.set_level(logging.DEBUG)
    texts: list[str] = []
    forbidden: set[str] = set()
    for fault in FAULTS:
        with S3StandIn() as standin:
            client = _client(standin)
            key = _key("leak")
            for op, call in _operations(client, key):
                _clear_faults(standin)
                if key not in standin.objects:  # something to read and delete
                    client.put(key, SMALL, sha256=_sha(SMALL))
                standin.inject(Fault(op, **fault))
                try:
                    call()
                except ProjectArtifactStorageError as error:
                    texts += _texts(error)
                    if "transport error" in str(error):
                        # nothing chained: the httpx request (URL, Authorization) is unreachable
                        assert error.__context__ is None and error.__cause__ is None
            _clear_faults(standin)
            # presigned URLs exist now: they must not leak through any log either
            url = client._presigned_url("GET", key)
            texts += [repr(url), str(url)]
            with httpx.Client(timeout=10.0) as http:
                http.get(url.reveal())
            texts.append(repr(client))
            forbidden |= {
                standin.secret,
                standin.access_key_id,
                standin.endpoint,
                standin.endpoint.rsplit(":", 1)[1],  # the bare port (httpcore DEBUG ``port=``)
                standin.bucket,
                *standin.signatures_seen(),
            }
    texts += [record.getMessage() for record in caplog.records]
    texts += [str(record.args) for record in caplog.records if record.args]
    assert texts, "the faults produced diagnostics to check"
    forbidden |= {LEAK_CANARY, "X-Amz-", "127.0.0.1", "host='"}
    forbidden.discard("")
    leaks = sorted({value for value in forbidden for text in texts if value in text})
    assert leaks == []
    assert any("HTTP 403 (AccessDenied)" in text for text in texts)
    assert any("transport error" in text for text in texts)
