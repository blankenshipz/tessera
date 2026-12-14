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

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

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


def canonical_policy_bytes(content: Mapping[str, Any]) -> bytes:
    return json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )


def load_price_only_policy(content: bytes) -> PriceOnlyDelistingPolicy:
    """Parse a policy file, refusing bytes that are not its canonical form.

    The gate stage receives the file's bytes and core compares their sha256 with the plan's
    pin, so a reformatted file would silently pin a different digest.
    """
    try:
        policy = PriceOnlyDelistingPolicy.model_validate(json.loads(content.decode("utf-8")))
    except ValueError as error:
        raise ValueError(f"delisting_policy_invalid: {error}") from None
    if policy.canonical_bytes() != content:
        raise ValueError(
            "delisting_policy_not_canonical: write the file as canonical JSON (sorted keys, "
            "compact separators, no trailing newline) so its digest is stable"
        )
    return policy


# The EXAMPLE policy the digest helper prints. Its values are placeholders, so a LOCKED plan
# that pins its digest is refused (``delisting_policy_is_example``).
EXAMPLE_POLICY = PriceOnlyDelistingPolicy(
    policy_id="example-policy",
    description="EXAMPLE only: placeholder values, not a research choice.",
    disappearance_return=-0.5,
    missing_sessions=10,
)
EXAMPLE_POLICY_DIGEST = EXAMPLE_POLICY.digest
