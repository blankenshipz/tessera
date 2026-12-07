"""The plan's delisting-policy pin: pure checks, no security-master import (change 4, D-5).

A LOCKED plan pins the delisting-return policy by the sha256 of its canonical JSON file
(sorted keys, compact separators). Two pins are refused because they name no owner choice:

* ``PLACEHOLDER_DIGEST`` (64 zeros), the value the shipped EXAMPLE carries;
* ``RESOLVER_DEFAULT_DIGEST``, the security master's built-in ``textbook-default`` policy.
  An owner who wants those exact numbers must give them a different ``policy_id``, which
  changes the digest. A security-master test keeps this constant equal to
  ``DEFAULT_POLICY.digest`` so drift is caught without importing it here.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any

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
    return None


def pinned_inputs(experiment: Mapping[str, Any]) -> dict[str, str]:
    """The inputs a gate stage must receive under this plan (D-7): the pinned policy file."""
    return {"delisting_policy": _pinned_digest(experiment)}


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
