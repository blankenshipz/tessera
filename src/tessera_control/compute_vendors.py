"""Compute vendor adapters: vocabulary, contract, registry and operator file.

A **compute provider** (``campaign_providers``) is what a campaign stage names. A **compute
vendor** is one level below it: an adapter for the API of a company that rents GPUs. This
module holds only the vendor level. It imports no vendor adapter and no HTTP client; adapters
are loaded by id when something asks for one.

Nothing here is reachable from a campaign. An operator opts in with an owner-only file (schema
``tessera.compute-vendors.v1``) that is never read implicitly, and every entry in it is
disabled until ``enabled`` says otherwise.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import UTC, datetime
from importlib.metadata import entry_points
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Literal,
    Protocol,
    get_args,
    runtime_checkable,
)

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .store import Conflict, canonical_digest

if TYPE_CHECKING:
    from .compute_vendor_http import VendorHttpRequest, VendorHttpTransport
    from .compute_vendor_money import CapDecision
    from .compute_vendor_secrets import VendorCredential

VENDOR_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
ATTEMPT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
WORKLOAD_NAME_PREFIX = "tsr-"
IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/:-]{0,254}@sha256:[0-9a-f]{64}$")
# Accepted only when the vendor entry sets ``allow_unpinned_image``.
UNPINNED_IMAGE_RE = re.compile(
    r"^[a-z0-9][a-z0-9._/-]{0,254}(:[0-9]{1,5}/[a-z0-9][a-z0-9._/-]{0,254})?"
    r"(:[A-Za-z0-9_][A-Za-z0-9._-]{0,127})?$"
)
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
STATE_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
ORIGIN_RE = re.compile(r"^https://[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")
MAX_ENV_VARS = 64
MAX_ENV_VALUE_BYTES = 8192
MAX_COMMAND_PARTS = 256
MAX_COMMAND_BYTES = 65536
MIN_RUNTIME_SECONDS = 60
MAX_RUNTIME_SECONDS = 7 * 86400

LifecycleState = Literal[
    "pending",
    "provisioning",
    "running",
    "stopping",
    "exited",
    "failed",
    "interrupted",
    "terminated",
    "unknown",
]
ACTIVE_STATES = frozenset({"pending", "provisioning", "running", "stopping"})
TerminationReason = Literal[
    "completed",
    "nonzero_exit",
    "stopped",
    "deadline",
    "interrupted",
    "vendor_failure",
    "unknown",
]
Pricing = Literal["on_demand", "spot"]
Availability = Literal["available", "limited", "unavailable", "unknown"]
# ``vendor_managed``: the vendor picks and runs the hosts and does not say whose they are.
HostTrust = Literal[
    "vendor_datacenter", "verified_datacenter", "vendor_managed", "community", "unknown"
]
GpuTier = Literal[
    "vram_8",
    "vram_12",
    "vram_16",
    "vram_24",
    "vram_32",
    "vram_48",
    "vram_80",
    "vram_96_plus",
]
DeadlineEnforcement = Literal["vendor_native", "caller_watchdog"]
EvidenceClass = Literal["live", "dry_run", "synthetic"]

GPU_TIER_FLOOR_GB: Mapping[str, int] = MappingProxyType(
    {
        "vram_8": 8,
        "vram_12": 12,
        "vram_16": 16,
        "vram_24": 24,
        "vram_32": 32,
        "vram_48": 48,
        "vram_80": 80,
        "vram_96_plus": 96,
    }
)

# The capability vocabulary a manifest may declare. Unknown words are refused, so an adapter
# cannot claim something the rest of Tessera does not understand.
CAPABILITIES = frozenset(
    {
        "launch",
        "observe",
        "stop",
        "cleanup",
        "catalog",
        "quote",
        "idempotency_key",  # the vendor replays a create by key
        "native_deadline",  # the vendor stops the workload at an absolute time
        "exit_code",  # the vendor reports the container's exit code
        "billed_cost",  # the vendor reports billed amounts per workload
        "spot_catalog",
        "spot_launch",
    }
)
REQUIRED_CAPABILITIES = frozenset({"launch", "observe", "stop", "cleanup", "catalog", "quote"})


class VendorUnavailable(Conflict):
    """A vendor cannot be opened (fixed text, never a path, variable name or secret)."""

    def __init__(self, text: str):
        super().__init__(f"compute_vendor_unavailable: {text}")


# -- small shared helpers ----------------------------------------------------------------------


def tier_for_vram(vram_gb: int) -> GpuTier | None:
    """The largest VRAM band at or below ``vram_gb``; None below 8 GB."""
    found = None
    for tier, floor in GPU_TIER_FLOOR_GB.items():
        if vram_gb >= floor:
            found = tier
    return found  # type: ignore[return-value]


def utc_text(moment: datetime) -> str:
    """UTC, second precision: ``YYYY-MM-DDTHH:MM:SSZ``."""
    if moment.tzinfo is None:
        raise ValueError("an aware datetime is required")
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(value: Any) -> datetime | None:
    """An RFC 3339 timestamp as an aware UTC datetime, or None when it is not one."""
    if not isinstance(value, str) or not 10 <= len(value) <= 40:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return None if parsed.tzinfo is None else parsed.astimezone(UTC)


def _require(condition: Any, text: str) -> None:
    if not condition:
        raise ValueError(text)


def _is_int(value: Any, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _one_of(value: Any, literal: Any, name: str) -> None:
    _require(value in get_args(literal), f"unknown {name}")


def _utc_field(value: Any, name: str) -> None:
    _require(parse_utc(value) is not None, f"{name} must be a UTC timestamp")


def _json_value(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        to_json = getattr(value, "to_json", None)
        if callable(to_json):
            return to_json()
        return {f.name: _json_value(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (frozenset, set)):
        return sorted(_json_value(item) for item in value)
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


class _Json:
    """``to_json()`` for the plain contract records (none of them holds a secret)."""

    def to_json(self) -> dict[str, Any]:
        return {f.name: _json_value(getattr(self, f.name)) for f in fields(self)}  # type: ignore[arg-type]


# -- what to launch ----------------------------------------------------------------------------


@dataclass(frozen=True)
class ResourceProfile(_Json):
    """The hardware a launch asks for: one exact vendor GPU type, or a VRAM tier."""

    gpu_count: int = 1
    vendor_gpu_id: str | None = None
    tier: GpuTier | None = None
    min_vcpus: int | None = None
    min_memory_gb: int | None = None
    disk_gb: int = 20
    pricing: Pricing = "on_demand"
    regions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require(_is_int(self.gpu_count, 1, 8), "gpu_count must be 1 to 8")
        _require(
            (self.vendor_gpu_id is None) != (self.tier is None),
            "exactly one of vendor_gpu_id and tier is required",
        )
        if self.vendor_gpu_id is not None:
            _check_text(self.vendor_gpu_id, "vendor_gpu_id", 128)
        if self.tier is not None:
            _one_of(self.tier, GpuTier, "GPU tier")
        for name in ("min_vcpus", "min_memory_gb"):
            value = getattr(self, name)
            _require(value is None or _is_int(value, 1, 4096), f"{name} must be 1 to 4096")
        _require(_is_int(self.disk_gb, 1, 2000), "disk_gb must be 1 to 2000")
        _one_of(self.pricing, Pricing, "pricing")
        object.__setattr__(self, "regions", _regions(self.regions))


def _check_text(value: Any, name: str, limit: int) -> None:
    _require(
        isinstance(value, str) and 0 < len(value) <= limit and value.isprintable(),
        f"{name} must be 1 to {limit} printable characters",
    )


def _regions(value: Any) -> tuple[str, ...]:
    _require(isinstance(value, (list, tuple)), "regions must be a list")
    found = tuple(value)
    _require(len(found) <= 16, "at most 16 regions")
    for region in found:
        _require(
            isinstance(region, str) and re.fullmatch(r"[A-Za-z0-9-]{2,32}", region),
            "a region must be a vendor region id or a country code",
        )
    return found


@dataclass(frozen=True, repr=False)
class LaunchSpec:
    """What to run. Every environment value is treated as secret: none is ever printed."""

    image: str
    profile: ResourceProfile
    max_runtime_seconds: int
    entrypoint: tuple[str, ...] = ()
    command: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    secret_env_names: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        _require(
            isinstance(self.image, str)
            and (IMAGE_RE.fullmatch(self.image) or UNPINNED_IMAGE_RE.fullmatch(self.image)),
            "image must be an image reference",
        )
        _require(isinstance(self.profile, ResourceProfile), "profile must be a ResourceProfile")
        _require(
            _is_int(self.max_runtime_seconds, MIN_RUNTIME_SECONDS, MAX_RUNTIME_SECONDS),
            f"max_runtime_seconds must be {MIN_RUNTIME_SECONDS} to {MAX_RUNTIME_SECONDS}",
        )
        for name in ("entrypoint", "command"):
            parts = getattr(self, name)
            _require(isinstance(parts, (list, tuple)), f"{name} must be a list")
            _require(
                len(parts) <= MAX_COMMAND_PARTS
                and all(isinstance(part, str) and "\0" not in part for part in parts)
                and sum(len(part.encode()) for part in parts) <= MAX_COMMAND_BYTES,
                f"{name} is not a bounded list of strings",
            )
            object.__setattr__(self, name, tuple(parts))
        _require(isinstance(self.env, Mapping), "env must be a mapping")
        env = dict(self.env)
        _require(len(env) <= MAX_ENV_VARS, f"at most {MAX_ENV_VARS} environment variables")
        for key, value in env.items():
            _require(
                isinstance(key, str) and ENV_NAME_RE.fullmatch(key),
                "an environment variable name is invalid",
            )
            _require(
                isinstance(value, str)
                and "\0" not in value
                and len(value.encode()) <= MAX_ENV_VALUE_BYTES,
                "an environment variable value is invalid",
            )
        object.__setattr__(self, "env", MappingProxyType(env))
        names = frozenset(self.secret_env_names)
        _require(names <= set(env), "secret_env_names must be a subset of env")
        object.__setattr__(self, "secret_env_names", names)

    @property
    def image_pinned(self) -> bool:
        return IMAGE_RE.fullmatch(self.image) is not None

    def to_public_json(self) -> dict[str, Any]:
        encoded = json.dumps(dict(self.env), sort_keys=True, separators=(",", ":"))
        return {
            "image": self.image,
            "entrypoint": list(self.entrypoint),
            "command": list(self.command),
            "env_names": sorted(self.env),
            "env_sha256": hashlib.sha256(encoded.encode()).hexdigest(),
            "secret_env_names": sorted(self.secret_env_names),
            "profile": self.profile.to_json(),
            "max_runtime_seconds": self.max_runtime_seconds,
        }

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_public_json())

    def __repr__(self) -> str:
        return f"LaunchSpec({json.dumps(self.to_public_json(), sort_keys=True)})"


@dataclass(frozen=True)
class LaunchBinding(_Json):
    """One launch of one attempt. The caller keeps it and replays it unchanged on a retry."""

    vendor_id: str
    attempt_ref: str
    launch_ordinal: int
    token: str
    workload_name: str
    spec_digest: str
    bound_at: str
    deadline_at: str

    def __post_init__(self) -> None:
        _require(VENDOR_ID_RE.fullmatch(self.vendor_id), "vendor_id is invalid")
        _require(ATTEMPT_REF_RE.fullmatch(self.attempt_ref), "attempt_ref is invalid")
        _require(_is_int(self.launch_ordinal, 0, 10**6), "launch_ordinal is invalid")
        _require(TOKEN_RE.fullmatch(self.token), "token is invalid")
        _require(self.workload_name == WORKLOAD_NAME_PREFIX + self.token, "workload_name differs")
        _require(re.fullmatch(r"[0-9a-f]{64}", self.spec_digest), "spec_digest is invalid")
        for name in ("bound_at", "deadline_at"):
            value = getattr(self, name)
            _utc_field(value, name)
            _require(utc_text(parse_utc(value)) == value, f"{name} must be UTC to the second")
        _require(self.deadline_at > self.bound_at, "deadline_at must follow bound_at")

    @property
    def deadline(self) -> datetime:
        return parse_utc(self.deadline_at)  # type: ignore[return-value]


# -- what a vendor reports ---------------------------------------------------------------------


@dataclass(frozen=True)
class GpuOffer(_Json):
    vendor_id: str
    offer_id: str
    vendor_gpu_id: str
    display_name: str
    tier: GpuTier
    vram_gb: int
    gpu_count: int
    vcpus: int | None
    memory_gb: int | None
    region: str | None
    pricing: Pricing
    availability: Availability
    host_trust: HostTrust
    hourly_rate_usd: str | None  # the whole offer (all GPUs); None means not published
    rate_basis: str
    observed_at: str

    def __post_init__(self) -> None:
        _one_of(self.tier, GpuTier, "GPU tier")
        _one_of(self.pricing, Pricing, "pricing")
        _one_of(self.availability, Availability, "availability")
        _one_of(self.host_trust, HostTrust, "host trust")
        _check_rate(self.hourly_rate_usd)
        _require(STATE_TOKEN_RE.fullmatch(self.rate_basis), "rate_basis is invalid")


def _check_rate(value: Any) -> None:
    _require(
        value is None
        or (isinstance(value, str) and re.fullmatch(r"(0|[1-9][0-9]*)(\.[0-9]+)?", value)),
        "a rate must be a decimal string or None",
    )


@dataclass(frozen=True)
class CatalogQuery(_Json):
    tier: GpuTier | None = None
    vendor_gpu_id: str | None = None
    gpu_count: int = 1
    pricing: Pricing | None = None
    regions: tuple[str, ...] = ()
    disk_gb: int = 20
    limit: int = 50

    def __post_init__(self) -> None:
        if self.tier is not None:
            _one_of(self.tier, GpuTier, "GPU tier")
        if self.vendor_gpu_id is not None:
            _check_text(self.vendor_gpu_id, "vendor_gpu_id", 128)
        _require(_is_int(self.gpu_count, 1, 8), "gpu_count must be 1 to 8")
        if self.pricing is not None:
            _one_of(self.pricing, Pricing, "pricing")
        object.__setattr__(self, "regions", _regions(self.regions))
        _require(_is_int(self.disk_gb, 1, 2000), "disk_gb must be 1 to 2000")
        _require(_is_int(self.limit, 1, 200), "limit must be 1 to 200")


@dataclass(frozen=True)
class Quote(_Json):
    """What a launch may cost at most. ``max_exposure_cents`` None means it is not known, and
    the cap gate refuses it."""

    vendor_id: str
    spec_digest: str
    token: str
    offer_id: str | None
    vendor_gpu_id: str
    gpu_count: int
    pricing: Pricing
    hourly_rate_usd: str | None
    rate_basis: str
    billed_seconds_bound: int
    compute_cents: int | None
    storage_cents: int | None
    reserve_cents: int
    max_exposure_cents: int | None
    unmetered: tuple[str, ...]
    deadline_enforcement: DeadlineEnforcement
    observed_at: str
    valid_seconds: int = 120

    def __post_init__(self) -> None:
        _check_rate(self.hourly_rate_usd)
        _one_of(self.pricing, Pricing, "pricing")
        _one_of(self.deadline_enforcement, DeadlineEnforcement, "deadline enforcement")
        _utc_field(self.observed_at, "observed_at")
        _require(_is_int(self.valid_seconds, 1, 3600), "valid_seconds must be 1 to 3600")

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_json())


@dataclass(frozen=True)
class Termination(_Json):
    reason: TerminationReason
    exit_code: int | None = None

    def __post_init__(self) -> None:
        _one_of(self.reason, TerminationReason, "termination reason")
        _require(
            self.exit_code is None or type(self.exit_code) is int, "exit_code must be an integer"
        )


@dataclass(frozen=True)
class CostObservation(_Json):
    hourly_rate_usd: str | None
    runtime_seconds: int | None
    estimated_cents: int | None  # ceil(rate x runtime): an estimate, never a bill
    billed_cents: int | None  # only from a vendor billing read
    basis: Literal["rate_times_runtime_estimate", "vendor_billed", "unknown"]
    final: bool
    billing_active: bool | None

    def __post_init__(self) -> None:
        _check_rate(self.hourly_rate_usd)
        _require(
            self.basis in ("rate_times_runtime_estimate", "vendor_billed", "unknown"),
            "unknown cost basis",
        )
        _require(
            not self.final or (self.basis == "vendor_billed" and self.billed_cents is not None),
            "only a vendor-billed cost can be final",
        )


@dataclass(frozen=True)
class WorkloadObservation(_Json):
    vendor_id: str
    external_id: str
    workload_name: str | None
    state: LifecycleState
    vendor_state: str
    termination: Termination | None
    cost: CostObservation
    started_at: str | None
    observed_at: str
    deadline_at: str | None
    raw_status: Mapping[str, str | int | float | bool | None]
    raw_digest: str

    def __post_init__(self) -> None:
        _one_of(self.state, LifecycleState, "lifecycle state")
        _require(STATE_TOKEN_RE.fullmatch(self.vendor_state), "vendor_state is not a closed token")
        object.__setattr__(self, "raw_status", MappingProxyType(dict(self.raw_status)))


@dataclass(frozen=True)
class LaunchResult(_Json):
    """``created`` False means an existing workload was found by name; then ``quote`` is None,
    because nothing was priced."""

    binding: LaunchBinding
    external_id: str
    created: bool
    observation: WorkloadObservation
    quote: Quote | None


@dataclass(frozen=True)
class StopResult(_Json):
    external_id: str
    state: LifecycleState
    basis: Literal["stopped", "already_stopped", "absent"]
    observation: WorkloadObservation | None = None


@dataclass(frozen=True)
class CleanupResult(_Json):
    external_ids: tuple[str, ...]
    settled: bool
    basis: Literal["deleted", "already_absent", "never_created"]
    reads: tuple[str, ...] = ()


# -- the adapter contract ----------------------------------------------------------------------


@dataclass(frozen=True)
class VendorManifest:
    vendor_id: str
    adapter_version: str
    summary: str
    api_origin: str
    settings_model: type[BaseModel] | None
    capabilities: frozenset[str]
    host_trust: HostTrust  # the best trust level the adapter can select
    deadline_enforcement: DeadlineEnforcement
    stop_margin_seconds: int  # billed seconds assumed between a stop and its effect

    def __post_init__(self) -> None:
        _require(VENDOR_ID_RE.fullmatch(self.vendor_id), "vendor_id is invalid")
        _require(ORIGIN_RE.fullmatch(self.api_origin), "api_origin must be a bare https origin")
        capabilities = frozenset(self.capabilities)
        unknown = capabilities - CAPABILITIES
        _require(not unknown, "unknown vendor capabilities: " + ", ".join(sorted(unknown)))
        missing = REQUIRED_CAPABILITIES - capabilities
        _require(not missing, "missing vendor capabilities: " + ", ".join(sorted(missing)))
        object.__setattr__(self, "capabilities", capabilities)
        _one_of(self.host_trust, HostTrust, "host trust")
        _one_of(self.deadline_enforcement, DeadlineEnforcement, "deadline enforcement")
        _require(
            ("native_deadline" in capabilities) == (self.deadline_enforcement == "vendor_native"),
            "native_deadline and vendor_native go together",
        )
        _require(_is_int(self.stop_margin_seconds, 0, 86400), "stop_margin_seconds is invalid")

    def to_json(self) -> dict[str, Any]:
        model = self.settings_model
        return {
            "vendor_id": self.vendor_id,
            "adapter_version": self.adapter_version,
            "summary": self.summary,
            "api_origin": self.api_origin,
            "config_schema": None if model is None else model.model_json_schema(),
            "capabilities": sorted(self.capabilities),
            "host_trust": self.host_trust,
            "deadline_enforcement": self.deadline_enforcement,
            "stop_margin_seconds": self.stop_margin_seconds,
        }

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_json())


@runtime_checkable
class ComputeVendorAdapter(Protocol):
    """What a vendor module implements. Only ``compute_vendor_ops`` calls these methods.

    An adapter never retries, never sleeps and raises ``ComputeVendorError`` only. ``launch``
    refuses without a matching, unexpired ``CapDecision``, so calling it directly does not
    get round the cap gate."""

    manifest: ClassVar[VendorManifest]
    evidence_class: EvidenceClass

    @classmethod
    def open(
        cls,
        *,
        settings: BaseModel | None,
        credential: VendorCredential,
        transport: VendorHttpTransport,
        limits: OperatorLimits,
        clock: Callable[[], datetime],
    ) -> ComputeVendorAdapter: ...

    def check_credential(self) -> None: ...

    def catalog(self, query: CatalogQuery) -> tuple[GpuOffer, ...]: ...

    def quote(self, spec: LaunchSpec, binding: LaunchBinding) -> Quote: ...

    def find(self, workload_name: str) -> tuple[WorkloadObservation, ...]: ...

    def launch(
        self, spec: LaunchSpec, binding: LaunchBinding, quote: Quote, decision: CapDecision
    ) -> LaunchResult: ...

    def build_launch_request(
        self, spec: LaunchSpec, binding: LaunchBinding, quote: Quote
    ) -> VendorHttpRequest: ...

    def observe(self, external_id: str) -> WorkloadObservation: ...

    def stop(self, external_id: str) -> StopResult: ...

    def cleanup(self, external_id: str) -> CleanupResult: ...

    def confirm_settled(self, external_id: str, workload_name: str) -> CleanupResult: ...


# ``billed_cost(external_id, started_at, ended_at) -> CostObservation`` is required only with
# the ``billed_cost`` capability.
ADAPTER_METHODS = (
    "open",
    "check_credential",
    "catalog",
    "quote",
    "find",
    "launch",
    "build_launch_request",
    "observe",
    "stop",
    "cleanup",
    "confirm_settled",
)


# -- operator file -----------------------------------------------------------------------------

VENDORS_FILE_SCHEMA = "tessera.compute-vendors.v1"
# Settings that only look like secrets: these are the names of public keys at the vendor.
NOT_SECRET_SETTINGS = frozenset({"ssh_key_names"})
MAX_VENDORS_FILE_BYTES = 262144


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class CredentialRef(_Strict):
    """Where one vendor's key lives: exactly one named source, never discovered."""

    source: Literal["file", "systemd", "env"]
    path: str | None = None
    name: str | None = None

    @model_validator(mode="after")
    def valid(self) -> CredentialRef:
        if self.source == "file":
            if self.name is not None or not (self.path or "").startswith("/"):
                raise ValueError("a file credential takes one absolute path")
            return self
        pattern = (
            r"[a-z][a-z0-9-]{0,63}"
            if self.source == "systemd"
            else r"TESSERA_COMPUTE_[A-Z][A-Z0-9_]{0,63}"
        )
        if self.path is not None or not re.fullmatch(pattern, self.name or ""):
            raise ValueError(f"a {self.source} credential takes one valid name")
        return self


