"""Cloudflare R2 storage provider for Tessera research data (optional plugin).

Registered under the ``tessera.storage_providers`` entry point as ``cloudflare.r2``. The
operator turns it on in ``research-data.json``::

    "storage": {
      "provider": "cloudflare.r2",
      "settings": {"bucket": "tessera-dated", "prefix": "garage", "jurisdiction": "default"},
      "secrets": {"account_id": "credential-ref:r2-account-id",
                  "access_key_id": "credential-ref:r2-access-key-id",
                  "secret_access_key": "credential-ref:r2-secret-access-key"}
    }

All three credentials are secret refs (``research-data-secrets/<name>``, 0600); settings
refuse anything secret-looking, and nothing here returns, logs or echoes a credential, the
account id or the endpoint. By default licensed connector data never leaves through this
provider: a connector whose declared licence label is licensed (or cannot be classified), and a
cut whose manifest names such a source, are skipped before any request. The operator can opt in
to storing data under a known licence label with ``"allow_licensed_data": true`` and
``"bucket_access": "private"`` (``licensed.py``); what cannot be classified still stays local.

``staging`` is the worker's side of load and unload; it holds no credential.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, ClassVar, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from tessera_control.storage_provider_kit import StorageProviderManifest, StorageUnavailable

from .audit import ReplicaAuditEntry, ReplicaAuditReport
from .client import R2Client, R2Conflict, R2Credentials, R2StorageError
from .storage import R2DatedDataStorage

__all__ = [
    "CloudflareR2StorageProvider",
    "R2Client",
    "R2Conflict",
    "R2Credentials",
    "R2DatedDataStorage",
    "R2Settings",
    "R2StorageError",
    "ReplicaAuditEntry",
    "ReplicaAuditReport",
]

PROVIDER_VERSION = "0.3.1"
SECRET_NAMES = ("account_id", "access_key_id", "secret_access_key")

# Test seam: a transport (``httpx.MockTransport``) every client opened by the provider uses.
TRANSPORT: httpx.BaseTransport | None = None
# Test seam: how those clients wait between retries.
SLEEP: Callable[[float], None] = time.sleep


class R2Settings(BaseModel):
    """Non-secret R2 settings. Credentials (and the account id) are secret refs only."""

    model_config = ConfigDict(extra="forbid", strict=True)

    bucket: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")]
    prefix: Annotated[
        str,
        StringConstraints(pattern=r"^([a-z0-9][a-z0-9_-]{0,62}(/[a-z0-9][a-z0-9_-]{0,62}){0,7})?$"),
    ] = ""
    cache_dir: Annotated[str, StringConstraints(min_length=1, max_length=4096)] | None = None
    jurisdiction: Literal["default", "eu", "fedramp", "us"] = "default"
    timeout_seconds: Annotated[int, Field(ge=1, le=300)] = 60
    # The opt-in for licensed data. It needs the operator's declaration that the bucket has no
    # public address; there is no setting that names one.
    allow_licensed_data: bool = False
    bucket_access: Literal["private"] | None = None

    @model_validator(mode="after")
    def _private_when_licensed(self) -> R2Settings:
        if self.allow_licensed_data and self.bucket_access != "private":
            raise ValueError('allow_licensed_data needs bucket_access "private"')
        return self


class CloudflareR2StorageProvider:
    # Test seam: a loopback stand-in (``http://127.0.0.1:<port>`` only) that clients opened
    # by this provider talk to instead of the R2 endpoint. Set only on a test's own subclass;
    # not a setting (research-data.json cannot reach it) and always None on this class.
    endpoint_override: ClassVar[str | None] = None

    manifest: ClassVar[StorageProviderManifest] = StorageProviderManifest(
        provider_id="cloudflare.r2",
        provider_version=PROVIDER_VERSION,
        summary=(
            "Local working copy replicated to a private Cloudflare R2 bucket (S3 API, SigV4): "
            "write-once blobs and cuts, append-only logs, hashed reads, read-through cache."
        ),
        settings_model=R2Settings,
        secret_names=SECRET_NAMES,
        # Bucket locks are an R2 bucket setting this plugin neither configures nor verifies,
        # and the manifests of logs and journals are replaced as they grow: claim neither.
        supports_object_lock=False,
        immutable_custody=False,
        capabilities=frozenset(
            {
                "local_working_copy",
                "remote_replica",
                "read_through_cache",
                "write_once_objects",
                "append_only_logs",
                "hashed_verify",
            }
        ),
    )

    @staticmethod
    def working_root(*, data_root: Path, settings: R2Settings | None) -> Path:
        if settings is not None and settings.cache_dir is not None:
            return Path(settings.cache_dir)
        return Path(data_root)

    @classmethod
    def open(
        cls, *, data_root: Path, settings: R2Settings | None, secrets: Mapping[str, str]
    ) -> R2DatedDataStorage:
        if not isinstance(settings, R2Settings):
            raise StorageUnavailable("cloudflare.r2 needs settings with a bucket")
        missing = [name for name in SECRET_NAMES if not secrets.get(name)]
        if missing:
            raise StorageUnavailable("cloudflare.r2 is missing secrets: " + ", ".join(missing))
        root = cls.working_root(data_root=data_root, settings=settings)
        if not root.is_absolute():
            raise StorageUnavailable("cloudflare.r2 cache_dir must be an absolute path")
        credentials = R2Credentials(
            secrets["account_id"], secrets["access_key_id"], secrets["secret_access_key"]
        )
        client = R2Client(
            credentials,
            settings.bucket,
            jurisdiction=settings.jurisdiction,
            timeout=float(settings.timeout_seconds),
            transport=TRANSPORT,
            endpoint_override=cls.endpoint_override,
            sleep=SLEEP,
        )
        return R2DatedDataStorage(
            root,
            client,
            settings.prefix,
            allow_licensed_data=settings.allow_licensed_data,
            bucket_access=settings.bucket_access,
        )
