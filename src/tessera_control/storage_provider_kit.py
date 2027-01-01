"""What a storage-provider plugin may import from core (docs/storage-providers.md).

A storage provider is a separate distribution found through the ``tessera.storage_providers``
entry-point group. This module is its whole import surface besides the connector seam
(``connector_kit``, ``dated_rows``, ``licensed_labels``): the names in ``__all__`` and no
others. ``tests/test_plugin_public_surface.py`` pins that list by name, so adding one is a
contract change, not a convenience.

Every class and function here is the object core itself uses, not a copy: core accepts a
provider only when its manifest is an instance of ``StorageProviderManifest``, and it turns
``StorageUnavailable`` into the ``storage_unavailable`` refusal. Nothing here opens the control
database, reads a secret or registers a provider.
"""

from __future__ import annotations

from .dated_data_store import LocalDatedDataStorage
from .s3_errors import install_httpx_log_filter, status_why, xml_body_is_safe
from .s3_sigv4 import (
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
from .segment_store import SegmentStore
from .storage_providers import StorageProviderManifest, StorageUnavailable


def declared_licence_label(connector_id: str) -> str:
    """The licence label the installed connector declares.

    Raises ``StorageUnavailable`` when the connector is unknown or fails to load: data that
    cannot be classified is never placed (fail closed). Core's own answer, asked on each call.
    """
    from . import platform_artifacts_storage

    return platform_artifacts_storage.declared_licence_label(connector_id)


__all__ = [
    "ALGORITHM",
    "EMPTY_SHA256",
    "MAX_PRESIGN_SECONDS",
    "PRESIGN_METHODS",
    "UNSIGNED_PAYLOAD",
    "UNSIGNED_SAFE",
    "LocalDatedDataStorage",
    "SegmentStore",
    "StorageProviderManifest",
    "StorageUnavailable",
    "amz_date",
    "canonical_query",
    "canonical_uri",
    "declared_licence_label",
    "install_httpx_log_filter",
    "presign",
    "sign",
    "signing_key",
    "status_why",
    "xml_body_is_safe",
]
