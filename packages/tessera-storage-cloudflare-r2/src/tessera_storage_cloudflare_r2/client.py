"""A minimal S3 client for Cloudflare R2: head, get, conditional put, list and delete.

``delete`` here is the bare primitive. ``R2DatedDataStorage.delete`` is the one to call: it
removes only what a replica audit listed (``audit.py``).

Requests go to ``https://<account_id>[.<jurisdiction>].r2.cloudflarestorage.com/<bucket>/<key>``
(path style; jurisdictions ``default``, ``eu``, ``fedramp``, ``us``), signed with SigV4 (region
``auto``, service ``s3``). Every write carries the payload's sha256 in ``x-amz-content-sha256``
(R2 checks it) and in object metadata ``x-amz-meta-tessera-sha256`` (we check it on every read).
Errors name the operation, the opaque key and the HTTP status with the allowlisted S3 error
code (``tessera_control.s3_errors``) only: never the account id, endpoint, key id, secret or
provider message. A transport error or a transient status (``RETRY_STATUSES``) is retried with
jittered backoff, at most ``attempts`` times (default 3), honouring ``Retry-After`` up to
``MAX_RETRY_DELAY``; an error that outlasts them is ``retryable``. ``endpoint_override``
(``http://127.0.0.1:<port>``/``http://localhost:<port>`` only) points the client at a local
stand-in for tests; it is not an operator setting.
"""

from __future__ import annotations

import hashlib
import random
import re
import time
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx

from tessera_control.s3_errors import install_httpx_log_filter, status_why, xml_body_is_safe
from tessera_control.storage_providers import StorageUnavailable

from .sigv4 import EMPTY_SHA256, amz_date, canonical_query, sign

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
DEFAULT_ATTEMPTS = 3
RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
RETRY_BASE_DELAY = 0.5  # seconds; doubles per retry, then half of it is jitter
MAX_RETRY_DELAY = 20.0  # seconds; also caps a Retry-After
MAX_LISTING_REPLY = 8 * 1024 * 1024  # bytes; one page holds at most 1,000 keys
_NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"
# Matched with ``fullmatch`` (``$`` would accept a trailing newline); port bounded 1..65535.
_OVERRIDE = re.compile(r"http://(127\.0\.0\.1|localhost):([0-9]{1,5})")


class R2StorageError(StorageUnavailable):
    """An R2 operation failed. Fixed text: provider, operation, opaque key, status.
    ``retryable`` is True only for a transport error or a ``RETRY_STATUSES`` reply."""

    def __init__(
        self,
        op: str,
        key: str,
        why: str,
        *,
        s3_code: str | None = None,
        retryable: bool = False,
    ):
        super().__init__(f"cloudflare.r2 {op} {key!r}: {why}")
        self.retryable = retryable
        self.op, self.key, self.why, self.s3_code = op, key, why, s3_code


class R2Conflict(R2StorageError):  # noqa: N818 - names the condition
    """A conditional write lost: the object is not the one the caller last read."""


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


