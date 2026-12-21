"""A minimal S3 client for Cloudflare R2: head, get, conditional put. Nothing else.

Requests go to ``https://<account_id>[.<jurisdiction>].r2.cloudflarestorage.com/<bucket>/<key>``
(path style; jurisdictions ``default``, ``eu``, ``fedramp``, ``us``), signed with SigV4 (region
``auto``, service ``s3``). Every write carries the payload's sha256 in ``x-amz-content-sha256``
(R2 checks it) and in object metadata ``x-amz-meta-tessera-sha256`` (we check it on every read).
Errors name the operation, the opaque key and the HTTP status with the allowlisted S3 error
code (``tessera_control.s3_errors``) only: never the account id, endpoint, key id, secret or
provider message. ``endpoint_override`` (``http://127.0.0.1:<port>``/``http://localhost:<port>``
only) points the client at a local stand-in for tests; it is not an operator setting.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from tessera_control.s3_errors import install_httpx_log_filter, status_why
from tessera_control.storage_providers import StorageUnavailable

from .sigv4 import EMPTY_SHA256, amz_date, sign

SHA_META = "x-amz-meta-tessera-sha256"
REGION = "auto"
SERVICE = "s3"
_ACCOUNT = re.compile(r"^[0-9a-f]{32}$")
_HEX = re.compile(r"^[a-f0-9]{64}$")
JURISDICTION_HOSTS = {
    "default": "r2.cloudflarestorage.com",
    "eu": "eu.r2.cloudflarestorage.com",
    "fedramp": "fedramp.r2.cloudflarestorage.com",
    "us": "us.r2.cloudflarestorage.com",
}
# Matched with ``fullmatch`` (``$`` would accept a trailing newline); port bounded 1..65535.
_OVERRIDE = re.compile(r"http://(127\.0\.0\.1|localhost):([0-9]{1,5})")


class R2StorageError(StorageUnavailable):
    """An R2 operation failed. Fixed text: provider, operation, opaque key, status."""

    def __init__(self, op: str, key: str, why: str, *, s3_code: str | None = None):
        super().__init__(f"cloudflare.r2 {op} {key!r}: {why}")
        self.op, self.key, self.why, self.s3_code = op, key, why, s3_code


@dataclass(frozen=True)
class R2Credentials:
    account_id: str
    access_key_id: str
    secret_access_key: str

    def __post_init__(self) -> None:
        if not _ACCOUNT.fullmatch(self.account_id or ""):
            raise StorageUnavailable("cloudflare.r2 account_id must be a 32-character hex id")
        for name in ("access_key_id", "secret_access_key"):
            value = getattr(self, name)
            if not value or re.search(r"\s", value):
                raise StorageUnavailable(f"cloudflare.r2 {name} is empty or malformed")

    def __repr__(self) -> str:  # never print a credential
        return "R2Credentials([redacted])"

    def values(self) -> tuple[str, str, str]:
        return (self.account_id, self.access_key_id, self.secret_access_key)


@dataclass(frozen=True)
class ObjectInfo:
    size: int
    sha256: str | None
    etag: str | None


class R2Client:
    def __init__(
        self,
        credentials: R2Credentials,
        bucket: str,
        *,
        jurisdiction: str = "default",
        timeout: float = 60.0,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], str] = amz_date,
        endpoint_override: str | None = None,
    ):
        self._credentials = credentials
        self.bucket = bucket
        if jurisdiction not in JURISDICTION_HOSTS:
            raise StorageUnavailable("cloudflare.r2 jurisdiction is not supported")
        self._account_host = f"{credentials.account_id}.{JURISDICTION_HOSTS[jurisdiction]}"
        self.scheme, self.host = "https", self._account_host
        if endpoint_override is not None:
            match = _OVERRIDE.fullmatch(endpoint_override or "")
            if match is None or not 1 <= int(match[2]) <= 65535:
                raise StorageUnavailable(
                    "cloudflare.r2 endpoint_override must be plain http to a loopback "
                    "address with an explicit port"
                )
            self.scheme, self.host = "http", f"{match[1]}:{match[2]}"
        install_httpx_log_filter()
        self._clock = clock
        # No proxy from the environment for the loopback http override: signed plain-http
        # requests must not be routed through HTTP_PROXY/ALL_PROXY.
        self._http = httpx.Client(
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
            trust_env=self.scheme != "http",
        )

    def __repr__(self) -> str:
        return "R2Client([bucket and endpoint redacted])"

    def close(self) -> None:
        self._http.close()

    # -- plumbing ----------------------------------------------------------------------------

    def _redact(self, text: str) -> str:
        for value in (*self._credentials.values(), self._account_host, self.host, self.bucket):
            text = text.replace(value, "[redacted]")
        return text

    def _error(self, op: str, key: str, why: str, *, s3_code: str | None = None) -> R2StorageError:
        """Every client error goes through ``_redact`` (credentials, endpoints, bucket)."""
        return R2StorageError(op, key, self._redact(why), s3_code=s3_code)

    def _send(
        self,
        op: str,
        method: str,
        key: str,
        *,
        content: bytes = b"",
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        path = f"/{self.bucket}/{key}"
        payload_sha = hashlib.sha256(content).hexdigest() if content else EMPTY_SHA256
        signed = sign(
            method=method,
            path=path,
            query=None,
            headers={"host": self.host, **(headers or {})},
            payload_sha256=payload_sha,
            access_key_id=self._credentials.access_key_id,
            secret_access_key=self._credentials.secret_access_key,
            region=REGION,
            service=SERVICE,
            timestamp=self._clock(),
        )
        url = f"{self.scheme}://{self.host}{quote(path, safe='/-_.~')}"
        try:
            return self._http.request(method, url, content=content or None, headers=signed)
        except httpx.HTTPError as error:
            # Raised after the handler, so the httpx request (URL, Authorization) is not
            # chained as __context__.
            failure = self._error(op, key, f"transport error ({type(error).__name__})")
        raise failure

    def _fail(self, op: str, key: str, response: httpx.Response):
        why, code = status_why(response.status_code, response.content)
        raise self._error(op, key, why, s3_code=code)

    @staticmethod
    def _info(response: httpx.Response) -> ObjectInfo:
        sha = response.headers.get(SHA_META)
        size = response.headers.get("content-length")
        return ObjectInfo(
            size=int(size) if size and size.isdigit() else -1,
            sha256=sha if sha and _HEX.match(sha) else None,
            etag=response.headers.get("etag"),
        )

    # -- operations --------------------------------------------------------------------------

    def head(self, key: str) -> ObjectInfo | None:
        response = self._send("head", "HEAD", key)
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            self._fail("head", key, response)
        return self._info(response)

    def get(self, key: str, *, expected_sha256: str | None = None) -> bytes:
        """The object's bytes, only if they hash to its recorded sha256 (and to
        ``expected_sha256`` when given). Fails closed on a missing or wrong digest."""
        response = self._send("get", "GET", key)
        if response.status_code == 404:
            raise self._error("get", key, "object not found")
        if response.status_code != 200:
            self._fail("get", key, response)
        content = response.content
        recorded = self._info(response).sha256
        actual = hashlib.sha256(content).hexdigest()
        if recorded is None:
            raise self._error("get", key, "object has no recorded sha256")
        if actual != recorded or (expected_sha256 is not None and actual != expected_sha256):
            raise self._error("get", key, "sha256 mismatch")
        return content

    def put(
        self,
        key: str,
        content: bytes,
        *,
        create_only: bool = False,
        if_match: str | None = None,
        content_type: str = "application/octet-stream",
    ) -> str | None:
        """Write ``content`` with its sha256 recorded. ``create_only`` sends
        ``If-None-Match: *`` and returns None when the object already exists (412);
        ``if_match`` replaces only that ETag (a race fails closed)."""
        digest = hashlib.sha256(content).hexdigest()
        headers = {"content-type": content_type, SHA_META: digest}
        if create_only:
            headers["if-none-match"] = "*"
        if if_match is not None:
            headers["if-match"] = if_match
        response = self._send("put", "PUT", key, content=content, headers=headers)
        if response.status_code == 412 and create_only:
            return None
        if response.status_code == 412:
            raise self._error("put", key, "the remote object changed underneath (412)")
        if response.status_code not in (200, 201):
            self._fail("put", key, response)
        return response.headers.get("etag")
