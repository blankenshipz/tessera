"""AWS Signature Version 4 for S3-compatible requests (pure Python, no boto3).

The shared copy: moved here from the optional R2 plugin so the platform's
``s3-compatible-v1`` backend and the plugin sign the same way; the plugin's ``sigv4``
module re-exports this one. Works for any S3 API (B2, R2 with region ``auto``, S3,
Wasabi). Requests use the header form (``Authorization``). ``presign`` is the query-string
form (a presigned URL) as a signer primitive only: methods GET, HEAD, PUT and DELETE, expiry
1 s to 7 days, payload ``UNSIGNED-PAYLOAD``; the secret never appears in the URL, but the URL
itself is a bearer token until it expires (callers wrap it in a redacting value type and
never log it). Header values are trimmed and single-spaced as the spec requires.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from datetime import UTC, datetime
from urllib.parse import quote

ALGORITHM = "AWS4-HMAC-SHA256"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
UNSIGNED_SAFE = "-_.~"
UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"
#: R2 and S3 accept presigned URLs for these methods only (R2 does not support POST).
PRESIGN_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE"})
MAX_PRESIGN_SECONDS = 604_800  # 7 days


def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def amz_date(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def canonical_uri(path: str, *, s3: bool = True) -> str:
    """S3 encodes each segment once (``/`` kept); other services double-encode."""
    encoded = quote(path or "/", safe="/" + UNSIGNED_SAFE)
    return encoded if s3 else quote(encoded, safe="/" + UNSIGNED_SAFE)


def canonical_query(params: Mapping[str, str] | None) -> str:
    if not params:
        return ""
    pairs = sorted(
        (quote(str(k), safe=UNSIGNED_SAFE), quote(str(v), safe=UNSIGNED_SAFE))
        for k, v in params.items()
    )
    return "&".join(f"{k}={v}" for k, v in pairs)


def _value(text: str) -> str:
    return " ".join(str(text).strip().split())


def signing_key(secret_access_key: str, day: str, region: str, service: str) -> bytes:
    key = _hmac(("AWS4" + secret_access_key).encode("utf-8"), day)
    key = _hmac(key, region)
    key = _hmac(key, service)
    return _hmac(key, "aws4_request")


def sign(
    *,
    method: str,
    path: str,
    query: Mapping[str, str] | None,
    headers: Mapping[str, str],
    payload_sha256: str,
    access_key_id: str,
    secret_access_key: str,
    region: str,
    service: str,
    timestamp: str,
    s3: bool = True,
) -> dict[str, str]:
    """Return ``headers`` plus ``x-amz-date``, ``x-amz-content-sha256`` (S3 only) and
    ``Authorization``. Every header passed in is signed (``host`` must be one of them)."""
    out = {k.lower(): _value(v) for k, v in headers.items()}
    if "host" not in out:
        raise ValueError("the host header must be signed")
    out["x-amz-date"] = timestamp
    if s3:
        out["x-amz-content-sha256"] = payload_sha256
    names = sorted(out)
    canonical_headers = "".join(f"{name}:{out[name]}\n" for name in names)
    signed = ";".join(names)
    request = "\n".join(
        [
            method.upper(),
            canonical_uri(path, s3=s3),
            canonical_query(query),
            canonical_headers,
            signed,
            payload_sha256,
        ]
    )
    day = timestamp[:8]
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(
        [ALGORITHM, timestamp, scope, hashlib.sha256(request.encode("utf-8")).hexdigest()]
    )
    signature = hmac.new(
        signing_key(secret_access_key, day, region, service),
        to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    out["authorization"] = (
        f"{ALGORITHM} Credential={access_key_id}/{scope}, "
        f"SignedHeaders={signed}, Signature={signature}"
    )
    return out


def presign(
    *,
    method: str,
    path: str,
    host: str,
    access_key_id: str,
    secret_access_key: str,
    region: str,
    timestamp: str,
    expires: int,
    service: str = "s3",
    content_type: str | None = None,
    query: Mapping[str, str] | None = None,
) -> str:
    """The query string of a presigned URL for ``method`` on ``path`` (SigV4 query form).

    Signs ``host`` (and ``content-type`` when given, so an upload with another type fails
    ``SignatureDoesNotMatch``) over ``UNSIGNED-PAYLOAD``. Emits the six ``X-Amz-*``
    parameters; the signature covers every parameter except ``X-Amz-Signature``. Raises
    ``ValueError`` for a method outside ``PRESIGN_METHODS`` or an expiry outside
    ``1..MAX_PRESIGN_SECONDS``."""
    verb = str(method).upper()
    if verb not in PRESIGN_METHODS:
        raise ValueError("presigned URLs support GET, HEAD, PUT and DELETE only")
    if type(expires) is not int or not 1 <= expires <= MAX_PRESIGN_SECONDS:
        raise ValueError("presigned URL expiry must be 1 to 604800 seconds")
    if content_type is not None and verb != "PUT":
        raise ValueError("content_type is pinned on presigned PUT only")
    headers = {"host": _value(host)}
    if content_type is not None:
        headers["content-type"] = _value(content_type)
    names = sorted(headers)
    signed = ";".join(names)
    day = timestamp[:8]
    scope = f"{day}/{region}/{service}/aws4_request"
    params = dict(query or {})
    if any(name.lower().startswith("x-amz-") for name in params):
        raise ValueError("extra presign parameters must not be X-Amz-*")
    params.update(
        {
            "X-Amz-Algorithm": ALGORITHM,
            "X-Amz-Credential": f"{access_key_id}/{scope}",
            "X-Amz-Date": timestamp,
            "X-Amz-Expires": str(expires),
            "X-Amz-SignedHeaders": signed,
        }
    )
    encoded = canonical_query(params)
    request = "\n".join(
        [
            verb,
            canonical_uri(path),
            encoded,
            "".join(f"{name}:{headers[name]}\n" for name in names),
            signed,
            UNSIGNED_PAYLOAD,
        ]
    )
    to_sign = "\n".join(
        [ALGORITHM, timestamp, scope, hashlib.sha256(request.encode("utf-8")).hexdigest()]
    )
    signature = hmac.new(
        signing_key(secret_access_key, day, region, service),
        to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{encoded}&X-Amz-Signature={signature}"
