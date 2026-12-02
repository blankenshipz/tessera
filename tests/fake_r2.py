"""An in-memory R2 (S3 API) behind ``httpx.MockTransport`` for  tests: no network.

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
from tessera_storage_cloudflare_r2.sigv4 import sign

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
