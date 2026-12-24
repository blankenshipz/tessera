"""Import of practice sessions that a robot cell ran locally under an owner-signed envelope.

The cell enforces the envelope and stops the robot. This module reads the record afterwards: it
sends nothing to a cell, and an import never updates a policy in the control plane.
"""

from __future__ import annotations

import hashlib
from collections.abc import Set
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BeforeValidator, Field, model_validator
from tessera_robotics.models import (
    PLACEHOLDER_DIGEST,
    Identifier,
    Positive,
    Sha256,
    StrictModel,
    Text,
    WorkspaceBounds,
    require_unique,
)
from tessera_robotics_datasets.schema import Count

from tessera_robotics_rl.campaigns import PinnedSha256

# Allowed gap between the reported duration and the start and end times.
DURATION_TOLERANCE_S = 1.0
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def _parse_iso(value: Any) -> Any:
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def _require_utc(value: datetime) -> datetime:
    if value.utcoffset() != timedelta(0):
        raise ValueError("timestamp must be in UTC with an explicit offset")
    return value


# ISO 8601 text is accepted because JSON has no datetime. Numbers are not.
UtcTimestamp = Annotated[datetime, BeforeValidator(_parse_iso), AfterValidator(_require_utc)]
NonNegative = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class SignedPracticeEnvelope(StrictModel):
    """Limits the owner signed for one policy on one robot.

    ``owner_signature_sha256`` is the digest of a signature kept elsewhere. This package does not
    verify that signature. ``cell_enforced_locally`` has no default: it must be stated.
    """

    envelope_id: Identifier
    owner_release_id: Identifier
    policy_digest: PinnedSha256
    robot_model: Text
    robot_unit_id: Identifier
    site_id: Identifier
    cell_id: Identifier
    workspace_bounds_m: WorkspaceBounds
    max_force_n: Positive
    max_speed_mps: Positive
    max_duration_s: Positive
    stop_authority: Text
    owner_signature_sha256: PinnedSha256
    issued_at_utc: UtcTimestamp
    expires_at_utc: UtcTimestamp
    cell_enforced_locally: Literal[True]

    @model_validator(mode="after")
    def _valid_period(self) -> SignedPracticeEnvelope:
        if self.expires_at_utc <= self.issued_at_utc:
            raise ValueError("expires_at_utc must be after issued_at_utc")
        return self


class PracticeSessionImport(StrictModel):
    """What the cell reported about one session.

    A session that broke its envelope still parses, so ``validate_practice_session_import`` can
    report every problem. ``control_plane_online_update`` has no default: it must be stated.
    """

    session_id: Identifier
    envelope: SignedPracticeEnvelope
    imported_at_utc: UtcTimestamp
    started_at_utc: UtcTimestamp
    ended_at_utc: UtcTimestamp
    actual_duration_s: NonNegative
    episode_manifests_sha256: Annotated[tuple[PinnedSha256, ...], Field(strict=False)]
    episode_count: Count
    intervention_count: Count
    safety_stop_count: Count
    max_observed_force_n: NonNegative
    max_observed_speed_mps: NonNegative
    local_policy_checkpoint_sha256: PinnedSha256 | None = None
    cell_receipt_sha256: Sha256
    control_plane_online_update: Literal[False]

    @model_validator(mode="after")
    def _distinct_manifests(self) -> PracticeSessionImport:
        require_unique(self.episode_manifests_sha256, "episode_manifests_sha256")
        return self


PracticeIssueCode = Literal[
    "duration_exceeded",
    "duration_mismatch",
    "session_times_out_of_order",
    "outside_envelope_validity",
    "force_exceeded",
    "speed_exceeded",
    "episode_count_mismatch",
    "receipt_missing",
    "owner_release_mismatch",
    "holdout_leakage",
    "holdout_check_incomplete",
    "not_enforced_locally",
    "online_update_forbidden",
]


class PracticeImportIssue(StrictModel):
    code: PracticeIssueCode
    message: str


