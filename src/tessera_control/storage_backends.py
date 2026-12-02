"""Bucket profiles and the backend registry for platform storage.

Profiles live in ``storage-backends.json`` in the state directory (file 0600, directory
0700, no symlinks, strictly validated, unknown keys refused)::

    {
      "version": 1,
      "profiles": {
        "private-primary": {
          "backend_kind": "s3-compatible-v1",
          "provider_label": "s3-other",
          "cloud": "example-cloud",
          "region": "region-1",
          "endpoint_host": "s3.region-1.storage.example",
          "bucket": "example-private-bucket",
          "prefix": "tessera",
          "audience": "private",
          "lock": {"mode": "governance", "retain_days": 365},
          "credentials": {"access_key_id": "credential-ref:example-uploader-key-id",
                          "secret_access_key": "credential-ref:example-uploader-secret"}
        }
      },
      "placement": {"dated_record": "private-primary"}
    }

Credentials are only ``credential-ref:<name>`` values, resolved from
``storage-backend-secrets/<name>`` (0700 directory, 0600 files) when a backend is opened,
never when profiles are listed. A public bucket is refused at load and at bind; a shared
bucket is allowed only for classes the licensed-input gate does not cover. ``placement``
maps a retention class to a profile: modules and connectors never pick a bucket or key.

The public repo ships the schema and a placeholder example only
(``docs/examples/storage-backends.example.json``, loaded by the tests). No real profile, account
or credential exists until the owner approves one. ``tessera deploy-check --state-dir``
validates the live file (``deploy_finding``), so a bad file is found at deploy time rather
than on first use.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from .research_data_config import DataConfigError, _private
from .s3_compatible import (
    BACKEND_KIND,
    DEFAULT_PART_SIZE,
    MIN_PART_SIZE,
    S3CompatibleBackend,
    S3CompatibleClient,
    S3Credentials,
)
from .storage_refs import RETENTION_CLASSES, StorageRef, StorageRefError

BACKENDS_FILE = "storage-backends.json"
BACKEND_SECRETS_DIR = "storage-backend-secrets"
PROVIDER_LABELS = ("backblaze-b2", "cloudflare-r2", "aws-s3", "wasabi", "s3-other")
#: Destinations no profile may name (Salad and other shared-tenant compute are not storage).
FORBIDDEN_HOST_WORDS = ("salad",)

ProfileId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
SecretRef = Annotated[str, StringConstraints(pattern=r"^credential-ref:[a-z0-9-]{1,63}$")]
Label = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9.-]{0,62}$")]


class StorageBackendConfigError(StorageRefError):
    """``storage-backends.json`` or a backend secret is unsafe or invalid (fixed text)."""

    def __init__(self, text: str):
        super().__init__("storage_backends_invalid", text)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class LockSpec(_Strict):
    mode: Literal["none", "governance", "compliance"] = "none"
    retain_days: int | None = Field(default=None, ge=1, le=3000)


class Credentials(_Strict):
    access_key_id: SecretRef
    secret_access_key: SecretRef


class BucketProfile(_Strict):
    backend_kind: Literal["s3-compatible-v1"]
    provider_label: Literal["backblaze-b2", "cloudflare-r2", "aws-s3", "wasabi", "s3-other"]
    cloud: Label  # the provider account's cloud, for counting licensed copies per cloud
    region: Label
    endpoint_host: Annotated[
        str, StringConstraints(pattern=r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
    ]
    bucket: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")]
    prefix: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")] | None = None
    audience: Literal["private", "shared"] = "private"
    lock: LockSpec = LockSpec()
    part_size_mib: int = Field(default=DEFAULT_PART_SIZE // (1024 * 1024), ge=5, le=512)
    credentials: Credentials


class StorageBackendsConfig(_Strict):
    version: Literal[1]
    profiles: dict[ProfileId, BucketProfile] = Field(max_length=32)
    placement: dict[str, ProfileId] = Field(default_factory=dict)


def _check_config(config: StorageBackendsConfig) -> None:
    for profile_id, profile in config.profiles.items():
        if any(word in profile.endpoint_host for word in FORBIDDEN_HOST_WORDS):
            raise StorageBackendConfigError(f"profile {profile_id} names a compute provider")
        if profile.lock.mode != "none" and profile.lock.retain_days is None:
            raise StorageBackendConfigError(f"profile {profile_id} lock needs retain_days")
    for retention_class, profile_id in config.placement.items():
        if retention_class not in RETENTION_CLASSES:
            raise StorageBackendConfigError(f"placement names unknown class {retention_class}")
        if profile_id not in config.profiles:
            raise StorageBackendConfigError(f"placement names unknown profile {profile_id}")


def parse_backends_document(text: str) -> StorageBackendsConfig:
    """The one parser for ``storage-backends.json`` content (the live file, the shipped
    example and the deploy check all use it). Raises ``StorageBackendConfigError``."""
    try:
        payload = json.loads(text)
        if _has_inline_secret(payload):
            raise StorageBackendConfigError("an inline credential is refused; use credential-ref")
        config = StorageBackendsConfig.model_validate(payload)
    except (ValueError, ValidationError) as error:
        if isinstance(error, StorageBackendConfigError):
            raise
        where = ""
        if isinstance(error, ValidationError):
            first = error.errors()[0]
            where = " at " + ".".join(str(part) for part in first.get("loc", ())) or ""
        raise StorageBackendConfigError(f"{BACKENDS_FILE} is not valid{where}") from None
    _check_config(config)
    return config


def load_backends_config(state_dir: Path) -> StorageBackendsConfig | None:
    """The validated profiles, or None when the operator has configured none."""
    state = Path(state_dir)
    path = state / BACKENDS_FILE
    if not path.exists() and not path.is_symlink():
        return None
    try:
        _private(state, directory=True)
        _private(path, directory=False)
        text = path.read_text(encoding="utf-8")
    except DataConfigError as error:
        raise StorageBackendConfigError(f"{BACKENDS_FILE} is unsafe ({error})") from None
    return parse_backends_document(text)


def deploy_finding(state_dir: Path):
    """The deploy check's view of ``storage-backends.json`` (one ``Finding``, area
    ``config``). Reads the file and checks that every credential file a profile names exists
    and is private; never reads a credential value. Absent: ``skipped``."""
    from .deploy_check import Finding

    check_id = "config.storage_backends"
    try:
        config = load_backends_config(Path(state_dir))
    except StorageBackendConfigError as error:
        return Finding(check_id, "config", "fail", str(error)[:300])
    if config is None:
        return Finding(check_id, "config", "skipped", f"{BACKENDS_FILE} is not configured.")
    missing: list[str] = []
    directory = Path(state_dir) / BACKEND_SECRETS_DIR
    for profile_id, profile in sorted(config.profiles.items()):
        for name in ("access_key_id", "secret_access_key"):
            ref = getattr(profile.credentials, name).split(":", 1)[1]
            try:
                _private(directory, directory=True)
                _private(directory / ref, directory=False)
            except (DataConfigError, FileNotFoundError, OSError):
                missing.append(profile_id)
                break
    detail = {
        "profiles": len(config.profiles),
        "placement": dict(sorted(config.placement.items())),
    }
    if missing:
        return Finding(
            check_id,
            "config",
            "warn",
            f"{len(missing)} profile(s) name credential files that are missing or not private.",
            {**detail, "profiles_missing_credentials": missing},
        )
    return Finding(check_id, "config", "ok", f"{BACKENDS_FILE} is valid.", detail)


_SECRETISH = re.compile(r"(secret|password|token|access_key)", re.IGNORECASE)


def _has_inline_secret(value: Any, key: str = "") -> bool:
    if isinstance(value, dict):
        return any(_has_inline_secret(item, str(name)) for name, item in value.items())
    if isinstance(value, list):
        return any(_has_inline_secret(item, key) for item in value)
    return (
        isinstance(value, str)
        and bool(_SECRETISH.search(key))
        and not value.startswith("credential-ref:")
    )


def resolve_backend_secrets(state_dir: Path, credentials: Credentials) -> S3Credentials:
    directory = Path(state_dir) / BACKEND_SECRETS_DIR
    values: dict[str, str] = {}
    try:
        _private(directory, directory=True)
        for name in ("access_key_id", "secret_access_key"):
            ref = getattr(credentials, name).split(":", 1)[1]
            path = directory / ref
            if not path.exists():
                raise StorageBackendConfigError(f"backend secret ref {ref!r} has no file")
            _private(path, directory=False)
            value = path.read_text(encoding="utf-8").strip()
            if not value or re.search(r"\s", value):
                raise StorageBackendConfigError(f"backend secret ref {ref!r} is empty or malformed")
            values[name] = value
    except FileNotFoundError:
        raise StorageBackendConfigError(f"{BACKEND_SECRETS_DIR} does not exist") from None
    except DataConfigError as error:
        raise StorageBackendConfigError(f"backend secret is unsafe ({error})") from None
    return S3Credentials(values["access_key_id"], values["secret_access_key"])


def describe_backends(config: StorageBackendsConfig | None) -> dict[str, Any]:
    """Read-only listing: profile ids, kinds, provider labels, cloud, region, audience, lock
    and the placement policy. Never an endpoint, bucket, prefix or credential (not even a
    secret ref name)."""
    if config is None:
        return {"configured": False, "profiles": [], "placement": {}}
    return {
        "configured": True,
        "placement": dict(sorted(config.placement.items())),
        "profiles": [
            {
                "audience": profile.audience,
                "backend_kind": profile.backend_kind,
                "cloud": profile.cloud,
                "lock": profile.lock.model_dump(),
                "profile_id": profile_id,
                "provider_label": profile.provider_label,
                "region": profile.region,
            }
            for profile_id, profile in sorted(config.profiles.items())
        ],
    }


class BackendRegistry:
    """Backends keyed by ``(backend_kind, profile_id)``; every consumer dispatches on the
    reference's own kind and profile, never on a default. Secrets are read when a backend is
    first opened. ``transport`` is for tests (an in-memory fake); production uses httpx's."""

    def __init__(
        self,
        state_dir: Path,
        config: StorageBackendsConfig | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        min_part_size: int = MIN_PART_SIZE,
        factories: Mapping[str, Callable[..., Any]] | None = None,
    ):
        self.state_dir = Path(state_dir)
        self.config = config if config is not None else load_backends_config(self.state_dir)
        self._transport = transport
        self._min_part_size = min_part_size
        self._opened: dict[tuple[str, str], Any] = {}
        self._factories = dict(factories or {BACKEND_KIND: self._open_s3})

    @property
    def configured(self) -> bool:
        return self.config is not None and bool(self.config.profiles)

    def profile(self, profile_id: str) -> BucketProfile:
        if self.config is None or profile_id not in self.config.profiles:
            raise StorageRefError("storage_profile_unknown", f"no profile {profile_id!r}")
        return self.config.profiles[profile_id]

    def placement_profile(self, retention_class: str) -> str:
        if self.config is None or retention_class not in self.config.placement:
            raise StorageRefError(
                "storage_placement_unset", f"no placement profile for {retention_class}"
            )
        return self.config.placement[retention_class]

    def backend(self, profile_id: str, backend_kind: str | None = None):
        profile = self.profile(profile_id)
        kind = backend_kind or profile.backend_kind
        if kind != profile.backend_kind:
            raise StorageRefError(
                "storage_kind_mismatch", f"{kind} does not match profile {profile_id}"
            )
        factory = self._factories.get(kind)
        if factory is None:
            raise StorageRefError("storage_kind_unknown", f"no backend for kind {kind}")
        key = (kind, profile_id)
        if key not in self._opened:
            self._opened[key] = factory(profile_id, profile)
        return self._opened[key]

    def for_ref(self, ref: StorageRef):
        return self.backend(ref.profile_id, ref.backend_kind)

    def _open_s3(self, profile_id: str, profile: BucketProfile) -> S3CompatibleBackend:
        credentials = resolve_backend_secrets(self.state_dir, profile.credentials)
        client = S3CompatibleClient(
            endpoint_host=profile.endpoint_host,
            bucket=profile.bucket,
            region=profile.region,
            credentials=credentials,
            profile_id=profile_id,
            transport=self._transport,
        )
        return S3CompatibleBackend(
            client,
            profile_id=profile_id,
            prefix=profile.prefix or "",
            part_size=profile.part_size_mib * 1024 * 1024,
            lock_mode=profile.lock.mode,
            retain_days=profile.lock.retain_days,
            min_part_size=self._min_part_size,
        )

    def check_binding(self, profile_id: str) -> dict[str, Any]:
        """Bind-time check (network): refuse a public bucket or one whose default lock mode
        is weaker than the profile expects. Returns what was observed."""
        profile = self.profile(profile_id)
        backend = self.backend(profile_id)
        public = backend.client.is_public()
        if public:
            raise StorageRefError("storage_bucket_public", f"profile {profile_id} is public")
        mode = backend.client.object_lock_mode()
        strength = {"none": 0, "governance": 1, "compliance": 2}
        if profile.lock.mode != "none" and (
            mode is None or strength.get(mode, 0) < strength[profile.lock.mode]
        ):
            raise StorageRefError(
                "storage_lock_missing", f"profile {profile_id} lacks the expected lock mode"
            )
        return {"profile_id": profile_id, "public": public, "lock_mode": mode}
