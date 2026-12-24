"""Modal adapter: one GPU Sandbox per launch, through the vendor's optional Python SDK.

Modal has no public REST API and no price API. The SDK sits behind ``ModalClient``, five calls
that take and return plain mappings, and is imported only when an adapter is opened without
another client. Prices come from the vendor's published list, copied below, or from the
operator. The vendor enforces the deadline itself through the Sandbox timeout and reports the
exit code.

The vendor does not report what a Sandbox costs either. The quoted rate is stored as a tag and
read back, so the rate check after a create proves that the Sandbox carries the launch that was
quoted, not that the vendor charges that rate.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import math
import os
import re
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Annotated, Any, ClassVar, Protocol, TypeVar

from pydantic import Field, StringConstraints, field_validator

from .compute_vendor_errors import (
    ComputeVendorError,
    ErrorKind,
    VendorTransportError,
    classify_http,
    classify_transport,
    closed_code,
    malformed_response,
    redact,
    scrub,
)
from .compute_vendor_http import VendorHttpRequest, VendorHttpTransport, allowlist
from .compute_vendor_money import (
    CapDecision,
    build_quote,
    cents_ceil,
    check_decision,
    parse_rate_usd,
    rate_text,
    require_launchable,
    verify_launched_rate,
)
from .compute_vendor_secrets import VendorCredential
from .compute_vendors import (
    CatalogQuery,
    CleanupResult,
    CostObservation,
    EvidenceClass,
    GpuOffer,
    LaunchBinding,
    LaunchResult,
    LaunchSpec,
    LifecycleState,
    OperatorLimits,
    Quote,
    StopResult,
    Termination,
    VendorManifest,
    VendorUnavailable,
    WorkloadObservation,
    _Strict,
    parse_utc,
    tier_for_vram,
    utc_text,
)
from .connector_kit import HTTP_CLIENT_LOGGERS, redacted_http_logs

VENDOR_ID = "modal"
API_ORIGIN = "https://api.modal.com"
SANDBOX_ID_RE = re.compile(r"^s[bx]-[A-Za-z0-9_-]{1,64}$")
MAX_TIMEOUT_SECONDS = 86400  # the vendor's limit for one Sandbox
MAX_DISK_GB = 512  # every Sandbox has this much; a size cannot be asked for
# A filter on a logger does not see the records of its children, so each one is named.
SDK_LOGGERS = (
    *HTTP_CLIENT_LOGGERS,
    *("modal", "modal-client", "modal.client", "modal.sandbox", "modal._grpc_client"),
    *("grpclib", "grpclib.protocol", "grpclib.client", "grpclib.stream"),
    *("grpclib.metadata", "grpclib.events"),
    *("hpack", "hpack.hpack", "hpack.table"),
)
_SDK_LOGGER_ROOTS = ("modal", "modal-client", "grpclib", "hpack")

# USD per GPU-hour and GB per GPU. Source: the vendor's pricing page as read in December 2026,
# which lists prices per second; these are those prices times 3600.
PUBLISHED_GPUS: Mapping[str, tuple[Decimal, int]] = MappingProxyType(
    {
        "T4": (Decimal("0.54"), 16),
        "L4": (Decimal("0.7416"), 24),
        "A10": (Decimal("0.99"), 24),
        "L40S": (Decimal("1.9908"), 48),
        "A100-40GB": (Decimal("2.1888"), 40),
        "A100-80GB": (Decimal("2.6892"), 80),
        "RTX-PRO-6000": (Decimal("3.3912"), 96),
        "H100": (Decimal("4.2912"), 80),
        "H200": (Decimal("4.9896"), 141),
        "B200": (Decimal("7.4916"), 180),
    }
)
GPU_ALIASES = MappingProxyType({"A10G": "A10"})
MAX_GPUS = MappingProxyType({"A10": 4})  # 8 for every other type
# A plain ``H100`` may be given a larger GPU; the mark asks for exactly this one.
EXACT_GPU = MappingProxyType({"H100": "H100!"})
# CPU and memory are billed on top of the GPU, at the Sandbox prices of the same page. Whether
# a GPU Sandbox pays these or the lower Function prices is not stated: these are the higher.
CPU_USD_PER_CORE_HOUR = Decimal("0.141912")
MEMORY_USD_PER_GIB_HOUR = Decimal("0.024012")
# Choosing a region multiplies every price.
ANY_REGION = "auto"
BROAD_REGIONS = frozenset({"us", "eu", "ap"})
NARROW_REGIONS = frozenset(
    {
        *("us-east", "us-central", "us-south", "us-west", "eu-west", "eu-north", "eu-south"),
        *("ap-northeast", "ap-southeast", "ap-south", "jp", "kr", "au", "in"),
        *("uk", "ca", "me", "sa", "af", "mx"),
    }
)
BROAD_MULTIPLIER = Decimal("1.15")
NARROW_MULTIPLIER = Decimal("1.75")
PUBLISHED_BASIS = "published_list"
OPERATOR_BASIS = "operator_rate_table"

# Tag values may hold only letters, digits, dashes, periods and underscores.
TAG_NAME = "tessera-workload"
TAG_RATE = "tessera-rate-usd-per-hour"
TAG_CREATED = "tessera-created"
TAG_DEADLINE = "tessera-deadline"
_TAG_TIME = "%Y%m%dT%H%M%SZ"

RAW_STATUS_FIELDS = (
    "sandbox_id",
    "name",
    "state",
    "termination_reason",
    "exit_code",
    "created_at",
    "finished_at",
    "deadline_at",
    "hourly_rate_usd",
)
_ACTIVE: dict[str, LifecycleState] = {
    "pending": "provisioning",
    "created": "provisioning",
    "creating": "provisioning",
    "scheduled": "provisioning",
    "provisioning": "provisioning",
    "starting": "provisioning",
    "ready": "running",
    "running": "running",
    "stopping": "stopping",
    "terminating": "stopping",
}
_FINISHED = frozenset({"exited", "completed", "terminated"})
_FAILED = frozenset({"failed", "error"})
_ENDED = frozenset({"exited", "failed", "interrupted", "terminated"})
_STOP_REASONS = frozenset({"user_terminated", "app_stopped", "idle_timeout"})
_FAILURE_REASONS = frozenset(
    {
        "start_failed",
        "memory_contention",
        "memory_thrashing",
        "memory_limit",
        "platform_error",
        "security_policy",
        "spend_limit",
        "scheduling_timeout",
    }
)

T = TypeVar("T")


# -- the facade --------------------------------------------------------------------------------


class ModalClient(Protocol):
    """What the adapter needs of Modal. ``read_sandbox`` and ``list_sandboxes`` return mappings
    with the fields of ``RAW_STATUS_FIELDS``; ``create_sandbox`` returns one with at least
    ``sandbox_id``. Any exception may be raised: the adapter classifies it."""

    def check_auth(self) -> Mapping[str, Any]: ...

    def list_sandboxes(self, workload_name: str) -> Sequence[Mapping[str, Any]]: ...

    def create_sandbox(self, payload: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def read_sandbox(self, external_id: str) -> Mapping[str, Any]: ...

    def terminate_sandbox(self, external_id: str) -> Mapping[str, Any]: ...


class ModalClientError(Exception):
    """For clients that are not the SDK: a failure as an HTTP-like status, with fixed text."""

    def __init__(self, status: int, *, retry_after: str | int | None = None):
        self.status = status
        self.retry_after = None if retry_after is None else str(retry_after)
        super().__init__(f"modal client failure {status}")


class ModalToken:
    """The two halves of a Modal credential. It does not print or pickle."""

    __slots__ = ("_raw", "token_id", "token_secret")

    def __init__(self, raw: str, token_id: str, token_secret: str):
        self._raw = raw
        self.token_id = token_id
        self.token_secret = token_secret

    @property
    def secrets(self) -> tuple[str, str, str]:
        """Everything that must never be shown: the credential as given, and each half."""
        return self._raw, self.token_id, self.token_secret

    def redact(self, text: str) -> str:
        return redact(text, self.secrets)

    def __repr__(self) -> str:
        return "<ModalToken redacted>"

    __str__ = __repr__

    def __reduce_ex__(self, protocol):
        raise TypeError("vendor credentials are not serializable")


def parse_token(credential: VendorCredential) -> ModalToken:
    """``token_id:token_secret``, or a JSON object with exactly those two strings."""
    raw = credential.reveal()
    halves: list[Any] = []
    if raw.startswith("{"):
        try:
            found = json.loads(raw, object_pairs_hook=_unique)
        except (ValueError, RecursionError):
            found = {}
        if set(found) == {"token_id", "token_secret"}:
            halves = [found["token_id"], found["token_secret"]]
    else:
        halves = list(raw.split(":"))
    # Raised here, outside the except block: a JSON error holds the whole text.
    if len(halves) != 2 or not all(_is_token(half) for half in halves):
        raise VendorUnavailable("credential malformed")
    return ModalToken(raw, halves[0], halves[1])


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({name for name, _ in pairs}) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def _is_token(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[!-9;-~]+", value) is not None


def _sdk_loggers() -> tuple[str, ...]:
    """``SDK_LOGGERS`` and every other logger the SDK's packages have registered by now."""
    prefixes = tuple(f"{root}." for root in _SDK_LOGGER_ROOTS)
    registered = [
        name
        for name, found in list(logging.root.manager.loggerDict.items())
        if isinstance(found, logging.Logger)
        and (name in _SDK_LOGGER_ROOTS or name.startswith(prefixes))
    ]
    return tuple(dict.fromkeys((*SDK_LOGGERS, *registered)))


