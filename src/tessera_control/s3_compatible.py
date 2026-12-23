"""The ``s3-compatible-v1`` storage backend: one kind for B2, R2, S3, Wasabi.

A minimal S3 client (``S3CompatibleClient``) over ``httpx`` with the shared SigV4 signer
(``s3_sigv4``): conditional put (``If-None-Match: *``), multipart upload with a sha256 per
part (the signed ``x-amz-content-sha256``) and for the whole object (``x-amz-meta-tessera-
sha256``), head, ranged get, streamed get, delete, list and ``head_bucket``. No boto3.
Requests carry credentials in the ``Authorization`` header only. Presigning is a signer
primitive (no product path issues one yet): the result is a ``PresignedUrl`` whose
``repr``/``str`` are redacted. The public entry points are ``presigned_preflight_url`` (the
preflight canary key only) and ``S3CompatibleBackend.presign_ref`` (GET/HEAD on an active,
unlicensed reference of the backend's own profile). The scheme is ``https``; ``http`` is
accepted only for a loopback host (``127.0.0.1:<port>``/``localhost:<port>``), a
constructor-only seam for the local stand-in
that ``storage-backends.json`` cannot select.

``S3CompatibleBackend`` places objects under opaque platform keys
(``<prefix>/v1/<tenant ns>/<project ns>/<sha256("artifact:" + id)>``), so no connector id,
licence or file name reaches the provider. It implements the reference operations the
publisher, verify and scrub use, and also the ``ProjectArtifactBackend`` contract (bytes
methods for small objects, plus ``stage_stream``/``read_stream``/``head``/``verify``).

Errors are ``S3BackendError`` with fixed text: backend kind, profile id, operation, the
64-hex opaque object key and an HTTP status (with the allowlisted S3 error code, e.g.
``HTTP 403 (SignatureDoesNotMatch)``, ``s3_errors``) or transport error type. Never an
endpoint, bucket, credential, signature, request id or provider error message.
"""

from __future__ import annotations

import base64
import gc
import hashlib
import io
import re
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, BinaryIO
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

import httpx

from .project_artifacts import (
    ProjectArtifactPlacement,
    ProjectArtifactStage,
    ProjectArtifactStorageError,
)
from .s3_errors import MAX_ERROR_BODY, install_httpx_log_filter, status_why, xml_body_is_safe
from .s3_sigv4 import EMPTY_SHA256, amz_date, canonical_query, presign, sign
from .storage_refs import ObjectHead, StorageRef, StorageRefError, namespaces, opaque_key