def _retry_after(response: httpx.Response) -> float:
    """Seconds asked for by ``Retry-After`` (delta-seconds or an HTTP date), else 0."""
    value = response.headers.get("retry-after", "").strip()
    if value.isascii() and value.isdigit():
        return min(float(value), MAX_RETRY_DELAY)
    try:
        when = parsedate_to_datetime(value)
    except ValueError:
        return 0.0
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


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
        attempts: int = DEFAULT_ATTEMPTS,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if attempts < 1:
            raise ValueError("attempts must be at least 1")
        self._attempts = attempts
        self._sleep = sleep
        self._timeout = timeout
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

    def identity(self) -> str:
        """An opaque digest of the endpoint, bucket and credentials, for in-memory cache keys."""
        parts = (self.scheme, self.host, self.bucket, *self._credentials.values())
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()

    def close(self) -> None:
        self._http.close()

    # -- plumbing ----------------------------------------------------------------------------

    def _redact(self, text: str) -> str:
        for value in (*self._credentials.values(), self._account_host, self.host, self.bucket):
            text = text.replace(value, "[redacted]")
        return text

    def _error(
        self,
        op: str,
        key: str,
        why: str,
        *,
        s3_code: str | None = None,
        retryable: bool = False,
    ) -> R2StorageError:
        """Every client error goes through ``_redact`` (credentials, endpoints, bucket)."""
        return R2StorageError(op, key, self._redact(why), s3_code=s3_code, retryable=retryable)

    def _send(
        self,
        op: str,
        method: str,
        key: str,
        *,
        content: bytes = b"",
        headers: Mapping[str, str] | None = None,
        query: Mapping[str, str] | None = None,
        attempts: int | None = None,
        timeout: float | None = None,
    ) -> tuple[httpx.Response, bool]:
        """The reply, and whether an earlier attempt of this request failed (so a write may
        already have landed). Retrying is safe: every write is conditional or replaces the
        object with the same bytes. Each attempt is signed afresh. ``attempts`` and
        ``timeout`` narrow the client's own for this request."""
        attempts = self._attempts if attempts is None else min(attempts, self._attempts)
        timeout = self._timeout if timeout is None else min(timeout, self._timeout)
        for attempt in range(1, attempts + 1):
            last = attempt == attempts
            wanted = 0.0
            try:
                response = self._send_once(
                    op,
                    method,
                    key,
                    content=content,
                    headers=headers,
                    query=query,
                    timeout=timeout,
                )
            except R2StorageError as error:
                if last or not error.retryable:
                    raise
            else:
                if last or response.status_code not in RETRY_STATUSES:
                    return response, attempt > 1
                wanted = _retry_after(response)
            backoff = RETRY_BASE_DELAY * 2 ** (attempt - 1) * random.uniform(0.5, 1.0)
            self._sleep(min(max(backoff, wanted), MAX_RETRY_DELAY))
        raise AssertionError("unreachable")

    def _send_once(
        self,
        op: str,
        method: str,
        key: str,
        *,
        content: bytes,
        headers: Mapping[str, str] | None,
        query: Mapping[str, str] | None,
        timeout: float,
    ) -> httpx.Response:
        """One signed request. A listing goes to the bucket; its ``key`` is only the prefix an
        error names."""
        path = f"/{self.bucket}" if op == "list" else f"/{self.bucket}/{key}"
        payload_sha = hashlib.sha256(content).hexdigest() if content else EMPTY_SHA256
        signed = sign(
            method=method,
            path=path,
            query=query,
            headers={"host": self.host, **(headers or {})},
            payload_sha256=payload_sha,
            access_key_id=self._credentials.access_key_id,
            secret_access_key=self._credentials.secret_access_key,
            region=REGION,
            service=SERVICE,
            timestamp=self._clock(),
        )
        url = f"{self.scheme}://{self.host}{quote(path, safe='/-_.~')}"
        if query:
            url += "?" + canonical_query(query)
        try:
            return self._http.request(
                method, url, content=content or None, headers=signed, timeout=timeout
            )
        except httpx.HTTPError as error:
            # Raised after the handler, so the httpx request (URL, Authorization) is not
            # chained as __context__.
            failure = self._error(
                op,
                key,
                f"transport error ({type(error).__name__})",
                retryable=isinstance(error, httpx.TransportError),
            )
        raise failure

    def _fail(self, op: str, key: str, response: httpx.Response):
        why, code = status_why(response.status_code, response.content)
        retryable = response.status_code in RETRY_STATUSES
        raise self._error(op, key, why, s3_code=code, retryable=retryable)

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

    def head(
        self, key: str, *, attempts: int | None = None, timeout: float | None = None
    ) -> ObjectInfo | None:
        response, _ = self._send("head", "HEAD", key, attempts=attempts, timeout=timeout)
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            self._fail("head", key, response)
        return self._info(response)

    def get(self, key: str, *, expected_sha256: str | None = None) -> bytes:
        """The object's bytes, only if they hash to its recorded sha256 (and to
        ``expected_sha256`` when given). Fails closed on a missing or wrong digest."""
        found = self.read(key, expected_sha256=expected_sha256)
        if found is None:
            raise self._error("get", key, "object not found")
        return found[0]

    def read(
        self,
        key: str,
        *,
        expected_sha256: str | None = None,
        attempts: int | None = None,
        timeout: float | None = None,
    ) -> tuple[bytes, ObjectInfo] | None:
        """``get`` with the ETag and size of the same reply, or None when there is no object."""
        response, _ = self._send("get", "GET", key, attempts=attempts, timeout=timeout)
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            self._fail("get", key, response)
        content = response.content
        info = self._info(response)
        recorded = info.sha256
        actual = hashlib.sha256(content).hexdigest()
        if recorded is None:
            raise self._error("get", key, "object has no recorded sha256")
        if actual != recorded or (expected_sha256 is not None and actual != expected_sha256):
            raise self._error("get", key, "sha256 mismatch")
        return content, info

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
        ``if_match`` replaces only that ETag (a race fails closed). A 412 after a retry may
        be our own first attempt, whose reply was lost: a HEAD showing this content's sha256
        and size makes it a success."""
        digest = hashlib.sha256(content).hexdigest()
        headers = {"content-type": content_type, SHA_META: digest}
        if create_only:
            headers["if-none-match"] = "*"
        if if_match is not None:
            headers["if-match"] = if_match
        response, retried = self._send("put", "PUT", key, content=content, headers=headers)
        if response.status_code == 412 and retried:
            info = self.head(key)
            if info is not None and info.sha256 == digest and info.size == len(content):
                return info.etag
        if response.status_code == 412 and create_only:
            return None
        if response.status_code == 412:
            raise R2Conflict("put", key, "the remote object changed underneath (412)")
        if response.status_code not in (200, 201):
            self._fail("put", key, response)
        return response.headers.get("etag")

    def list_objects(self, prefix: str = "") -> Iterator[tuple[str, int]]:
        """Every ``(key, size)`` under ``prefix`` (ListObjectsV2, paged). No object is read."""
        token: str | None = None
        seen: set[str] = set()
        while True:
            query = {"list-type": "2", "prefix": prefix}
            if token:
                query["continuation-token"] = token
            response, _ = self._send("list", "GET", prefix, query=query)
            if response.status_code != 200:
                self._fail("list", prefix, response)
            page, token = self._listing(prefix, response.content)
            yield from page
            if token is None:
                return
            if token in seen:  # following it would list the same pages forever
                raise self._error("list", prefix, "malformed listing: repeated continuation token")
            seen.add(token)

    def _listing(self, prefix: str, body: bytes) -> tuple[list[tuple[str, int]], str | None]:
        """One page of a listing, and the token of the next page (None: this is the last)."""
        root = None
        if len(body) <= MAX_LISTING_REPLY and xml_body_is_safe(body):
            try:
                root = ElementTree.fromstring(body)  # noqa: S314 - bounded, UTF-8, no DTD
            except ElementTree.ParseError:
                pass
        if root is None or root.tag.removeprefix(_NS) != "ListBucketResult":
            raise self._error("list", prefix, "malformed listing")

        def text(element: ElementTree.Element, name: str) -> str:
            found = element.find(_NS + name)
            found = element.find(name) if found is None else found
            return "" if found is None else found.text or ""

        page = []
        for item in (*root.findall(_NS + "Contents"), *root.findall("Contents")):
            key, size = text(item, "Key"), text(item, "Size")
            if not key.startswith(prefix) or not key or not (size.isascii() and size.isdigit()):
                raise self._error("list", prefix, "malformed listing")
            page.append((key, int(size)))
        if text(root, "IsTruncated").lower() != "true":
            return page, None
        token = text(root, "NextContinuationToken")
        if not token:
            raise self._error("list", prefix, "malformed listing: truncated without a token")
        return page, token

    def delete(self, key: str) -> bool:
        """Delete one object. False when the store says it was already absent (S3 itself
        answers 204 either way, which is True)."""
        if not key:
            raise ValueError("delete needs an object key")
        response, _ = self._send("delete", "DELETE", key)
        if response.status_code == 404:
            return False
        if response.status_code not in (200, 204):
            self._fail("delete", key, response)
        return True

    # Last in the class: the name would hide the builtin from the annotations above.
    list = list_objects
