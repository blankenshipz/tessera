"""An in-memory R2 (S3 API) behind ``httpx.MockTransport`` for the R2 tests: no network.

It checks every request the way R2 would: the path-style bucket, the host, the
``x-amz-content-sha256`` of the body and the SigV4 signature (recomputed from the signed
headers with the expected secret), and honours ``If-None-Match: *`` and ``If-Match``.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from urllib.parse import unquote

import httpx

from tessera_control.s3_sigv4 import sign  # the shared signer; the plugin re-exports it

ACCOUNT = "0123456789abcdef0123456789abcdef"
KEY_ID = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
SECRET = "s3cr3t" + "f" * 58
BUCKET = "tessera-dated"
_AUTH = re.compile(
    r"^AWS4-HMAC-SHA256 Credential=(?P<key>[^/]+)/(?P<day>\d{8})/auto/s3/aws4_request, "
    r"SignedHeaders=(?P<signed>[a-z0-9;-]+), Signature=(?P<sig>[a-f0-9]{64})$"
)


@dataclass
class FakeR2:
    host: str = f"{ACCOUNT}.r2.cloudflarestorage.com"
    secret: str = SECRET
    objects: dict[str, tuple[bytes, dict[str, str]]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    fail_with: int | None = None
    raise_transport: bool = False

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def keys(self) -> list[str]:
        return sorted(self.objects)

    def corrupt(self, key: str, content: bytes) -> None:
        _, meta = self.objects[key]
        self.objects[key] = (content, meta)

    def _check_signature(self, request: httpx.Request) -> str | None:
        match = _AUTH.match(request.headers.get("authorization", ""))
        if match is None or match["key"] != KEY_ID:
            return "bad authorization"
        names = match["signed"].split(";")
        if "host" not in names or "x-amz-content-sha256" not in names:
            return "host and payload hash must be signed"
        headers = {
            n: request.headers[n] for n in names if n not in ("x-amz-date", "x-amz-content-sha256")
        }
        expected = sign(
            method=request.method,
            path=unquote(request.url.raw_path.decode()),
            query=None,
            headers=headers,
            payload_sha256=request.headers["x-amz-content-sha256"],
            access_key_id=KEY_ID,
            secret_access_key=self.secret,
            region="auto",
            service="s3",
            timestamp=request.headers["x-amz-date"],
        )["authorization"]
        return None if expected == request.headers["authorization"] else "signature mismatch"

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.raise_transport:
            raise httpx.ConnectError(f"cannot reach https://{self.host}/", request=request)
        if request.url.host != self.host or request.url.scheme != "https":
            return httpx.Response(400, text="wrong endpoint")
        problem = self._check_signature(request)
        if problem:
            return httpx.Response(403, text=problem)
        body = request.content
        if hashlib.sha256(body).hexdigest() != request.headers["x-amz-content-sha256"]:
            return httpx.Response(400, text="XAmzContentSHA256Mismatch")
        if self.fail_with:
            return httpx.Response(self.fail_with, text="injected failure")
        path = unquote(request.url.raw_path.decode())
        bucket, _, key = path.lstrip("/").partition("/")
        if bucket != BUCKET or not key:
            return httpx.Response(404, text="NoSuchBucket")
        current = self.objects.get(key)
        if request.method in ("GET", "HEAD"):
            if current is None:
                return httpx.Response(404)
            content, meta = current
            headers = {**meta, "content-length": str(len(content))}
            return httpx.Response(
                200, headers=headers, content=b"" if request.method == "HEAD" else content
            )
        if request.method == "PUT":
            if request.headers.get("if-none-match") == "*" and current is not None:
                return httpx.Response(412)
            if_match = request.headers.get("if-match")
            if if_match is not None and (current is None or current[1]["etag"] != if_match):
                return httpx.Response(412)
            etag = '"' + hashlib.md5(body).hexdigest() + '"'  # noqa: S324 - fake ETag
            meta = {"etag": etag}
            for name, value in request.headers.items():
                if name.startswith("x-amz-meta-"):
                    meta[name] = value
            self.objects[key] = (body, meta)
            return httpx.Response(200, headers={"etag": etag})
        return httpx.Response(405)


# -- a generic in-memory S3 API for the platform ``s3-compatible-v1`` backend --------

S3_HOST = "s3.us-west-004.example-storage.test"
S3_REGION = "us-west-004"
S3_BUCKET = "example-private-bucket"
S3_KEY_ID = "AKIAEXAMPLEPLATFORM01"
S3_SECRET = "pl4tf0rm" + "s" * 32
_S3_AUTH = re.compile(
    r"^AWS4-HMAC-SHA256 Credential=(?P<key>[^/]+)/(?P<day>\d{8})/(?P<region>[a-z0-9-]+)/s3/"
    r"aws4_request, SignedHeaders=(?P<signed>[a-z0-9;-]+), Signature=(?P<sig>[a-f0-9]{64})$"
)


@dataclass
class FakeS3:
    """S3 path-style API behind ``httpx.MockTransport``: SigV4 (with query), payload sha256,
    Content-MD5, ``If-None-Match: *`` on PUT and CompleteMultipartUpload, multipart
    uploads, Range GETs, DELETE (object-lock refusal), ListObjectsV2 with paging, bucket
    ``?object-lock`` and ``?policyStatus``. ``keep_bytes=False`` keeps only digests of
    multipart objects (for bounded-memory tests); such objects cannot be read back."""

    host: str = S3_HOST
    region: str = S3_REGION
    bucket: str = S3_BUCKET
    secret: str = S3_SECRET
    keep_bytes: bool = True
    lock_mode: str | None = "GOVERNANCE"  # bucket default; None means lock not enabled
    public: bool = False
    page_size: int = 1000
    objects: dict[str, tuple[bytes, dict[str, str]]] = field(default_factory=dict)
    uploads: dict[str, dict] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    fail_with: int | None = None
    fail_on: str | None = None  # "PUT?partNumber" etc: fail requests whose op matches
    raise_transport: bool = False

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def keys(self) -> list[str]:
        return sorted(self.objects)

    def corrupt(self, key: str, content: bytes) -> None:
        _, meta = self.objects[key]
        self.objects[key] = (content, meta)

    def _check_signature(self, request: httpx.Request) -> str | None:
        match = _S3_AUTH.match(request.headers.get("authorization", ""))
        if match is None or match["key"] != S3_KEY_ID or match["region"] != self.region:
            return "bad authorization"
        names = match["signed"].split(";")
        if "host" not in names or "x-amz-content-sha256" not in names:
            return "host and payload hash must be signed"
        headers = {
            n: request.headers[n] for n in names if n not in ("x-amz-date", "x-amz-content-sha256")
        }
        expected = sign(
            method=request.method,
            path=request.url.path,
            query=dict(request.url.params),
            headers=headers,
            payload_sha256=request.headers["x-amz-content-sha256"],
            access_key_id=S3_KEY_ID,
            secret_access_key=self.secret,
            region=self.region,
            service="s3",
            timestamp=request.headers["x-amz-date"],
        )["authorization"]
        return None if expected == request.headers["authorization"] else "signature mismatch"

    @staticmethod
    def _md5_ok(request: httpx.Request) -> bool:
        import base64

        want = request.headers.get("content-md5")
        if want is None:
            return False
        got = base64.b64encode(hashlib.md5(request.content).digest()).decode()  # noqa: S324
        return want == got

    def _xml(self, body: str, status: int = 200) -> httpx.Response:
        return httpx.Response(
            status,
            headers={"content-type": "application/xml"},
            content=(
                '<?xml version="1.0" encoding="UTF-8"?>'
                + body.replace("<NS>", ' xmlns="http://s3.amazonaws.com/doc/2006-03-01/"')
            ).encode(),
        )

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: C901 - one fake API
        # keep_bytes=False keeps a body-less copy so the request log stays small too
        kept = (
            request
            if self.keep_bytes
            else httpx.Request(request.method, request.url, headers=request.headers)
        )
        self.requests.append(kept)
        if self.raise_transport:
            raise httpx.ConnectError(f"cannot reach https://{self.host}/", request=request)
        if request.url.host != self.host or request.url.scheme != "https":
            return httpx.Response(400, text="wrong endpoint")
        problem = self._check_signature(request)
        if problem:
            return httpx.Response(403, text=problem)
        body = request.content
        if hashlib.sha256(body).hexdigest() != request.headers["x-amz-content-sha256"]:
            return httpx.Response(400, text="XAmzContentSHA256Mismatch")
        params = dict(request.url.params)
        op = request.method + ("?" + "&".join(sorted(params)) if params else "")
        if self.fail_with and (self.fail_on is None or self.fail_on == op):
            return httpx.Response(
                self.fail_with, text=f"injected failure for {self.host} key {S3_KEY_ID}"
            )
        bucket, _, key = request.url.path.lstrip("/").partition("/")
        if bucket != self.bucket:
            return httpx.Response(404, text="NoSuchBucket")
        if not key:
            return self._bucket_op(request, params)
        current = self.objects.get(key)
        if request.method == "POST" and "uploads" in params:
            upload_id = (
                "up-" + hashlib.sha256(f"{key}{len(self.uploads)}".encode()).hexdigest()[:24]
            )
            meta = {k: v for k, v in request.headers.items() if k.startswith("x-amz-meta-")}
            for name in ("x-amz-object-lock-mode", "x-amz-object-lock-retain-until-date"):
                if name in request.headers:
                    meta[name] = request.headers[name]
            self.uploads[upload_id] = {"key": key, "meta": meta, "parts": {}}
            return self._xml(
                f"<InitiateMultipartUploadResult<NS>><Bucket>{self.bucket}</Bucket>"
                f"<Key>{key}</Key><UploadId>{upload_id}</UploadId></InitiateMultipartUploadResult>"
            )
        if request.method == "PUT" and "partNumber" in params:
            upload = self.uploads.get(params.get("uploadId", ""))
            if upload is None or upload["key"] != key:
                return httpx.Response(404, text="NoSuchUpload")
            if not self._md5_ok(request):
                return httpx.Response(400, text="BadDigest")
            etag = '"' + hashlib.md5(body).hexdigest() + '"'  # noqa: S324 - fake ETag
            kept = body if self.keep_bytes else hashlib.sha256(body).hexdigest().encode()
            upload["parts"][int(params["partNumber"])] = (etag, kept, len(body))
            return httpx.Response(200, headers={"etag": etag})
        if request.method == "POST" and "uploadId" in params:
            upload = self.uploads.get(params["uploadId"])
            if upload is None or upload["key"] != key:
                return httpx.Response(404, text="NoSuchUpload")
            if request.headers.get("if-none-match") == "*" and current is not None:
                return httpx.Response(412)
            listed = re.findall(
                r"<Part><PartNumber>(\d+)</PartNumber><ETag>([^<]+)</ETag></Part>", body.decode()
            )
            chunks, size = [], 0
            for number, etag in listed:
                part = upload["parts"].get(int(number))
                if part is None or part[0] != etag:
                    return self._xml("<Error><Code>InvalidPart</Code></Error>", 400)
                chunks.append(part[1])
                size += part[2]
            content = b"".join(chunks) if self.keep_bytes else b""
            etag = '"' + hashlib.md5(b"".join(chunks)).hexdigest() + f'-{len(listed)}"'  # noqa: S324
            meta = {**upload["meta"], "etag": etag, "x-fake-size": str(size)}
            self.objects[key] = (content, meta)
            del self.uploads[params["uploadId"]]
            return self._xml(
                f"<CompleteMultipartUploadResult<NS>><Key>{key}</Key><ETag>{etag}</ETag>"
                "</CompleteMultipartUploadResult>"
            )
        if request.method == "DELETE" and "uploadId" in params:
            self.uploads.pop(params["uploadId"], None)
            return httpx.Response(204)
        if request.method in ("GET", "HEAD"):
            if current is None:
                return httpx.Response(404)
            content, meta = current
            size = int(meta.get("x-fake-size", len(content)))
            headers = {k: v for k, v in meta.items() if k != "x-fake-size"}
            ranged = request.headers.get("range")
            if ranged and request.method == "GET":
                start, end = (int(v) for v in ranged.removeprefix("bytes=").split("-"))
                piece = content[start : end + 1]
                return httpx.Response(
                    206, headers={**headers, "content-length": str(len(piece))}, content=piece
                )
            headers["content-length"] = str(size)
            return httpx.Response(
                200, headers=headers, content=b"" if request.method == "HEAD" else content
            )
        if request.method == "PUT":
            if not self._md5_ok(request):
                return httpx.Response(400, text="BadDigest")
            if request.headers.get("if-none-match") == "*" and current is not None:
                return httpx.Response(412)
            etag = '"' + hashlib.md5(body).hexdigest() + '"'  # noqa: S324 - fake ETag
            meta = {"etag": etag}
            for name, value in request.headers.items():
                if name.startswith("x-amz-meta-") or name.startswith("x-amz-object-lock-"):
                    meta[name] = value
            self.objects[key] = (body, meta)
            return httpx.Response(200, headers={"etag": etag})
        if request.method == "DELETE":
            if current is None:
                return httpx.Response(204)
            until = current[1].get("x-amz-object-lock-retain-until-date")
            if until and until > "2026-11-27T23:59:59Z":
                return self._xml("<Error><Code>ObjectLocked</Code></Error>", 403)
            del self.objects[key]
            return httpx.Response(204)
        return httpx.Response(405)

    def _bucket_op(self, request: httpx.Request, params: dict[str, str]) -> httpx.Response:
        if request.method != "GET":
            return httpx.Response(405)
        if "object-lock" in params:
            if self.lock_mode is None:
                return httpx.Response(404, text="ObjectLockConfigurationNotFoundError")
            return self._xml(
                "<ObjectLockConfiguration<NS>><ObjectLockEnabled>Enabled</ObjectLockEnabled>"
                f"<Rule><DefaultRetention><Mode>{self.lock_mode}</Mode><Days>365</Days>"
                "</DefaultRetention></Rule></ObjectLockConfiguration>"
            )
        if "policyStatus" in params:
            value = "true" if self.public else "false"
            return self._xml(f"<PolicyStatus<NS>><IsPublic>{value}</IsPublic></PolicyStatus>")
        if params.get("list-type") == "2":
            prefix = params.get("prefix", "")
            keys = [k for k in sorted(self.objects) if k.startswith(prefix)]
            start = int(params.get("continuation-token", "0") or 0)
            page = keys[start : start + self.page_size]
            more = start + self.page_size < len(keys)
            items = "".join(
                f"<Contents><Key>{k}</Key><Size>"
                f"{int(self.objects[k][1].get('x-fake-size', len(self.objects[k][0])))}"
                "</Size></Contents>"
                for k in page
            )
            token = f"<NextContinuationToken>{start + self.page_size}</NextContinuationToken>"
            return self._xml(
                f"<ListBucketResult<NS>><IsTruncated>{'true' if more else 'false'}</IsTruncated>"
                f"{items}{token if more else ''}</ListBucketResult>"
            )
        return httpx.Response(400)
