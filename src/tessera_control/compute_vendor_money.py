"""The money gate for compute vendors: rates, quotes and caps.

Everything is exact: rates are ``Decimal`` and never ``float``, arithmetic is rational, every
rounding is up, and every comparison is between integer cents. There is no tolerance and no
warn-and-continue path. A number that cannot be read is unknown, and unknown is refused.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

from .compute_vendor_errors import CapExceeded, ComputeVendorError
from .compute_vendors import (
    GpuOffer,
    LaunchBinding,
    LaunchSpec,
    OperatorLimits,
    Quote,
    VendorManifest,
    _Json,
    parse_utc,
    utc_text,
)
from .store import canonical_digest

MAX_SANE_HOURLY_USD = Decimal("1000")
MAX_SANE_AMOUNT_USD = Decimal("1000000")
QUOTE_VALID_SECONDS = 120
HOURS_PER_MONTH = 730
# The most a binding may add to the runtime for provisioning, and the stop margin assumed by a
# gate call that does not say which vendor's margin applies.
MAX_PROVISIONING_ALLOWANCE_SECONDS = 7200
MAX_STOP_MARGIN_SECONDS = 3600
_DECIMAL_RE = re.compile(r"(0|[1-9][0-9]{0,11})(\.[0-9]{1,30})?")

REFUSALS = (
    "rate_unknown",
    "quote_stale",
    "exposure_unknown",
    "duration_unbounded",
    "cap_missing",
    "hourly_rate_cap_exceeded",
    "runtime_cap_exceeded",
    "operator_launch_cap_exceeded",
    "per_launch_cap_exceeded",
    "per_arm_cap_exceeded",
    "remaining_budget_exceeded",
    "caller_watchdog_not_allowed",
    "launched_rate_above_quote",
)


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, str):
        return Decimal(value) if _DECIMAL_RE.fullmatch(value) else None
    if type(value) not in (int, float, Decimal):
        return None
    try:
        # str() of a float is its shortest exact spelling, so 0.69 stays 0.69.
        found = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return found if found.is_finite() else None


def parse_rate_usd(value: Any) -> Decimal | None:
    """A usable hourly rate, or None for anything else. Zero is not a usable rate."""
    found = _decimal(value)
    return found if found is not None and 0 < found <= MAX_SANE_HOURLY_USD else None


def parse_amount_usd(value: Any) -> Decimal | None:
    """A billed amount, which may be zero, or None."""
    found = _decimal(value)
    return found if found is not None and 0 <= found <= MAX_SANE_AMOUNT_USD else None


def rate_text(rate: Decimal | None) -> str | None:
    """A plain decimal string (no exponent), as ``hourly_rate_usd`` holds it."""
    return None if rate is None else format(rate, "f")


def cents_ceil(rate_usd: Decimal, seconds: int) -> int:
    return math.ceil(Fraction(rate_usd) * 100 * seconds / 3600)


def amount_cents_ceil(amount_usd: Decimal) -> int:
    return math.ceil(Fraction(amount_usd) * 100)


def storage_cents_ceil(disk_gb: int, usd_per_gb_month: Decimal, seconds: int) -> int:
    return math.ceil(
        Fraction(usd_per_gb_month) * disk_gb * 100 * seconds / (HOURS_PER_MONTH * 3600)
    )


def billed_seconds_bound(now: datetime, deadline_at: datetime, stop_margin_seconds: int) -> int:
    remaining = math.ceil((deadline_at - now).total_seconds())
    return max(0, remaining) + stop_margin_seconds


def build_quote(
    *,
    spec: LaunchSpec,
    binding: LaunchBinding,
    offer: GpuOffer | None,
    hourly_rate: Decimal | None,
    rate_basis: str,
    storage_included: bool,
    storage_rate_usd_per_gb_month: Decimal | None = None,
    limits: OperatorLimits,
    manifest: VendorManifest,
    now: datetime,
    unmetered: tuple[str, ...] = (),
) -> Quote:
    """The most a launch can cost until its deadline plus the vendor's stop margin.

    ``storage_included`` says the hourly rate already pays for the disk. When it does not and
    the disk rate is unknown, the exposure is unknown and the gate refuses."""
    bound = billed_seconds_bound(now, binding.deadline, manifest.stop_margin_seconds)
    compute = None if hourly_rate is None else cents_ceil(hourly_rate, bound)
    if storage_included:
        storage: int | None = 0
    elif storage_rate_usd_per_gb_month is None:
        storage = None
    else:
        storage = storage_cents_ceil(spec.profile.disk_gb, storage_rate_usd_per_gb_month, bound)
    exposure = (
        None if compute is None or storage is None else compute + storage + limits.reserve_cents
    )
    return Quote(
        vendor_id=manifest.vendor_id,
        spec_digest=spec.digest,
        token=binding.token,
        offer_id=None if offer is None else offer.offer_id,
        vendor_gpu_id=(
            offer.vendor_gpu_id
            if offer is not None
            else spec.profile.vendor_gpu_id or spec.profile.tier or "unknown"
        ),
        gpu_count=spec.profile.gpu_count,
        pricing=spec.profile.pricing,
        hourly_rate_usd=rate_text(hourly_rate),
        rate_basis=rate_basis,
        billed_seconds_bound=bound,
        compute_cents=compute,
        storage_cents=storage,
        reserve_cents=limits.reserve_cents,
        max_exposure_cents=exposure,
        unmetered=unmetered,
        deadline_enforcement=manifest.deadline_enforcement,
        observed_at=utc_text(now),
        valid_seconds=QUOTE_VALID_SECONDS,
    )


@dataclass(frozen=True)
class SpendCaps(_Json):
    """The caller's caps, in cents. The gate checks them, not this class, so that a missing or
    malformed cap is a recorded refusal."""

    per_launch_cents: int
    remaining_budget_cents: int
    per_arm_cents: int | None = None
    arm_committed_cents: int = 0


@dataclass(frozen=True)
class CapDecision(_Json):
    """The gate's yes for one quote. An adapter refuses to launch without it."""

    vendor_id: str
    token: str
    spec_digest: str
    quote_digest: str
    max_exposure_cents: int
    binding_cap_cents: int
    binding_cap: str
    decided_at: str
    expires_at: str

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_json())


