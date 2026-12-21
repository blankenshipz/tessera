"""Presigned URLs (SigV4 query form) as a signer primitive, and their licensed refusal."""

from __future__ import annotations

import pickle
from urllib.parse import parse_qs, urlsplit

import pytest

from tessera_control.project_artifacts import ProjectArtifactStorageError
from tessera_control.s3_compatible import (
    PresignedUrl,
    S3CompatibleBackend,
    S3CompatibleClient,
    S3Credentials,
)
from tessera_control.s3_sigv4 import MAX_PRESIGN_SECONDS, PRESIGN_METHODS, presign
from tessera_control.storage_refs import StorageRef, StorageRefError

# AWS's public "Authenticating Requests: Using Query Parameters" example values.
AWS_KEY, AWS_SECRET = "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
KEY_ID, SECRET = "PRESIGNTESTKEYID", "presign-test-secret-value-0123456789"


def _aws(**over) -> str:
    options = {
        "method": "GET",
        "path": "/test.txt",
        "host": "examplebucket.s3.amazonaws.com",
        "access_key_id": AWS_KEY,
        "secret_access_key": AWS_SECRET,
        "region": "us-east-1",
        "timestamp": "20130524T000000Z",
        "expires": 86400,
    }
    options.update(over)
    return presign(**options)


def test_presign_matches_the_published_aws_get_object_vector():
    query = _aws()
    assert query == (
        "X-Amz-Algorithm=AWS4-HMAC-SHA256"
        "&X-Amz-Credential=AKIAIOSFODNN7EXAMPLE%2F20130524%2Fus-east-1%2Fs3%2Faws4_request"
        "&X-Amz-Date=20130524T000000Z&X-Amz-Expires=86400&X-Amz-SignedHeaders=host"
        "&X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404"
    )


@pytest.mark.parametrize("expires", [0, -1, MAX_PRESIGN_SECONDS + 1, 1.5, "60", True])
def test_expiry_outside_1_to_604800_is_refused(expires):
    with pytest.raises(ValueError, match="expiry"):
        _aws(expires=expires)


@pytest.mark.parametrize("expires", [1, MAX_PRESIGN_SECONDS])
def test_expiry_bounds_are_accepted(expires):
    assert f"X-Amz-Expires={expires}&" in _aws(expires=expires)


@pytest.mark.parametrize("method", ["POST", "PATCH", "OPTIONS", "get-ish"])
def test_post_and_unknown_methods_are_refused(method):
    assert PRESIGN_METHODS == {"GET", "HEAD", "PUT", "DELETE"}
    with pytest.raises(ValueError, match="GET, HEAD, PUT and DELETE"):
        _aws(method=method)


def test_content_type_is_signed_when_given():
    plain = parse_qs(_aws(method="PUT"))
    pinned = parse_qs(_aws(method="PUT", content_type="application/octet-stream"))
    assert plain["X-Amz-SignedHeaders"] == ["host"]
    assert pinned["X-Amz-SignedHeaders"] == ["content-type;host"]
    assert plain["X-Amz-Signature"] != pinned["X-Amz-Signature"]
    with pytest.raises(ValueError, match="PUT only"):
        _aws(method="GET", content_type="text/plain")


def _client() -> S3CompatibleClient:
    return S3CompatibleClient(
        endpoint_host="0" * 32 + ".r2.cloudflarestorage.com",
        bucket="presign-bucket",
        region="auto",
        credentials=S3Credentials(KEY_ID, SECRET),
        profile_id="r2-private",
        clock=lambda: "20261221T000000Z",
    )


def test_the_secret_never_appears_in_the_url():
    for method in sorted(PRESIGN_METHODS):
        url = _client()._presigned_url(method, "p/v1/" + "a" * 64).reveal()
        parts = urlsplit(url)
        assert parts.scheme == "https" and parts.path == "/presign-bucket/p/v1/" + "a" * 64
        assert SECRET not in url
        params = parse_qs(parts.query)
        assert sorted(params) == [
            "X-Amz-Algorithm",
            "X-Amz-Credential",
            "X-Amz-Date",
            "X-Amz-Expires",
            "X-Amz-Signature",
            "X-Amz-SignedHeaders",
        ]
        assert params["X-Amz-Expires"] == ["300"]
        assert params["X-Amz-Credential"] == [f"{KEY_ID}/20261221/auto/s3/aws4_request"]
    with pytest.raises(ProjectArtifactStorageError, match="presign refused") as refused:
        _client()._presigned_url("POST", "k")
    assert SECRET not in str(refused.value) and KEY_ID not in str(refused.value)


