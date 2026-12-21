"""Contract tests for the local S3 stand-in (``tests/s3_standin.py``).

Driven with raw ``http.client`` and a SigV4 signer written here, so the stand-in is checked
without the storage clients it will later test.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import pytest
from s3_standin import (  # noqa: F401 - s3_standin is a fixture
    LEAK_CANARY,
    STANDIN_BUCKET,
    STANDIN_KEY_ID,
    Fault,
    S3StandIn,
    s3_standin,
)

EMPTY = hashlib.sha256(b"").hexdigest()


# -- a tiny independent signer ------------------------------------------------------------


def _enc(text: str) -> str:
    return quote(text, safe="-_.~")


def _query(params: dict[str, str]) -> str:
    return "&".join(f"{_enc(k)}={_enc(v)}" for k, v in sorted(params.items()))


def _key(secret: str, day: str, region: str) -> bytes:
    key = ("AWS4" + secret).encode()
    for part in (day, region, "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    return key


def _signature(secret, region, method, path, query, headers, payload, amz_date) -> str:  # noqa: ANN001
    names = sorted(headers)
    canonical = "\n".join(
        [
            method,
            path,
            query,
            "".join(f"{n}:{headers[n].strip()}\n" for n in names),
            ";".join(names),
            payload,
        ]
    )
    scope = f"{amz_date[:8]}/{region}/s3/aws4_request"
    to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()]
    )
    return hmac.new(
        _key(secret, amz_date[:8], region), to_sign.encode(), hashlib.sha256
    ).hexdigest()


def _now(standin: S3StandIn) -> datetime:
    return standin.clock()


def signed_headers(
    standin: S3StandIn,
    method: str,
    path: str,
    query: str = "",
    body: bytes = b"",
    extra: dict[str, str] | None = None,
    *,
    secret: str | None = None,
    key_id: str | None = None,
    when: datetime | None = None,
    payload: str | None = None,
) -> dict[str, str]:
    amz_date = (when or _now(standin)).strftime("%Y%m%dT%H%M%SZ")
    payload = payload or hashlib.sha256(body).hexdigest()
    headers = {
        "host": standin.endpoint,
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload,
        **{k.lower(): v for k, v in (extra or {}).items()},
    }
    sig = _signature(
        secret or standin.secret, standin.region, method, path, query, headers, payload, amz_date
    )
    credential = (
        f"{key_id or standin.access_key_id}/{amz_date[:8]}/{standin.region}/s3/aws4_request"
    )
    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={credential}, "
        f"SignedHeaders={';'.join(sorted(headers))}, Signature={sig}"
    )
    return headers


def presign(
    standin: S3StandIn,
    method: str,
    path: str,
    expires: int = 300,
    *,
    when: datetime | None = None,
    extra: dict[str, str] | None = None,
) -> str:
    amz_date = (when or _now(standin)).strftime("%Y%m%dT%H%M%SZ")
    params = {
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": (
            f"{standin.access_key_id}/{amz_date[:8]}/{standin.region}/s3/aws4_request"
        ),
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(expires),
        "X-Amz-SignedHeaders": "host",
        **(extra or {}),
    }
    query = _query(params)
    sig = _signature(
        standin.secret,
        standin.region,
        method,
        path,
        query,
        {"host": standin.endpoint},
        "UNSIGNED-PAYLOAD",
        amz_date,
    )
    return f"{path}?{query}&X-Amz-Signature={sig}"


class Client:
    """One keep-alive ``http.client`` connection to the stand-in."""

    def __init__(self, standin: S3StandIn) -> None:
        self.standin = standin
        host, port = standin.endpoint.split(":")
        self.conn = http.client.HTTPConnection(host, int(port), timeout=5)

    def raw(self, method, target, body=b"", headers=None):  # noqa: ANN001, ANN201
        headers = dict(headers or {})
        headers.setdefault("host", self.standin.endpoint)
        self.conn.request(method, target, body=body or None, headers=headers)
        response = self.conn.getresponse()
        return response, response.read()

    def signed(self, method, path, query="", body=b"", extra=None, **kwargs):  # noqa: ANN001, ANN201
        headers = signed_headers(self.standin, method, path, query, body, extra, **kwargs)
        return self.raw(method, path + (f"?{query}" if query else ""), body, headers)


def _code(body: bytes) -> str:
    match = re.search(rb"<Code>([^<]+)</Code>", body)
    return match[1].decode() if match else ""


def _obj(key: str, bucket: str = STANDIN_BUCKET) -> str:
    return f"/{bucket}/{quote(key, safe='/-_.~')}"


# -- auth ---------------------------------------------------------------------------------


def test_unsigned_request_is_denied_with_xml(s3_standin):  # noqa: F811
    response, body = Client(s3_standin).raw("GET", _obj("a"))
    assert response.status == 403
    assert response.getheader("content-type") == "application/xml"
    assert response.getheader("x-amz-request-id")
    assert body.startswith(b"<?xml")
    assert _code(body) == "AccessDenied"
    message = re.search(rb"<Message>([^<]+)</Message>", body)[1].decode()
    assert LEAK_CANARY in message
    assert s3_standin.endpoint in message
    assert STANDIN_KEY_ID in message
    assert s3_standin.requests[-1].auth_mode == "none"


def test_both_auth_modes_together_are_refused(s3_standin):  # noqa: F811
    client = Client(s3_standin)
    target = presign(s3_standin, "GET", _obj("a"))
    headers = signed_headers(s3_standin, "GET", _obj("a"))
    response, body = client.raw("GET", target, headers=headers)
    assert (response.status, _code(body)) == (403, "AccessDenied")
    assert s3_standin.requests[-1].auth_mode == "both"


def test_wrong_secret_is_refused_with_signature_does_not_match(s3_standin):  # noqa: F811
    response, body = Client(s3_standin).signed("GET", _obj("a"), secret="not-the-secret")
    assert (response.status, _code(body)) == (403, "SignatureDoesNotMatch")
    seen = s3_standin.requests[-1]
    assert seen.auth_mode == "header"
    assert seen.signature in s3_standin.signatures_seen()
    assert re.fullmatch(r"[0-9a-f]{64}", seen.signature)


def test_unknown_key_id_is_refused(s3_standin):  # noqa: F811
    response, body = Client(s3_standin).signed("GET", _obj("a"), key_id="STANDINUNKNOWN")
    assert (response.status, _code(body)) == (403, "InvalidAccessKeyId")


def test_skewed_date_is_refused(s3_standin):  # noqa: F811
    client = Client(s3_standin)
    for drift in (timedelta(minutes=-16), timedelta(minutes=16)):
        when = datetime.now(UTC) + drift
        response, body = client.signed("GET", _obj("a"), when=when)
        assert (response.status, _code(body)) == (403, "RequestTimeTooSkewed")
    response, _ = client.signed("GET", _obj("a"), when=datetime.now(UTC) - timedelta(minutes=14))
    assert response.status == 404  # within the window: authenticated, key is absent


def test_wrong_host_is_refused(s3_standin):  # noqa: F811
    headers = signed_headers(s3_standin, "GET", _obj("a"))
    response, body = Client(s3_standin).raw(
        "GET", _obj("a"), headers={**headers, "host": "localhost:1"}
    )
    assert (response.status, _code(body)) == (403, "AccessDenied")


def test_tampered_path_or_query_is_refused(s3_standin):  # noqa: F811
    client = Client(s3_standin)
    headers = signed_headers(s3_standin, "GET", _obj("a"))
    response, body = client.raw("GET", _obj("b"), headers=headers)
    assert (response.status, _code(body)) == (403, "SignatureDoesNotMatch")

    query = _query({"list-type": "2", "prefix": "a"})
    headers = signed_headers(s3_standin, "GET", f"/{STANDIN_BUCKET}", query)
    tampered = _query({"list-type": "2", "prefix": "b"})
    response, body = client.raw("GET", f"/{STANDIN_BUCKET}?{tampered}", headers=headers)
    assert (response.status, _code(body)) == (403, "SignatureDoesNotMatch")

    # signing the decoded path but sending it encoded is a divergence too
    headers = signed_headers(s3_standin, "GET", f"/{STANDIN_BUCKET}/a b")
    response, body = client.raw("GET", _obj("a b"), headers=headers)
    assert (response.status, _code(body)) == (403, "SignatureDoesNotMatch")

    # an under-encoded path signed exactly as sent is refused: S3 normalises the path
    # (decode, encode once), so ``+`` is canonically ``%2B`` (Fable F-17)
    for raw in ("a+b", "a!b", "a(b)"):
        response, body = client.signed("GET", f"/{STANDIN_BUCKET}/{raw}")
        assert (response.status, _code(body)) == (403, "SignatureDoesNotMatch")

    # the untampered request authenticates
    response, _ = client.signed("GET", f"/{STANDIN_BUCKET}", query)
    assert response.status == 200


def test_payload_hash_mismatch_is_400(s3_standin):  # noqa: F811
    client = Client(s3_standin)
    headers = signed_headers(s3_standin, "PUT", _obj("a"), body=b"one")
    response, body = client.raw("PUT", _obj("a"), b"two", headers)
    assert (response.status, _code(body)) == (400, "XAmzContentSHA256Mismatch")
    assert s3_standin.keys() == []


def test_content_md5_mismatch_is_bad_digest(s3_standin):  # noqa: F811
    client = Client(s3_standin)
    wrong = base64.b64encode(hashlib.md5(b"other").digest()).decode()  # noqa: S324
    response, body = client.signed("PUT", _obj("a"), body=b"x", extra={"content-md5": wrong})
    assert (response.status, _code(body)) == (400, "BadDigest")
    right = base64.b64encode(hashlib.md5(b"x").digest()).decode()  # noqa: S324
    response, _ = client.signed("PUT", _obj("a"), body=b"x", extra={"content-md5": right})
    assert response.status == 200


def test_unsigned_payload_is_accepted_only_when_signed_as_such(s3_standin):  # noqa: F811
    client = Client(s3_standin)
    response, _ = client.signed("PUT", _obj("u"), body=b"data", payload="UNSIGNED-PAYLOAD")
    assert response.status == 200
    assert s3_standin.objects["u"].body == b"data"

    # signed as UNSIGNED-PAYLOAD but the header carries a hash: the signature cannot match
    headers = signed_headers(s3_standin, "PUT", _obj("v"), body=b"data", payload="UNSIGNED-PAYLOAD")
    headers["x-amz-content-sha256"] = hashlib.sha256(b"data").hexdigest()
    response, body = client.raw("PUT", _obj("v"), b"data", headers)
    assert (response.status, _code(body)) == (403, "SignatureDoesNotMatch")
    assert "v" not in s3_standin.objects


# -- presigned ----------------------------------------------------------------------------


def test_presigned_put_get_head_delete_round_trip(s3_standin):  # noqa: F811
    client = Client(s3_standin)
    path = _obj("dir/obj one")
    response, _ = client.raw("PUT", presign(s3_standin, "PUT", path), b"hello")
    assert response.status == 200
    assert s3_standin.requests[-1].auth_mode == "query"
    response, body = client.raw("GET", presign(s3_standin, "GET", path))
    assert (response.status, body) == (200, b"hello")
    response, body = client.raw("HEAD", presign(s3_standin, "HEAD", path))
    assert (response.status, body, response.getheader("content-length")) == (200, b"", "5")
    response, _ = client.raw("DELETE", presign(s3_standin, "DELETE", path))
    assert response.status == 204
    response, body = client.raw("GET", presign(s3_standin, "GET", path))
    assert (response.status, _code(body)) == (404, "NoSuchKey")
    # an SDK-style extra parameter is part of the canonical query and tolerated
    extra = {"X-Amz-Content-Sha256": "UNSIGNED-PAYLOAD"}
    response, _ = client.raw("PUT", presign(s3_standin, "PUT", path, extra=extra), b"x")
    assert response.status == 200
    sigs = s3_standin.signatures_seen()
    assert len(sigs) == 6 and all(re.fullmatch(r"[0-9a-f]{64}", s) for s in sigs)


def test_presigned_url_expires():
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    now = [t0]
    with S3StandIn(clock=lambda: now[0]) as standin:
        client = Client(standin)
        target = presign(standin, "GET", _obj("a"), expires=60, when=t0)
        now[0] = t0 + timedelta(seconds=60)
        response, body = client.raw("GET", target)
        assert (response.status, _code(body)) == (404, "NoSuchKey")  # still valid
        now[0] = t0 + timedelta(seconds=61)
        response, body = client.raw("GET", target)
        assert (response.status, _code(body)) == (403, "ExpiredRequest")


def test_presigned_expiry_over_seven_days_is_refused(s3_standin):  # noqa: F811
    client = Client(s3_standin)
    for expires in (0, 604801):
        response, body = client.raw("GET", presign(s3_standin, "GET", _obj("a"), expires))
        assert (response.status, _code(body)) == (400, "AuthorizationQueryParametersError")
    response, _ = client.raw("GET", presign(s3_standin, "GET", _obj("a"), 604800))
    assert response.status == 404


def test_presigned_post_is_refused(s3_standin):  # noqa: F811
    target = presign(s3_standin, "POST", _obj("a")).replace("?", "?uploads=&", 1)
    response, body = Client(s3_standin).raw("POST", target)
    assert (response.status, _code(body)) == (403, "AccessDenied")
    assert s3_standin.uploads == {}


def test_tampering_a_presigned_param_is_403(s3_standin):  # noqa: F811
    client = Client(s3_standin)
    target = presign(s3_standin, "GET", _obj("a"), expires=60)
    for tampered in (
        target.replace("X-Amz-Expires=60", "X-Amz-Expires=600"),
        target.replace(_obj("a"), _obj("b")),
        target + "&extra=1",
    ):
        response, body = client.raw("GET", tampered)
        assert (response.status, _code(body)) == (403, "SignatureDoesNotMatch")
    # a presigned GET cannot be replayed as a PUT
    response, body = client.raw("PUT", target, b"x")
    assert (response.status, _code(body)) == (403, "SignatureDoesNotMatch")
    stripped = re.sub(r"&X-Amz-Date=[^&]+", "", target)
    response, body = client.raw("GET", stripped)
    assert (response.status, _code(body)) == (403, "AccessDenied")


# -- operations ---------------------------------------------------------------------------


def test_put_conditions_and_reads(s3_standin):  # noqa: F811
    client = Client(s3_standin)
    meta = {"x-amz-meta-tessera-sha256": "ab" * 32, "content-type": "text/plain"}
    response, _ = client.signed(
        "PUT", _obj("k"), body=b"0123456789", extra={**meta, "if-none-match": "*"}
    )
    assert response.status == 200
    etag = response.getheader("etag")
    assert etag == '"' + hashlib.md5(b"0123456789").hexdigest() + '"'  # noqa: S324
    response, body = client.signed("PUT", _obj("k"), body=b"x", extra={"if-none-match": "*"})
    assert (response.status, _code(body)) == (412, "PreconditionFailed")
    response, body = client.signed("PUT", _obj("k"), body=b"x", extra={"if-match": '"nope"'})
    assert (response.status, _code(body)) == (412, "PreconditionFailed")
    response, body = client.signed("PUT", _obj("absent"), body=b"x", extra={"if-match": etag})
    assert (response.status, _code(body)) == (412, "PreconditionFailed")

    response, body = client.signed("HEAD", _obj("k"))
    assert response.status == 200 and body == b""
    assert response.getheader("content-length") == "10"
    assert response.getheader("x-amz-meta-tessera-sha256") == "ab" * 32
    assert response.getheader("content-type") == "text/plain"
    response, body = client.signed("GET", _obj("k"), extra={"range": "bytes=2-5"})
    assert (response.status, body) == (206, b"2345")
    assert response.getheader("content-range") == "bytes 2-5/10"

    response, _ = client.signed("PUT", _obj("k"), body=b"new", extra={"if-match": etag})
    assert response.status == 200
    assert s3_standin.objects["k"].body == b"new"
    for _ in range(2):  # absent keys delete with 204 too
        response, _ = client.signed("DELETE", _obj("k"))
        assert response.status == 204
    response, body = client.signed("GET", _obj("k", bucket="other-bucket"))
    assert (response.status, _code(body)) == (404, "NoSuchBucket")
    response, _ = client.signed("HEAD", f"/{STANDIN_BUCKET}")
    assert response.status == 200
    response, body = client.signed("HEAD", "/other-bucket")
    assert (response.status, body) == (404, b"")


def test_multipart_round_trip_and_refusals():
    with S3StandIn(min_part_size=4) as standin:
        client = Client(standin)
        path, create = _obj("big"), _query({"uploads": ""})
        response, body = client.signed(
            "POST", path, create, extra={"x-amz-meta-tessera-size": "9", "if-none-match": "*"}
        )
        assert response.status == 200
        upload_id = re.search(rb"<UploadId>([^<]+)</UploadId>", body)[1].decode()
        etags = []
        for number, chunk in ((1, b"aaaa"), (2, b"bbbb"), (3, b"c")):
            q = _query({"partNumber": str(number), "uploadId": upload_id})
            response, _ = client.signed("PUT", path, q, body=chunk)
            assert response.status == 200
            etags.append(response.getheader("etag"))

        def complete(parts, extra=None):  # noqa: ANN001, ANN202
            xml = "<CompleteMultipartUpload>" + "".join(
                f"<Part><PartNumber>{n}</PartNumber><ETag>{e}</ETag></Part>" for n, e in parts
            )
            body = (xml + "</CompleteMultipartUpload>").encode()
            return client.signed("POST", path, _query({"uploadId": upload_id}), body, extra)

        response, body = complete([(1, etags[0]), (2, '"wrong"')])
        assert (response.status, _code(body)) == (400, "InvalidPart")
        response, body = complete([(3, etags[2]), (1, etags[0])])
        assert (response.status, _code(body)) == (400, "EntityTooSmall")
        response, body = complete(list(zip((1, 2, 3), etags, strict=True)), {"if-none-match": "*"})
        assert response.status == 200
        digests = b"".join(hashlib.md5(c).digest() for c in (b"aaaa", b"bbbb", b"c"))  # noqa: S324
        expected = f'"{hashlib.md5(digests).hexdigest()}-3"'  # noqa: S324
        assert re.search(rb"<ETag>([^<]+)</ETag>", body)[1].decode() == expected
        stored = standin.objects["big"]
        assert (stored.body, stored.etag) == (b"aaaabbbbc", expected)
        assert stored.meta == {"x-amz-meta-tessera-size": "9"}

        response, body = complete([(1, etags[0])])
        assert (response.status, _code(body)) == (404, "NoSuchUpload")
        response, body = client.signed("DELETE", path, _query({"uploadId": "unknown"}))
        assert (response.status, _code(body)) == (404, "NoSuchUpload")

        # R2 does not keep If-None-Match from create; it must be sent on complete
        response, body = client.signed("POST", path, create, extra={"if-none-match": "*"})
        second = re.search(rb"<UploadId>([^<]+)</UploadId>", body)[1].decode()
        q = _query({"partNumber": "1", "uploadId": second})
        response, _ = client.signed("PUT", path, q, body=b"z")
        part = response.getheader("etag")
        xml = f"<CompleteMultipartUpload><Part><PartNumber>1</PartNumber><ETag>{part}</ETag></Part></CompleteMultipartUpload>"  # noqa: E501
        cq = _query({"uploadId": second})
        response, body = client.signed("POST", path, cq, xml.encode(), {"if-none-match": "*"})
        assert (response.status, _code(body)) == (412, "PreconditionFailed")
        response, _ = client.signed("POST", path, cq, xml.encode())
        assert response.status == 200
        assert standin.objects["big"].body == b"z"
        response, body = client.signed("POST", path, create)
        third = re.search(rb"<UploadId>([^<]+)</UploadId>", body)[1].decode()
        response, _ = client.signed("DELETE", path, _query({"uploadId": third}))
        assert response.status == 204


def test_list_objects_pages_with_tokens_that_need_encoding():
    with S3StandIn(page_size=2) as standin:
        client = Client(standin)
        for key in ("p/a", "p/b", "p/c", "p/d", "p/e", "q/z"):
            client.signed("PUT", _obj(key), body=key.encode())
        seen, token, pages = [], None, 0
        while True:
            params = {"list-type": "2", "prefix": "p/"}
            if token:
                assert re.search(r"[+/=]", token)
                params["continuation-token"] = token
            response, body = client.signed("GET", f"/{STANDIN_BUCKET}", _query(params))
            assert response.status == 200
            assert b'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"' in body
            pages += 1
            seen += [k.decode() for k in re.findall(rb"<Key>([^<]+)</Key>", body)]
            assert all(s == b"3" for s in re.findall(rb"<Size>([^<]+)</Size>", body))
            if b"<IsTruncated>true</IsTruncated>" not in body:
                break
            token = re.search(rb"<NextContinuationToken>([^<]+)<", body)[1].decode()
        assert (seen, pages) == (["p/a", "p/b", "p/c", "p/d", "p/e"], 3)
        # signing the token unencoded while sending it encoded is a divergence
        signed_raw = f"continuation-token={token}&list-type=2&prefix=p%2F"
        headers = signed_headers(standin, "GET", f"/{STANDIN_BUCKET}", signed_raw)
        wire = _query({"list-type": "2", "prefix": "p/", "continuation-token": token})
        response, body = client.raw("GET", f"/{STANDIN_BUCKET}?{wire}", headers=headers)
        assert (response.status, _code(body)) == (403, "SignatureDoesNotMatch")


def test_r2_mode_answers_not_implemented_for_lock_and_policy_status(s3_standin):  # noqa: F811
    client = Client(s3_standin)
    bucket = f"/{STANDIN_BUCKET}"
    for query in ("object-lock=", "policyStatus="):
        response, body = client.signed("GET", bucket, query)
        assert (response.status, _code(body)) == (501, "NotImplemented")
    lock = {"x-amz-object-lock-mode": "GOVERNANCE"}
    response, body = client.signed("PUT", _obj("a"), body=b"x", extra=lock)
    assert (response.status, _code(body)) == (501, "NotImplemented")
    assert s3_standin.keys() == []

    with S3StandIn(r2_mode=False) as plain:
        client = Client(plain)
        response, body = client.signed("GET", bucket, "object-lock=")
        assert (response.status, _code(body)) == (404, "ObjectLockConfigurationNotFoundError")
        response, body = client.signed("GET", bucket, "policyStatus=")
        assert response.status == 200 and b"<IsPublic>false</IsPublic>" in body
        response, _ = client.signed("PUT", _obj("a"), body=b"x", extra=lock)
        assert response.status == 200
        response, _ = client.signed("HEAD", _obj("a"))
        assert response.getheader("x-amz-object-lock-mode") == "GOVERNANCE"


# -- faults -------------------------------------------------------------------------------


def test_faults_apply_n_times_then_clear(s3_standin):  # noqa: F811
    client = Client(s3_standin)
    s3_standin.inject(Fault("PUT", status=503, times=2))
    for _ in range(2):
        response, body = client.signed("PUT", _obj("a"), body=b"x")
        assert (response.status, _code(body)) == (503, "ServiceUnavailable")
        assert LEAK_CANARY in body.decode()
    response, _ = client.signed("PUT", _obj("a"), body=b"x")
    assert response.status == 200

    s3_standin.inject(Fault("GET?list-type&prefix", status=500))
    response, body = client.signed(
        "GET", f"/{STANDIN_BUCKET}", _query({"list-type": "2", "prefix": ""})
    )  # noqa: E501
    assert (response.status, _code(body)) == (500, "InternalError")
    s3_standin.inject(Fault("GET", status=403, code="SlowDown"))
    response, body = client.raw("GET", presign(s3_standin, "GET", _obj("a")))  # X-Amz-* ignored
    assert (response.status, _code(body)) == (403, "SlowDown")
    response, body = client.signed("GET", _obj("a"))
    assert (response.status, body) == (200, b"x")


def test_fault_effects_on_the_wire(s3_standin):  # noqa: F811
    client = Client(s3_standin)
    meta = {"x-amz-meta-tessera-sha256": "cd" * 32}
    client.signed("PUT", _obj("a"), body=b"abcdef", extra=meta)

    s3_standin.inject(Fault("GET", corrupt_body=True))
    response, body = client.signed("GET", _obj("a"))
    assert body == bytes(b ^ 0xFF for b in b"abcdef")
    assert response.getheader("x-amz-meta-tessera-sha256") == "cd" * 32

    s3_standin.inject(Fault("HEAD", strip_meta=True))
    response, _ = client.signed("HEAD", _obj("a"))
    assert response.status == 200 and response.getheader("x-amz-meta-tessera-sha256") is None

    s3_standin.inject(Fault("GET", truncate=True))
    with pytest.raises(http.client.IncompleteRead):
        client.signed("GET", _obj("a"))
    client = Client(s3_standin)

    s3_standin.inject(Fault("GET", drop_connection=True))
    with pytest.raises((http.client.RemoteDisconnected, ConnectionError)):
        client.signed("GET", _obj("a"))
    client = Client(s3_standin)

    s3_standin.inject(Fault("PUT", lose_response=True, delay=0.05))
    with pytest.raises((http.client.RemoteDisconnected, ConnectionError)):
        client.signed("PUT", _obj("b"), body=b"written")
    assert s3_standin.objects["b"].body == b"written"  # applied, then the reply was lost

    s3_standin.corrupt("b")
    client = Client(s3_standin)
    response, body = client.signed("GET", _obj("b"))
    assert body == bytes(b ^ 0xFF for b in b"written")
    assert s3_standin.objects["b"].etag == '"' + hashlib.md5(b"written").hexdigest() + '"'  # noqa: S324


def test_head_errors_have_no_body(s3_standin):  # noqa: F811
    client = Client(s3_standin)
    response, body = client.signed("HEAD", _obj("missing"))
    assert (response.status, body, response.getheader("content-length")) == (404, b"", "0")
    response, body = client.raw("HEAD", _obj("missing"))
    assert (response.status, body, response.getheader("content-length")) == (403, b"", "0")
    s3_standin.inject(Fault("HEAD", status=500))
    response, body = client.signed("HEAD", _obj("missing"))
    assert (response.status, body) == (500, b"")
    # the keep-alive connection is still in sync after body-less error replies
    client.signed("PUT", _obj("x"), body=b"1")
    response, body = client.signed("GET", _obj("x"))
    assert (response.status, body) == (200, b"1")
    assert len(s3_standin.requests) == 5


def test_clear_faults_and_fast_restarts():
    import time

    began = time.monotonic()
    for _ in range(5):
        with S3StandIn() as standin:
            standin.inject(Fault("GET", status=500, times=3))
            standin.clear_faults()
            response, body = Client(standin).signed("GET", _obj("a"))
            assert (response.status, _code(body)) == (404, "NoSuchKey")
    assert time.monotonic() - began < 2.5


def test_a_fault_whose_effect_does_not_apply_is_still_consumed(s3_standin):  # noqa: F811
    client = Client(s3_standin)
    s3_standin.inject(Fault("PUT", corrupt_body=True))
    response, _ = client.signed("PUT", _obj("a"), body=b"x")
    assert response.status == 200 and s3_standin.objects["a"].body == b"x"
    s3_standin.inject(Fault("PUT", status=500))  # the earlier fault is gone; this one is next
    response, _ = client.signed("PUT", _obj("a"), body=b"y")
    assert response.status == 500