class OperatorLimits(_Strict):
    """The operator's own ceilings. They bind on top of whatever cap a caller supplies."""

    max_hourly_rate_cents: Annotated[int, Field(strict=True, ge=1, le=100_000)]
    max_launch_cents: Annotated[int, Field(strict=True, ge=1, le=10_000_000)]
    max_runtime_seconds: Annotated[
        int, Field(strict=True, ge=MIN_RUNTIME_SECONDS, le=MAX_RUNTIME_SECONDS)
    ]
    # Added to every quote; the only cover for charges the hourly rate does not include.
    reserve_cents: Annotated[int, Field(strict=True, ge=0, le=10_000_000)] = 0
    allow_caller_watchdog_deadline: Annotated[bool, Field(strict=True)] = False
    allow_unpinned_image: Annotated[bool, Field(strict=True)] = False


class VendorEntry(_Strict):
    vendor: Annotated[str, Field(pattern=VENDOR_ID_RE.pattern)]
    enabled: Annotated[bool, Field(strict=True)] = False
    credential: CredentialRef
    limits: OperatorLimits
    settings: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def no_secret_settings(self) -> VendorEntry:
        from .connector_kit import secret_like

        if any(secret_like(name) for name in set(self.settings) - NOT_SECRET_SETTINGS):
            raise ValueError("a settings key looks like a secret; use credential")
        return self