def test_presigned_url_repr_is_redacted():
    url = _client()._presigned_url("GET", "k", expires=60)
    assert isinstance(url, PresignedUrl) and url.method == "GET" and url.expires_in == 60
    for text in (repr(url), str(url), f"{url}", f"{url!r}"):
        assert "X-Amz" not in text and "r2.cloudflarestorage" not in text
        assert KEY_ID not in text and "presign-bucket" not in text
    with pytest.raises(TypeError):
        pickle.dumps(url)


def _ref(**over) -> StorageRef:
    values = {
        "ref_id": "sref_" + "1" * 32,
        "project_id": "proj",
        "backend_kind": "s3-compatible-v1",
        "profile_id": "r2-private",
        "tenant_namespace": "2" * 64,
        "project_namespace": "3" * 64,
        "object_key": "4" * 64,
        "sha256": "5" * 64,
        "size": 10,
        "state": "active",
        "retention_class": "artifact_large",
        "lock_mode": "none",
        "data_class": "private_derived",
        "licence_label": None,
    }
    values.update(over)
    return StorageRef(**values)


def test_presign_is_refused_for_a_licensed_reference():
    backend = S3CompatibleBackend(_client(), profile_id="r2-private", prefix="t")
    url = backend.presign_ref(_ref()).reveal()
    assert "/presign-bucket/t/v1/" + "2" * 64 + "/" + "3" * 64 + "/" + "4" * 64 + "?" in url
    for over in (
        {"data_class": "licensed", "licence_label": "vendor-x"},
        {"data_class": "licensed"},
        {"licence_label": "vendor-x"},  # the label alone is enough
    ):
        with pytest.raises(StorageRefError, match="presign_licensed_refused") as refused:
            backend.presign_ref(_ref(**over), "GET")
        assert "vendor-x" not in str(refused.value)


def test_presign_ref_refuses_writes_other_profiles_inactive_and_dated_licensed_refs():
    backend = S3CompatibleBackend(_client(), profile_id="r2-private", prefix="t")
    assert "X-Amz-Signature=" in backend.presign_ref(_ref(), "HEAD").reveal()
    for method in ("PUT", "DELETE", "put"):
        with pytest.raises(StorageRefError, match="presign_method_refused"):
            backend.presign_ref(_ref(), method)
    with pytest.raises(StorageRefError, match="presign_licensed_refused"):
        backend.presign_ref(_ref(retention_class="dated_licensed"))
    with pytest.raises(StorageRefError, match="presign_profile_mismatch"):
        backend.presign_ref(_ref(profile_id="other-profile"))
    for state in ("tombstoned", "delete_intent", "publishing", "degraded"):
        with pytest.raises(StorageRefError, match="presign_ref_not_active"):
            backend.presign_ref(_ref(state=state))


def test_the_public_client_presign_accepts_only_the_preflight_canary_key():
    client = _client()
    canary = "t/v1/_preflight/" + "a" * 64
    assert "X-Amz-Signature=" in client.presigned_preflight_url("PUT", canary).reveal()
    assert not hasattr(client, "presigned_url")
    for key in (
        "t/v1/" + "2" * 64 + "/" + "3" * 64 + "/" + "4" * 64,  # a stored object
        "t/v1/_preflight/" + "a" * 63,
        canary + "\n",
        "t/v1/_preflight/" + "a" * 64 + "/x",
    ):
        with pytest.raises(ProjectArtifactStorageError, match="preflight prefix"):
            client.presigned_preflight_url("GET", key)


@pytest.mark.parametrize("host", ["127.0.0.1:80\n", "127.0.0.1:0", "127.0.0.1:65536", "localhost:"])
def test_loopback_http_hosts_are_matched_whole_and_ports_bounded(host):
    from tessera_control.s3_compatible import loopback_host_ok

    assert not loopback_host_ok(host)
    with pytest.raises(ProjectArtifactStorageError):
        S3CompatibleClient(
            endpoint_host=host,
            bucket="b",
            region="auto",
            credentials=S3Credentials("AKID", "secret"),
            profile_id="p",
            scheme="http",
        )
    assert loopback_host_ok("127.0.0.1:9000") and loopback_host_ok("localhost:65535")
