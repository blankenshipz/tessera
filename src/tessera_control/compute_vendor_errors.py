"""Typed failures of a compute vendor call, and the scrubbing of anything shown about one.

Every failure is one of eight kinds with a closed-shape ``code``. Messages are fixed text: no
response body, URL, header or secret is ever part of an error. Callers raise the errors built
here outside the ``except`` block that caught the cause, so an exception that holds a request
(with its ``Authorization`` header) or a body never travels along as ``__context__``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any, Literal, get_args

ErrorKind = Literal[
    "auth",
    "quota_capacity",
    "rate_limit",
    "transient_transport",
    "invalid_request",
    "cap_exceeded",
    "vendor_internal",
    "not_found",
]
DEFAULT_RETRYABLE = {"rate_limit": True, "transient_transport": True, "vendor_internal": True}
CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
RETRY_AFTER_MAX_SECONDS = 3600
REDACTED = "[redacted]"
_CREDENTIAL_RE = re.compile(r"\b(Bearer|Basic)\s+\S+", re.IGNORECASE)
_TOKEN_RUN_RE = re.compile(r"[A-Za-z0-9_+/=.~-]{24,}")
_WORKLOAD_NAME_RE = re.compile(r"tsr-[0-9a-f]{32}")


class ComputeVendorError(Exception):
    """A vendor call failed. ``effect_unknown`` means the request may have taken effect: the
    caller reconciles before it launches again."""

    def __init__(
        self,
        kind: ErrorKind,
        code: str,
        *,
        vendor_id: str,
        operation: str,
        retryable: bool | None = None,
        effect_unknown: bool = False,
        http_status: int | None = None,
        retry_after_seconds: int | None = None,
        external_id: str | None = None,
    ):
        if kind not in get_args(ErrorKind) or not CODE_RE.fullmatch(code):
            raise ValueError("a closed error kind and code are required")
        self.kind = kind
        self.code = code
        self.vendor_id = vendor_id
        self.operation = operation
        self.retryable = DEFAULT_RETRYABLE.get(kind, False) if retryable is None else retryable
        self.effect_unknown = effect_unknown
        self.http_status = (
            http_status if type(http_status) is int and 100 <= http_status <= 599 else None
        )
        self.retry_after_seconds = retry_after_seconds
        # The workload a failed launch left or removed, for the receipt and the operator.
        self.external_id = external_id
        super().__init__(f"compute_vendor_{kind}: {vendor_id} {operation} {code}")

    def __reduce__(self):
        return (
            _rebuild,
            (type(self), self.to_json(), self.external_id),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "code": self.code,
            "vendor_id": self.vendor_id,
            "operation": self.operation,
            "retryable": self.retryable,
            "effect_unknown": self.effect_unknown,
            "http_status": self.http_status,
            "retry_after_seconds": self.retry_after_seconds,
        }


class CapExceeded(ComputeVendorError):  # noqa: N818 - the refusal, named as the gate names it
    """The money gate refused. Never retryable: nothing changes by asking again."""

    def __init__(self, code: str, *, vendor_id: str, operation: str = "enforce_caps", **extra: Any):
        extra.pop("kind", None)
        extra["retryable"] = False
        super().__init__("cap_exceeded", code, vendor_id=vendor_id, operation=operation, **extra)


def _rebuild(cls: type, body: dict[str, Any], external_id: str | None) -> ComputeVendorError:
    if cls is CapExceeded:
        return CapExceeded(**body, external_id=external_id)
    return cls(**body, external_id=external_id)


TransportPhase = Literal["not_sent", "sent"]
TransportClass = Literal["dns", "connect", "tls", "timeout", "reset", "body_too_large", "other"]


class VendorTransportError(Exception):
    """Raised by transports only. ``phase`` says whether the request may have left."""

    def __init__(self, phase: TransportPhase, cls: TransportClass):
        if phase not in get_args(TransportPhase) or cls not in get_args(TransportClass):
            raise ValueError("a closed transport phase and class are required")
        self.phase = phase
        self.cls = cls
        super().__init__(f"compute_vendor_transport: {phase} {cls}")


# status: (kind, code, retryable)
_HTTP: dict[int, tuple[ErrorKind, str, bool]] = {
    400: ("invalid_request", "request_rejected", False),
    401: ("auth", "credential_rejected", False),
    402: ("quota_capacity", "insufficient_balance", False),
    403: ("auth", "forbidden", False),
    404: ("not_found", "not_found", False),
    409: ("invalid_request", "conflict", False),
    413: ("invalid_request", "request_rejected", False),
    422: ("invalid_request", "request_rejected", False),
    429: ("rate_limit", "rate_limited", True),
}


def classify_http(
    vendor_id: str,
    operation: str,
    status: int,
    *,
    retry_after: Any = None,
    code: str | None = None,
    mutating: bool,
) -> ComputeVendorError:
    """The error for a non-success status. ``code``, already closed, replaces the default."""
    if 500 <= status <= 599:
        kind, default, retryable = "vendor_internal", "server_error", True
    else:
        kind, default, retryable = _HTTP.get(
            status, ("vendor_internal", "unexpected_status", False)
        )
    return ComputeVendorError(
        kind,  # type: ignore[arg-type]
        closed_code(code, default),
        vendor_id=vendor_id,
        operation=operation,
        retryable=retryable,
        effect_unknown=mutating and 500 <= status <= 599,
        http_status=status,
        retry_after_seconds=retry_after_seconds(retry_after),
    )


def malformed_response(
    vendor_id: str, operation: str, *, status: int | None = None, mutating: bool
) -> ComputeVendorError:
    """A success status whose body is not what the vendor documents."""
    return ComputeVendorError(
        "vendor_internal",
        "malformed_response",
        vendor_id=vendor_id,
        operation=operation,
        retryable=False,
        effect_unknown=mutating,
        http_status=status,
    )


def classify_transport(
    vendor_id: str, operation: str, error: VendorTransportError, *, mutating: bool
) -> ComputeVendorError:
    tls = error.cls == "tls"
    return ComputeVendorError(
        "transient_transport",
        "tls_verify_failed" if tls else f"{error.cls}_{error.phase}",
        vendor_id=vendor_id,
        operation=operation,
        retryable=not tls,
        effect_unknown=mutating and error.phase == "sent",
    )


def retry_after_seconds(value: Any) -> int | None:
    """Delta-seconds only, bounded; an HTTP date or anything else is None."""
    text = value if isinstance(value, str) else ""
    if not re.fullmatch(r"[0-9]{1,4}", text.strip()):
        return None
    seconds = int(text)
    return seconds if seconds <= RETRY_AFTER_MAX_SECONDS else None


def closed_code(value: Any, default: str) -> str:
    """``value`` when it is a short lowercase identifier, else ``default``. A word of 24 or more
    characters is refused too: it looks like a token, not like a reason."""
    if not isinstance(value, str) or not CODE_RE.fullmatch(value):
        return default
    return default if any(len(word) >= 24 for word in value.split("_")) else value


def redact(text: str, secrets: Iterable[str]) -> str:
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return text


def scrub(text: str) -> str:
    """Mask credentials and token-like runs in text that may be shown. A Tessera workload name
    is a public identifier and is kept."""

    def mask(match: re.Match[str]) -> str:
        return match[0] if _WORKLOAD_NAME_RE.fullmatch(match[0]) else REDACTED

    return _TOKEN_RUN_RE.sub(mask, _CREDENTIAL_RE.sub(rf"\1 {REDACTED}", text))
