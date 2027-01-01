"""AWS Signature Version 4 for S3-compatible requests: re-exports the shared core copy.

The signer lives in core so the platform's ``s3-compatible-v1`` backend and this plugin share
one implementation; a plugin imports it from ``tessera_control.storage_provider_kit``.
Cloudflare R2 accepts SigV4 with region ``auto`` and service ``s3``.

``presign_with_headers`` is this plugin's own: core's ``presign`` signs only the host and the
content type, and an upload URL for a worker must also sign ``If-None-Match: *``, so that its
holder can create the object but never replace one.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping

from tessera_control.storage_provider_kit import (  # noqa: F401 - the plugin's public signer names
    ALGORITHM,
    EMPTY_SHA256,
    MAX_PRESIGN_SECONDS,
    PRESIGN_METHODS,
    UNSIGNED_PAYLOAD,
    UNSIGNED_SAFE,
    amz_date,
    canonical_query,
    canonical_uri,
    presign,
    sign,
    signing_key,
)


def presign_with_headers(
    *,
    method: str,
    path: str,
    headers: Mapping[str, str],
    access_key_id: str,
    secret_access_key: str,
    region: str,
    service: str,
    timestamp: str,
    expires: int,
) -> str:
    """The query string of a presigned URL that signs every header in ``headers``."""
    if method not in PRESIGN_METHODS:
        raise ValueError("presigned URLs support GET, HEAD, PUT and DELETE only")
    if type(expires) is not int or not 1 <= expires <= MAX_PRESIGN_SECONDS:
        raise ValueError("presigned URL expiry must be 1 to 604800 seconds")
    lines = {name.lower(): " ".join(value.split()) for name, value in headers.items()}
    if "host" not in lines:
        raise ValueError("the host header must be signed")
    names = sorted(lines)
    day = timestamp[:8]
    scope = f"{day}/{region}/{service}/aws4_request"
    query = canonical_query(
        {
            "X-Amz-Algorithm": ALGORITHM,
            "X-Amz-Credential": f"{access_key_id}/{scope}",
            "X-Amz-Date": timestamp,
            "X-Amz-Expires": str(expires),
            "X-Amz-SignedHeaders": ";".join(names),
        }
    )
    request = "\n".join(
        [
            method,
            canonical_uri(path),
            query,
            "".join(f"{name}:{lines[name]}\n" for name in names),
            ";".join(names),
            UNSIGNED_PAYLOAD,
        ]
    )
    digest = hashlib.sha256(request.encode()).hexdigest()
    to_sign = "\n".join([ALGORITHM, timestamp, scope, digest])
    key = signing_key(secret_access_key, day, region, service)
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"{query}&X-Amz-Signature={signature}"
