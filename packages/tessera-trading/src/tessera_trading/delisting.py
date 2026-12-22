"""The plan's delisting-policy pin: pure checks, no security-master import (change 4, D-5).

A LOCKED plan pins the delisting-return policy by the sha256 of its canonical JSON file
(sorted keys, compact separators). Two pins are refused because they name no owner choice:

* ``PLACEHOLDER_DIGEST`` (64 zeros), the value the shipped EXAMPLE carries;
* ``RESOLVER_DEFAULT_DIGEST``, the security master's built-in ``textbook-default`` policy.
  An owner who wants those exact numbers must give them a different ``policy_id``, which
  changes the digest. A security-master test keeps this constant equal to
  ``DEFAULT_POLICY.digest`` so drift is caught without importing it here;
* ``EXAMPLE_POLICY_DIGEST``, the EXAMPLE price-only policy that
  ``python -m tessera_trading.policy_digest --example`` prints (placeholder values).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

PLACEHOLDER_DIGEST = "0" * 64
RESOLVER_DEFAULT_DIGEST = "1d304c7d3cdd612f4849d7f4d780fc161ab2937d71aeb4ec04bcf874f8e0a36b"


def policy_file_digest(content: bytes) -> str:
    """The sha256 of a policy file's bytes. For canonical JSON this equals the security
    master's ``digest(content)``; reformatted bytes digest differently."""
    return hashlib.sha256(content).hexdigest()


def _pinned_digest(experiment: Mapping[str, Any]) -> str:
    return str((experiment.get("delisting_policy_ref") or {}).get("policy_digest") or "")


def delisting_pin_problem(experiment: Mapping[str, Any]) -> str | None:
    """Why the plan's delisting pin names no owner-chosen policy, or ``None`` if it does."""
    pinned = _pinned_digest(experiment)
    if pinned == PLACEHOLDER_DIGEST:
        return "delisting_policy_placeholder"
    if pinned == RESOLVER_DEFAULT_DIGEST:
        return "delisting_policy_is_resolver_default"
    if pinned == EXAMPLE_POLICY_DIGEST:
        return "delisting_policy_is_example"
    return None


DELISTING_PIN_NAME = "delisting_policy"


def pinned_inputs(experiment: Mapping[str, Any]) -> dict[str, str]:
    """The inputs a gate stage must receive under this plan (D-7): the pinned policy file and
    every entry of the plan's optional ``pinned_inputs`` (name -> sha256)."""
    pins = {
        str(name): str(digest) for name, digest in (experiment.get("pinned_inputs") or {}).items()
    }
    pins[DELISTING_PIN_NAME] = _pinned_digest(experiment)
    return pins


def require_pinned_policy(experiment: Mapping[str, Any], content: bytes) -> str:
    """Refuse a policy file that is not the one the plan pins; return its digest."""
    problem = delisting_pin_problem(experiment)
    if problem is not None:
        raise ValueError(problem)
    actual = policy_file_digest(content)
    if actual != _pinned_digest(experiment):
        raise ValueError(
            f"delisting_policy_digest_mismatch: the plan pins {_pinned_digest(experiment)}, "
            f"the policy file digests to {actual}"
        )
    return actual


# --- A price-only delisting policy file (change 4, next-steps M3) -------------------------
#
# The policy a gate plan pins may use no security-master output at all: one strict return,
# applied from price data alone to every disappearance (a security whose prices stop before
# the end of the test window, with no explanation consulted). The file is canonical JSON so
# its sha256 is the digest the plan pins and core binds to the gate stage's inputs (D-7).
# Values below are framework defaults for the format only; an owner writes their own file.

PRICE_ONLY_POLICY_VERSION = "tessera-trading-price-only-delisting-v1"