def _status_word(status: Any, field: str, prefix: str) -> str | None:
    """A state or reason of the SDK's status in lower case, without its enum prefix. The SDK
    documents ``<field>_name``; an enum's name, its text value and plain text also work."""
    value = getattr(status, field, None)
    for found in (
        getattr(status, f"{field}_name", None),
        getattr(value, "name", None),
        getattr(value, "value", None),
        value,
    ):
        if isinstance(found, str) and found:
            return found.lower().removeprefix(prefix)
    return None


def _exit_code(sandbox: Any, status: Any) -> int | None:
    """The SDK gives the exit code on the Sandbox, and None while there is none."""
    code = getattr(sandbox, "returncode", None)
    if callable(code):
        code = code()
    if type(code) is not int and callable(poll := getattr(sandbox, "poll", None)):
        code = poll()
    if type(code) is not int:
        code = getattr(status, "exit_code", None)
    return code if type(code) is int else None


def _moment_text(value: Any) -> str | None:
    """An aware datetime, RFC 3339 text or Unix seconds as UTC text; None for all else."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            value = datetime.fromtimestamp(value, UTC)
        except (ValueError, OverflowError, OSError):
            return None
    elif isinstance(value, str):
        value = parse_utc(value)
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    return utc_text(value)


_ENVIRONMENT_LOCK = threading.RLock()


@contextmanager
def pinned_sdk_environment(environment_name: str | None) -> Iterator[None]:
    """Hide the machine's own Modal configuration from the SDK while it runs.

    ``Client.from_credentials`` takes the tokens but still reads the server address, and a lookup
    the default environment, from ``MODAL_*`` variables and ``~/.modal.toml``. Either could send
    the operator's credential to another server. In here no such variable is visible, the file is
    not read, and the two values that matter are set: a variable wins over the file even when
    something else imported the SDK first."""
    with _ENVIRONMENT_LOCK:
        ambient = {name: os.environ[name] for name in os.environ if name.startswith("MODAL_")}
        for name in ambient:
            del os.environ[name]
        os.environ.update(
            MODAL_CONFIG_PATH=os.devnull,
            MODAL_SERVER_URL=API_ORIGIN,
            MODAL_ENVIRONMENT=environment_name or "",
        )
        try:
            yield
        finally:
            for name in [name for name in os.environ if name.startswith("MODAL_")]:
                del os.environ[name]
            os.environ.update(ambient)


class SdkModalClient:
    """The real SDK. Opening it makes no request: it connects on the first call. Every use of the
    SDK is inside ``pinned_sdk_environment``."""

    def __init__(self, token: ModalToken, settings: ModalSettings):
        sdk, server = None, API_ORIGIN
        with pinned_sdk_environment(settings.environment_name):
            try:
                sdk = importlib.import_module("modal")
            except ImportError:
                pass
            config = getattr(getattr(sdk, "config", None), "config", None)
            if callable(read := getattr(config, "get", None)):
                server = read("server_url")
        if sdk is None:
            raise VendorUnavailable("modal SDK is not installed")
        if not hasattr(getattr(sdk, "Sandbox", None), "status"):
            raise VendorUnavailable("modal SDK is too old")
        if server != API_ORIGIN:
            raise VendorUnavailable("modal SDK does not use the pinned server")
        self._sdk = sdk
        self._token = token
        self._settings = settings
        self._client: Any = None

    def _pinned(self):
        return pinned_sdk_environment(self._settings.environment_name)

    def _connection(self) -> Any:
        if self._client is None:
            self._client = self._sdk.Client.from_credentials(
                self._token.token_id, self._token.token_secret
            )
        return self._client

    def _app(self, *, create: bool) -> Any:
        """The app that holds every Sandbox, or None while no launch has created it."""
        try:
            return self._sdk.App.lookup(
                self._settings.app_name,
                client=self._connection(),
                environment_name=self._settings.environment_name,
                create_if_missing=create,
            )
        except self._sdk.exception.NotFoundError:
            if create:
                raise
            return None

    def _sandbox(self, external_id: str) -> Any:
        return self._sdk.Sandbox.from_id(external_id, client=self._connection())

    def check_auth(self) -> Mapping[str, Any]:
        with self._pinned():
            self._app(create=False)
        return {"authenticated": True}

    def list_sandboxes(self, workload_name: str) -> Sequence[Mapping[str, Any]]:
        with self._pinned():
            app = self._app(create=False)
            if app is None:
                return []
            found = self._sdk.Sandbox.list(
                app_id=app.app_id, tags={TAG_NAME: workload_name}, client=self._connection()
            )
            return [self._describe(sandbox) for sandbox in found]

    def create_sandbox(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        with self._pinned():
            return self._create(payload)

    def _create(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        image = self._sdk.Image.from_registry(payload["image"])
        if payload["entrypoint"]:
            image = image.entrypoint(list(payload["entrypoint"]))
        cpu, memory = payload["cpu_cores"], payload["memory_mib"]
        sandbox = self._sdk.Sandbox.create(
            *payload["command"],
            app=self._app(create=True),
            name=payload["name"],
            tags=dict(payload["tags"]),
            image=image,
            env=dict(payload["env"]) or None,
            timeout=payload["timeout_seconds"],
            gpu=payload["gpu"],
            region=payload["regions"] or None,
            # The limit equals the request, so use above what was priced cannot be billed.
            cpu=(cpu, cpu),
            memory=(memory, memory),
            client=self._connection(),
        )
        return {"sandbox_id": sandbox.object_id}

    def read_sandbox(self, external_id: str) -> Mapping[str, Any]:
        with self._pinned():
            return self._describe(self._sandbox(external_id))

    def terminate_sandbox(self, external_id: str) -> Mapping[str, Any]:
        with self._pinned():
            self._sandbox(external_id).terminate()
        return {"sandbox_id": external_id}

    def _describe(self, sandbox: Any) -> Mapping[str, Any]:
        status, tags = sandbox.status(), sandbox.get_tags()
        state = _status_word(status, "state", "sandbox_state_") or "unknown"
        # ``since`` is not documented: without it the end, and so the cost, is unknown.
        since = _moment_text(getattr(status, "since", None))
        return {
            "sandbox_id": sandbox.object_id,
            "name": tags.get(TAG_NAME),
            "state": state,
            "termination_reason": _status_word(
                status, "termination_reason", "sandbox_termination_reason_"
            ),
            "exit_code": _exit_code(sandbox, status),
            "created_at": tags.get(TAG_CREATED),
            "finished_at": since if state in _FINISHED | _FAILED else None,
            "deadline_at": tags.get(TAG_DEADLINE),
            "hourly_rate_usd": tags.get(TAG_RATE),
        }


# -- failures ----------------------------------------------------------------------------------

# SDK exception class names, and the HTTP status that means the same. Names, because the SDK is
# optional; the first class of an exception's own ancestry that is listed decides.
_STATUS_BY_NAME = {
    "AuthError": 401,
    "PermissionDeniedError": 403,
    "NotFoundError": 404,
    "AlreadyExistsError": 409,
    "ConflictError": 409,
    "InvalidError": 400,
    "RequestSizeError": 413,
    "UnimplementedError": 400,
    "InternalError": 500,
    "InternalFailure": 500,
    "DataLossError": 500,
    "RemoteError": 500,
}
_TRANSPORT_BY_NAME = {
    "ClientClosed": VendorTransportError("not_sent", "other"),
    "ServiceError": VendorTransportError("sent", "reset"),
    "ConnectionError": VendorTransportError("sent", "reset"),
    "StreamTerminatedError": VendorTransportError("sent", "reset"),
    "TimeoutError": VendorTransportError("sent", "timeout"),
    "OSError": VendorTransportError("sent", "other"),
}
# A bare gRPC error carries a status name instead.
_NAME_BY_GRPC = {
    "UNAUTHENTICATED": "AuthError",
    "PERMISSION_DENIED": "PermissionDeniedError",
    "NOT_FOUND": "NotFoundError",
    "ALREADY_EXISTS": "AlreadyExistsError",
    "ABORTED": "ConflictError",
    "INVALID_ARGUMENT": "InvalidError",
    "FAILED_PRECONDITION": "InvalidError",
    "OUT_OF_RANGE": "InvalidError",
    "UNIMPLEMENTED": "UnimplementedError",
    "RESOURCE_EXHAUSTED": "ResourceExhaustedError",
    "INTERNAL": "InternalError",
    "DATA_LOSS": "DataLossError",
    "UNAVAILABLE": "ServiceError",
    "CANCELLED": "ServiceError",
    "DEADLINE_EXCEEDED": "TimeoutError",
}


def classify_client_error(
    error: Exception, operation: str, *, mutating: bool
) -> ComputeVendorError:
    """One of the eight kinds for whatever a client raised. Its text is never read."""
    if isinstance(error, VendorTransportError):
        return classify_transport(VENDOR_ID, operation, error, mutating=mutating)
    if isinstance(error, ModalClientError):
        return classify_http(
            VENDOR_ID, operation, error.status, retry_after=error.retry_after, mutating=mutating
        )

    def failed(kind: ErrorKind, code: str, **extra: Any) -> ComputeVendorError:
        return ComputeVendorError(kind, code, vendor_id=VENDOR_ID, operation=operation, **extra)

    names = [cls.__name__ for cls in type(error).__mro__]
    if names[0] == "GRPCError":
        status = getattr(getattr(error, "status", None), "name", None)
        names = [_NAME_BY_GRPC.get(status, "")] if isinstance(status, str) else []
    for name in names:
        if name == "ImageBuildError":
            return failed("invalid_request", "image_build_failed")
        if name == "ResourceExhaustedError":
            # The vendor uses it for quotas and for request rates alike. A read may be repeated;
            # a create is never repeated here, so there the likelier reading is a quota.
            if mutating:
                return failed("quota_capacity", "resource_exhausted")
            return failed("rate_limit", "rate_limited")
        if name == "AlreadyExistsError" and mutating:
            # A Sandbox with the launch's own name is running: reconcile finds it.
            return failed("invalid_request", "workload_name_in_use", effect_unknown=True)
        if name in _STATUS_BY_NAME:
            found = classify_http(VENDOR_ID, operation, _STATUS_BY_NAME[name], mutating=mutating)
            found.http_status = None  # there was no HTTP response
            return found
        if name in _TRANSPORT_BY_NAME:
            return classify_transport(
                VENDOR_ID, operation, _TRANSPORT_BY_NAME[name], mutating=mutating
            )
    return failed("vendor_internal", "client_error", retryable=False, effect_unknown=mutating)


# -- settings ----------------------------------------------------------------------------------

ObjectName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")]


class ModalSettings(_Strict):
    app_name: ObjectName = "tessera"
    # None: the SDK's own default environment.
    environment_name: ObjectName | None = None
    cpu_cores: Annotated[int, Field(strict=True, ge=1, le=64)] = 4  # physical; 2 vCPUs each
    memory_gib: Annotated[int, Field(strict=True, ge=1, le=512)] = 16
    # Replaces the published price of one GPU. CPU, memory and region are still added.
    gpu_rates_usd_per_hour: Annotated[dict[str, str], Field(max_length=32)] = {}

    @field_validator("gpu_rates_usd_per_hour")
    @classmethod
    def known_and_positive(cls, value: dict[str, str]) -> dict[str, str]:
        rates = {}
        for name, rate in value.items():
            gpu = GPU_ALIASES.get(name, name)
            if gpu not in PUBLISHED_GPUS or gpu in rates:
                raise ValueError("an unknown or repeated GPU type")
            if parse_rate_usd(rate) is None:
                raise ValueError("a rate must be a positive decimal string")
            rates[gpu] = rate
        return rates


# -- the adapter -------------------------------------------------------------------------------


class ModalAdapter:
    manifest: ClassVar[VendorManifest] = VendorManifest(
        vendor_id=VENDOR_ID,
        adapter_version="1",
        summary="Modal GPU Sandboxes (optional SDK) with a vendor-enforced timeout.",
        api_origin=API_ORIGIN,
        settings_model=ModalSettings,
        capabilities=frozenset(
            {
                "launch",
                "observe",
                "stop",
                "cleanup",
                "catalog",
                "quote",
                "native_deadline",
                "exit_code",
            }
        ),
        host_trust="vendor_managed",
        deadline_enforcement="vendor_native",
        stop_margin_seconds=120,
    )
    # ``open_vendor`` builds no default HTTP transport for this adapter.
    uses_http_transport: ClassVar[bool] = False

    def __init__(
        self,
        settings: ModalSettings,
        client: ModalClient,
        token: ModalToken,
        limits: OperatorLimits,
        clock: Callable[[], datetime],
        evidence_class: EvidenceClass,
    ):
        self._settings = settings
        self._client = client
        self._token = token
        self._limits = limits
        self._clock = clock
        self.evidence_class = evidence_class
        # The Sandbox this adapter created for a workload name. The vendor stops listing one that
        # has ended, but it stays readable by id.
        self._created: dict[str, str] = {}

    @classmethod
    def open(
        cls,
        *,
        settings: ModalSettings | None,
        credential: VendorCredential,
        transport: VendorHttpTransport | None = None,
        limits: OperatorLimits,
        clock: Callable[[], datetime],
        client: ModalClient | None = None,
    ) -> ModalAdapter:
        """``transport`` is part of the shared contract, but the SDK has its own: one given
        without a ``client`` is refused, so nobody who meant to script the calls reaches the
        real vendor. An injected ``client`` may be a fake, so its receipts can only ever say
        ``synthetic``."""
        if transport is not None and client is None:
            raise VendorUnavailable(
                "modal adapter does not use HTTP transport; pass client instead"
            )
        settings = settings or ModalSettings()
        token = parse_token(credential)
        evidence: EvidenceClass = "synthetic"
        if client is None:
            client, evidence = SdkModalClient(token, settings), "live"
        return cls(settings, client, token, limits, clock, evidence)

    # -- calls -----------------------------------------------------------------------------

    def _error(self, kind: ErrorKind, code: str, operation: str, **extra: Any):
        return ComputeVendorError(kind, code, vendor_id=VENDOR_ID, operation=operation, **extra)

    def _call(self, operation: str, call: Callable[[], T], *, mutating: bool = False) -> T:
        # Raised after the except block: an SDK error may hold the request or the credential.
        failure: ComputeVendorError
        with redacted_http_logs(self._token.secrets, _sdk_loggers()):
            try:
                return call()
            except Exception as error:  # noqa: BLE001 - every failure becomes a closed one
                failure = classify_client_error(error, operation, mutating=mutating)
        raise failure

    def _mapping(self, value: Any, operation: str, *, mutating: bool = False) -> Mapping[str, Any]:
        if not isinstance(value, Mapping):
            raise malformed_response(VENDOR_ID, operation, mutating=mutating)
        return value

    def _id(self, value: Any, operation: str) -> str:
        if not isinstance(value, str) or not SANDBOX_ID_RE.fullmatch(value):
            raise self._error("invalid_request", "external_id_invalid", operation)
        return value

    def check_credential(self) -> None:
        self._mapping(self._call("check_auth", self._client.check_auth), "check_auth")

    # -- catalog and quote -----------------------------------------------------------------

    def _regions(self, wanted: tuple[str, ...], operation: str) -> tuple[str, ...]:
        """The regions to pin; empty lets the vendor choose, at the plain price."""
        if wanted == (ANY_REGION,):
            return ()
        if not set(wanted) <= BROAD_REGIONS | NARROW_REGIONS:
            raise self._error("invalid_request", "region_unsupported", operation)
        return tuple(sorted(set(wanted)))

    def _resources(self, min_vcpus: int | None, min_memory_gb: int | None) -> tuple[int, int]:
        """Physical cores and GiB: the operator's defaults, raised to what the launch needs."""
        return (
            max(self._settings.cpu_cores, math.ceil((min_vcpus or 0) / 2)),
            max(self._settings.memory_gib, min_memory_gb or 0),
        )

    def _offer(
        self, gpu: str, count: int, regions: tuple[str, ...], resources: tuple[int, int]
    ) -> GpuOffer:
        published, vram = PUBLISHED_GPUS[gpu]
        override = self._settings.gpu_rates_usd_per_hour.get(gpu)
        cores, memory = resources
        rate = (published if override is None else Decimal(override)) * count
        rate += CPU_USD_PER_CORE_HOUR * cores + MEMORY_USD_PER_GIB_HOUR * memory
        if set(regions) & NARROW_REGIONS:
            rate *= NARROW_MULTIPLIER
        elif regions:
            rate *= BROAD_MULTIPLIER
        region = "+".join(regions) or ANY_REGION
        return GpuOffer(
            vendor_id=VENDOR_ID,
            offer_id=f"{gpu}/{region}",
            vendor_gpu_id=gpu,
            display_name=f"NVIDIA {gpu}",
            tier=tier_for_vram(vram),  # type: ignore[arg-type]
            vram_gb=vram,
            gpu_count=count,
            vcpus=cores * 2,
            memory_gb=memory,
            region=region,
            pricing="on_demand",
            # The vendor publishes no stock level: this says that the type is on sale.
            availability="available",
            host_trust="vendor_managed",
            hourly_rate_usd=rate_text(parse_rate_usd(rate.normalize())),
            rate_basis=PUBLISHED_BASIS if override is None else OPERATOR_BASIS,
            observed_at=utc_text(self._clock()),
        )

    def _offers(
        self,
        gpu: str | None,
        tier: str | None,
        count: int,
        regions: tuple[str, ...],
        resources: tuple[int, int],
    ) -> list[GpuOffer]:
        """Cheapest first."""
        offers = [
            self._offer(name, count, regions, resources)
            for name, (_, vram) in PUBLISHED_GPUS.items()
            if gpu in (None, name)
            and tier in (None, tier_for_vram(vram))
            and count <= MAX_GPUS.get(name, 8)
        ]
        return sorted(offers, key=lambda offer: Decimal(offer.hourly_rate_usd or 10**6))

    def catalog(self, query: CatalogQuery) -> tuple[GpuOffer, ...]:
        """The price list; no request is made. One row per GPU type and wanted region."""
        regions = self._regions(query.regions, "catalog")
        if query.pricing == "spot" or query.disk_gb > MAX_DISK_GB:
            return ()
        places = [(region,) for region in regions] or [()]
        gpu = query.vendor_gpu_id
        offers = [
            offer
            for place in places
            for offer in self._offers(
                None if gpu is None else GPU_ALIASES.get(gpu, gpu),
                query.tier,
                query.gpu_count,
                place,
                self._resources(None, None),
            )
        ]
        return tuple(offers[: query.limit])

    def quote(self, spec: LaunchSpec, binding: LaunchBinding) -> Quote:
        profile = spec.profile
        if profile.pricing != "on_demand":
            raise self._error("invalid_request", "pricing_unsupported", "quote")
        if profile.disk_gb > MAX_DISK_GB:
            raise self._error("invalid_request", "disk_unsupported", "quote")
        regions = self._regions(profile.regions, "quote")
        gpu = profile.vendor_gpu_id
        gpu = None if gpu is None else GPU_ALIASES.get(gpu, gpu)
        if gpu is not None and profile.gpu_count > MAX_GPUS.get(gpu, 8):
            raise self._error("invalid_request", "gpu_count_unsupported", "quote")
        offers = self._offers(
            gpu,
            profile.tier,
            profile.gpu_count,
            regions,
            self._resources(profile.min_vcpus, profile.min_memory_gb),
        )
        if not offers and gpu is None:
            raise self._error("quota_capacity", "no_offer", "quote")
        # A type that is not in the list has no known price: the gate refuses it.
        offer = offers[0] if offers else None
        return build_quote(
            spec=spec,
            binding=binding,
            offer=offer,
            hourly_rate=None if offer is None else parse_rate_usd(offer.hourly_rate_usd),
            rate_basis=PUBLISHED_BASIS if offer is None else offer.rate_basis,
            storage_included=True,
            limits=self._limits,
            manifest=self.manifest,
            now=self._clock(),
            unmetered=("network_transfer",),
        )

    # -- launch ----------------------------------------------------------------------------

    def build_launch_request(
        self, spec: LaunchSpec, binding: LaunchBinding, quote: Quote
    ) -> VendorHttpRequest:
        """The exact plan ``create_sandbox`` is given. It is no HTTP request: the shared type
        keeps the values out of its repr and gives the digest that receipts record.

        The timeout counts from the quote, not from now, so that the plan of a recorded intent
        and the launch that follows it are the same. The create is sent at most the quote's
        validity later, which the stop margin covers. The vendor starts counting when the
        Sandbox starts, so a slow image build moves the end but not the billed time."""
        operation = "create_sandbox"
        observed = parse_utc(quote.observed_at)
        assert observed is not None
        timeout = int((binding.deadline - observed).total_seconds())
        if timeout <= 0:
            raise self._error("invalid_request", "binding_expired", operation)
        if timeout > MAX_TIMEOUT_SECONDS:
            raise self._error("invalid_request", "timeout_unsupported", operation)
        gpu = quote.vendor_gpu_id
        if gpu not in PUBLISHED_GPUS or quote.hourly_rate_usd is None:
            raise self._error("invalid_request", "gpu_unsupported", operation)
        profile = spec.profile
        cores, memory = self._resources(profile.min_vcpus, profile.min_memory_gb)
        return VendorHttpRequest(
            "POST",
            "/sandboxes",
            json_body={
                "name": binding.workload_name,
                "app_name": self._settings.app_name,
                "environment_name": self._settings.environment_name,
                "image": spec.image,
                "entrypoint": list(spec.entrypoint),
                "command": list(spec.command),
                "env": dict(spec.env),
                "gpu": f"{EXACT_GPU.get(gpu, gpu)}:{profile.gpu_count}",
                "cpu_cores": cores,
                "memory_mib": memory * 1024,
                "disk_gb": profile.disk_gb,  # within the fixed size; nothing to ask for
                "regions": list(self._regions(profile.regions, operation)),
                "timeout_seconds": timeout,
                "tags": {
                    TAG_NAME: binding.workload_name,
                    TAG_RATE: quote.hourly_rate_usd,
                    TAG_CREATED: observed.strftime(_TAG_TIME),
                    TAG_DEADLINE: binding.deadline.strftime(_TAG_TIME),
                },
            },
            operation=operation,
            mutating=True,
        )

    def launch(
        self, spec: LaunchSpec, binding: LaunchBinding, quote: Quote, decision: CapDecision
    ) -> LaunchResult:
        require_launchable(VENDOR_ID, spec, self._limits)
        check_decision(decision, spec, binding, quote, self._clock())
        request = self.build_launch_request(spec, binding, quote)
        operation = request.operation
        earlier = self._earlier(binding.workload_name)
        if earlier is not None:
            return LaunchResult(binding, earlier.external_id, False, earlier, None)
        created = self._mapping(
            self._call(
                operation,
                lambda: self._client.create_sandbox(request.json_body),  # type: ignore[arg-type]
                mutating=True,
            ),
            operation,
            mutating=True,
        )
        external_id = created.get("sandbox_id")
        if not isinstance(external_id, str) or not SANDBOX_ID_RE.fullmatch(external_id):
            raise malformed_response(VENDOR_ID, operation, mutating=True)
        self._created[binding.workload_name] = external_id
        observation, failure = self._verify(external_id, binding, quote)
        if failure is not None or observation is None:
            assert failure is not None
            failure.external_id = external_id
            failure.effect_unknown = not self._remove(external_id, binding.workload_name)
            raise failure
        return LaunchResult(binding, external_id, True, observation, quote)

    def _earlier(self, workload_name: str) -> WorkloadObservation | None:
        """A Sandbox that already ran for this name, ended or not: a second one would be billed
        again. ``find`` leaves out the ended ones, because nothing is left to clean up there."""
        rows = self._named(workload_name)
        if rows:
            return next((item for item in rows if item.state not in _ENDED), rows[0])
        external_id = self._created.get(workload_name)
        if external_id is None:
            return None
        found = self.observe(external_id)
        if found.vendor_state == "absent":
            failure = self._error("invalid_request", "workload_already_launched", "create_sandbox")
            failure.external_id, failure.effect_unknown = external_id, True
            raise failure
        return found

    def _verify(
        self, external_id: str, binding: LaunchBinding, quote: Quote
    ) -> tuple[WorkloadObservation | None, ComputeVendorError | None]:
        """Read the new Sandbox once: it must carry the name and rate of this launch."""
        try:
            observation = self.observe(external_id)
            verify_launched_rate(quote, observation.cost.hourly_rate_usd)
        except ComputeVendorError as error:
            return None, error
        if observation.workload_name != binding.workload_name:
            return None, self._error(
                "vendor_internal", "launch_echo_mismatch", "create_sandbox", retryable=False
            )
        return observation, None

    def _remove(self, external_id: str, workload_name: str) -> bool:
        """Terminate a Sandbox this launch must not keep; True only when it is proved over: the
        vendor shows it as ended. One it does not know may only not be visible yet."""
        try:
            self.stop(external_id)
        except ComputeVendorError:
            pass  # the cleanup below terminates too
        try:
            self.cleanup(external_id)
        except ComputeVendorError:
            return False
        after = self._read_first(external_id)
        if after is None or after.vendor_state == "absent":
            return False
        return self.confirm_settled(external_id, workload_name).settled

    # -- observe ---------------------------------------------------------------------------

    def find(self, workload_name: str) -> tuple[WorkloadObservation, ...]:
        """The Sandboxes of that name that have not ended."""
        return tuple(item for item in self._named(workload_name) if item.state not in _ENDED)

    def _named(self, workload_name: str) -> list[WorkloadObservation]:
        operation = "list_sandboxes"
        rows = self._call(operation, lambda: self._client.list_sandboxes(workload_name))
        if not isinstance(rows, (list, tuple)):
            raise malformed_response(VENDOR_ID, operation, mutating=False)
        found = [self._observation(row, operation) for row in rows]
        if any(item.workload_name != workload_name for item in found):
            raise self._error("vendor_internal", "filter_not_applied", operation, retryable=False)
        return found

    def observe(self, external_id: str) -> WorkloadObservation:
        operation = "read_sandbox"
        external_id = self._id(external_id, operation)
        try:
            row = self._call(operation, lambda: self._client.read_sandbox(external_id))
        except ComputeVendorError as error:
            if error.kind != "not_found":
                raise
            row = None
        if row is None:
            return WorkloadObservation(
                vendor_id=VENDOR_ID,
                external_id=external_id,
                workload_name=None,
                state="terminated",
                vendor_state="absent",
                termination=Termination("unknown"),
                cost=CostObservation(None, None, None, None, "unknown", False, False),
                started_at=None,
                observed_at=utc_text(self._clock()),
                deadline_at=None,
                raw_status={},
                raw_digest=hashlib.sha256(b"").hexdigest(),
            )
        observation = self._observation(row, operation)
        if observation.external_id != external_id:
            raise malformed_response(VENDOR_ID, operation, mutating=False)
        return observation

    def _observation(self, row: Any, operation: str) -> WorkloadObservation:
        encoded = None
        if isinstance(row, Mapping) and SANDBOX_ID_RE.fullmatch(str(row.get("sandbox_id"))):
            try:
                encoded = json.dumps(
                    dict(row), sort_keys=True, separators=(",", ":"), allow_nan=False
                ).encode()
            except (TypeError, ValueError):
                pass
        if encoded is None:
            raise malformed_response(VENDOR_ID, operation, mutating=False)
        now = self._clock()
        raw_state, name = row.get("state"), row.get("name")
        state, termination = _lifecycle(
            raw_state, row.get("termination_reason"), row.get("exit_code")
        )
        started, deadline = parse_utc(row.get("created_at")), parse_utc(row.get("deadline_at"))
        return WorkloadObservation(
            vendor_id=VENDOR_ID,
            external_id=row["sandbox_id"],
            workload_name=scrub(name)[:200] if isinstance(name, str) else None,
            state=state,
            vendor_state=closed_code(raw_state, "unrecognized"),
            termination=termination,
            cost=_cost(row, state, started, now),
            started_at=None if started is None else utc_text(started),
            observed_at=utc_text(now),
            deadline_at=None if deadline is None else utc_text(deadline),
            raw_status=allowlist(row, RAW_STATUS_FIELDS),
            raw_digest=hashlib.sha256(encoded).hexdigest(),
        )

    # -- stop and cleanup ------------------------------------------------------------------

    def _read_first(self, external_id: str) -> WorkloadObservation | None:
        try:
            return self.observe(external_id)
        except ComputeVendorError:
            return None  # an unreadable Sandbox is terminated all the same

    def _terminate(self, external_id: str, operation: str) -> bool:
        """False when the vendor does not know the Sandbox."""
        try:
            reply = self._call(
                operation, lambda: self._client.terminate_sandbox(external_id), mutating=True
            )
        except ComputeVendorError as error:
            if error.kind != "not_found":
                raise
            return False
        self._mapping(reply, operation, mutating=True)
        return True

    def stop(self, external_id: str) -> StopResult:
        """Terminates: a Sandbox cannot be resumed, and one that ended costs nothing."""
        external_id = self._id(external_id, "stop_sandbox")
        before = self._read_first(external_id)
        if before is not None and before.vendor_state == "absent":
            return StopResult(external_id, "terminated", "absent", before)
        if before is not None and (before.state in _ENDED or before.state == "stopping"):
            return StopResult(external_id, before.state, "already_stopped", before)
        if not self._terminate(external_id, "stop_sandbox"):
            return StopResult(external_id, "terminated", "absent")
        return StopResult(external_id, "stopping", "stopped")

    def cleanup(self, external_id: str) -> CleanupResult:
        """A Sandbox leaves nothing that bills, so one that has ended needs no request."""
        external_id = self._id(external_id, "terminate_sandbox")
        before = self._read_first(external_id)
        if before is not None and before.state in _ENDED:
            return CleanupResult((external_id,), False, "already_absent")
        known = self._terminate(external_id, "terminate_sandbox")
        return CleanupResult((external_id,), False, "deleted" if known else "already_absent")

    def confirm_settled(self, external_id: str, workload_name: str) -> CleanupResult:
        try:
            ended = self.observe(external_id).state in _ENDED
            live = self.find(workload_name)
        except ComputeVendorError:
            return CleanupResult((external_id,), False, "already_absent")
        reads = ("read_sandbox", "list_sandboxes")
        return CleanupResult((external_id,), ended and not live, "already_absent", reads)


