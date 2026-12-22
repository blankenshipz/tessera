"""Pluggable storage providers for research data (ADR 0199).

The data API keeps dated-row logs, raw custody and cuts behind ``DatedDataStorage``
(``dated_data_store``). This module is the narrow plugin seam in front of it: a provider is
a class with a ``StorageProviderManifest`` and an ``open`` factory, discovered from the
``tessera.storage_providers`` entry-point group (the same pattern as research connectors).
The operator picks one in ``research-data.json``::

    "storage": {
      "provider": "cloudflare.r2",
      "settings": {"bucket": "tessera-dated", "prefix": "garage"},
      "secrets": {"account_id": "credential-ref:r2-account",
                  "access_key_id": "credential-ref:r2-key-id",
                  "secret_access_key": "credential-ref:r2-secret"}
    }

Without a ``storage`` block the built-in ``local`` provider is used: garage-local files
under ``data_root``, exactly as before. Core ships no remote provider and imports none; a
remote provider is an optional package. An unknown, broken or misconfigured provider fails
closed (``storage_unavailable``); it never silently falls back to local files.

A provider may also implement ``StorageReplication``: after an ingest the data API calls
``sync_connector`` and after a cut ``publish_cut``. The rows and cut files are already durable
locally by then, so a failure there is recorded beside the result (``storage_sync``) and the
request still succeeds; the owner's ``resync`` runs ``sync_connector`` again, or
``publish_cut`` for one cut.
Settings are non-secret; secrets come only from ``credential-ref:`` files and are never
returned, logged or put into an error.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, ClassVar, Protocol, runtime_checkable

from pydantic import BaseModel, ValidationError

from .dated_data_store import DatedDataStorage, LocalDatedDataStorage
from .store import Conflict

STORAGE_PROVIDER_ENTRY_POINT_GROUP = "tessera.storage_providers"
DEFAULT_STORAGE_PROVIDER = "local"

# The capability vocabulary a manifest may declare. Unknown words are refused so a provider
# cannot claim something the data API does not understand.
CAPABILITIES = frozenset(
    {
        "local_working_copy",  # rows, custody and cuts are files under a local root
        "remote_replica",  # sync_connector/publish_cut copy them to remote storage
        "read_through_cache",  # a missing local file is fetched (and hash-checked) on read
        "write_once_objects",  # raw blobs and cut files are created, never overwritten
        "append_only_logs",  # a remote log/journal only ever grows (prefix-checked)
        "hashed_verify",  # every remote read is checked against a recorded sha256
    }
)


class StorageUnavailable(Conflict):
    """The configured storage cannot be opened or a storage operation failed (fixed text,
    never a secret, endpoint or credential). ``retryable``: a transient transport or server
    failure, so the same operation may succeed later."""

    def __init__(self, text: str, *, retryable: bool = False):
        super().__init__(f"storage_unavailable: {text}")
        self.retryable = retryable


@dataclass(frozen=True)
class StorageProviderManifest:
    provider_id: str
    provider_version: str
    summary: str
    settings_model: type[BaseModel] | None = None
    secret_names: tuple[str, ...] = ()
    supports_object_lock: bool = False
    immutable_custody: bool = False
    capabilities: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        unknown = set(self.capabilities) - CAPABILITIES
        if unknown:
            raise ValueError("unknown storage capabilities: " + ", ".join(sorted(unknown)))

    def to_json(self) -> dict[str, Any]:
        model = self.settings_model
        return {
            "provider_id": self.provider_id,
            "provider_version": self.provider_version,
            "summary": self.summary,
            "config_schema": None if model is None else model.model_json_schema(),
            "secret_names": list(self.secret_names),
            "supports_object_lock": self.supports_object_lock,
            "immutable_custody": self.immutable_custody,
            "capabilities": sorted(self.capabilities),
        }

    @property
    def digest(self) -> str:
        text = json.dumps(self.to_json(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode()).hexdigest()


class StorageProvider(Protocol):
    """What an entry point in ``tessera.storage_providers`` must load."""

    manifest: ClassVar[StorageProviderManifest]

    @classmethod
    def open(
        cls, *, data_root: Path, settings: BaseModel | None, secrets: Mapping[str, str]
    ) -> DatedDataStorage: ...


@runtime_checkable
class StorageReplication(Protocol):
    """Optional: a storage that copies the local working set somewhere durable."""

    def sync_connector(self, connector_id: str) -> dict[str, Any]: ...

    def publish_cut(self, cut_id: str) -> dict[str, Any]: ...


class LocalStorageProvider:
    """Built in: garage-local files under ``data_root`` (``LocalDatedDataStorage``)."""

    manifest: ClassVar[StorageProviderManifest] = StorageProviderManifest(
        provider_id=DEFAULT_STORAGE_PROVIDER,
        provider_version="1",
        summary="Garage-local files under data_root; the default when no storage is configured.",
        capabilities=frozenset({"local_working_copy"}),
    )

    @classmethod
    def open(cls, *, data_root: Path, settings: BaseModel | None, secrets: Mapping[str, str]):
        return LocalDatedDataStorage(data_root)


BUILTIN_STORAGE_PROVIDERS: dict[str, type] = {DEFAULT_STORAGE_PROVIDER: LocalStorageProvider}


def _register_platform_artifacts() -> None:
    # Built in: platform storage behind the same seam. Registered lazily, on first discovery,
    # never at import time: the provider module imports this module's names, so importing it
    # here at module end would be circular whichever module is imported first.
    from .platform_artifacts_storage import PROVIDER_ID, PlatformArtifactsStorageProvider

    BUILTIN_STORAGE_PROVIDERS.setdefault(PROVIDER_ID, PlatformArtifactsStorageProvider)


@dataclass(frozen=True)
class DiscoveredStorageProvider:
    provider_id: str
    provider: type | None
    error: str | None = None


def _entry_points(group: str):
    return entry_points(group=group)


def _check_provider(loaded: Any) -> type:
    manifest = getattr(loaded, "manifest", None)
    if not isinstance(loaded, type) or not isinstance(manifest, StorageProviderManifest):
        raise TypeError("entry point is not a storage provider")
    if not callable(getattr(loaded, "open", None)):
        raise TypeError("storage provider has no open()")
    return loaded


def discover_storage_providers() -> tuple[DiscoveredStorageProvider, ...]:
    """Built-in and installed providers, by id. A broken entry point is listed with the
    error's type name only; it never breaks discovery and never shadows a built-in."""
    _register_platform_artifacts()
    found: dict[str, DiscoveredStorageProvider] = {
        pid: DiscoveredStorageProvider(pid, cls) for pid, cls in BUILTIN_STORAGE_PROVIDERS.items()
    }
    for entry in sorted(_entry_points(STORAGE_PROVIDER_ENTRY_POINT_GROUP), key=lambda e: e.name):
        try:
            cls = _check_provider(entry.load())
            pid = cls.manifest.provider_id
            if pid != entry.name:
                raise TypeError("entry point name differs from the manifest provider_id")
            found.setdefault(pid, DiscoveredStorageProvider(pid, cls))
        except Exception as failure:  # noqa: BLE001 - a broken plugin must not break discovery
            found.setdefault(
                entry.name, DiscoveredStorageProvider(entry.name, None, type(failure).__name__)
            )
    return tuple(found[pid] for pid in sorted(found))


