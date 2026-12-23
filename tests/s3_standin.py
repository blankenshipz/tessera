"""A local S3-compatible HTTP stand-in on 127.0.0.1 for the storage clients: real sockets.

Unlike ``fake_r2`` (``httpx.MockTransport``, verified with the same signer it tests), this
server speaks HTTP/1.1 over a real socket and verifies SigV4 with its own implementation,
computed from the raw request line (undecoded path and query). A client that signs one
thing and sends another is refused. Stdlib only; synthetic constants only.

Header auth and presigned (query) auth are both supported. Operations: object PUT (with
``If-None-Match: *`` / ``If-Match``), GET (with ``Range``), HEAD, DELETE; multipart create,
part, complete and abort; ListObjectsV2 with opaque continuation tokens; HeadBucket. With
``r2_mode`` the bucket lock / policy-status probes and lock headers answer 501, as R2's
unimplemented list says.

Provider behaviours a test can switch on (attributes, all off by default):

* ``lock_refusal_code``: every object DELETE is refused with this ``<Code>`` (409 for R2's
  ``ObjectLockedByBucketPolicy``, else 403) and the object stays;
* ``versioned``: a DELETE answers ``x-amz-delete-marker: true`` and hides the object; its bytes
  move to ``noncurrent``;
* ``max_put_bytes`` (one PUT or part) and ``max_object_bytes`` (a completed object): larger is
  400 ``EntityTooLarge``;
* ``throttle_next``: this many authenticated requests are answered 429 ``TooManyRequests``.

Every error ``<Message>`` embeds ``LEAK_CANARY``, the endpoint and
the key id so tests can prove no client diagnostic repeats provider text.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import socket
import threading
import time
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Iterator
from dataclasses import KW_ONLY, dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote
from xml.sax.saxutils import escape

import pytest

STANDIN_ACCOUNT = "0" * 32
STANDIN_BUCKET = "standin-bucket"
STANDIN_KEY_ID = "STANDINKEY" + secrets.token_hex(8).upper()
STANDIN_SECRET = secrets.token_urlsafe(30)
LEAK_CANARY = "standin-leak-canary-7f3e"

S3_NS = "http://s3.amazonaws.com/doc/2006-03-01/"
ALGORITHM = "AWS4-HMAC-SHA256"
UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"
MAX_PRESIGN_SECONDS = 604800
MAX_SKEW = timedelta(minutes=15)
PRESIGN_METHODS = frozenset({"GET", "PUT", "HEAD", "DELETE"})
_AMZ_DATE = "%Y%m%dT%H%M%SZ"
_AUTH_HEADER = re.compile(
    r"^AWS4-HMAC-SHA256 Credential=(?P<credential>[^,\s]+),\s*"
    r"SignedHeaders=(?P<signed>[^,\s]+),\s*Signature=(?P<sig>[0-9a-f]{64})$"
)
_SIGNATURE_LOOSE = re.compile(r"Signature=([^,\s]+)")
_DEFAULT_CODES = {
    400: "InvalidRequest",
    403: "AccessDenied",
    404: "NoSuchKey",
    412: "PreconditionFailed",
    429: "TooManyRequests",
    500: "InternalError",
    501: "NotImplemented",
    503: "ServiceUnavailable",
}


@dataclass
class StoredObject:
    body: bytes
    meta: dict[str, str]  # lower-case header names: x-amz-meta-* (and lock headers off R2)
    etag: str
    content_type: str | None


@dataclass
class Seen:
    method: str
    raw_path: str
    raw_query: str
    auth_mode: str  # "header" | "query" | "none" | "both"
    signature: str | None
    headers: dict[str, str]  # lower-case names


@dataclass
class Fault:
    op: str
    _: KW_ONLY
    status: int | None = None
    code: str | None = None
    times: int = 1
    corrupt_body: bool = False
    truncate: bool = False
    drop_connection: bool = False
    strip_meta: bool = False
    lose_response: bool = False
    delay: float = 0.0


@dataclass
class _Reply:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""


class _AuthError(Exception):
    def __init__(self, status: int, code: str, text: str) -> None:
        super().__init__(code)
        self.status, self.code, self.text = status, code, text


# -- independent SigV4 --------------------------------------------------------------------


def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode(), hashlib.sha256).digest()


def signing_key(secret: str, day: str, region: str, service: str = "s3") -> bytes:
    key = _hmac(("AWS4" + secret).encode(), day)
    for part in (region, service, "aws4_request"):
        key = _hmac(key, part)
    return key


def _norm(text: str) -> str:
    return quote(unquote(text), safe="-_.~")


def split_query(raw_query: str) -> list[tuple[str, str]]:
    """Raw ``(name, value)`` pairs exactly as sent (still percent-encoded)."""
    pairs = []
    for item in raw_query.split("&") if raw_query else []:
        name, _, value = item.partition("=")
        pairs.append((name, value))
    return pairs


def canonical_query_from_raw(pairs: list[tuple[str, str]]) -> str:
    normal = sorted((_norm(name), _norm(value)) for name, value in pairs)
    return "&".join(f"{name}={value}" for name, value in normal)


def _header_value(values: list[str]) -> str:
    return ",".join(" ".join(v.strip().split()) for v in values)


def _parse_amz_date(text: str) -> datetime:
    return datetime.strptime(text, _AMZ_DATE).replace(tzinfo=UTC)


# -- the server ---------------------------------------------------------------------------


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def handle_error(self, request, client_address) -> None:  # noqa: ANN001 - stdlib hook
        return  # a client that hangs up must not print a traceback into the test output


class S3StandIn:
    def __init__(
        self,
        bucket: str = STANDIN_BUCKET,
        access_key_id: str = STANDIN_KEY_ID,
        secret: str = STANDIN_SECRET,
        region: str = "auto",
        r2_mode: bool = True,
        min_part_size: int = 1,
        clock: Callable[[], datetime] | None = None,
        page_size: int = 1000,
    ) -> None:
        self.bucket = bucket
        self.access_key_id = access_key_id
        self.secret = secret
        self.region = region
        self.r2_mode = r2_mode
        self.min_part_size = min_part_size
        self.clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self.page_size = page_size
        self.endpoint = ""
        self.lock_refusal_code: str | None = None
        self.versioned = False
        self.max_put_bytes: int | None = None
        self.max_object_bytes: int | None = None
        self.throttle_next = 0
        self.objects: dict[str, StoredObject] = {}
        self.noncurrent: dict[str, list[StoredObject]] = {}  # hidden behind a delete marker
        self.uploads: dict[str, dict] = {}
        self.requests: list[Seen] = []
        self._signatures: list[str] = []
        self._faults: list[Fault] = []
        self._lock = threading.RLock()
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None
        self._connections: set[socket.socket] = set()

    def __repr__(self) -> str:
        return f"S3StandIn(endpoint={self.endpoint!r}, bucket={self.bucket!r})"

    # -- lifecycle ------------------------------------------------------------------------

    def start(self) -> S3StandIn:
        if self._server is not None:
            return self
        standin = self

        class Handler(_Handler):
            owner = standin

        self._server = _Server(("127.0.0.1", 0), Handler)
        self.endpoint = f"127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},  # keeps stop() fast
            name="s3-standin",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        server, thread = self._server, self._thread
        if server is None:
            return
        self._server = self._thread = None
        server.shutdown()
        server.server_close()
        with self._lock:
            open_now = list(self._connections)
        for conn in open_now:  # wake handler threads parked on idle keep-alive sockets
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if thread is not None:
            thread.join(timeout=5)

    def __enter__(self) -> S3StandIn:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # -- test controls ----------------------------------------------------------------------

    def inject(self, fault: Fault) -> None:
        """Queue a fault. A matching request consumes one use of it even when an effect
        does not apply to that method (e.g. ``corrupt_body`` on a PUT)."""
        with self._lock:
            self._faults.append(fault)

    def clear_faults(self) -> None:
        with self._lock:
            self._faults.clear()

    def corrupt(self, key: str) -> None:
        with self._lock:
            stored = self.objects[key]
            stored.body = bytes(b ^ 0xFF for b in stored.body)

    def signatures_seen(self) -> list[str]:
        with self._lock:
            return list(self._signatures)

    def keys(self) -> list[str]:
        with self._lock:
            return sorted(self.objects)

    # -- helpers used by the handler -----------------------------------------------------

    def message(self, text: str) -> str:
        return f"{text} [{LEAK_CANARY} endpoint={self.endpoint} key={self.access_key_id}]"

    def error(self, status: int, code: str, text: str, resource: str) -> _Reply:
        request_id = secrets.token_hex(8).upper()
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f"<Error><Code>{escape(code)}</Code>"
            f"<Message>{escape(self.message(text))}</Message>"
            f"<Resource>{escape(resource)}</Resource>"
            f"<RequestId>{request_id}</RequestId></Error>"
        ).encode()
        return _Reply(
            status,
            {"Content-Type": "application/xml", "x-amz-request-id": request_id},
            body,
        )

    @staticmethod
    def xml(body: str) -> _Reply:
        text = '<?xml version="1.0" encoding="UTF-8"?>' + body.replace("<NS>", f' xmlns="{S3_NS}"')
        return _Reply(200, {"Content-Type": "application/xml"}, text.encode())

    def take_throttle(self) -> bool:
        with self._lock:
            if self.throttle_next <= 0:
                return False
            self.throttle_next -= 1
            return True

    def _too_large(self, resource: str) -> _Reply:
        return self.error(400, "EntityTooLarge", "the object is too large", resource)

    def _delete(self, key: str, resource: str) -> _Reply:
        with self._lock:
            if self.lock_refusal_code is not None and key in self.objects:
                status = 409 if self.lock_refusal_code == "ObjectLockedByBucketPolicy" else 403
                return self.error(
                    status, self.lock_refusal_code, "a retention rule protects it", resource
                )
            stored = self.objects.pop(key, None)
            if not self.versioned:
                return _Reply(204)
            if stored is not None:
                self.noncurrent.setdefault(key, []).append(stored)
        return _Reply(
            204, {"x-amz-delete-marker": "true", "x-amz-version-id": secrets.token_hex(8)}
        )

    def take_fault(self, op: str) -> Fault | None:
        with self._lock:
            for fault in self._faults:
                if fault.op == op:
                    fault.times -= 1
                    if fault.times <= 0:
                        self._faults.remove(fault)
                    return fault
        return None

    # -- auth -------------------------------------------------------------------------------

    def _scope(self, credential: str, *, query: bool) -> tuple[str, str]:
        bad = 400 if query else 403
        bad_code = "AuthorizationQueryParametersError" if query else "AccessDenied"
        parts = credential.split("/")
        if len(parts) != 5:
            raise _AuthError(bad, bad_code, "credential is malformed")
        key, day, region, service, terminator = parts
        if key != self.access_key_id:
            raise _AuthError(403, "InvalidAccessKeyId", "the access key id is not known")
        if region != self.region or service != "s3" or terminator != "aws4_request":
            raise _AuthError(bad, bad_code, "credential scope is wrong")
        return day, "/".join(parts[1:])

    def _check_date(self, amz_date: str, day: str, *, query: bool) -> datetime:
        try:
            when = _parse_amz_date(amz_date)
        except ValueError:
            if query:
                raise _AuthError(
                    400, "AuthorizationQueryParametersError", "X-Amz-Date is malformed"
                ) from None
            raise _AuthError(403, "AccessDenied", "x-amz-date is malformed") from None
        if amz_date[:8] != day:
            raise _AuthError(403, "SignatureDoesNotMatch", "credential date does not match")
        return when

    def _verify(
        self,
        *,
        method: str,
        raw_path: str,
        canonical_query: str,
        headers: Callable[[str], list[str]],
        signed: str,
        amz_date: str,
        scope: str,
        day: str,
        payload: str,
        signature: str,
    ) -> None:
        names = signed.split(";")
        if names != sorted(set(names)) or any(n != n.lower() or not n for n in names):
            raise _AuthError(403, "AccessDenied", "signed headers must be sorted lower-case")
        lines = []
        for name in names:
            values = headers(name)
            if not values:
                raise _AuthError(403, "AccessDenied", "a signed header is missing")
            lines.append(f"{name}:{_header_value(values)}\n")
        # S3 normalises the path (decode, then encode once) as it does the query: a client
        # that signs an under-encoded path (``+``, ``!``, ``(``, lower-case ``%2f``) fails here.
        canonical_uri = quote(unquote(raw_path or "/"), safe="/-_.~")
        canonical = "\n".join(
            [method, canonical_uri, canonical_query, "".join(lines), signed, payload]
        )
        to_sign = "\n".join(
            [ALGORITHM, amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()]
        )
        expected = hmac.new(
            signing_key(self.secret, day, self.region), to_sign.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise _AuthError(403, "SignatureDoesNotMatch", "the signature does not match")

    def authenticate(
        self,
        *,
        method: str,
        raw_path: str,
        pairs: list[tuple[str, str]],
        headers: Callable[[str], list[str]],
        body: bytes,
        mode: str,
    ) -> None:
        if mode in ("none", "both"):
            raise _AuthError(403, "AccessDenied", "exactly one authentication mode is required")
        host = headers("host")
        if host != [self.endpoint]:
            raise _AuthError(403, "AccessDenied", "the host is not this endpoint")
        now = self.clock()
        if mode == "header":
            match = _AUTH_HEADER.match(headers("authorization")[0])
            if match is None:
                raise _AuthError(403, "AccessDenied", "authorization header is malformed")
            day, scope = self._scope(match["credential"], query=False)
            names = match["signed"].split(";")
            if not {"host", "x-amz-date", "x-amz-content-sha256"} <= set(names):
                raise _AuthError(403, "AccessDenied", "required headers are not signed")
            amz_date = (headers("x-amz-date") or [""])[0]
            when = self._check_date(amz_date, day, query=False)
            if abs(now - when) > MAX_SKEW:
                raise _AuthError(403, "RequestTimeTooSkewed", "the request time is skewed")
            payload = (headers("x-amz-content-sha256") or [""])[0].strip()
            self._verify(
                method=method,
                raw_path=raw_path,
                canonical_query=canonical_query_from_raw(pairs),
                headers=headers,
                signed=match["signed"],
                amz_date=amz_date,
                scope=scope,
                day=day,
                payload=payload,
                signature=match["sig"],
            )
            if payload != UNSIGNED_PAYLOAD and payload != hashlib.sha256(body).hexdigest():
                raise _AuthError(400, "XAmzContentSHA256Mismatch", "the payload hash differs")
        else:
            if method not in PRESIGN_METHODS:
                raise _AuthError(
                    403, "AccessDenied", "presigned requests allow GET/PUT/HEAD/DELETE"
                )
            params: dict[str, str] = {}
            for name, value in pairs:
                params.setdefault(unquote(name), unquote(value))
            required = (
                "X-Amz-Algorithm",
                "X-Amz-Credential",
                "X-Amz-Date",
                "X-Amz-Expires",
                "X-Amz-SignedHeaders",
                "X-Amz-Signature",
            )
            if any(name not in params for name in required):
                raise _AuthError(403, "AccessDenied", "presigned parameters are missing")
            if params["X-Amz-Algorithm"] != ALGORITHM:
                raise _AuthError(400, "AuthorizationQueryParametersError", "unknown algorithm")
            day, scope = self._scope(params["X-Amz-Credential"], query=True)
            when = self._check_date(params["X-Amz-Date"], day, query=True)
            expires_text = params["X-Amz-Expires"]
            if not expires_text.isdigit() or not 1 <= int(expires_text) <= MAX_PRESIGN_SECONDS:
                raise _AuthError(
                    400, "AuthorizationQueryParametersError", "X-Amz-Expires is out of range"
                )
            if when - now > MAX_SKEW:
                raise _AuthError(403, "RequestTimeTooSkewed", "the request time is skewed")
            if now > when + timedelta(seconds=int(expires_text)):
                raise _AuthError(403, "ExpiredRequest", "the request has expired")
            signed = params["X-Amz-SignedHeaders"]
            if "host" not in signed.split(";"):
                raise _AuthError(403, "AccessDenied", "host is not signed")
            signature = params["X-Amz-Signature"]
            if not re.fullmatch(r"[0-9a-f]{64}", signature):
                raise _AuthError(403, "SignatureDoesNotMatch", "the signature does not match")
            rest = [(n, v) for n, v in pairs if unquote(n) != "X-Amz-Signature"]
            self._verify(
                method=method,
                raw_path=raw_path,
                canonical_query=canonical_query_from_raw(rest),
                headers=headers,
                signed=signed,
                amz_date=params["X-Amz-Date"],
                scope=scope,
                day=day,
                payload=UNSIGNED_PAYLOAD,
                signature=signature,
            )
        md5 = headers("content-md5")
        if md5 and md5[0].strip() != base64.b64encode(hashlib.md5(body).digest()).decode():  # noqa: S324
            raise _AuthError(400, "BadDigest", "the Content-MD5 does not match")

    # -- operations -----------------------------------------------------------------------

    def dispatch(  # noqa: C901 - one routing table
        self,
        method: str,
        key: str | None,
        bucket: str,
        params: dict[str, str],
        headers: Callable[[str], list[str]],
        all_headers: dict[str, str],
        body: bytes,
        resource: str,
    ) -> _Reply:
        if bucket != self.bucket:
            return self.error(404, "NoSuchBucket", "the bucket does not exist", resource)
        lock_headers = {k: v for k, v in all_headers.items() if k.startswith("x-amz-object-lock-")}
        if self.r2_mode and lock_headers:
            return self.error(501, "NotImplemented", "object lock is not implemented", resource)
        if not key:
            return self._bucket_op(method, params, resource)
        if method == "POST" and "uploads" in params:
            return self._create(key, all_headers, lock_headers, headers, resource)
        if method == "PUT" and "partNumber" in params and "uploadId" in params:
            return self._part(key, params, body, resource)
        if method == "POST" and "uploadId" in params:
            return self._complete(key, params["uploadId"], headers, body, resource)
        if method == "DELETE" and "uploadId" in params:
            with self._lock:
                upload = self.uploads.get(params["uploadId"])
                if upload is None or upload["key"] != key:
                    return self.error(404, "NoSuchUpload", "the upload does not exist", resource)
                del self.uploads[params["uploadId"]]
            return _Reply(204)
        if params:
            return self.error(501, "NotImplemented", "this operation is not implemented", resource)
        if method in ("GET", "HEAD"):
            return self._read(method, key, headers, resource)
        if method == "PUT":
            return self._put(key, all_headers, lock_headers, headers, body, resource)
        if method == "DELETE":
            return self._delete(key, resource)
        return self.error(501, "NotImplemented", "this operation is not implemented", resource)

    @staticmethod
    def _meta(all_headers: dict[str, str], lock_headers: dict[str, str]) -> dict[str, str]:
        meta = {k: v for k, v in all_headers.items() if k.startswith("x-amz-meta-")}
        meta.update(lock_headers)
        return meta

    @staticmethod
    def _etag_matches(given: str, etag: str) -> bool:
        return given.strip() == "*" or given.strip().strip('"') == etag.strip('"')

    def _put(self, key, all_headers, lock_headers, headers, body, resource) -> _Reply:  # noqa: ANN001
        if self.max_put_bytes is not None and len(body) > self.max_put_bytes:
            return self._too_large(resource)
        etag = '"' + hashlib.md5(body).hexdigest() + '"'  # noqa: S324 - S3 ETag shape
        with self._lock:
            current = self.objects.get(key)
            if_none = headers("if-none-match")
            if if_none and if_none[0].strip() == "*" and current is not None:
                return self.error(412, "PreconditionFailed", "the object exists", resource)
            if_match = headers("if-match")
            if if_match and (current is None or not self._etag_matches(if_match[0], current.etag)):
                return self.error(412, "PreconditionFailed", "the ETag does not match", resource)
            self.objects[key] = StoredObject(
                body=body,
                meta=self._meta(all_headers, lock_headers),
                etag=etag,
                content_type=all_headers.get("content-type"),
            )
        return _Reply(200, {"ETag": etag})

    def _read(self, method, key, headers, resource) -> _Reply:  # noqa: ANN001
        with self._lock:
            stored = self.objects.get(key)
            if stored is None:
                return self.error(404, "NoSuchKey", "the key does not exist", resource)
            body, meta, etag = stored.body, dict(stored.meta), stored.etag
            content_type = stored.content_type or "application/octet-stream"
        out = {
            **meta,
            "ETag": etag,
            "Content-Type": content_type,
            "Accept-Ranges": "bytes",
            "Content-Length": str(len(body)),
        }
        ranged = headers("range")
        if method == "GET" and ranged:
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", ranged[0].strip())
            if match is None or int(match[1]) >= len(body):
                return self.error(416, "InvalidRange", "the range is not satisfiable", resource)
            start = int(match[1])
            end = min(int(match[2]) if match[2] else len(body) - 1, len(body) - 1)
            if end < start:
                return self.error(416, "InvalidRange", "the range is not satisfiable", resource)
            piece = body[start : end + 1]
            out["Content-Range"] = f"bytes {start}-{end}/{len(body)}"
            out["Content-Length"] = str(len(piece))
            return _Reply(206, out, piece)
        return _Reply(200, out, body)

    def _create(self, key, all_headers, lock_headers, headers, resource) -> _Reply:  # noqa: ANN001
        upload_id = "standin-up-" + secrets.token_urlsafe(18)
        if_none = headers("if-none-match")
        with self._lock:
            self.uploads[upload_id] = {
                "key": key,
                "meta": self._meta(all_headers, lock_headers),
                "content_type": all_headers.get("content-type"),
                # R2 does not retain a create-time condition; plain S3 mode keeps it
                "create_only": bool(not self.r2_mode and if_none and if_none[0].strip() == "*"),
                "parts": {},
            }
        return self.xml(
            f"<InitiateMultipartUploadResult<NS>><Bucket>{escape(self.bucket)}</Bucket>"
            f"<Key>{escape(key)}</Key><UploadId>{upload_id}</UploadId>"
            "</InitiateMultipartUploadResult>"
        )

    def _part(self, key, params, body, resource) -> _Reply:  # noqa: ANN001
        number = params["partNumber"]
        if not number.isdigit() or not 1 <= int(number) <= 10000:
            return self.error(400, "InvalidArgument", "the part number is invalid", resource)
        if self.max_put_bytes is not None and len(body) > self.max_put_bytes:
            return self._too_large(resource)
        etag = '"' + hashlib.md5(body).hexdigest() + '"'  # noqa: S324 - S3 ETag shape
        with self._lock:
            upload = self.uploads.get(params["uploadId"])
            if upload is None or upload["key"] != key:
                return self.error(404, "NoSuchUpload", "the upload does not exist", resource)
            upload["parts"][int(number)] = (etag, body)
        return _Reply(200, {"ETag": etag})

    def _complete(self, key, upload_id, headers, body, resource) -> _Reply:  # noqa: ANN001
        try:
            root = ElementTree.fromstring(body)  # noqa: S314 - test server, local client
        except ElementTree.ParseError:
            return self.error(400, "MalformedXML", "the body is not valid XML", resource)
        listed: list[tuple[int, str]] = []
        for part in root.iter():
            if part.tag.rpartition("}")[2] != "Part":
                continue
            fields = {child.tag.rpartition("}")[2]: (child.text or "") for child in part}
            number = fields.get("PartNumber", "")
            if not number.isdigit() or "ETag" not in fields:
                return self.error(400, "MalformedXML", "a part is malformed", resource)
            listed.append((int(number), fields["ETag"].strip()))
        if not listed:
            return self.error(400, "MalformedXML", "no parts were listed", resource)
        with self._lock:
            upload = self.uploads.get(upload_id)
            if upload is None or upload["key"] != key:
                return self.error(404, "NoSuchUpload", "the upload does not exist", resource)
            if_none = headers("if-none-match")
            create_only = upload["create_only"] or (if_none and if_none[0].strip() == "*")
            if create_only and key in self.objects:
                return self.error(412, "PreconditionFailed", "the object exists", resource)
            chunks, digests = [], []
            for index, (number, etag) in enumerate(listed):
                part = upload["parts"].get(number)
                if part is None or part[0].strip('"') != etag.strip('"'):
                    return self.error(400, "InvalidPart", "a part is missing or wrong", resource)
                if index < len(listed) - 1 and len(part[1]) < self.min_part_size:
                    return self.error(400, "EntityTooSmall", "a part is too small", resource)
                chunks.append(part[1])
                digests.append(hashlib.md5(part[1]).digest())  # noqa: S324 - S3 ETag shape
            total = sum(len(chunk) for chunk in chunks)
            if self.max_object_bytes is not None and total > self.max_object_bytes:
                return self._too_large(resource)
            joined = hashlib.md5(b"".join(digests)).hexdigest()  # noqa: S324
            etag = f'"{joined}-{len(listed)}"'
            self.objects[key] = StoredObject(
                body=b"".join(chunks),
                meta=dict(upload["meta"]),
                etag=etag,
                content_type=upload["content_type"],
            )
            del self.uploads[upload_id]
        return self.xml(
            f"<CompleteMultipartUploadResult<NS>><Bucket>{escape(self.bucket)}</Bucket>"
            f"<Key>{escape(key)}</Key><ETag>{escape(etag)}</ETag>"
            "</CompleteMultipartUploadResult>"
        )

    def _bucket_op(self, method: str, params: dict[str, str], resource: str) -> _Reply:
        if method == "HEAD" and not params:
            return _Reply(200, {"x-amz-bucket-region": self.region})
        if method != "GET":
            return self.error(501, "NotImplemented", "this operation is not implemented", resource)
        if "object-lock" in params:
            if self.r2_mode:
                return self.error(501, "NotImplemented", "object lock is not implemented", resource)
            return self.error(
                404, "ObjectLockConfigurationNotFoundError", "object lock is not enabled", resource
            )
        if "policyStatus" in params:
            if self.r2_mode:
                return self.error(
                    501, "NotImplemented", "policy status is not implemented", resource
                )
            return self.xml("<PolicyStatus<NS>><IsPublic>false</IsPublic></PolicyStatus>")
        if params.get("list-type") == "2":
            return self._list(params, resource)
        return self.error(501, "NotImplemented", "this operation is not implemented", resource)

    def _list(self, params: dict[str, str], resource: str) -> _Reply:
        prefix = params.get("prefix", "")
        size = self.page_size
        if params.get("max-keys", "").isdigit():
            size = max(1, min(size, int(params["max-keys"])))
        after = ""
        token = params.get("continuation-token")
        if token is not None:
            try:
                raw = base64.b64decode(token, validate=True)
            except ValueError:
                raw = b""
            if not raw.startswith(_TOKEN_TAG):
                return self.error(400, "InvalidArgument", "the token is invalid", resource)
            after = raw[len(_TOKEN_TAG) :].decode()
        with self._lock:
            keys = [k for k in sorted(self.objects) if k.startswith(prefix) and k > after]
            page = [(k, len(self.objects[k].body)) for k in keys[:size]]
        more = len(keys) > size
        items = "".join(
            f"<Contents><Key>{escape(k)}</Key><Size>{n}</Size></Contents>" for k, n in page
        )
        nxt = ""
        if more:
            nxt_token = base64.b64encode(_TOKEN_TAG + page[-1][0].encode()).decode()
            nxt = f"<NextContinuationToken>{escape(nxt_token)}</NextContinuationToken>"
        echoed = f"<ContinuationToken>{escape(token)}</ContinuationToken>" if token else ""
        return self.xml(
            f"<ListBucketResult<NS>><Name>{escape(self.bucket)}</Name>"
            f"<Prefix>{escape(prefix)}</Prefix><KeyCount>{len(page)}</KeyCount>"
            f"<MaxKeys>{size}</MaxKeys>{echoed}"
            f"<IsTruncated>{'true' if more else 'false'}</IsTruncated>"
            f"{items}{nxt}</ListBucketResult>"
        )


# two leading bytes that base64-encode to "+/", so every token needs URL encoding
_TOKEN_TAG = b"\xfb\xff\x00"


def op_name(method: str, pairs: list[tuple[str, str]]) -> str:
    """``FakeS3.fail_on`` convention, ignoring the ``X-Amz-*`` presign parameters."""
    names = sorted({unquote(n) for n, _ in pairs if not unquote(n).lower().startswith("x-amz-")})
    return method + ("?" + "&".join(names) if names else "")


class _Handler(BaseHTTPRequestHandler):
    owner: S3StandIn
    timeout = 5  # a stalled client cannot park a handler thread forever
    protocol_version = "HTTP/1.1"
    server_version = "StandIn"
    sys_version = ""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib name
        return

    def setup(self) -> None:
        super().setup()
        with self.owner._lock:
            self.owner._connections.add(self.connection)

    def finish(self) -> None:
        with self.owner._lock:
            self.owner._connections.discard(self.connection)
        try:
            super().finish()
        except OSError:
            pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib dispatch names
        self._handle()

    do_PUT = do_HEAD = do_DELETE = do_POST = do_GET

    def _read_body(self) -> bytes:
        length = self.headers.get("content-length")
        if length is not None:
            return self.rfile.read(int(length)) if int(length) > 0 else b""
        if "chunked" in (self.headers.get("transfer-encoding") or "").lower():
            chunks = []
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip(), 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return b"".join(chunks)
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
        return b""

    def _get(self, name: str) -> list[str]:
        return list(self.headers.get_all(name) or [])

    def _handle(self) -> None:
        owner = self.owner
        method = self.command
        raw_path, _, raw_query = self.path.partition("?")
        pairs = split_query(raw_query)
        body = self._read_body()
        all_headers = {k.lower(): v for k, v in self.headers.items()}
        auth_header = self.headers.get("authorization")
        query_sig = [unquote(v) for n, v in pairs if unquote(n) == "X-Amz-Signature"]
        mode = {
            (True, True): "both",
            (True, False): "header",
            (False, True): "query",
            (False, False): "none",
        }[(auth_header is not None, bool(query_sig))]
        found = _SIGNATURE_LOOSE.search(auth_header or "")
        signatures = ([found[1]] if found else []) + query_sig
        with owner._lock:
            owner.requests.append(
                Seen(
                    method=method,
                    raw_path=raw_path,
                    raw_query=raw_query,
                    auth_mode=mode,
                    signature=signatures[0] if signatures else None,
                    headers=all_headers,
                )
            )
            owner._signatures.extend(signatures)
        resource = unquote(raw_path)
        try:
            owner.authenticate(
                method=method,
                raw_path=raw_path,
                pairs=pairs,
                headers=self._get,
                body=body,
                mode=mode,
            )
        except _AuthError as refused:
            self._send(method, owner.error(refused.status, refused.code, refused.text, resource))
            return
        if owner.take_throttle():
            reply = owner.error(429, "TooManyRequests", "slow down", resource)
            reply.headers["Retry-After"] = "1"
            self._send(method, reply)
            return
        fault = owner.take_fault(op_name(method, pairs))
        if fault is not None and fault.delay:
            time.sleep(fault.delay)
        if fault is not None and fault.drop_connection:
            self._hang_up()
            return
        if fault is not None and fault.status is not None:
            code = fault.code or _DEFAULT_CODES.get(fault.status, "InternalError")
            self._send(method, owner.error(fault.status, code, "injected failure", resource))
            return
        bucket, _, key = resource.lstrip("/").partition("/")
        params = {unquote(n): unquote(v) for n, v in pairs}
        if mode == "query":
            # The X-Amz-* presign parameters were verified above; route what remains.
            params = {n: v for n, v in params.items() if not n.lower().startswith("x-amz-")}
        try:
            reply = owner.dispatch(
                method, key, bucket, params, self._get, all_headers, body, resource
            )
        except Exception:  # noqa: BLE001 - a stand-in bug must answer, not hang the client
            reply = owner.error(500, "InternalError", "the stand-in failed", resource)
        if fault is not None:
            if fault.lose_response:
                self._hang_up()
                return
            if fault.strip_meta:
                reply.headers = {
                    k: v for k, v in reply.headers.items() if not k.startswith("x-amz-meta-")
                }
            if fault.corrupt_body and method == "GET":
                reply.body = bytes(b ^ 0xFF for b in reply.body)
            if fault.truncate and method == "GET" and reply.body:
                self._send(method, reply, cut=len(reply.body) // 2)
                return
        self._send(method, reply)

    def _hang_up(self) -> None:
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _send(self, method: str, reply: _Reply, *, cut: int | None = None) -> None:
        headers = {"x-amz-request-id": secrets.token_hex(8).upper(), **reply.headers}
        if "Content-Length" not in headers:
            headers["Content-Length"] = "0" if method == "HEAD" else str(len(reply.body))
        if method == "HEAD" and reply.status >= 300:
            headers["Content-Length"] = "0"
            headers.pop("Content-Type", None)
        try:
            self.send_response(reply.status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            if method != "HEAD" and reply.status not in (204, 304):
                self.wfile.write(reply.body if cut is None else reply.body[:cut])
            self.wfile.flush()
        except OSError:
            self.close_connection = True
            return
        if cut is not None:
            self._hang_up()


def iter_standin(**kwargs: object) -> Iterator[S3StandIn]:
    standin = S3StandIn(**kwargs)  # type: ignore[arg-type]
    standin.start()
    try:
        yield standin
    finally:
        standin.stop()


@pytest.fixture
def s3_standin() -> Iterator[S3StandIn]:
    """A started ``S3StandIn`` with the default synthetic settings."""
    yield from iter_standin()
