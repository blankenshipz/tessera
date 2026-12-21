"""S3 error codes and diagnostic redaction for the ``s3-compatible-v1`` backend and the R2 plugin.

An S3 error reply is XML (``<Error><Code/><Message/><Resource/><RequestId/></Error>``).
Only ``<Code>`` is ever read, and only when it is in a fixed allowlist (``S3_ERROR_CODES``);
anything else reads as ``"other"``. ``<Message>``, ``<Resource>``, ``<RequestId>`` and
``<HostId>`` are provider text that may repeat an endpoint, bucket, key id or request detail,
so they are never parsed. The body is bounded (64 KiB), must decode as strict UTF-8 (a
UTF-16/UTF-32 body, a BOM other than UTF-8's, or a NUL byte is refused), and a body carrying a
DTD or entity declaration (``<!``) is refused before parsing.

``redact_url`` drops a URL's query (a presigned URL's ``X-Amz-*`` parameters are a bearer
token) and userinfo; ``redact_text`` scrubs given secret values and any ``X-Amz-*=``,
``Signature=`` or ``Credential=`` value. ``install_httpx_log_filter`` attaches a filter to the
``httpx``/``httpcore`` loggers that reduces every URL they would print to its scheme (httpx
logs each request URL at INFO: host, bucket, key and, for a presigned URL, its token) and
blanks the ``host=``/``server_hostname=``/``port=``/``sni_hostname=`` values ``httpcore`` prints
at DEBUG. The filter is process-wide: once a storage client is built, every other ``httpx``
user in the process also loses URLs and connection targets in its logs (intended).
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ElementTree
from collections.abc import Iterable
from urllib.parse import urlsplit, urlunsplit

MAX_ERROR_BODY = 64 * 1024
OTHER = "other"
#: The closed vocabulary a diagnostic may carry (``HTTP 403 (SignatureDoesNotMatch)``).
S3_ERROR_CODES = frozenset(
    {
        "AccessDenied",
        "SignatureDoesNotMatch",
        "InvalidAccessKeyId",
        "RequestTimeTooSkewed",
        "ExpiredRequest",
        "NoSuchKey",
        "NoSuchBucket",
        "NoSuchUpload",
        "PreconditionFailed",
        "BadDigest",
        "InvalidDigest",
        "XAmzContentSHA256Mismatch",
        "EntityTooSmall",
        "InvalidPart",
        "NotImplemented",
        "InternalError",
        "ServiceUnavailable",
        "SlowDown",
    }
)
_CODE = re.compile(r"^[A-Za-z0-9]{1,64}$")


def error_code(body: bytes | None) -> str | None:
    """The allowlisted ``<Code>`` of an S3 error body; ``"other"`` for any other code, an
    ``<Error>`` without one, or a body refused unread (over 64 KiB, not strict UTF-8, or
    carrying ``<!``: no DTD or entity is ever parsed); None when there is no body or it is
    not an S3 ``<Error>`` document. Never reads any element but ``<Code>``."""
    if not body:
        return None
    if len(body) > MAX_ERROR_BODY:
        return OTHER
    return _parse_code(body)


def xml_body_is_safe(body: bytes) -> bool:
    """True when ``body`` is strict UTF-8 with no NUL, no non-UTF-8 BOM, no non-UTF-8 encoding
    declaration and no ``<!`` (so no DTD, entity or other markup declaration can reach the
    parser). A UTF-16 or UTF-32 body would hide ``<!`` from a byte search, so such bodies are
    refused outright."""
    if b"\x00" in body or body.startswith((b"\xff\xfe", b"\xfe\xff")):
        return False
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if "<!" in text:
        return False
    head = text.lstrip("\ufeff").lstrip()[:100].lower()
    if head.startswith("<?xml") and "encoding" in head.split("?>", 1)[0]:
        declared = head.split("?>", 1)[0]
        if "utf-8" not in declared and "utf8" not in declared:
            return False
    return True


def _parse_code(body: bytes) -> str | None:
    if not xml_body_is_safe(body):
        return OTHER
    try:
        root = ElementTree.fromstring(body)  # noqa: S314 - bounded, UTF-8, no DTD (checked)
    except ElementTree.ParseError:
        return None
    if root.tag.rsplit("}", 1)[-1] != "Error":
        return None
    for child in root:
        if child.tag.rsplit("}", 1)[-1] == "Code":
            code = (child.text or "").strip()
            if _CODE.match(code) and code in S3_ERROR_CODES:
                return code
            return OTHER
    return OTHER


def status_why(status: int, body: bytes | None) -> tuple[str, str | None]:
    """``("HTTP 403 (SignatureDoesNotMatch)", "SignatureDoesNotMatch")`` for a failed reply:
    fixed text plus the allowlisted code (``HTTP 404`` alone when there was no body)."""
    code = error_code(body)
    return (f"HTTP {status}" + (f" ({code})" if code else ""), code)


def redact_url(url: object) -> str:
    """The URL without its query, fragment or userinfo (``https://host/path``)."""
    text = str(url)
    try:
        parts = urlsplit(text)
    except ValueError:
        return "[url redacted]"
    host = parts.hostname or ""
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    redacted = urlunsplit((parts.scheme, host, parts.path, "", ""))
    return redacted + ("?[redacted]" if parts.query else "")


_TOKENS = re.compile(
    r"(?P<name>X-Amz-[A-Za-z0-9-]+=|Signature=|Credential=)(?P<value>[^&\s,\"'<>]*)",
    re.IGNORECASE,
)


def redact_text(text: str, secrets: Iterable[str] = ()) -> str:
    """``text`` with every given secret value and every ``X-Amz-*=``, ``Signature=`` and
    ``Credential=`` value replaced by ``[redacted]``."""
    for value in sorted((s for s in secrets if s), key=len, reverse=True):
        text = text.replace(value, "[redacted]")
    return _TOKENS.sub(lambda m: m["name"] + "[redacted]", text)


_URLISH = re.compile(r"[a-z][a-z0-9+.-]*://[^\s\"'<>]+", re.IGNORECASE)


def _log_url(match: re.Match[str]) -> str:
    return match.group(0).split("://", 1)[0] + "://[redacted]"


#: ``httpcore`` DEBUG records name the connection target as keyword text
#: (``connect_tcp.started host='127.0.0.1' port=35987``; ``start_tls.started
#: server_hostname='<account>.r2.cloudflarestorage.com'``).
_HOSTISH = re.compile(
    r"\b(?P<name>host|server_hostname|sni_hostname|port|local_address|remote_address)="
    r"(?P<value>'[^']*'|\"[^\"]*\"|\([^)]*\)|[^\s,)]+)",
    re.IGNORECASE,
)


def _scrub_hosts(text: str) -> str:
    return _HOSTISH.sub(lambda m: m["name"] + "=[redacted]", text)


class RedactUrlFilter(logging.Filter):
    """Reduces every URL in a log record to ``<scheme>://[redacted]``, blanks ``host=``,
    ``server_hostname=`` and ``port=`` values and scrubs signature tokens: an endpoint,
    bucket, key or presigned query never reaches a log handler."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a malformed record is dropped, never printed raw
            return False
        cleaned = redact_text(_scrub_hosts(_URLISH.sub(_log_url, message)))
        if cleaned != message or record.args:
            record.msg, record.args = cleaned, None
        return True


_FILTER = RedactUrlFilter()
_HTTP_LOGGERS = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
)


def install_httpx_log_filter() -> None:
    """Idempotent: attach the redacting filter to the ``httpx`` and ``httpcore`` loggers (a
    logger's filters do not see records propagated from its children, so each is named)."""
    for name in _HTTP_LOGGERS:
        logger = logging.getLogger(name)
        if _FILTER not in logger.filters:
            logger.addFilter(_FILTER)


__all__ = [
    "MAX_ERROR_BODY",
    "OTHER",
    "RedactUrlFilter",
    "S3_ERROR_CODES",
    "error_code",
    "install_httpx_log_filter",
    "redact_text",
    "redact_url",
    "status_why",
    "xml_body_is_safe",
]