class PriceOnlyDelistingPolicy(BaseModel):
    """A delisting policy that reads price data only, never the security master.

    ``disappearance_return`` is applied to every security whose price series ends at least
    ``missing_sessions`` trading sessions before the last session of the data the stage holds
    (the plan names that end). It must not be positive: a missing explanation never flatters
    a backtest.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["tessera-trading-price-only-delisting-v1"] = PRICE_ONLY_POLICY_VERSION
    policy_id: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
    description: Annotated[str, StringConstraints(max_length=1000)] = ""
    inputs: Literal["price_data_only"] = "price_data_only"
    rule: Literal["every_disappearance"] = "every_disappearance"
    disappearance_return: Annotated[float, Field(ge=-1.0, le=0.0)]
    missing_sessions: Annotated[int, Field(ge=1, le=260)]

    def canonical_bytes(self) -> bytes:
        """Canonical JSON (sorted keys, compact separators, ASCII): the file to deliver."""
        return canonical_policy_bytes(self.model_dump(mode="json"))

    @property
    def digest(self) -> str:
        return policy_file_digest(self.canonical_bytes())

    def final_return(self, sessions_missing: int) -> float | None:
        """The terminal return for a series that stopped ``sessions_missing`` sessions before
        the last session of the data the stage holds, or ``None`` if that is not (yet) a
        disappearance."""
        return self.disappearance_return if sessions_missing >= self.missing_sessions else None


# --- The dual-bound file: one digest, two assumed returns --------------------------------
#
# One assumed return hides how much a result depends on it. A v2 file states a harsh and an
# optimistic one; a plan that pins it must gate the harsh series and require the optimistic
# one as a stored diagnostic (``delisting_bounds_problem``).

DUAL_BOUND_POLICY_VERSION = "tessera-trading-price-only-delisting-v2"
BOUND_NAMES = ("harsh", "optimistic")
OPTIMISTIC_LABEL = "delist_optimistic"
# Refusal code: the plan and the policy file disagree about dual bounds, or a dual-bound plan
# does not plan the optimistic score.
DELISTING_BOUNDS_NOT_PLANNED = "delisting_bounds_not_planned"


class DelistingBound(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    disappearance_return: Annotated[float, Field(ge=-1.0, le=0.0, allow_inf_nan=False)]


class DelistingBounds(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    harsh: DelistingBound
    optimistic: DelistingBound

    @model_validator(mode="after")
    def _ordered(self) -> DelistingBounds:
        if not self.harsh.disappearance_return < self.optimistic.disappearance_return:
            raise ValueError("bounds.harsh must be strictly below bounds.optimistic")
        return self


class DualBoundDelistingPolicy(BaseModel):
    """The v1 rule (every disappearance, from prices alone) under two assumed returns, with
    ``-1 <= harsh < optimistic <= 0``. The stage writes one returns output per bound."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["tessera-trading-price-only-delisting-v2"] = DUAL_BOUND_POLICY_VERSION
    policy_id: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
    description: Annotated[str, StringConstraints(max_length=1000)] = ""
    inputs: Literal["price_data_only"] = "price_data_only"
    rule: Literal["every_disappearance"] = "every_disappearance"
    missing_sessions: Annotated[int, Field(ge=1, le=260)]
    bounds: DelistingBounds

    def canonical_bytes(self) -> bytes:
        return canonical_policy_bytes(self.model_dump(mode="json"))

    @property
    def digest(self) -> str:
        return policy_file_digest(self.canonical_bytes())

    def final_return(
        self, sessions_missing: int, *, bound: Literal["harsh", "optimistic"]
    ) -> float | None:
        """As ``PriceOnlyDelistingPolicy.final_return``, for the named bound (no default)."""
        if bound not in BOUND_NAMES:
            raise ValueError("bound must be harsh or optimistic")
        if sessions_missing < self.missing_sessions:
            return None
        return getattr(self.bounds, bound).disappearance_return


DelistingPolicy = PriceOnlyDelistingPolicy | DualBoundDelistingPolicy


def canonical_policy_bytes(content: Mapping[str, Any]) -> bytes:
    return json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )


def load_price_only_policy(content: bytes) -> PriceOnlyDelistingPolicy:
    """Parse a v1 policy file, refusing bytes that are not its canonical form.

    The gate stage receives the file's bytes and core compares their sha256 with the plan's
    pin, so a reformatted file would silently pin a different digest.
    """
    return _load(content, PriceOnlyDelistingPolicy)


def load_delisting_policy(content: bytes) -> DelistingPolicy:
    """Parse a v1 or v2 policy file by its ``version``, with the same canonical-form check.
    It reads no plan; stage code uses ``load_pinned_delisting_policy``."""
    try:
        document = json.loads(content.decode("utf-8"))
    except ValueError as error:
        raise ValueError(f"delisting_policy_invalid: {error}") from None
    dual = isinstance(document, dict) and document.get("version") == DUAL_BOUND_POLICY_VERSION
    return _load(content, DualBoundDelistingPolicy if dual else PriceOnlyDelistingPolicy)