def _cap(value: Any, low: int = 0) -> bool:
    return type(value) is int and value >= low


def enforce_caps(
    quote: Quote,
    caps: SpendCaps | None,
    limits: OperatorLimits,
    spec: LaunchSpec,
    now: datetime,
    *,
    stop_margin_seconds: int = MAX_STOP_MARGIN_SECONDS,
) -> CapDecision:
    """Allow the launch, or raise ``CapExceeded``. The first failing rule wins.

    The quote's own seconds are checked too: a binding with a far deadline would otherwise run
    longer than the operator allows although the spec asks for little."""

    def refuse(code: str) -> CapExceeded:
        return CapExceeded(code, vendor_id=quote.vendor_id)

    rate = parse_rate_usd(quote.hourly_rate_usd)
    if rate is None:
        raise refuse("rate_unknown")
    exposure = quote.max_exposure_cents
    if not _cap(exposure):
        raise refuse("exposure_unknown")
    expires = _expires(quote)
    if now > expires or now < _observed(quote) or quote.spec_digest != spec.digest:
        raise refuse("quote_stale")
    if not _cap(quote.billed_seconds_bound, 1):
        raise refuse("duration_unbounded")
    longest = limits.max_runtime_seconds + MAX_PROVISIONING_ALLOWANCE_SECONDS + stop_margin_seconds
    if (
        spec.max_runtime_seconds > limits.max_runtime_seconds
        or quote.billed_seconds_bound > longest
    ):
        raise refuse("runtime_cap_exceeded")
    if (
        quote.deadline_enforcement != "vendor_native"
        and limits.allow_caller_watchdog_deadline is not True
    ):
        raise refuse("caller_watchdog_not_allowed")
    if (
        not isinstance(caps, SpendCaps)
        or not _cap(caps.per_launch_cents, 1)
        or not _cap(caps.remaining_budget_cents)
        or not (caps.per_arm_cents is None or _cap(caps.per_arm_cents))
        or not _cap(caps.arm_committed_cents)
    ):
        raise refuse("cap_missing")
    if cents_ceil(rate, 3600) > limits.max_hourly_rate_cents:
        raise refuse("hourly_rate_cap_exceeded")
    ceilings = [
        ("operator_launch_cap", limits.max_launch_cents),
        ("per_launch_cap", caps.per_launch_cents),
    ]
    if caps.per_arm_cents is not None:
        ceilings.append(("per_arm_cap", caps.per_arm_cents - caps.arm_committed_cents))
    ceilings.append(("remaining_budget", caps.remaining_budget_cents))
    for name, ceiling in ceilings:
        if exposure > ceiling:
            raise refuse(f"{name}_exceeded")
    name, ceiling = min(ceilings, key=lambda item: item[1])
    return CapDecision(
        vendor_id=quote.vendor_id,
        token=quote.token,
        spec_digest=quote.spec_digest,
        quote_digest=quote.digest,
        max_exposure_cents=exposure,
        binding_cap_cents=ceiling,
        binding_cap=name,
        decided_at=utc_text(now),
        expires_at=utc_text(expires),
    )


