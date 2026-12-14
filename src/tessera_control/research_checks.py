"""Required checks a research module can demand of a campaign that pins it (ADR 0192 section 3).

A module lists check ids in ``required_checks``. The check ids are core vocabulary: a module
cannot invent one, and the registry refuses a manifest naming an id this table does not know.
Admission fails closed. Every required check of a pinned module must have a verifier on this
instance, and every verifier must pass. A check with no verifier refuses the campaign with
``required_check_unverifiable``; nothing is skipped silently.

``lookahead_reidentification`` is verified by the as-of check (``availability``), which runs
just before these verifiers. The other three are refused until the slice that verifies them
registers its verifier (``register_check_verifier``): ``research_experiment_checks`` verifies
``kill_rule`` and ``beat_baseline_and_null`` from bound experiments, and
``research_split_checks`` verifies ``purged_walk_forward`` from the stage's split locks.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any

from .store import Conflict

LOOKAHEAD_REIDENTIFICATION = "lookahead_reidentification"
PURGED_WALK_FORWARD = "purged_walk_forward"
BEAT_BASELINE_AND_NULL = "beat_baseline_and_null"
KILL_RULE = "kill_rule"

# Every check id a module may require, with what it means (shown in the module list).
KNOWN_CHECKS: dict[str, str] = {
    LOOKAHEAD_REIDENTIFICATION: "every dataset input carries an as-of date and no input was "
    "available after it",
    PURGED_WALK_FORWARD: "evaluation folds are purged walk-forward folds with the module's "
    "embargo, verified against the split locks",
    BEAT_BASELINE_AND_NULL: "the campaign binds a locked gate whose machine-readable criteria "
    "(the bar against baseline and null) are each measured by a bound gate stage",
    KILL_RULE: "the campaign binds the module's current locked plan, with machine-readable "
    "kill_conditions",
}

REQUIRED_CHECK_UNKNOWN = "required_check_unknown"
REQUIRED_CHECK_UNVERIFIABLE = "required_check_unverifiable"
REQUIRED_CHECK_FAILED = "required_check_failed"
REQUIRED_CHECK_CODES = frozenset(
    {REQUIRED_CHECK_UNKNOWN, REQUIRED_CHECK_UNVERIFIABLE, REQUIRED_CHECK_FAILED}
)

Verifier = Callable[[sqlite3.Connection, Any], None]


class RequiredCheckRefused(Conflict, ValueError):  # noqa: N818 - matches Conflict naming
    """A pinned module's required check is unknown, unverifiable here, or failed (409)."""

    def __init__(self, code: str, check: str, detail: str | None = None) -> None:
        self.code = code
        self.check = check
        message = f"{code}: {check}"
        super().__init__(message if detail is None else f"{message}: {detail}")


def _lookahead_verified_by_availability(connection: sqlite3.Connection, spec: Any) -> None:
    """The as-of check already ran with this id in force (see ``check_required_checks``)."""


_VERIFIERS: dict[str, Verifier] = {LOOKAHEAD_REIDENTIFICATION: _lookahead_verified_by_availability}


def unknown_checks(checks: list[str] | tuple[str, ...]) -> list[str]:
    return [check for check in checks if check not in KNOWN_CHECKS]


def register_check_verifier(check: str, verifier: Verifier) -> None:
    """Install the verifier for a known check id (a core slice does this at import)."""
    if check not in KNOWN_CHECKS:
        raise ValueError(f"unknown required check {check!r}")
    _VERIFIERS[check] = verifier


def verifiable_checks() -> tuple[str, ...]:
    return tuple(sorted(_VERIFIERS))


def check_required_checks(
    connection: sqlite3.Connection, spec: Any, checks: tuple[str, ...]
) -> None:
    """Fail closed: refuse unless every required check is known, verifiable and passes."""
    for check in checks:
        if check not in KNOWN_CHECKS:
            raise RequiredCheckRefused(REQUIRED_CHECK_UNKNOWN, check)
        verifier = _VERIFIERS.get(check)
        if verifier is None:
            raise RequiredCheckRefused(
                REQUIRED_CHECK_UNVERIFIABLE,
                check,
                "this instance cannot verify it yet, so a campaign pinning the module is refused",
            )
        verifier(connection, spec)
