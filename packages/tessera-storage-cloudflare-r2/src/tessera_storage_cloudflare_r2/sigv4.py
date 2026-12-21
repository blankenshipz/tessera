"""AWS Signature Version 4 for S3-compatible requests: re-exports the shared core copy.

The signer moved to ``tessera_control.s3_sigv4`` so the platform's
``s3-compatible-v1`` backend and this plugin share one implementation. Cloudflare R2
accepts SigV4 with region ``auto`` and service ``s3``.
"""

from __future__ import annotations

from tessera_control.s3_sigv4 import (  # noqa: F401 - the plugin's public signer names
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