def provider_class(provider_id: str) -> type:
    for item in discover_storage_providers():
        if item.provider_id == provider_id:
            if item.provider is None:
                raise StorageUnavailable(f"storage provider {provider_id!r} failed to load")
            return item.provider
    raise StorageUnavailable(f"storage provider {provider_id!r} is not installed")


def _redact(text: str, secrets: Mapping[str, str]) -> str:
    for value in secrets.values():
        if value:
            text = text.replace(value, "[redacted]")
    return text


def provider_settings(cls: type, settings: Mapping[str, Any]) -> BaseModel | None:
    model = cls.manifest.settings_model
    if model is None:
        if settings:
            raise StorageUnavailable(
                f"storage provider {cls.manifest.provider_id!r} takes no settings"
            )
        return None
    try:
        return model.model_validate(dict(settings))
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(part) for part in first.get("loc", ())) or "settings"
        raise StorageUnavailable(f"storage settings are invalid at {where}") from None


def resolve_storage(state_dir: Path, config) -> DatedDataStorage:
    """The storage ``config`` (a ``ResearchDataConfig``) names; local files when unset."""
    from .research_data_config import DataConfigError, resolve_secrets

    block = getattr(config, "storage", None)
    data_root = Path(config.data_root)
    if block is None:
        return LocalDatedDataStorage(data_root)
    cls = provider_class(block.provider)
    settings = provider_settings(cls, block.settings)
    try:
        secrets = resolve_secrets(Path(state_dir), block.secrets, cls.manifest.secret_names)
    except DataConfigError as error:
        raise StorageUnavailable(f"storage secret unavailable ({error})") from None
    options: dict[str, Any] = {}
    if _accepts_state_dir(cls.open):
        options["state_dir"] = Path(state_dir)  # e.g. platform.artifacts
    try:
        return cls.open(data_root=data_root, settings=settings, secrets=secrets, **options)
    except StorageUnavailable as error:
        raise StorageUnavailable(_redact(str(error).split(": ", 1)[-1], secrets)) from None
    except (ValueError, TypeError, OSError) as error:
        text = _redact(f"{type(error).__name__}: {error}", secrets)[:300]
        raise StorageUnavailable(f"storage provider {block.provider!r} refused: {text}") from None


def _accepts_state_dir(open_method) -> bool:
    try:
        return "state_dir" in inspect.signature(open_method).parameters
    except (TypeError, ValueError):
        return False


def storage_root(state_dir: Path, config) -> Path | None:
    """The local working root a provider keeps files under, without opening it (no secret
    is read): the ``working_root`` classmethod when the provider has one, else data_root."""
    block = getattr(config, "storage", None)
    if block is None:
        return Path(config.data_root)
    try:
        cls = provider_class(block.provider)
        settings = provider_settings(cls, block.settings)
    except StorageUnavailable:
        return Path(config.data_root)
    working = getattr(cls, "working_root", None)
    if working is None:
        return Path(config.data_root)
    return Path(working(data_root=Path(config.data_root), settings=settings))


def describe_storage(state_dir: Path, config) -> dict[str, Any]:
    """Read-only listing: every discovered provider's manifest and which one is active.
    Never a secret value, endpoint, bucket or account; secret *names* only."""
    active = DEFAULT_STORAGE_PROVIDER
    if config is not None and getattr(config, "storage", None) is not None:
        active = config.storage.provider
    providers = []
    for item in discover_storage_providers():
        entry: dict[str, Any] = {
            "provider_id": item.provider_id,
            "installed": True,
            "broken": item.error,
            "active": item.provider_id == active,
        }
        if item.provider is not None:
            manifest = item.provider.manifest
            entry.update(manifest.to_json(), manifest_digest=manifest.digest)
        providers.append(entry)
    if active not in {item["provider_id"] for item in providers}:
        providers.append(
            {"provider_id": active, "installed": False, "broken": "not installed", "active": True}
        )
    configured = []
    if config is not None and getattr(config, "storage", None) is not None:
        configured = sorted(config.storage.secrets)
    return {
        "configured": config is not None,
        "active_provider": active,
        "configured_secret_names": configured,
        "providers": providers,
    }