BACKEND_KIND = "s3-compatible-v1"
SHA_META = "x-amz-meta-tessera-sha256"
SIZE_META = "x-amz-meta-tessera-size"
MIN_PART_SIZE = 5 * 1024 * 1024  # S3's minimum for every part but the last
DEFAULT_PART_SIZE = 8 * 1024 * 1024
MAX_PARTS = 10_000
READ_CHUNK = 1024 * 1024
#: Upper bound on an XML reply that is parsed (list, multipart create/complete).
MAX_XML_REPLY = 8 * 1024 * 1024
_HEX = re.compile(r"^[0-9a-f]{64}$")
_HOST = re.compile(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?(:[0-9]{1,5})?")
#: The only hosts plain ``http`` may reach: a loopback stand-in on an explicit port.
#: Matched with ``fullmatch`` (``$`` would accept a trailing newline); the port is also
#: bounded to 1..65535 by ``loopback_host_ok``.
LOOPBACK_HOST = re.compile(r"(127\.0\.0\.1|localhost):([0-9]{1,5})")
#: The only keys a public presign may name: the preflight canary (``<prefix>/v1/_preflight/<hex>``).
_PREFLIGHT_KEY = re.compile(r"(?:[^/]+/)*v1/_preflight/[0-9a-f]{64}")
#: Methods ``presign_ref`` serves: a presigned PUT carries no create-only condition or sha256
#: metadata and a presigned DELETE bypasses tombstones and holds, so neither is offered.
PRESIGN_REF_METHODS = frozenset({"GET", "HEAD"})


def loopback_host_ok(host: str) -> bool:
    """True for ``127.0.0.1:<port>`` or ``localhost:<port>`` with a port in 1..65535."""
    match = LOOPBACK_HOST.fullmatch(host or "")
    return match is not None and 1 <= int(match[2]) <= 65535


DEFAULT_PRESIGN_SECONDS = 300
_NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"


#: Error kinds, decided once in ``classify_backend_error`` (never by matching text elsewhere).
#: Only ``transport`` and ``server`` are retryable: a client error (4xx: refused, forbidden,
#: bad request, missing upload) never succeeds by sending the same request again.
ERROR_KINDS = ("integrity", "not_found", "lock", "transport", "server", "client")
RETRYABLE_KINDS = frozenset({"transport", "server"})
_INTEGRITY_WHY = frozenset(
    {
        "sha256 mismatch",
        "size mismatch",
        "object has no recorded sha256",
        "resumed part sha256 mismatch",
    }
)


def classify_backend_error(why: str, status: int | None = None) -> str:
    """The one place a backend failure is classified (see ``ERROR_KINDS``)."""
    if status is not None:
        if status == 404:
            return "not_found"
        if status >= 500 or status in (408, 429):
            return "server"
        return "client"
    if why in _INTEGRITY_WHY:
        return "integrity"
    if why == "object not found":
        return "not_found"
    if why == "object lock still holds":
        return "lock"
    if why.startswith("transport error"):
        return "transport"
    return "client"


#: ``<Code>`` values by which a provider says that an object lock refused a delete:
#: ``ObjectLockedByBucketPolicy`` (HTTP 409) is Cloudflare R2's bucket lock. A bare
#: ``AccessDenied`` is not here: it also means a token without the delete permission.
LOCK_REFUSAL_CODES = frozenset({"ObjectLocked", "ObjectLockedByBucketPolicy"})
_LOCK_REFUSAL_STATUSES = frozenset({403, 409})


def is_lock_refusal(status: int, body: bytes) -> bool:
    """True when a failed delete is an object-lock refusal: the ``<Code>`` of the S3 error
    document, and only it, is in ``LOCK_REFUSAL_CODES``. A message, resource or key that
    merely contains such a word never counts. The body is parsed under the rules of
    ``s3_errors`` (bounded, strict UTF-8, no DTD)."""
    if status not in _LOCK_REFUSAL_STATUSES or not body or len(body) > MAX_ERROR_BODY:
        return False
    if not xml_body_is_safe(body):
        return False
    try:
        root = ElementTree.fromstring(body)  # noqa: S314 - bounded, UTF-8, no DTD (checked)
    except ElementTree.ParseError:
        return False
    if root.tag.rsplit("}", 1)[-1] != "Error":
        return False
    codes = [child.text or "" for child in root if child.tag.rsplit("}", 1)[-1] == "Code"]
    return bool(codes) and codes[0].strip() in LOCK_REFUSAL_CODES


class S3BackendError(ProjectArtifactStorageError):
    """A backend operation failed. Fixed text only (kind, profile, op, opaque key, why).

    ``kind`` is one of ``ERROR_KINDS``; ``retryable`` is True only for transport and server
    errors. Callers branch on these attributes, never on the message text."""

    def __init__(
        self,
        profile_id: str,
        op: str,
        key: str,
        why: str,
        *,
        code: str = "",
        status: int | None = None,
        kind: str | None = None,
        s3_code: str | None = None,
    ):
        object_key = key.rsplit("/", 1)[-1]
        super().__init__(f"{BACKEND_KIND} {profile_id} {op} {object_key!r}: {why}")
        self.profile_id, self.op, self.object_key, self.why = profile_id, op, object_key, why
        self.status = status
        self.s3_code = s3_code  # allowlisted S3 error code (``s3_errors``) or "other"/None
        self.kind = kind or classify_backend_error(why, status)
        self.code = code or "storage_unavailable"

    @property
    def retryable(self) -> bool:
        return self.kind in RETRYABLE_KINDS


class LockRefused(S3BackendError):
    """The backend refused a delete because an object lock still holds (``delete_deferred``)."""


@dataclass(frozen=True)
class S3Credentials:
    access_key_id: str
    secret_access_key: str

    def __post_init__(self) -> None:
        for name in ("access_key_id", "secret_access_key"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value or re.search(r"\s", value):
                raise ProjectArtifactStorageError(f"{BACKEND_KIND} {name} is empty or malformed")

    def __repr__(self) -> str:  # never print a credential
        return "S3Credentials([redacted])"

    def values(self) -> tuple[str, str]:
        return (self.access_key_id, self.secret_access_key)


@dataclass(frozen=True)
class S3ObjectInfo:
    size: int
    sha256: str | None
    etag: str | None
    lock_mode: str | None = None
    retain_until: str | None = None


@dataclass(frozen=True)
class S3DeleteInfo:
    """What a DELETE reported. ``delete_marker``: the bucket is versioned, so the object is
    hidden behind a marker and its bytes are still stored (and billed)."""

    existed: bool
    delete_marker: bool = False


class PresignedUrl:
    """A presigned URL: a bearer token until it expires. ``repr``/``str`` are redacted; only
    ``reveal()`` returns the URL, for the one caller that hands it to an HTTP client."""

    __slots__ = ("_url", "expires_in", "method")

    def __init__(self, url: str, method: str, expires_in: int):
        self._url, self.method, self.expires_in = url, method, expires_in

    def reveal(self) -> str:
        return self._url

    def __repr__(self) -> str:
        return f"PresignedUrl(method={self.method!r}, expires_in={self.expires_in}, [redacted])"

    __str__ = __repr__

    def __reduce__(self):  # never pickled into a cache or a job payload
        raise TypeError("a presigned URL is not serializable")


def _md5_b64(content: bytes) -> str:
    return base64.b64encode(hashlib.md5(content).digest()).decode()  # noqa: S324 - S3 wire check


class S3CompatibleClient:
    """Path-style S3 requests to one bucket on one endpoint host, SigV4 header auth (and
    ``presigned_preflight_url``, query auth, as a primitive). ``scheme="http"`` only for
    loopback."""

    def __init__(
        self,
        *,
        endpoint_host: str,
        bucket: str,
        region: str,
        credentials: S3Credentials,
        profile_id: str,
        timeout: float = 60.0,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], str] = amz_date,
        scheme: str = "https",
    ):
        if not _HOST.fullmatch(endpoint_host or ""):
            raise ProjectArtifactStorageError(f"{BACKEND_KIND} endpoint host is malformed")
        if scheme not in ("https", "http") or (
            scheme == "http" and not loopback_host_ok(endpoint_host)
        ):
            raise ProjectArtifactStorageError(
                f"{BACKEND_KIND} plain http is allowed only for a loopback host"
            )
        install_httpx_log_filter()
        self.scheme = scheme
        self.host = endpoint_host
        self.bucket = bucket
        self.region = region
        self.profile_id = profile_id
        self._credentials = credentials
        self._clock = clock
        # trust_env=False for loopback http: a HTTP_PROXY/ALL_PROXY in the environment must not
        # route plain-http signed requests through a proxy.
        self._http = httpx.Client(
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
            trust_env=scheme != "http",
        )

    def __repr__(self) -> str:
        return f"S3CompatibleClient(profile={self.profile_id!r}, [endpoint redacted])"

    def close(self) -> None:
        self._http.close()

    # -- plumbing ----------------------------------------------------------------------------

    def _error(
        self,
        op: str,
        key: str,
        why: str,
        cls=S3BackendError,
        *,
        status: int | None = None,
        s3_code: str | None = None,
    ) -> S3BackendError:
        return cls(self.profile_id, op, key, why, status=status, s3_code=s3_code)

    def _request(
        self,
        op: str,
        method: str,
        key: str,
        *,
        query: Mapping[str, str] | None = None,
        content: bytes = b"",
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Request:
        path = f"/{self.bucket}/{key}" if key else f"/{self.bucket}"
        payload_sha = hashlib.sha256(content).hexdigest() if content else EMPTY_SHA256
        signed = sign(
            method=method,
            path=path,
            query=query,
            headers={"host": self.host, **(headers or {})},
            payload_sha256=payload_sha,
            access_key_id=self._credentials.access_key_id,
            secret_access_key=self._credentials.secret_access_key,
            region=self.region,
            service="s3",
            timestamp=self._clock(),
        )
        url = f"{self.scheme}://{self.host}{quote(path, safe='/-_.~')}"
        encoded = canonical_query(query)
        if encoded:
            url += "?" + encoded
        return self._http.build_request(method, url, content=content or None, headers=signed)

    def _send(self, op: str, method: str, key: str, **kwargs: Any) -> httpx.Response:
        request = self._request(op, method, key, **kwargs)
        try:
            return self._http.send(request)
        except httpx.HTTPError as error:
            # Built here, raised after the handler: nothing (the httpx request, its URL and
            # Authorization header) is chained as __context__ or __cause__.
            failure = self._error(op, key, f"transport error ({type(error).__name__})")
        raise failure

    @staticmethod
    def _error_body(response: httpx.Response) -> bytes:
        """At most ``MAX_ERROR_BODY + 1`` bytes of a failed reply (streamed or not); empty
        when it cannot be read. Only ``s3_errors.error_code`` ever looks at it."""
        body = b""
        try:
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_ERROR_BODY:
                    break
        except (httpx.HTTPError, RuntimeError):
            return body
        return body[: MAX_ERROR_BODY + 1]

    def _fail(self, op: str, key: str, response: httpx.Response):
        why, code = status_why(response.status_code, self._error_body(response))
        raise self._error(op, key, why, status=response.status_code, s3_code=code)

    @staticmethod
    def _info(response: httpx.Response) -> S3ObjectInfo:
        sha = response.headers.get(SHA_META)
        size = response.headers.get("content-length")
        mode = response.headers.get("x-amz-object-lock-mode")
        return S3ObjectInfo(
            size=int(size) if size and size.isdigit() else -1,
            sha256=sha if sha and _HEX.match(sha) else None,
            etag=response.headers.get("etag"),
            lock_mode=mode.lower() if mode else None,
            retain_until=response.headers.get("x-amz-object-lock-retain-until-date"),
        )

    @staticmethod
    def _lock_headers(lock_mode: str, retain_until: str | None) -> dict[str, str]:
        if lock_mode == "none" or retain_until is None:
            return {}
        return {
            "x-amz-object-lock-mode": lock_mode.upper(),
            "x-amz-object-lock-retain-until-date": retain_until,
        }

    def _xml(self, op: str, key: str, response: httpx.Response) -> ElementTree.Element:
        body = response.content
        if len(body) > MAX_XML_REPLY or not xml_body_is_safe(body):
            raise self._error(op, key, "malformed XML reply")
        root = None
        try:
            root = ElementTree.fromstring(body)  # noqa: S314 - bounded, UTF-8, no DTD (checked)
        except ElementTree.ParseError:
            pass
        if root is None:
            raise self._error(op, key, "malformed XML reply")
        if root.tag.replace(_NS, "") == "Error":  # S3 can answer 200 with an error body
            # S3 documents a 200 carrying <Error> (CompleteMultipartUpload) as retryable.
            raise S3BackendError(self.profile_id, op, key, "error in reply", kind="server")
        return root

    @staticmethod
    def _text(element: ElementTree.Element, name: str) -> str | None:
        found = element.find(_NS + name)
        if found is None:
            found = element.find(name)
        return None if found is None else (found.text or "")

    # -- objects -----------------------------------------------------------------------------

    def head(self, key: str) -> S3ObjectInfo | None:
        response = self._send("head", "HEAD", key)
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            self._fail("head", key, response)
        return self._info(response)

    def get(self, key: str, *, expected_sha256: str | None = None) -> bytes:
        sink = io.BytesIO()
        self.read_to(key, sink, expected_sha256=expected_sha256)
        return sink.getvalue()

    def read_to(
        self,
        key: str,
        sink: BinaryIO,
        *,
        expected_sha256: str | None = None,
        expected_size: int | None = None,
    ) -> int:
        """Stream the object into ``sink`` in 1 MiB chunks, hashing as it goes. Fails closed
        (after writing) when the bytes do not hash to the recorded or expected sha256: the
        caller must stage ``sink`` and discard it on error."""
        request = self._request("get", "GET", key)
        failure: S3BackendError | None = None
        try:
            response = self._http.send(request, stream=True)
        except httpx.HTTPError as error:
            failure = self._error("get", key, f"transport error ({type(error).__name__})")
        if failure is not None:
            raise failure
        try:
            if response.status_code == 404:
                raise self._error("get", key, "object not found")
            if response.status_code != 200:
                self._fail("get", key, response)
            recorded = self._info(response).sha256
            digest = hashlib.sha256()
            total = 0
            try:
                for chunk in response.iter_bytes(READ_CHUNK):
                    digest.update(chunk)
                    total += len(chunk)
                    if expected_size is not None and total > expected_size:
                        raise self._error("get", key, "size mismatch")
                    sink.write(chunk)
            except httpx.HTTPError as error:
                failure = self._error("get", key, f"transport error ({type(error).__name__})")
            if failure is not None:
                raise failure
        finally:
            response.close()
        actual = digest.hexdigest()
        if recorded is None:
            raise self._error("get", key, "object has no recorded sha256")
        if actual != recorded or (expected_sha256 is not None and actual != expected_sha256):
            raise self._error("get", key, "sha256 mismatch")
        if expected_size is not None and total != expected_size:
            raise self._error("get", key, "size mismatch")
        return total

    def get_range(self, key: str, start: int, end: int) -> bytes:
        """Bytes ``start``..``end`` inclusive (HTTP Range). Not hash-verifiable on its own."""
        if start < 0 or end < start:
            raise ProjectArtifactStorageError("range is invalid")
        response = self._send("get_range", "GET", key, headers={"range": f"bytes={start}-{end}"})
        if response.status_code == 404:
            raise self._error("get_range", key, "object not found")
        if response.status_code != 206:
            self._fail("get_range", key, response)
        content = response.content
        if len(content) != end - start + 1:
            raise self._error("get_range", key, "short range")
        return content

    def put(
        self,
        key: str,
        content: bytes,
        *,
        sha256: str,
        create_only: bool = True,
        lock_mode: str = "none",
        retain_until: str | None = None,
    ) -> str | None:
        """Single PUT with the sha256 recorded. ``create_only`` (default) sends
        ``If-None-Match: *`` and returns None when the object already exists (412)."""
        if hashlib.sha256(content).hexdigest() != sha256:
            raise self._error("put", key, "content does not match its sha256")
        headers = {
            "content-type": "application/octet-stream",
            "content-md5": _md5_b64(content),
            SHA_META: sha256,
            SIZE_META: str(len(content)),
            **self._lock_headers(lock_mode, retain_until),
        }
        if create_only:
            headers["if-none-match"] = "*"
        response = self._send("put", "PUT", key, content=content, headers=headers)
        if response.status_code == 412 and create_only:
            return None
        if response.status_code not in (200, 201):
            self._fail("put", key, response)
        return response.headers.get("etag")

    def delete(self, key: str) -> bool:
        """True when deleted, False when already absent. A lock refusal is ``LockRefused``."""
        return self.delete_info(key).existed

    def delete_info(self, key: str) -> S3DeleteInfo:
        """``delete``, also saying whether the bucket only wrote a delete marker."""
        response = self._send("delete", "DELETE", key)
        if response.status_code in (200, 204):
            marker = response.headers.get("x-amz-delete-marker", "").strip().lower() == "true"
            return S3DeleteInfo(True, marker)
        if response.status_code == 404:
            return S3DeleteInfo(False)
        if is_lock_refusal(response.status_code, self._error_body(response)):
            raise self._error("delete", key, "object lock still holds", LockRefused)
        self._fail("delete", key, response)
        raise AssertionError("unreachable")  # _fail always raises

    # -- multipart ---------------------------------------------------------------------------

    def create_multipart(
        self, key: str, *, sha256: str, size: int, lock_mode: str, retain_until: str | None
    ) -> str:
        headers = {
            "content-type": "application/octet-stream",
            SHA_META: sha256,
            SIZE_META: str(size),
            **self._lock_headers(lock_mode, retain_until),
        }
        response = self._send(
            "create_multipart", "POST", key, query={"uploads": ""}, headers=headers
        )
        if response.status_code != 200:
            self._fail("create_multipart", key, response)
        upload_id = self._text(self._xml("create_multipart", key, response), "UploadId")
        if not upload_id or len(upload_id) > 1024:
            raise self._error("create_multipart", key, "no upload id in reply")
        return upload_id

    def upload_part(self, key: str, upload_id: str, number: int, content: bytes) -> str:
        response = self._send(
            "upload_part",
            "PUT",
            key,
            query={"partNumber": str(number), "uploadId": upload_id},
            content=content,
            headers={"content-md5": _md5_b64(content)},
        )
        if response.status_code != 200:
            self._fail("upload_part", key, response)
        etag = response.headers.get("etag")
        if not etag:
            raise self._error("upload_part", key, "no ETag in reply")
        return etag

    def complete_multipart(
        self, key: str, upload_id: str, parts: list[tuple[int, str]], *, create_only: bool = True
    ) -> str | None:
        body = (
            "<CompleteMultipartUpload>"
            + "".join(
                f"<Part><PartNumber>{number}</PartNumber><ETag>{xml_escape(etag)}</ETag></Part>"
                for number, etag in parts
            )
            + "</CompleteMultipartUpload>"
        )
        headers = {"content-type": "application/xml"}
        if create_only:
            headers["if-none-match"] = "*"
        response = self._send(
            "complete_multipart",
            "POST",
            key,
            query={"uploadId": upload_id},
            content=body.encode(),
            headers=headers,
        )
        if response.status_code == 412 and create_only:
            return None
        if response.status_code != 200:
            self._fail("complete_multipart", key, response)
        try:
            root = self._xml("complete_multipart", key, response)
        except S3BackendError as error:
            # A 200 whose body cannot be read does not say whether the object was assembled.
            # Never a definite client failure: the caller must look before treating it as absent.
            unread = error.why
        else:
            return self._text(root, "ETag")
        raise S3BackendError(self.profile_id, "complete_multipart", key, unread, kind="server")

    def abort_multipart(self, key: str, upload_id: str) -> None:
        response = self._send("abort_multipart", "DELETE", key, query={"uploadId": upload_id})
        if response.status_code not in (200, 204, 404):
            self._fail("abort_multipart", key, response)

    # -- bucket ------------------------------------------------------------------------------

    def head_bucket(self) -> bool:
        """HeadBucket: True when the bucket answers, False on 404 (so a missing bucket is not
        mistaken for a missing object). Any other status is an ``S3BackendError``."""
        response = self._send("head_bucket", "HEAD", "")
        if response.status_code == 200:
            return True
        if response.status_code == 404:
            return False
        self._fail("head_bucket", "", response)
        return False  # unreachable

    # -- presigned URLs (primitive) ----------------------------------------------------------

    def presigned_preflight_url(
        self, method: str, key: str, *, expires: int = DEFAULT_PRESIGN_SECONDS
    ) -> PresignedUrl:
        """The public presign: only for the preflight canary key
        (``<prefix>/v1/_preflight/<64 hex>``). Stored objects are presigned through
        ``S3CompatibleBackend.presign_ref``, which applies the licensed-data checks."""
        if not _PREFLIGHT_KEY.fullmatch(key or ""):
            raise ProjectArtifactStorageError(
                f"{BACKEND_KIND} presigning is refused outside the preflight prefix"
            )
        return self._presigned_url(method, key, expires=expires)

    def _presigned_url(
        self,
        method: str,
        key: str,
        *,
        expires: int = DEFAULT_PRESIGN_SECONDS,
        content_type: str | None = None,
    ) -> PresignedUrl:
        """A presigned URL for one object (GET, HEAD, PUT or DELETE; 1 s to 7 days). Signed
        offline: no request is sent. ``content_type`` pins the type of a presigned PUT.
        Private: it checks nothing about the key; use ``presigned_preflight_url`` or
        ``S3CompatibleBackend.presign_ref``. Before any product path issues URLs: the signer
        does not validate the clock's timestamp or the host, and has no session-token
        (``X-Amz-Security-Token``) parameter, which R2 temporary credentials need."""
        if not key:
            raise ProjectArtifactStorageError(f"{BACKEND_KIND} presigning needs an object key")
        path = f"/{self.bucket}/{key}"
        try:
            query = presign(
                method=method,
                path=path,
                host=self.host,
                access_key_id=self._credentials.access_key_id,
                secret_access_key=self._credentials.secret_access_key,
                region=self.region,
                timestamp=self._clock(),
                expires=expires,
                content_type=content_type,
            )
        except ValueError as error:
            query, refusal = (
                None,
                ProjectArtifactStorageError(f"{BACKEND_KIND} presign refused: {error}"),
            )
        if query is None:
            raise refusal
        url = f"{self.scheme}://{self.host}{quote(path, safe='/-_.~')}?{query}"
        return PresignedUrl(url, str(method).upper(), expires)

    def list_objects(self, prefix: str) -> Iterator[tuple[str, int]]:
        """Every ``(key, size)`` under ``prefix`` (ListObjectsV2, paged)."""
        token: str | None = None
        while True:
            query = {"list-type": "2", "prefix": prefix}
            if token:
                query["continuation-token"] = token
            response = self._send("list", "GET", "", query=query)
            if response.status_code != 200:
                self._fail("list", prefix, response)
            root = self._xml("list", prefix, response)
            for item in [*root.findall(_NS + "Contents"), *root.findall("Contents")]:
                key, size = self._text(item, "Key"), self._text(item, "Size")
                if key is None or size is None or not size.isdigit():
                    raise self._error("list", prefix, "malformed listing")
                yield key, int(size)
            if (self._text(root, "IsTruncated") or "false").lower() != "true":
                return
            token = self._text(root, "NextContinuationToken")
            if not token:
                raise self._error("list", prefix, "truncated listing without a token")

    def object_lock_mode(self) -> str | None:
        """The bucket's default lock mode (``governance``/``compliance``), ``none`` when lock
        is not enabled, None when the provider cannot say (not implemented there)."""
        response = self._send("object_lock", "GET", "", query={"object-lock": ""})
        if response.status_code in (404, 501):
            return "none" if response.status_code == 404 else None
        if response.status_code != 200:
            self._fail("object_lock", "", response)
        root = self._xml("object_lock", "", response)
        if (self._text(root, "ObjectLockEnabled") or "").lower() != "enabled":
            return "none"
        mode = None
        for element in root.iter():
            if element.tag.replace(_NS, "") == "Mode" and element.text:
                mode = element.text.strip().lower()
        return mode or "none"

    def is_public(self) -> bool | None:
        """S3 ``?policyStatus``: True/False, None when the provider does not implement it."""
        response = self._send("policy_status", "GET", "", query={"policyStatus": ""})
        if response.status_code in (404, 501):
            return None if response.status_code == 501 else False
        if response.status_code != 200:
            self._fail("policy_status", "", response)
        root = self._xml("policy_status", "", response)
        return (self._text(root, "IsPublic") or "false").strip().lower() == "true"


# -- streaming upload ------------------------------------------------------------------------


@dataclass
class UploadProgress:
    """What the publisher persists between network calls (never bytes)."""

    upload_id: str | None = None
    parts: list[dict[str, Any]] | None = None  # [{"number", "etag", "sha256", "size"}]


def _read_exact(source: BinaryIO, size: int) -> bytes:
    chunks, remaining = [], size
    while remaining > 0:
        chunk = source.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def put_stream(
    client: S3CompatibleClient,
    key: str,
    source: BinaryIO,
    *,
    sha256: str,
    size: int,
    part_size: int = DEFAULT_PART_SIZE,
    lock_mode: str = "none",
    retain_until: str | None = None,
    on_create: Callable[[str], None] | None = None,
    on_part: Callable[[dict[str, Any]], None] | None = None,
    resume: UploadProgress | None = None,
    min_part_size: int = MIN_PART_SIZE,
    keep_on_error: bool = False,
) -> str:
    """Upload ``size`` bytes from ``source`` (read once, one part in memory at a time) and
    return ``created`` or ``existing`` (the same bytes were already there). The declared
    ``sha256``/``size`` must match what was read, or the upload is aborted. ``resume``
    continues a recorded multipart upload: already-sent parts are re-read from ``source``
    and must hash to their recorded sha256 (a mismatch fails closed). An integrity failure
    always aborts the multipart upload; a transport or HTTP failure aborts it too unless
    ``keep_on_error`` (the caller recorded the progress and may resume)."""
    if not _HEX.match(sha256 or "") or type(size) is not int or size < 0:
        raise ProjectArtifactStorageError("declared sha256 or size is invalid")
    if part_size < 1 or (size > part_size and part_size < min_part_size):
        raise ProjectArtifactStorageError("part size is below the S3 minimum")
    if size <= part_size and resume is None:
        content = _read_exact(source, size)
        if len(content) != size or source.read(1):
            raise client._error("put", key, "size mismatch")
        if hashlib.sha256(content).hexdigest() != sha256:
            raise client._error("put", key, "sha256 mismatch")
        etag = client.put(
            key, content, sha256=sha256, lock_mode=lock_mode, retain_until=retain_until
        )
        return "created" if etag is not None else _existing(client, key, sha256, size)
    if (size + part_size - 1) // part_size > MAX_PARTS:
        raise ProjectArtifactStorageError("object needs more than 10,000 parts")
    progress = resume or UploadProgress()
    if progress.upload_id is None:
        progress.upload_id = client.create_multipart(
            key, sha256=sha256, size=size, lock_mode=lock_mode, retain_until=retain_until
        )
        progress.parts = []
        if on_create is not None:
            on_create(progress.upload_id)
    recorded = {part["number"]: part for part in progress.parts or []}
    whole = hashlib.sha256()
    total, number, parts = 0, 0, []
    try:
        while total < size:
            number += 1
            content = _read_exact(source, min(part_size, size - total))
            if not content:
                break
            total += len(content)
            whole.update(content)
            part_sha = hashlib.sha256(content).hexdigest()
            done = recorded.get(number)
            if done is not None:
                if done["sha256"] != part_sha or done["size"] != len(content):
                    raise client._error("upload_part", key, "resumed part sha256 mismatch")
                parts.append((number, done["etag"]))
                continue
            etag = client.upload_part(key, progress.upload_id, number, content)
            part = {"etag": etag, "number": number, "sha256": part_sha, "size": len(content)}
            # httpx keeps each sent request (and its part bytes) in a Response<->stream
            # reference cycle until the collector runs; collect the young generations once
            # per part so a large upload holds a few parts, not the whole object.
            content = b""
            gc.collect(1)
            parts.append((number, etag))
            if on_part is not None:
                on_part(part)
        if total != size or source.read(1):
            raise client._error("complete_multipart", key, "size mismatch")
        if whole.hexdigest() != sha256:
            raise client._error("complete_multipart", key, "sha256 mismatch")
        etag = client.complete_multipart(key, progress.upload_id, parts)
    except S3BackendError as error:
        if keep_on_error and error.retryable:
            raise
        try:
            client.abort_multipart(key, progress.upload_id)
        except ProjectArtifactStorageError:
            pass
        raise
    except BaseException:
        try:
            client.abort_multipart(key, progress.upload_id)
        except ProjectArtifactStorageError:
            pass
        raise
    return "created" if etag is not None else _existing(client, key, sha256, size)


def _existing(client: S3CompatibleClient, key: str, sha256: str, size: int) -> str:
    info = client.head(key)
    if info is None or info.sha256 != sha256 or info.size != size:
        raise client._error("put", key, "a different object already exists under this key")
    return "existing"


class _NullSink:
    def write(self, data: bytes) -> int:
        return len(data)


# -- the backend -----------------------------------------------------------------------------


def _utc(instant: datetime) -> str:
    return instant.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class S3CompatibleBackend:
    """``s3-compatible-v1`` for one bucket profile. Holds no SQLite handle."""

    kind = BACKEND_KIND

    def __init__(
        self,
        client: S3CompatibleClient,
        *,
        profile_id: str,
        prefix: str = "",
        part_size: int = DEFAULT_PART_SIZE,
        lock_mode: str = "none",
        retain_days: int | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        min_part_size: int = MIN_PART_SIZE,
    ):
        self.client = client
        self.profile_id = profile_id
        self.prefix = prefix.strip("/")
        self.part_size = part_size
        self.lock_mode = lock_mode
        self.retain_days = retain_days
        self._now = now
        self.min_part_size = min_part_size  # S3's 5 MiB; tests against the fake go lower
        self._staged: dict[str, bytes] = {}

    def __repr__(self) -> str:
        return f"S3CompatibleBackend(profile={self.profile_id!r})"

    # -- keys and locks ----------------------------------------------------------------------

    def remote_key(self, tenant_namespace: str, project_namespace: str, object_key: str) -> str:
        parts = [self.prefix] if self.prefix else []
        return "/".join([*parts, "v1", tenant_namespace, project_namespace, object_key])

    def inventory_prefix(self) -> str:
        return ((self.prefix + "/") if self.prefix else "") + "v1/"

    def retain_until(self, *, cap: datetime | None = None) -> str | None:
        """The retain-until for a new object: now + the profile's days, never past ``cap``
        (a licence deadline). None when the profile sets no lock."""
        if self.lock_mode == "none" or not self.retain_days:
            return None
        until = self._now() + timedelta(days=self.retain_days)
        if cap is not None and until > cap:
            until = cap
        return _utc(until)

    def _ref_key(self, ref: StorageRef) -> str:
        return self.remote_key(ref.tenant_namespace, ref.project_namespace, ref.object_key)

    # -- reference operations (publisher, verify, scrub) -------------------------------------

    def head_ref(self, ref: StorageRef) -> ObjectHead | None:
        info = self.client.head(self._ref_key(ref))
        if info is None:
            return None
        return ObjectHead(info.size, info.sha256, info.lock_mode or "none", info.retain_until)

    def verify_ref(self, ref: StorageRef) -> bool:
        """A full hashed read (never a HEAD): True only if the bytes hash to the ref."""
        try:
            self.client.read_to(
                self._ref_key(ref), _NullSink(), expected_sha256=ref.sha256, expected_size=ref.size
            )
        except S3BackendError as error:
            if error.kind == "integrity":
                return False
            raise
        return True

    def put_ref_stream(
        self,
        ref: StorageRef,
        source: BinaryIO,
        *,
        on_create: Callable[[str], None] | None = None,
        on_part: Callable[[dict[str, Any]], None] | None = None,
        resume: UploadProgress | None = None,
        keep_on_error: bool = False,
    ) -> str:
        return put_stream(
            self.client,
            self._ref_key(ref),
            source,
            sha256=ref.sha256,
            size=ref.size,
            part_size=self.part_size,
            lock_mode=ref.lock_mode,
            retain_until=ref.retain_until,
            on_create=on_create,
            on_part=on_part,
            resume=resume,
            min_part_size=self.min_part_size,
            keep_on_error=keep_on_error,
        )

    def read_ref_to(self, ref: StorageRef, sink: BinaryIO) -> int:
        return self.client.read_to(
            self._ref_key(ref), sink, expected_sha256=ref.sha256, expected_size=ref.size
        )

    def range_ref(self, ref: StorageRef, start: int, length: int) -> bytes:
        if length < 1 or start + length > ref.size:
            raise ProjectArtifactStorageError("range is outside the object")
        return self.client.get_range(self._ref_key(ref), start, start + length - 1)

    def delete_ref(self, ref: StorageRef) -> str:
        """``deleted``, ``absent`` or ``deferred`` (a lock still holds)."""
        try:
            return "deleted" if self.client.delete(self._ref_key(ref)) else "absent"
        except LockRefused:
            return "deferred"

    def abort_upload(self, ref: StorageRef, upload_id: str) -> None:
        self.client.abort_multipart(self._ref_key(ref), upload_id)

    def presign_ref(
        self,
        ref: StorageRef,
        method: str = "GET",
        *,
        expires: int = DEFAULT_PRESIGN_SECONDS,
        content_type: str | None = None,
    ) -> PresignedUrl:
        """A GET or HEAD presigned URL for an active reference of this profile. Refused for
        licensed data (data class ``licensed``, retention class ``dated_licensed`` or any
        licence label): a bearer URL would carry licensed bytes past every placement and
        compute gate. PUT and DELETE are refused: they would bypass create-only writes,
        sha256 metadata, tombstones and holds. The caller should pass a reference re-read
        from the database; the fields of the object are what is checked."""
        if (
            ref.data_class == "licensed"
            or ref.licence_label is not None
            or ref.retention_class == "dated_licensed"
        ):
            raise StorageRefError(
                "presign_licensed_refused", "a licensed reference is never presigned"
            )
        if str(method).upper() not in PRESIGN_REF_METHODS:
            raise StorageRefError(
                "presign_method_refused", "only GET and HEAD are presigned for a reference"
            )
        if ref.profile_id != self.profile_id:
            raise StorageRefError(
                "presign_profile_mismatch", "the reference belongs to another profile"
            )
        if ref.state != "active":
            raise StorageRefError("presign_ref_not_active", "the reference is not active")
        return self.client._presigned_url(
            method, self._ref_key(ref), expires=expires, content_type=content_type
        )

    def inventory(self) -> Iterator[tuple[str, str, str, int]]:
        """``(tenant ns, project ns, object key, size)`` for every object under this
        profile's prefix; other keys are reported as ``("?", "?", key, size)``."""
        prefix = self.inventory_prefix()
        for key, size in self.client.list_objects(prefix):
            rest = key[len(prefix) :].split("/")
            if len(rest) == 3 and all(_HEX.match(part) for part in rest):
                yield rest[0], rest[1], rest[2], size
            else:
                yield "?", "?", key, size

    # -- ProjectArtifactBackend: bytes methods for small objects -----------------------------

    @staticmethod
    def _names(tenant_id: str, project_id: str, artifact_id: str) -> tuple[str, str, str]:
        tenant, project = namespaces(tenant_id, project_id)
        return tenant, project, hashlib.sha256(("artifact:" + artifact_id).encode()).hexdigest()

    def _key(self, tenant_id: str, project_id: str, artifact_id: str) -> str:
        return self.remote_key(*self._names(tenant_id, project_id, artifact_id))

    def _placement(
        self, tenant_id: str, project_id: str, artifact_id: str, sha256: str, size: int
    ) -> ProjectArtifactPlacement:
        tenant, project, key = self._names(tenant_id, project_id, artifact_id)
        return ProjectArtifactPlacement(tenant, project, key, sha256, size)

    def stage(
        self, tenant_id: str, project_id: str, artifact_id: str, sha256: str, content: bytes
    ) -> ProjectArtifactStage:
        if hashlib.sha256(content).hexdigest() != sha256:
            raise ProjectArtifactStorageError("Project artifact checksum does not match content.")
        token = (
            "s3-"
            + hashlib.sha256(
                f"{tenant_id}\0{project_id}\0{artifact_id}\0{sha256}".encode()
            ).hexdigest()
        )
        self._staged[token] = content
        return ProjectArtifactStage(tenant_id, project_id, artifact_id, sha256, len(content), token)

    def commit(self, stage: ProjectArtifactStage) -> ProjectArtifactPlacement:
        content = self._staged.pop(stage.token, None)
        if content is None or len(content) != stage.size:
            raise ProjectArtifactStorageError("Project artifact stage is unavailable or corrupt.")
        key = self._key(stage.tenant_id, stage.project_id, stage.artifact_id)
        put_stream(
            self.client,
            key,
            io.BytesIO(content),
            sha256=stage.sha256,
            size=stage.size,
            part_size=max(self.part_size, stage.size),
            lock_mode=self.lock_mode,
            retain_until=self.retain_until(),
        )
        return self._placement(
            stage.tenant_id, stage.project_id, stage.artifact_id, stage.sha256, stage.size
        )

    def reconcile(
        self, tenant_id: str, project_id: str, artifact_id: str, sha256: str, size: int
    ) -> ProjectArtifactPlacement | None:
        return self.inspect(tenant_id, project_id, artifact_id, sha256, size)

    def inspect(
        self, tenant_id: str, project_id: str, artifact_id: str, sha256: str, size: int
    ) -> ProjectArtifactPlacement | None:
        """Hashed (review: a remote ``inspect`` must never be a bare HEAD)."""
        placement = self._placement(tenant_id, project_id, artifact_id, sha256, size)
        if self.head(tenant_id, project_id, artifact_id) is None:
            return None
        if not self.verify(tenant_id, project_id, artifact_id, placement):
            raise ProjectArtifactStorageError("Project artifact placement is corrupt or conflicts.")
        return placement

    def read(
        self, tenant_id: str, project_id: str, artifact_id: str, placement: ProjectArtifactPlacement
    ) -> bytes:
        """One download, hash-checked (never inspect-then-read: that would be two)."""
        if placement != self._placement(
            tenant_id, project_id, artifact_id, placement.sha256, placement.size
        ):
            raise ProjectArtifactStorageError("Project artifact placement is missing or conflicts.")
        sink = io.BytesIO()
        self.read_stream(tenant_id, project_id, artifact_id, placement, sink)
        return sink.getvalue()

    def delete(
        self, tenant_id: str, project_id: str, artifact_id: str, placement: ProjectArtifactPlacement
    ) -> bool:
        observed = self.head(tenant_id, project_id, artifact_id)
        if observed is None:
            return False
        if observed.size != placement.size or (
            observed.sha256 is not None and observed.sha256 != placement.sha256
        ):
            raise ProjectArtifactStorageError("Project artifact deletion identity conflicts.")
        return self.client.delete(self._key(tenant_id, project_id, artifact_id))

    # -- ProjectArtifactBackend: streaming additions -------------------------------

    def stage_stream(
        self,
        tenant_id: str,
        project_id: str,
        artifact_id: str,
        source: BinaryIO,
        sha256: str,
        size: int,
    ) -> ProjectArtifactPlacement:
        put_stream(
            self.client,
            self._key(tenant_id, project_id, artifact_id),
            source,
            sha256=sha256,
            size=size,
            part_size=self.part_size,
            lock_mode=self.lock_mode,
            retain_until=self.retain_until(),
            min_part_size=self.min_part_size,
        )
        return self._placement(tenant_id, project_id, artifact_id, sha256, size)

    def read_stream(
        self,
        tenant_id: str,
        project_id: str,
        artifact_id: str,
        placement: ProjectArtifactPlacement,
        sink: BinaryIO,
    ) -> None:
        self.client.read_to(
            self.remote_key(
                placement.tenant_namespace, placement.project_namespace, placement.object_key
            ),
            sink,
            expected_sha256=placement.sha256,
            expected_size=placement.size,
        )

    def head(self, tenant_id: str, project_id: str, artifact_id: str) -> ObjectHead | None:
        info = self.client.head(self._key(tenant_id, project_id, artifact_id))
        if info is None:
            return None
        return ObjectHead(info.size, info.sha256, info.lock_mode or "none", info.retain_until)

    def verify(
        self, tenant_id: str, project_id: str, artifact_id: str, placement: ProjectArtifactPlacement
    ) -> bool:
        try:
            self.read_stream(tenant_id, project_id, artifact_id, placement, _NullSink())
        except S3BackendError as error:
            if error.kind in ("integrity", "not_found"):
                return False
            raise
        return True


__all__ = [
    "BACKEND_KIND",
    "ERROR_KINDS",
    "LOCK_REFUSAL_CODES",
    "LOOPBACK_HOST",
    "PRESIGN_REF_METHODS",
    "loopback_host_ok",
    "LockRefused",
    "PresignedUrl",
    "RETRYABLE_KINDS",
    "classify_backend_error",
    "is_lock_refusal",
    "S3BackendError",
    "S3CompatibleBackend",
    "S3CompatibleClient",
    "S3Credentials",
    "S3DeleteInfo",
    "S3ObjectInfo",
    "UploadProgress",
    "opaque_key",
    "put_stream",
]