def _observed(quote: Quote) -> datetime:
    return parse_utc(quote.observed_at)  # type: ignore[return-value]


def _expires(quote: Quote) -> datetime:
    return _observed(quote) + timedelta(seconds=quote.valid_seconds)


def check_decision(
    decision: Any, spec: LaunchSpec, binding: LaunchBinding, quote: Quote, now: datetime
) -> None:
    """Refuse a launch that does not carry the gate's unexpired yes for exactly this launch."""
    if not isinstance(decision, CapDecision):
        raise CapExceeded("cap_missing", vendor_id=quote.vendor_id, operation="launch")
    expires = parse_utc(decision.expires_at)
    if (
        decision.vendor_id != quote.vendor_id
        or decision.vendor_id != binding.vendor_id
        or not decision.token == quote.token == binding.token
        or not decision.spec_digest == quote.spec_digest == binding.spec_digest == spec.digest
        or decision.quote_digest != quote.digest
        or decision.max_exposure_cents != quote.max_exposure_cents
        or decision.max_exposure_cents > decision.binding_cap_cents
        or expires is None
        or now > min(expires, _expires(quote))
    ):
        raise CapExceeded("quote_stale", vendor_id=quote.vendor_id, operation="launch")


def verify_launched_rate(quote: Quote, reported: Any) -> None:
    """The vendor must report a readable rate no higher than the quoted one."""
    quoted, launched = parse_rate_usd(quote.hourly_rate_usd), parse_rate_usd(reported)
    if quoted is None or launched is None or launched > quoted:
        raise CapExceeded(
            "launched_rate_above_quote", vendor_id=quote.vendor_id, operation="launch"
        )


def require_launchable(vendor_id: str, spec: LaunchSpec, limits: OperatorLimits) -> None:
    """What no launch may do yet, whichever adapter: spot capacity, or a tag the operator did
    not allow (a tag can change what runs between two launches)."""
    code = None
    if spec.profile.pricing != "on_demand":
        code = "spot_launch_not_supported"
    elif not spec.image_pinned and not limits.allow_unpinned_image:
        code = "image_not_pinned"
    if code is not None:
        raise ComputeVendorError("invalid_request", code, vendor_id=vendor_id, operation="launch")


def quote_summary(quote: Quote) -> Mapping[str, Any]:
    """What a receipt keeps of a quote."""
    return {**quote.to_json(), "quote_digest": quote.digest}