def _lifecycle(
    state: Any, reason: Any, exit_code: Any
) -> tuple[LifecycleState, Termination | None]:
    """An unlisted state is ``unknown``, never terminal. For one that ended, the vendor's reason
    comes before the exit code: the SDK gives a timeout and a termination codes of their own."""
    if not isinstance(state, str):
        return "unknown", None
    if state in _ACTIVE:
        return _ACTIVE[state], None
    if state in _FAILED:
        return "failed", Termination("vendor_failure")
    if state not in _FINISHED:
        return "unknown", None
    if not isinstance(reason, str):
        reason = None
    if reason == "timeout":
        return "exited", Termination("deadline")
    if reason in _STOP_REASONS:
        return "exited", Termination("stopped")
    if reason == "preempted":
        return "interrupted", Termination("interrupted")
    if reason in _FAILURE_REASONS:
        return "failed", Termination("vendor_failure")
    if type(exit_code) is int:
        return "exited", Termination("completed" if exit_code == 0 else "nonzero_exit", exit_code)
    return ("terminated" if state == "terminated" else "exited"), Termination("unknown")


def _cost(
    row: Mapping[str, Any], state: LifecycleState, started: datetime | None, now: datetime
) -> CostObservation:
    rate = parse_rate_usd(row.get("hourly_rate_usd"))
    ended = state in _ENDED
    until = parse_utc(row.get("finished_at")) if ended else now
    runtime = None
    if started is not None and until is not None:
        runtime = max(0, math.ceil((until - started).total_seconds()))
    known = rate is not None and runtime is not None
    return CostObservation(
        hourly_rate_usd=rate_text(rate),
        runtime_seconds=runtime,
        estimated_cents=cents_ceil(rate, runtime) if known else None,  # type: ignore[arg-type]
        billed_cents=None,
        basis="rate_times_runtime_estimate" if known else "unknown",
        final=False,
        billing_active=not ended,
    )


ADAPTER = ModalAdapter