def _load(content: bytes, model: type[Any]) -> Any:
    try:
        policy = model.model_validate(json.loads(content.decode("utf-8")))
    except ValueError as error:
        raise ValueError(f"delisting_policy_invalid: {error}") from None
    if policy.canonical_bytes() != content:
        raise ValueError(
            "delisting_policy_not_canonical: write the file as canonical JSON (sorted keys, "
            "compact separators, no trailing newline) so its digest is stable"
        )
    return policy


def load_pinned_delisting_policy(experiment: Mapping[str, Any], content: bytes) -> DelistingPolicy:
    """The policy a stage applies: the bytes the plan pins, in the format the plan declares.

    Refuses ``delisting_bounds_not_planned`` for a v2 file under a plan without
    ``delisting_policy_ref.bounds: "dual"``, and for a v1 file under a plan with it. Core checks
    only the digest, so this is where the file's version meets the plan."""
    require_pinned_policy(experiment, content)
    policy = load_delisting_policy(content)
    planned = (experiment.get("delisting_policy_ref") or {}).get("bounds") == "dual"
    if isinstance(policy, DualBoundDelistingPolicy) != planned:
        found = "a single-return (v1)" if planned else "a dual-bound (v2)"
        wanted = 'declares bounds: "dual"' if planned else 'does not declare bounds: "dual"'
        raise ValueError(
            f"{DELISTING_BOUNDS_NOT_PLANNED}: {found} policy file under a plan that {wanted}"
        )
    return policy


def _series_kind(series: Any) -> str:
    """The series a plan names: the gate's is ``{"kind": ...}``, a diagnostic's a bare string.
    Core scores either as ``absolute`` when it is unset (``score_terms``)."""
    if isinstance(series, Mapping):
        series = series.get("kind")
    return series or "absolute"


def delisting_bounds_problem(experiment: Mapping[str, Any]) -> str | None:
    """What a plan with ``delisting_policy_ref.bounds: "dual"`` fails to plan, or ``None``.

    It must name ``scoring.gate_output`` (the harsh returns), declare a ``delist_optimistic``
    diagnostic at the gate's ``bps_per_turn`` and series (unset means ``absolute``, as in core,
    never the gate's), and require that diagnostic, from a different output, with
    ``detects_edge: true``."""
    if (experiment.get("delisting_policy_ref") or {}).get("bounds") != "dual":
        return None
    scoring = experiment.get("scoring") or {}
    gate_output = scoring.get("gate_output")
    if gate_output is None:
        return "scoring.gate_output must name the harsh returns output"
    diagnostics = {d["label"]: d for d in scoring.get("diagnostics") or ()}
    optimistic = diagnostics.get(OPTIMISTIC_LABEL)
    if optimistic is None:
        return f"scoring.diagnostics must declare {OPTIMISTIC_LABEL}"
    if optimistic["bps_per_turn"] != scoring["bps_per_turn"]:
        return f"{OPTIMISTIC_LABEL} must use the gate's bps_per_turn"
    gate_series = _series_kind(scoring.get("series"))
    if _series_kind(optimistic.get("series")) != gate_series:
        return f"{OPTIMISTIC_LABEL} must score the gate's series ({gate_series})"
    required = {p["label"]: p for p in scoring.get("prerequisites") or ()}.get(OPTIMISTIC_LABEL)
    if required is None or required.get("detects_edge") is not True:
        return f"scoring.prerequisites must require {OPTIMISTIC_LABEL} with detects_edge: true"
    if (required["stage"], required["output"]) == (scoring.get("gate_stage"), gate_output):
        return f"{OPTIMISTIC_LABEL} must come from its own output, not the harsh gate output"
    return None


# The EXAMPLE policy the digest helper prints. Its values are placeholders, so a LOCKED plan
# that pins its digest is refused (``delisting_policy_is_example``).
EXAMPLE_POLICY = PriceOnlyDelistingPolicy(
    policy_id="example-policy",
    description="EXAMPLE only: placeholder values, not a research choice.",
    disappearance_return=-0.5,
    missing_sessions=10,
)
EXAMPLE_POLICY_DIGEST = EXAMPLE_POLICY.digest