class VendorsFile(_Strict):
    schema_: Annotated[str, Field(alias="schema")]
    vendors: Annotated[list[VendorEntry], Field(min_length=1, max_length=16)]

    @model_validator(mode="after")
    def valid(self) -> VendorsFile:
        if self.schema_ != VENDORS_FILE_SCHEMA:
            raise ValueError(f"schema must be {VENDORS_FILE_SCHEMA}")
        if len({entry.vendor for entry in self.vendors}) != len(self.vendors):
            raise ValueError("vendor ids must be unique")
        return self

    def entry(self, vendor_id: str) -> VendorEntry:
        for entry in self.vendors:
            if entry.vendor == vendor_id:
                return entry
        raise VendorUnavailable("the vendor is not configured")


def load_vendors_file(path: Any) -> dict[str, Any]:
    """Read an owner-only (0600, single-link, no symlink) compute vendors file."""
    from .salad_live_check import _private_bytes
    from .salad_workload_jwt import strict_json

    try:
        document = strict_json(_private_bytes(path, MAX_VENDORS_FILE_BYTES))
    except (OSError, ValueError, RecursionError):
        document = None
    if not isinstance(document, dict) or document.get("schema") != VENDORS_FILE_SCHEMA:
        raise ValueError(
            "Compute vendors must be an owner-only (0600) absolute JSON file holding "
            f"a {VENDORS_FILE_SCHEMA} document."
        )
    return document


