"""Operator-configured policy of evidence-based Salad settlement (default off).

Three modes. ``off`` is today's behaviour exactly: nothing is recorded and nothing changes.
``record`` stores an evidence bound beside each full-hold settlement, with no money effect.
``release`` also lets an accepted true-up lower counted amounts, and additionally needs a
recorded owner enablement (not held here).

No file means ``off``. A file that was requested and cannot be used also means ``off``, with a
warning for the health read: here ``off`` is the fail-closed direction, because it is the mode
in which no counted amount can ever be lowered. The constants have floors; a file below a floor
is unusable as a whole, never clamped.
"""

from __future__ import annotations

import threading
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError, model_validator

from .campaign_models import _Strict

SETTLEMENT_POLICY_SCHEMA = "tessera.salad-settlement-policy.v1"
MAX_SETTLEMENT_POLICY_BYTES = 65536
POLICY_UNUSABLE = "salad_settlement_policy_unusable"
POLICY_OFF = "settlement_policy_off"

Mode = Literal["off", "record", "release"]


class SettlementPolicy(_Strict):
    schema_: Annotated[str, Field(alias="schema")]
    mode: Mode
    # Added to the guardian's estimate for billing above the published rate. Floor 25.
    rate_uplift_percent: Annotated[int, Field(strict=True, ge=25, le=1000)] = 25
    # Seconds of billing assumed after the group read stopped. Floor 120.
    tail_seconds: Annotated[int, Field(strict=True, ge=120, le=86400)] = 120
    # How old a period's end must be before its billed total is accepted.
    min_period_age_seconds: Annotated[int, Field(strict=True, ge=3600, le=7_776_000)] = 86400
    # How long before a period's end an attempt's stop must have been observed.
    quiet_seconds: Annotated[int, Field(strict=True, ge=600, le=604_800)] = 3600
    # Added to a billed total before anything is released against it. Floor 10.
    trueup_margin_percent: Annotated[int, Field(strict=True, ge=10, le=1000)] = 10

    @model_validator(mode="after")
    def valid(self) -> SettlementPolicy:
        if self.schema_ != SETTLEMENT_POLICY_SCHEMA:
            raise ValueError(f"schema must be {SETTLEMENT_POLICY_SCHEMA}")
        return self

    model_config = {**_Strict.model_config, "populate_by_name": False}


_lock = threading.Lock()
_policy: SettlementPolicy | None = None
# Set when a policy was requested but could not be used: the mode is off and health says so.
_warning: str | None = None


def load_policy_file(path: Any) -> SettlementPolicy:
    """Read an owner-only (0600, single-link, no symlink) ``--salad-settlement-policy`` file."""
    from .salad_live_check import _private_bytes
    from .salad_workload_jwt import strict_json

    try:
        document = strict_json(_private_bytes(path, MAX_SETTLEMENT_POLICY_BYTES))
        return SettlementPolicy.model_validate(document)
    except (OSError, ValueError, ValidationError):
        raise ValueError(
            "The Salad settlement policy must be an owner-only (0600) absolute JSON file "
            f"holding a valid {SETTLEMENT_POLICY_SCHEMA} document."
        ) from None


def configure(policy: SettlementPolicy | None) -> None:
    global _policy, _warning
    with _lock:
        _policy, _warning = policy, None


def mark_unusable() -> None:
    """A policy was requested and failed to load: the mode is off, with a health warning."""
    global _policy, _warning
    with _lock:
        _policy, _warning = None, POLICY_UNUSABLE


def configure_from_file(path: Any) -> None:
    """Configure from ``path``; no path is off, an unusable file is off with a warning."""
    if path is None:
        configure(None)
        return
    try:
        policy = load_policy_file(path)
    except ValueError:
        mark_unusable()
        return
    configure(policy)


def current() -> SettlementPolicy | None:
    with _lock:
        return _policy


def mode() -> Mode:
    """The effective mode: ``off`` unless a usable policy says otherwise."""
    with _lock:
        return "off" if _policy is None else _policy.mode


def warning() -> str | None:
    """The closed health warning code when a requested policy could not be used."""
    with _lock:
        return _warning


def reset() -> None:
    configure(None)
