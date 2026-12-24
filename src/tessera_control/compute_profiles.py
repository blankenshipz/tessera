"""Pure contracts for operator-approved compute profiles and lease budgets.

A profile declares what a workload needs instead of inferring it from an image name.
Placement is refused unless a provider explicitly reports each needed capability. A
lease reserves its maximum possible cost before it starts, because a service bills
while idle.

These functions decide and calculate only. They do not contact a provider, start a
service or schedule a multi-node job. Profiles are operator configuration: this module
defines no database table and stores nothing.

An externally run job is an external request like any other. :class:`ExternalJobReceipt` is
the evidence attached to that request, not a separate kind of record.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any, TypeVar

from .digest_values import contract_digest

_DIGEST = re.compile(r"[0-9a-f]{64}")
_CONTAINER_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_MAX_TEXT_LENGTH = 200
_SECONDS_PER_HOUR = 3600

NO_ACCELERATOR = "none"
"""GPU class recorded for work that ran without an accelerator."""

_EnumT = TypeVar("_EnumT", bound=StrEnum)


class ComputeProfileError(ValueError):
    """A malformed contract or refused request, identified by stable reason codes."""

    def __init__(self, code: str, message: str, reason_codes: tuple[str, ...] = ()) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.reason_codes = reason_codes or (code,)


class ExecutionTopology(StrEnum):
    COLOCATED_SIMULATION = "colocated_simulation"
    PRIVATE_SERVICE_LEASE = "private_service_lease"
    EXTERNAL_MULTINODE_JOB = "external_multinode_job"


class ProfileKind(StrEnum):
    BATCH_GPU = "batch_gpu"
    XLA_BATCH = "xla_batch"
    SIM_GPU = "sim_gpu"
    CPU_HPC = "cpu_hpc"
    INFERENCE_SERVICE = "inference_service"
    MULTI_GPU_TRAIN = "multi_gpu_train"
    CLUSTER_TRAIN = "cluster_train"


class NumericPrecision(StrEnum):
    FP64 = "fp64"
    FP32 = "fp32"
    TF32 = "tf32"
    BF16 = "bf16"
    FP16 = "fp16"
    FP8 = "fp8"
    CPU_FP64 = "cpu_fp64"


class SettlementStatus(StrEnum):
    COMPLETED = "completed"
    PARTIAL_LOSS = "partial_loss"
    ABORTED_NO_PROGRESS = "aborted_no_progress"


EXTERNAL_JOB_KINDS = frozenset({ProfileKind.CPU_HPC, ProfileKind.CLUSTER_TRAIN})
"""Workloads run by an outside scheduler and only recorded here."""


_GPU_ONLY_PRECISIONS = frozenset(
    {NumericPrecision.TF32, NumericPrecision.BF16, NumericPrecision.FP16, NumericPrecision.FP8}
)


@dataclass(frozen=True)
class KindRequirements:
    """Facts a kind must declare beyond the fields every profile already has.

    ``flags`` are exact capability names. ``valued`` are names that need a value, written
    ``name:value`` in ``required_capabilities``, such as ``gpu-memory:24gb``.
    """

    flags: tuple[str, ...] = ()
    valued: tuple[str, ...] = ()
    checkpoint_interval: bool = False


KIND_REQUIREMENTS: Mapping[ProfileKind, KindRequirements] = MappingProxyType(
    {
        ProfileKind.BATCH_GPU: KindRequirements(flags=("checkpointing",), valued=("gpu-memory",)),
        ProfileKind.XLA_BATCH: KindRequirements(
            valued=("precision", "compile-cache", "memory-preallocation")
        ),
        ProfileKind.SIM_GPU: KindRequirements(
            flags=("headless-rendering",),
            valued=("driver", "simulator-digest", "parallel-environments"),
        ),
        ProfileKind.CPU_HPC: KindRequirements(
            valued=("cpu-cores", "memory", "scratch", "license", "scheduler")
        ),
        ProfileKind.INFERENCE_SERVICE: KindRequirements(
            valued=("latency-target", "warm-up", "concurrency")
        ),
        ProfileKind.MULTI_GPU_TRAIN: KindRequirements(
            valued=("interconnect",), checkpoint_interval=True
        ),
        ProfileKind.CLUSTER_TRAIN: KindRequirements(
            flags=("all-or-nothing-start",),
            valued=("nodes", "rank-contract", "rendezvous"),
            checkpoint_interval=True,
        ),
    }
)
"""Minimum declarations for each kind; constructing a less complete profile fails."""


def _require_text(name: str, value: object) -> None:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > _MAX_TEXT_LENGTH
        or not value.isprintable()
    ):
        raise ComputeProfileError(
            "invalid_text", f"{name} must be trimmed, printable, non-empty text."
        )


def _require_digest(name: str, value: object) -> None:
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise ComputeProfileError(
            "invalid_digest", f"{name} must be a lowercase hexadecimal SHA-256 digest."
        )


def _require_int(name: str, value: object, *, minimum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ComputeProfileError(
            "invalid_integer", f"{name} must be an integer of at least {minimum}."
        )


def _require_bool(name: str, value: object) -> None:
    if not isinstance(value, bool):
        raise ComputeProfileError("invalid_boolean", f"{name} must be a boolean.")


def _require_text_set(name: str, value: object) -> None:
    if not isinstance(value, frozenset):
        raise ComputeProfileError("invalid_type", f"{name} must be a frozenset.")
    for item in value:
        _require_text(name, item)


def _closed_value(name: str, value: object, choices: type[_EnumT]) -> _EnumT:
    try:
        return choices(value)
    except ValueError as error:
        allowed = ", ".join(choice.value for choice in choices)
        raise ComputeProfileError("invalid_choice", f"{name} must be one of: {allowed}.") from error


def _checked_digest(payload: dict[str, Any]) -> str:
    """Digest a payload, converting values JSON cannot write into a typed error."""
    try:
        return contract_digest(payload)
    except (TypeError, ValueError) as error:
        raise ComputeProfileError(
            "invalid_canonical_value", "A value has no canonical JSON form."
        ) from error


def _lease_cost_cents(seconds: int, rate_cents_per_hour: int) -> int:
    """Return the cost rounded up to a whole cent, using integers throughout."""
    return (seconds * rate_cents_per_hour + _SECONDS_PER_HOUR - 1) // _SECONDS_PER_HOUR


@dataclass(frozen=True)
class HardwareProvenance:
    """Hardware and software facts that can change a numerical result.

    ``container_digest`` uses the ``sha256:<hex>`` image form, while
    ``simulator_digest`` is plain hexadecimal. Work that used no accelerator records a
    count of zero, the class ``NO_ACCELERATOR`` and a precision that a CPU can use.
    """

    gpu_class: str
    driver_version: str
    numeric_precision: NumericPrecision
    container_digest: str
    accelerator_count: int
    compile_cache_policy: str | None = None
    simulator_digest: str | None = None
    host_id: str | None = None

    def __post_init__(self) -> None:
        _require_text("GPU class", self.gpu_class)
        _require_text("Driver version", self.driver_version)
        object.__setattr__(
            self,
            "numeric_precision",
            _closed_value("Numeric precision", self.numeric_precision, NumericPrecision),
        )
        if (
            not isinstance(self.container_digest, str)
            or _CONTAINER_DIGEST.fullmatch(self.container_digest) is None
        ):
            raise ComputeProfileError(
                "invalid_digest", "Container digest must have the form sha256:<64 hex digits>."
            )
        _require_int("Accelerator count", self.accelerator_count, minimum=0)
        if (self.accelerator_count == 0) != (self.gpu_class == NO_ACCELERATOR):
            raise ComputeProfileError(
                "inconsistent_hardware", "GPU class and accelerator count disagree."
            )
        if self.numeric_precision is NumericPrecision.CPU_FP64 and self.accelerator_count:
            raise ComputeProfileError(
                "inconsistent_hardware", "CPU precision cannot describe accelerator work."
            )
        if self.numeric_precision in _GPU_ONLY_PRECISIONS and not self.accelerator_count:
            raise ComputeProfileError(
                "inconsistent_hardware",
                f"Precision {self.numeric_precision.value} needs an accelerator.",
            )
        if self.compile_cache_policy is not None:
            _require_text("Compile cache policy", self.compile_cache_policy)
        if self.simulator_digest is not None:
            _require_digest("Simulator digest", self.simulator_digest)
        if self.host_id is not None:
            _require_text("Host ID", self.host_id)

    def to_payload(self) -> dict[str, Any]:
        return {
            "version": 1,
            "gpu_class": self.gpu_class,
            "driver_version": self.driver_version,
            "numeric_precision": self.numeric_precision.value,
            "container_digest": self.container_digest,
            "accelerator_count": self.accelerator_count,
            "compile_cache_policy": self.compile_cache_policy,
            "simulator_digest": self.simulator_digest,
            "host_id": self.host_id,
        }

    def provenance_digest(self) -> str:
        return _checked_digest(self.to_payload())


@dataclass(frozen=True)
class ProviderCapabilities:
    """What a provider explicitly reports; anything absent is treated as unsupported."""

    provider_id: str
    reported_capabilities: frozenset[str]
    supports_interruptible: bool
    supports_dedicated: bool
    gpu_classes: frozenset[str]
    max_gpus_per_host: int

    def __post_init__(self) -> None:
        _require_text("Provider ID", self.provider_id)
        _require_text_set("Reported capabilities", self.reported_capabilities)
        _require_bool("Interruptible support flag", self.supports_interruptible)
        _require_bool("Dedicated support flag", self.supports_dedicated)
        _require_text_set("Provider GPU classes", self.gpu_classes)
        _require_int("Maximum GPUs per host", self.max_gpus_per_host, minimum=0)


@dataclass(frozen=True)
class ComputeProfile:
    """Named resource declaration for one kind of workload.

    ``rate_cents_per_hour`` covers the whole lease, including all of its GPUs.
    ``allow_interruptible`` records that the plan accepts lost episodes; it matters
    only for low-latency leases. Each kind must include its ``KIND_REQUIREMENTS``.

    A profile is an unapproved draft unless ``operator_approved`` is set explicitly, and
    every operation that would use a draft refuses.
    """

    profile_id: str
    kind: ProfileKind
    topology: ExecutionTopology
    required_capabilities: frozenset[str]
    allowed_gpu_classes: frozenset[str]
    min_gpu_count: int
    max_gpu_count: int
    requires_low_latency: bool
    max_lifetime_seconds: int
    rate_cents_per_hour: int
    allow_interruptible: bool = False
    checkpoint_interval_seconds: int | None = None
    operator_approved: bool = False

    def __post_init__(self) -> None:
        _require_text("Profile ID", self.profile_id)
        object.__setattr__(self, "kind", _closed_value("Profile kind", self.kind, ProfileKind))
        object.__setattr__(
            self, "topology", _closed_value("Topology", self.topology, ExecutionTopology)
        )
        _require_text_set("Required capabilities", self.required_capabilities)
        _require_text_set("Allowed GPU classes", self.allowed_gpu_classes)
        _require_int("Minimum GPU count", self.min_gpu_count, minimum=0)
        _require_int("Maximum GPU count", self.max_gpu_count, minimum=0)
        _require_bool("Low latency flag", self.requires_low_latency)
        _require_int("Maximum lifetime", self.max_lifetime_seconds, minimum=1)
        _require_int("Hourly rate", self.rate_cents_per_hour, minimum=0)
        _require_bool("Interruptible flag", self.allow_interruptible)
        _require_bool("Operator approved flag", self.operator_approved)
        if self.checkpoint_interval_seconds is not None:
            _require_int("Checkpoint interval", self.checkpoint_interval_seconds, minimum=1)
        self._check_consistency()

    def _check_consistency(self) -> None:
        external = self.topology is ExecutionTopology.EXTERNAL_MULTINODE_JOB
        if external != (self.kind in EXTERNAL_JOB_KINDS):
            raise ComputeProfileError(
                "topology_mismatch", f"Kind {self.kind.value} cannot use {self.topology.value}."
            )
        if self.min_gpu_count > self.max_gpu_count:
            raise ComputeProfileError(
                "invalid_gpu_range", "Minimum GPU count cannot exceed the maximum."
            )
        if self.min_gpu_count == 0 and self.kind is not ProfileKind.CPU_HPC:
            raise ComputeProfileError(
                "invalid_gpu_range", f"Kind {self.kind.value} needs at least one GPU."
            )
        if bool(self.allowed_gpu_classes) != (self.max_gpu_count > 0):
            raise ComputeProfileError(
                "invalid_gpu_classes", "GPU classes must be declared exactly when GPUs are allowed."
            )
        self._check_kind_declarations()

    def _check_kind_declarations(self) -> None:
        needed = KIND_REQUIREMENTS[self.kind]
        # A valued name counts only with text after the colon.
        named = {
            name
            for name, _, value in (item.partition(":") for item in self.required_capabilities)
            if value.strip()
        }
        missing = [name for name in needed.flags if name not in self.required_capabilities]
        missing += [f"{name}:<value>" for name in needed.valued if name not in named]
        problems: list[tuple[str, str]] = []
        if missing:
            problems.append(
                (
                    "capability_declaration_missing",
                    f"Kind {self.kind.value} must also declare: {', '.join(missing)}.",
                )
            )
        if needed.checkpoint_interval and self.checkpoint_interval_seconds is None:
            problems.append(
                (
                    "checkpoint_interval_required",
                    f"Kind {self.kind.value} must declare a checkpoint interval.",
                )
            )
        if problems:
            raise ComputeProfileError(*problems[0], tuple(code for code, _ in problems))

    @property
    def is_low_latency(self) -> bool:
        return self.requires_low_latency or self.topology is ExecutionTopology.PRIVATE_SERVICE_LEASE

    def to_payload(self) -> dict[str, Any]:
        return {
            "version": 1,
            "profile_id": self.profile_id,
            "kind": self.kind.value,
            "topology": self.topology.value,
            "required_capabilities": sorted(self.required_capabilities),
            "allowed_gpu_classes": sorted(self.allowed_gpu_classes),
            "min_gpu_count": self.min_gpu_count,
            "max_gpu_count": self.max_gpu_count,
            "requires_low_latency": self.requires_low_latency,
            "allow_interruptible": self.allow_interruptible,
            "max_lifetime_seconds": self.max_lifetime_seconds,
            "rate_cents_per_hour": self.rate_cents_per_hour,
            "checkpoint_interval_seconds": self.checkpoint_interval_seconds,
            "operator_approved": self.operator_approved,
        }

    def profile_digest(self) -> str:
        return _checked_digest(self.to_payload())


@dataclass(frozen=True)
class PlacementRefusal:
    code: str
    message: str


@dataclass(frozen=True)
class PlacementDecision:
    """Whether a provider may host a profile, with every reason it may not."""

    profile_id: str
    provider_id: str
    refusals: tuple[PlacementRefusal, ...]
    missing_capabilities: tuple[str, ...]

    @property
    def accepted(self) -> bool:
        return not self.refusals

    @property
    def reason_codes(self) -> tuple[str, ...]:
        return tuple(refusal.code for refusal in self.refusals)

    def raise_for_refusal(self) -> None:
        if self.refusals:
            first = self.refusals[0]
            raise ComputeProfileError(first.code, first.message, self.reason_codes)


def validate_profile_placement(
    profile: ComputeProfile,
    provider: ProviderCapabilities,
    *,
    requested_interruptible: bool,
    requested_gpu_class: str,
    requested_gpu_count: int,
) -> PlacementDecision:
    """Decide whether reported provider facts satisfy a profile and exact request.

    External multi-node jobs are always refused, because an outside scheduler places
    them and this service only records their receipts.
    """
    _require_bool("Requested interruptible flag", requested_interruptible)
    _require_text("Requested GPU class", requested_gpu_class)
    _require_int("Requested GPU count", requested_gpu_count, minimum=0)
    refusals: list[PlacementRefusal] = []

    def refuse(code: str, message: str) -> None:
        refusals.append(PlacementRefusal(code, message))

    if not profile.operator_approved:
        refuse("profile_not_approved", "The profile has no operator approval.")
    if profile.topology is ExecutionTopology.EXTERNAL_MULTINODE_JOB:
        refuse("external_job_not_placeable", "External jobs are recorded, not placed.")
    missing = tuple(sorted(profile.required_capabilities - provider.reported_capabilities))
    if missing:
        refuse(
            "capability_not_reported",
            f"The provider does not report: {', '.join(missing)}.",
        )
    if requested_gpu_class not in profile.allowed_gpu_classes:
        refuse("gpu_class_not_allowed", "The profile does not allow the requested GPU class.")
    if requested_gpu_class not in provider.gpu_classes:
        refuse("gpu_class_not_reported", "The provider does not report the requested GPU class.")
    if not profile.min_gpu_count <= requested_gpu_count <= profile.max_gpu_count:
        refuse("gpu_count_not_allowed", "The GPU count is outside the profile's range.")
    if requested_gpu_count > provider.max_gpus_per_host:
        refuse("gpu_count_not_supported", "The provider has too few GPUs on one host.")
    if requested_interruptible:
        if not provider.supports_interruptible:
            refuse("interruptible_not_supported", "The provider has no interruptible capacity.")
        if profile.is_low_latency and not profile.allow_interruptible:
            refuse(
                "interruptible_not_accepted",
                "A low-latency lease needs explicit acceptance of lost episodes.",
            )
    elif not provider.supports_dedicated:
        refuse("dedicated_not_supported", "The provider has no dedicated capacity.")
    return PlacementDecision(profile.profile_id, provider.provider_id, tuple(refusals), missing)


@dataclass(frozen=True)
class LeaseBudgetReservation:
    """Maximum lease exposure held before start, tied to exact profile terms."""

    profile_id: str
    profile_digest: str
    max_lifetime_seconds: int
    rate_cents_per_hour: int
    reserved_cents: int

    def __post_init__(self) -> None:
        _require_text("Profile ID", self.profile_id)
        _require_digest("Profile digest", self.profile_digest)
        _require_int("Maximum lifetime", self.max_lifetime_seconds, minimum=1)
        _require_int("Hourly rate", self.rate_cents_per_hour, minimum=0)
        _require_int("Reserved amount", self.reserved_cents, minimum=0)
        if self.reserved_cents != _lease_cost_cents(
            self.max_lifetime_seconds, self.rate_cents_per_hour
        ):
            raise ComputeProfileError(
                "reservation_mismatch", "The reservation must equal the maximum lease cost."
            )


def reserve_lease_budget(
    profile: ComputeProfile, *, available_budget_cents: int
) -> LeaseBudgetReservation:
    """Calculate the full lifetime cost and refuse when the budget cannot cover it."""
    _require_int("Available budget", available_budget_cents, minimum=0)
    if not profile.operator_approved:
        raise ComputeProfileError("profile_not_approved", "The profile has no operator approval.")
    if profile.topology is ExecutionTopology.EXTERNAL_MULTINODE_JOB:
        raise ComputeProfileError(
            "external_job_not_leasable", "External jobs use a recorded spend limit, not a lease."
        )
    reserved = _lease_cost_cents(profile.max_lifetime_seconds, profile.rate_cents_per_hour)
    if reserved > available_budget_cents:
        raise ComputeProfileError(
            "insufficient_budget",
            f"The lease needs {reserved} cents but {available_budget_cents} are available.",
        )
    return LeaseBudgetReservation(
        profile_id=profile.profile_id,
        profile_digest=profile.profile_digest(),
        max_lifetime_seconds=profile.max_lifetime_seconds,
        rate_cents_per_hour=profile.rate_cents_per_hour,
        reserved_cents=reserved,
    )


def _settlement_status(completed_episodes: int, total_planned_episodes: int) -> SettlementStatus:
    if completed_episodes == total_planned_episodes:
        return SettlementStatus.COMPLETED
    if completed_episodes == 0:
        return SettlementStatus.ABORTED_NO_PROGRESS
    return SettlementStatus.PARTIAL_LOSS


@dataclass(frozen=True)
class LeaseSettlement:
    """Final division of a reservation and the state of its planned episodes.

    ``billable_lease_seconds`` is wall-clock time from lease start to confirmed
    termination, including warm-up and idle time. It splits into ``billed_seconds``,
    which the reservation covers, and ``overrun_seconds`` past the lifetime, which
    ``billed_cents`` does not include.

    ``lost_episodes`` were cut off by a service loss. ``incomplete_episodes`` includes
    them as well as episodes that never started or finished for another reason.
    """

    profile_id: str
    profile_digest: str
    status: SettlementStatus
    max_lifetime_seconds: int
    rate_cents_per_hour: int
    reserved_cents: int
    billed_cents: int
    refund_cents: int
    billable_lease_seconds: int
    billed_seconds: int
    overrun_seconds: int
    total_planned_episodes: int
    completed_episodes: int
    incomplete_episodes: int
    lost_episodes: int
    service_lost: bool

    def __post_init__(self) -> None:
        _require_text("Profile ID", self.profile_id)
        _require_digest("Profile digest", self.profile_digest)
        object.__setattr__(
            self, "status", _closed_value("Settlement status", self.status, SettlementStatus)
        )
        _require_int("max_lifetime_seconds", self.max_lifetime_seconds, minimum=1)
        _require_int("total_planned_episodes", self.total_planned_episodes, minimum=1)
        for name in (
            "rate_cents_per_hour",
            "reserved_cents",
            "billed_cents",
            "refund_cents",
            "billable_lease_seconds",
            "billed_seconds",
            "overrun_seconds",
            "completed_episodes",
            "incomplete_episodes",
            "lost_episodes",
        ):
            _require_int(name, getattr(self, name), minimum=0)
        _require_bool("Service lost flag", self.service_lost)
        self._check_billing()
        self._check_episodes()

    def _check_billing(self) -> None:
        if self.billed_cents + self.refund_cents != self.reserved_cents:
            raise ComputeProfileError(
                "settlement_not_conserved", "Billed and refunded cents must equal the reservation."
            )
        rate = self.rate_cents_per_hour
        if self.reserved_cents != _lease_cost_cents(self.max_lifetime_seconds, rate):
            raise ComputeProfileError(
                "reservation_mismatch", "The reservation must equal the maximum lease cost."
            )
        billed_seconds = min(self.billable_lease_seconds, self.max_lifetime_seconds)
        if (
            self.billed_seconds != billed_seconds
            or self.overrun_seconds != self.billable_lease_seconds - billed_seconds
            or self.billed_cents != _lease_cost_cents(billed_seconds, rate)
        ):
            raise ComputeProfileError(
                "billing_mismatch", "Billing does not match the lease time and hourly rate."
            )

    def _check_episodes(self) -> None:
        if (
            self.completed_episodes + self.incomplete_episodes != self.total_planned_episodes
            or self.lost_episodes > self.incomplete_episodes
        ):
            raise ComputeProfileError(
                "episode_count_mismatch", "Episode counts do not match the planned total."
            )
        if self.completed_episodes and not self.billable_lease_seconds:
            raise ComputeProfileError(
                "completed_without_lease_time", "Episodes cannot complete in a zero-second lease."
            )
        if self.lost_episodes and not self.service_lost:
            raise ComputeProfileError(
                "lost_episodes_without_service_loss", "Lost episodes need a lost service."
            )
        if self.status is not _settlement_status(
            self.completed_episodes, self.total_planned_episodes
        ):
            raise ComputeProfileError(
                "settlement_status_mismatch", "The status does not match the episode counts."
            )


def settle_lease_partial_loss(
    reservation: LeaseBudgetReservation,
    *,
    billable_lease_seconds: int,
    completed_episodes: int,
    total_planned_episodes: int,
    lost_episodes: int,
    service_lost: bool,
) -> LeaseSettlement:
    """Bill lease time, release the remainder and classify unfinished work.

    ``billable_lease_seconds`` is wall-clock time from lease start to confirmed
    termination, including warm-up and idle time. It is not time spent on episodes.
    Callers should round a partial second up. A negative value is refused, and time past
    the reserved lifetime is reported as overrun instead of being billed.

    Status describes the episodes, so a service lost after every episode finished is
    still completed, with ``service_lost`` retained as a separate fact.
    """
    _require_int("Billable lease seconds", billable_lease_seconds, minimum=0)
    _require_int("Completed episodes", completed_episodes, minimum=0)
    _require_int("Planned episodes", total_planned_episodes, minimum=1)
    _require_int("Lost episodes", lost_episodes, minimum=0)
    if completed_episodes + lost_episodes > total_planned_episodes:
        raise ComputeProfileError(
            "episode_count_mismatch", "Completed and lost episodes exceed the planned total."
        )

    billed_seconds = min(billable_lease_seconds, reservation.max_lifetime_seconds)
    billed = _lease_cost_cents(billed_seconds, reservation.rate_cents_per_hour)
    return LeaseSettlement(
        profile_id=reservation.profile_id,
        profile_digest=reservation.profile_digest,
        status=_settlement_status(completed_episodes, total_planned_episodes),
        max_lifetime_seconds=reservation.max_lifetime_seconds,
        rate_cents_per_hour=reservation.rate_cents_per_hour,
        reserved_cents=reservation.reserved_cents,
        billed_cents=billed,
        refund_cents=reservation.reserved_cents - billed,
        billable_lease_seconds=billable_lease_seconds,
        billed_seconds=billed_seconds,
        overrun_seconds=billable_lease_seconds - billed_seconds,
        total_planned_episodes=total_planned_episodes,
        completed_episodes=completed_episodes,
        incomplete_episodes=total_planned_episodes - completed_episodes,
        lost_episodes=lost_episodes,
        service_lost=service_lost,
    )


@dataclass(frozen=True)
class ExternalJobReceipt:
    """Evidence of a finished job that an outside scheduler placed and ran.

    It belongs to the released external request named by ``external_request_digest``, which
    holds the wait, the owner's release and the budget reservation. A job without a final
    receipt has no value of this type, so its request stays open and keeps its reservation.

    Spend above the limit is recorded and flagged rather than rejected, because
    refusing the receipt would hide a real cost. ``profile_digest`` binds the receipt to
    the exact approved terms, not only to a reusable profile name.
    """

    profile_id: str
    profile_digest: str
    kind: ProfileKind
    approved_input_digest: str
    spend_limit_cents: int
    external_job_id: str
    checkpoint_digests: tuple[str, ...]
    final_receipt_digest: str
    actual_spend_cents: int
    hardware_provenance: HardwareProvenance
    external_request_digest: str

    def __post_init__(self) -> None:
        _require_text("Profile ID", self.profile_id)
        _require_digest("Profile digest", self.profile_digest)
        object.__setattr__(self, "kind", _closed_value("Profile kind", self.kind, ProfileKind))
        if self.kind not in EXTERNAL_JOB_KINDS:
            raise ComputeProfileError(
                "not_an_external_job", f"Kind {self.kind.value} does not run as an external job."
            )
        _require_digest("External request digest", self.external_request_digest)
        _require_digest("Approved input digest", self.approved_input_digest)
        _require_int("Spend limit", self.spend_limit_cents, minimum=0)
        _require_text("External job ID", self.external_job_id)
        if not isinstance(self.checkpoint_digests, tuple):
            raise ComputeProfileError("invalid_type", "Checkpoint digests must be a tuple.")
        for digest in self.checkpoint_digests:
            _require_digest("Checkpoint digest", digest)
        _require_digest("Final receipt digest", self.final_receipt_digest)
        _require_int("Actual spend", self.actual_spend_cents, minimum=0)
        if not isinstance(self.hardware_provenance, HardwareProvenance):
            raise ComputeProfileError("invalid_type", "Hardware provenance is required.")

    @property
    def topology(self) -> ExecutionTopology:
        return ExecutionTopology.EXTERNAL_MULTINODE_JOB

    @property
    def spend_limit_exceeded(self) -> bool:
        return self.actual_spend_cents > self.spend_limit_cents

    def receipt_digest(self) -> str:
        return _checked_digest(
            {
                "version": 1,
                "profile_id": self.profile_id,
                "profile_digest": self.profile_digest,
                "kind": self.kind.value,
                "topology": self.topology.value,
                "approved_input_digest": self.approved_input_digest,
                "spend_limit_cents": self.spend_limit_cents,
                "external_job_id": self.external_job_id,
                "checkpoint_digests": list(self.checkpoint_digests),
                "final_receipt_digest": self.final_receipt_digest,
                "actual_spend_cents": self.actual_spend_cents,
                "hardware_provenance": self.hardware_provenance.to_payload(),
                "external_request_digest": self.external_request_digest,
            }
        )


def validate_external_job_receipt(profile: ComputeProfile, receipt: ExternalJobReceipt) -> None:
    """Raise unless a receipt matches the approved external profile it names."""
    if not profile.operator_approved:
        raise ComputeProfileError("profile_not_approved", "The profile has no operator approval.")
    if receipt.profile_id != profile.profile_id or receipt.kind is not profile.kind:
        raise ComputeProfileError("profile_mismatch", "The receipt names a different profile.")
    if receipt.profile_digest != profile.profile_digest():
        raise ComputeProfileError(
            "profile_digest_mismatch", "The receipt was made under different profile terms."
        )
    hardware = receipt.hardware_provenance
    if hardware.accelerator_count and hardware.gpu_class not in profile.allowed_gpu_classes:
        raise ComputeProfileError(
            "gpu_class_not_allowed", "The job used a GPU class the profile does not allow."
        )
    if not profile.min_gpu_count <= hardware.accelerator_count <= profile.max_gpu_count:
        raise ComputeProfileError(
            "gpu_count_not_allowed", "The job's GPU count is outside the profile's range."
        )