def parse_vendors(document: Mapping[str, Any]) -> VendorsFile:
    """Validate the document. A refusal names the field, never the value it holds."""
    problem = None
    try:
        return VendorsFile.model_validate(dict(document))
    except ValidationError as error:
        problem = _first_location(error)
    raise ValueError(f"Compute vendors file is invalid at {problem}.")


def _first_location(error: ValidationError) -> str:
    # An unknown key is operator text and could be a misplaced secret: name its parent only.
    first = error.errors(include_input=False)[0]
    where = [str(part) for part in first.get("loc", ())]
    if first.get("type") == "extra_forbidden" and where:
        where = [*where[:-1], "(unknown key)"]
    return ".".join(where) or "the document"


# -- registry ----------------------------------------------------------------------------------

VENDOR_ENTRY_POINT_GROUP = "tessera.compute_vendors"
# Each built-in module exposes ``ADAPTER``, its adapter class.
BUILTIN_VENDOR_MODULES = {
    "runpod": "tessera_control.compute_vendor_runpod",
    "vast": "tessera_control.compute_vendor_vast",
    "modal": "tessera_control.compute_vendor_modal",
    "lambda": "tessera_control.compute_vendor_lambda",
}


@dataclass(frozen=True)
class DiscoveredVendor:
    vendor_id: str
    adapter: type | None
    error: str | None = None


