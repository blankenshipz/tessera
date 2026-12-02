"""AWS Signature Version 4 for S3-compatible requests (pure Python, no boto3).

The shared copy: moved here from the optional R2 plugin so the platform's
``s3-compatible-v1`` backend and the plugin sign the same way; the plugin's ``sigv4``
module re-exports this one. Works for any S3 API (B2, R2 with region ``auto``, S3,
Wasabi). Only the header form (``Authorization``) is implemented; presigned URLs are not,
so no credential ever lands in a URL. Header values are trimmed and single-spaced as the
spec requires.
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