class PracticeImportReport(StrictModel):
    """``owner_release_checked`` and ``holdout_checked`` are False when the caller did not give
    what those checks need. ``passed`` then says nothing about them."""

    session_id: str
    passed: bool
    owner_release_checked: bool
    holdout_checked: bool
    issues: tuple[PracticeImportIssue, ...]


def validate_practice_session_import(
    session: PracticeSessionImport,
    *,
    expected_owner_release_id: str | None = None,
    holdout_capture_sessions: Set[str] | None = None,
    session_capture_ids: Set[str] | None = None,
) -> PracticeImportReport:
    """Check a session against its envelope, and list every problem found.

    ``holdout_capture_sessions`` and ``session_capture_ids`` are needed together. If the first is
    given and either is empty or missing, the check fails, because leakage could not be ruled out.
    """
    envelope = session.envelope
    issues: list[PracticeImportIssue] = []

    def check(ok: bool, code: PracticeIssueCode, message: str) -> None:
        if not ok:
            issues.append(PracticeImportIssue(code=code, message=message))

    start, end = session.started_at_utc, session.ended_at_utc
    check(
        start <= end <= session.imported_at_utc,
        "session_times_out_of_order",
        "a session must start, then end, then be imported",
    )
    check(
        envelope.issued_at_utc <= start and end <= envelope.expires_at_utc,
        "outside_envelope_validity",
        "the session ran outside the period the envelope is valid for",
    )
    # The elapsed time counts too: an understated duration must not hide an overrun.
    elapsed = (end - start).total_seconds()
    longest = max(session.actual_duration_s, elapsed)
    check(
        longest <= envelope.max_duration_s,
        "duration_exceeded",
        f"{longest} s exceeds {envelope.max_duration_s} s",
    )
    check(
        abs(elapsed - session.actual_duration_s) <= DURATION_TOLERANCE_S,
        "duration_mismatch",
        f"reported {session.actual_duration_s} s, but start and end are {elapsed} s apart",
    )
    check(
        session.max_observed_force_n <= envelope.max_force_n,
        "force_exceeded",
        f"{session.max_observed_force_n} N exceeds {envelope.max_force_n} N",
    )
    check(
        session.max_observed_speed_mps <= envelope.max_speed_mps,
        "speed_exceeded",
        f"{session.max_observed_speed_mps} m/s exceeds {envelope.max_speed_mps} m/s",
    )
    check(
        session.episode_count == len(session.episode_manifests_sha256),
        "episode_count_mismatch",
        "episode_count does not match the number of episode manifests",
    )
    check(
        session.cell_receipt_sha256 not in ("", PLACEHOLDER_DIGEST, EMPTY_SHA256),
        "receipt_missing",
        "the cell receipt is a placeholder or the digest of an empty file",
    )
    if expected_owner_release_id is not None:
        check(
            envelope.owner_release_id == expected_owner_release_id,
            "owner_release_mismatch",
            "the envelope belongs to a different owner release",
        )
    holdout_checked = bool(holdout_capture_sessions) and bool(session_capture_ids)
    if holdout_checked:
        leaked = sorted(holdout_capture_sessions & session_capture_ids)
        check(not leaked, "holdout_leakage", f"holdout capture sessions were used: {leaked}")
    elif holdout_capture_sessions is not None:
        check(
            False,
            "holdout_check_incomplete",
            "non-empty holdout_capture_sessions and session_capture_ids are needed to rule out"
            " leakage",
        )
    # The model already refuses these two. Checked again because model_copy skips validation.
    check(
        envelope.cell_enforced_locally is True,
        "not_enforced_locally",
        "the cell must enforce the envelope locally",
    )
    check(
        session.control_plane_online_update is False,
        "online_update_forbidden",
        "a session must not update a policy online in the control plane",
    )
    return PracticeImportReport(
        session_id=session.session_id,
        passed=not issues,
        owner_release_checked=expected_owner_release_id is not None,
        holdout_checked=holdout_checked,
        issues=tuple(issues),
    )