def _entry_points(group: str):
    return entry_points(group=group)


def validate_adapter_class(loaded: Any) -> type:
    """The class if it satisfies the contract's shape, else TypeError."""
    manifest = getattr(loaded, "manifest", None)
    if not isinstance(loaded, type) or not isinstance(manifest, VendorManifest):
        raise TypeError("not a compute vendor adapter")
    methods = ADAPTER_METHODS
    if "billed_cost" in manifest.capabilities:
        methods = (*methods, "billed_cost")
    missing = [name for name in methods if not callable(getattr(loaded, name, None))]
    if missing:
        raise TypeError("compute vendor adapter lacks " + ", ".join(missing))
    return loaded


def discover_vendors() -> tuple[DiscoveredVendor, ...]:
    """Built-in and installed adapters, by id. One that fails to load is listed with the
    error's type name only; it never breaks discovery and never shadows a built-in."""
    found: dict[str, DiscoveredVendor] = {}
    for vendor_id, module in BUILTIN_VENDOR_MODULES.items():
        found[vendor_id] = _discover(
            vendor_id, lambda module=module: importlib.import_module(module).ADAPTER
        )
    for entry in sorted(_entry_points(VENDOR_ENTRY_POINT_GROUP), key=lambda e: e.name):
        if entry.name not in found:
            found[entry.name] = _discover(entry.name, entry.load)
    return tuple(found[vendor_id] for vendor_id in sorted(found))


