"""The one HTTPS path to a compute vendor, and the helpers adapters read responses with.

The transport is pinned to one origin, follows no redirect, inherits no proxy, bounds the body
and the time, and is the only place that sets ``Authorization``. It never retries: only
``compute_vendor_ops.read_with_retry`` repeats a call, and only a read.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import socket
import ssl
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, Protocol

import httpx

from .compute_vendor_errors import (
    ComputeVendorError,
    VendorTransportError,
    classify_http,
    classify_transport,
    malformed_response,
    scrub,
)
from .compute_vendor_secrets import VendorCredential
from .compute_vendors import ORIGIN_RE, EvidenceClass
from .connector_kit import redacted_http_logs

MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_RAW_STRING = 200
RESPONSE_HEADERS = frozenset(
    {"content-type", "retry-after", "location", "ratelimit", "ratelimit-policy"}
)
_PATH_RE = re.compile(r"^/[A-Za-z0-9/_.~-]*$")
_HEADER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$")
# Set by the transport, or able to change where or how the request goes.
_REFUSED_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
    }
)


@dataclass(frozen=True)
class VendorHttpRequest:
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str
    query: tuple[tuple[str, str], ...] = ()
    headers: tuple[tuple[str, str], ...] = ()
    # Holds environment values on a create, so it is never part of the repr.
    json_body: Any | None = field(default=None, repr=False)
    operation: str = ""
    mutating: bool = False
    timeout_seconds: float = 10.0

    def __post_init__(self) -> None:
        if self.method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            raise ValueError("unknown HTTP method")
        if not _PATH_RE.fullmatch(self.path) or "//" in self.path or ".." in self.path:
            raise ValueError("a plain absolute path is required")
        for name, value in self.headers:
            if not _HEADER_RE.fullmatch(name) or name.lower() in _REFUSED_HEADERS:
                raise ValueError("this header is set by the transport only")
            if not value.isascii() or not value.isprintable():
                raise ValueError("a header value must be printable ASCII")
        if not 0 < self.timeout_seconds <= 120:
            raise ValueError("timeout_seconds must be at most 120")

    def body_bytes(self) -> bytes | None:
        """Sorted keys and fixed separators, so the same request is always the same bytes."""
        if self.json_body is None:
            return None
        return json.dumps(
            self.json_body, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()

    def digest(self) -> str:
        body = self.body_bytes()
        public = {
            "method": self.method,
            "path": self.path,
            "query": sorted([list(pair) for pair in self.query]),
            "headers": sorted(name.lower() for name, _ in self.headers),
            "body_sha256": None if body is None else hashlib.sha256(body).hexdigest(),
        }
        encoded = json.dumps(public, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True)
class VendorHttpResponse:
    status: int
    headers: Mapping[str, str]
    # May echo environment values; hashed and parsed, never shown.
    body: bytes = field(repr=False)

    def __post_init__(self) -> None:
        kept = {
            name.lower(): value
            for name, value in dict(self.headers).items()
            if name.lower() in RESPONSE_HEADERS
        }
        object.__setattr__(self, "headers", MappingProxyType(kept))

    @property
    def body_sha256(self) -> str:
        return hashlib.sha256(self.body).hexdigest()


class VendorHttpTransport(Protocol):
    evidence_class: EvidenceClass

    def send(
        self, request: VendorHttpRequest, credential: VendorCredential
    ) -> VendorHttpResponse: ...  # raises VendorTransportError only


class HttpxVendorTransport:
    """``evidence_class`` is ``live`` only with the default network client. An injected client
    or transport may be a mock, so its receipts can only ever say ``synthetic``."""

    def __init__(
        self,
        origin: str,
        *,
        auth: Literal["bearer"] = "bearer",
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        max_body_bytes: int = MAX_BODY_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ):
        if not ORIGIN_RE.fullmatch(origin):
            raise ValueError("a bare https origin is required")
        if auth != "bearer":
            raise ValueError("unknown vendor authentication")
        if client is not None and (transport is not None or client.trust_env):
            raise ValueError("an injected client must not trust the environment")
        self.evidence_class: EvidenceClass = (
            "live" if client is None and transport is None else "synthetic"
        )
        self._origin = origin
        self._client = client or httpx.Client(
            follow_redirects=False, trust_env=False, transport=transport
        )
        self._max_body_bytes = max_body_bytes
        self._clock = clock

    def send(self, request: VendorHttpRequest, credential: VendorCredential) -> VendorHttpResponse:
        # Raised after the except block: the httpx error holds the request and its headers.
        failure: VendorTransportError
        with redacted_http_logs([credential.reveal()]):
            try:
                return self._send(request, credential)
            except VendorTransportError as error:
                failure = VendorTransportError(error.phase, error.cls)
            except Exception as error:  # noqa: BLE001 - every failure becomes a closed one
                failure = _transport_failure(error)
        raise failure

    def _send(self, request: VendorHttpRequest, credential: VendorCredential) -> VendorHttpResponse:
        headers = dict(request.headers)
        headers["Accept"] = "application/json"
        headers["Accept-Encoding"] = "identity"
        headers["User-Agent"] = "tessera-compute-vendor/1"
        body = request.body_bytes()
        if body is not None:
            headers["Content-Type"] = "application/json"
        headers["Authorization"] = f"Bearer {credential.reveal()}"
        started = self._clock()
        with self._client.stream(
            request.method,
            self._origin + request.path,
            params=list(request.query) or None,
            headers=headers,
            content=body,
            timeout=httpx.Timeout(request.timeout_seconds),
            follow_redirects=False,
        ) as response:
            chunks, size = [], 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > self._max_body_bytes:
                    raise VendorTransportError("sent", "body_too_large")
                # httpx bounds each read, not the whole body: a trickle ends here.
                if self._clock() - started > 2 * request.timeout_seconds:
                    raise VendorTransportError("sent", "timeout")
                chunks.append(chunk)
            return VendorHttpResponse(
                response.status_code, dict(response.headers), b"".join(chunks)
            )


def _transport_failure(error: Exception) -> VendorTransportError:
    if isinstance(error, (httpx.ConnectTimeout, httpx.PoolTimeout)):
        return VendorTransportError("not_sent", "timeout")
    if isinstance(error, httpx.ConnectError):
        return VendorTransportError("not_sent", _connect_class(error))
    if isinstance(error, (httpx.InvalidURL, httpx.UnsupportedProtocol, httpx.ProxyError)):
        return VendorTransportError("not_sent", "other")
    if isinstance(error, httpx.TimeoutException):
        return VendorTransportError("sent", "timeout")
    if isinstance(error, (httpx.NetworkError, httpx.RemoteProtocolError)):
        return VendorTransportError("sent", "reset")
    # Anything unrecognized may have left: assume it did.
    return VendorTransportError("sent", "other")


def _connect_class(error: BaseException) -> Literal["tls", "dns", "connect"]:
    seen: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in seen:
        if isinstance(current, ssl.SSLError):
            return "tls"
        if isinstance(current, socket.gaierror):
            return "dns"
        seen.append(current)
        current = current.__cause__ or current.__context__
    return "connect"


def evidence_class_of(transport: Any) -> EvidenceClass:
    """``live`` only from the real HTTPS transport; whatever else a transport claims, it is
    synthetic."""
    if isinstance(transport, HttpxVendorTransport) and transport.evidence_class == "live":
        return "live"
    return "synthetic"


class VendorApi:
    """One vendor's transport and credential, with every failure already classified."""

    def __init__(self, vendor_id: str, transport: VendorHttpTransport, credential):
        self.vendor_id = vendor_id
        self.evidence_class = evidence_class_of(transport)
        self._transport = transport
        self._credential = credential

    def send(self, request: VendorHttpRequest) -> VendorHttpResponse:
        try:
            return self._transport.send(request, self._credential)
        except VendorTransportError as error:
            failure = classify_transport(
                self.vendor_id, request.operation, error, mutating=request.mutating
            )
        raise failure

    def http_error(
        self, request: VendorHttpRequest, response: VendorHttpResponse, code: str | None = None
    ) -> ComputeVendorError:
        return classify_http(
            self.vendor_id,
            request.operation,
            response.status,
            retry_after=response.headers.get("retry-after"),
            code=code,
            mutating=request.mutating,
        )

    def malformed(
        self, request: VendorHttpRequest, response: VendorHttpResponse
    ) -> ComputeVendorError:
        return malformed_response(
            self.vendor_id, request.operation, status=response.status, mutating=request.mutating
        )

    def error(self, kind, code: str, operation: str, **extra: Any) -> ComputeVendorError:
        return ComputeVendorError(
            kind, code, vendor_id=self.vendor_id, operation=operation, **extra
        )

    def json_object(
        self, request: VendorHttpRequest, response: VendorHttpResponse
    ) -> dict[str, Any]:
        found = parse_object(response.body)
        if found is None:
            raise self.malformed(request, response)
        return found


def parse_object(body: bytes) -> dict[str, Any] | None:
    """A JSON object, or None. The parse error is dropped here: it holds the whole body."""

    def refuse(_: str) -> None:
        raise ValueError("not JSON")

    try:
        found = json.loads(body, parse_constant=refuse)
    except (ValueError, RecursionError):
        return None
    return found if isinstance(found, dict) else None


def allowlist(raw: Mapping[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    """The named fields of a vendor object, scalars only, strings cut and scrubbed. A dotted
    name reads one nested object. Vendors echo environment values in these objects, which is
    why this is a list of what to keep and not of what to drop."""
    kept: dict[str, Any] = {}
    for name in names:
        value: Any = raw
        for part in name.split("."):
            value = value.get(part, _ABSENT) if isinstance(value, Mapping) else _ABSENT
        if isinstance(value, str):
            kept[name] = scrub(value)[:MAX_RAW_STRING]
        elif value is None or isinstance(value, (bool, int)):
            kept[name] = value
        elif isinstance(value, float) and math.isfinite(value):
            kept[name] = value
    return kept


_ABSENT: Any = object()