def _discover(vendor_id: str, load: Callable[[], Any]) -> DiscoveredVendor:
    try:
        adapter = validate_adapter_class(load())
        if adapter.manifest.vendor_id != vendor_id:  # type: ignore[attr-defined]
            raise TypeError("the registered name differs from the manifest vendor_id")
        return DiscoveredVendor(vendor_id, adapter)
    except Exception as failure:  # noqa: BLE001 - a broken plugin must not break discovery
        return DiscoveredVendor(vendor_id, None, type(failure).__name__)


def vendor_class(vendor_id: str) -> type:
    for item in discover_vendors():
        if item.vendor_id == vendor_id:
            if item.adapter is None:
                raise VendorUnavailable("the vendor adapter failed to load")
            return item.adapter
    raise VendorUnavailable("the vendor adapter is not installed")


def vendor_settings(adapter: type, settings: Mapping[str, Any]) -> BaseModel | None:
    model = adapter.manifest.settings_model  # type: ignore[attr-defined]
    if model is None:
        if settings:
            raise VendorUnavailable("the vendor takes no settings")
        return None
    problem = None
    try:
        return model.model_validate(dict(settings))
    except ValidationError as error:
        problem = _first_location(error)
    raise VendorUnavailable(f"vendor settings are invalid at {problem}")


def open_vendor(
    entry: VendorEntry,
    *,
    transport: VendorHttpTransport | None = None,
    environ: Mapping[str, str] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> ComputeVendorAdapter:
    """Open one enabled entry: settings first, then its credential, then the adapter."""
    if not entry.enabled:
        raise VendorUnavailable("the vendor is not enabled")
    adapter = vendor_class(entry.vendor)
    settings = vendor_settings(adapter, entry.settings)
    from .compute_vendor_http import HttpxVendorTransport
    from .compute_vendor_secrets import resolve_credential

    credential = resolve_credential(entry.credential, environ=environ)
    if transport is None and getattr(adapter, "uses_http_transport", True):
        transport = HttpxVendorTransport(adapter.manifest.api_origin)  # type: ignore[attr-defined]
    return adapter.open(  # type: ignore[attr-defined]
        settings=settings,
        credential=credential,
        transport=transport,
        limits=entry.limits,
        clock=clock or (lambda: datetime.now(UTC)),
    )


def describe_vendors(document: Mapping[str, Any] | None) -> dict[str, Any]:
    """Every discovered adapter's manifest and which are configured. Reads no credential;
    of a credential it returns the source kind only, never a path, variable name or value."""
    entries = {} if document is None else {e.vendor: e for e in parse_vendors(document).vendors}
    listed = []
    for item in discover_vendors():
        entry = entries.pop(item.vendor_id, None)
        row: dict[str, Any] = {"vendor_id": item.vendor_id, "installed": True, "broken": item.error}
        if item.adapter is not None:
            manifest = item.adapter.manifest  # type: ignore[attr-defined]
            row.update(manifest.to_json(), manifest_digest=manifest.digest)
        listed.append(row | _configured(entry))
    for vendor_id in sorted(entries):
        row = {"vendor_id": vendor_id, "installed": False, "broken": "not installed"}
        listed.append(row | _configured(entries[vendor_id]))
    return {"configured": document is not None, "vendors": listed}


def _configured(entry: VendorEntry | None) -> dict[str, Any]:
    return {
        "configured": entry is not None,
        "enabled": entry is not None and entry.enabled,
        "credential_source": None if entry is None else entry.credential.source,
        "limits": None if entry is None else entry.limits.model_dump(),
    }
