"""Shared records for the storage retention policy (backups and unreferenced artifacts).

The policy only ever *selects* things to delete; every selection is listed first (dry run),
and every deletion lands on a receipt with the size and digest of what was removed.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

POLICY_FILE = "storage-retention.json"  # operator-owned, inside the state directory
RECEIPT_DIR = "storage-retention"  # private receipts, one JSON file per run
MIN_KEEP = 1  # the newest verified backup is never selected, whatever the policy says
# Names inside the backup root that belong to the platform, never to a person's bundle listing.
QUARANTINE_DIR = ".quarantine"  # bundles moved aside instead of deleted
# A backup in progress: the scheduled pass's ``.backup-auto-<stamp>.partial``, or the deploy and
# ``tessera backup`` writers' ``.backup-<kind>-<stamp>-<id>.partial`` (``backup_staging``).
STAGING_RE = re.compile(r"^\.backup-[a-z]+-\d{8}T\d{6}Z(?:-[0-9a-f]{8})?\.partial$")
AUTO_PREFIX = "backup-auto-"  # a finished scheduled backup: ``backup-auto-<stamp>``
# Upper bound of a configurable backup size (recovery.MAX_CONFIGURABLE_BACKUP_BYTES, 64 GiB).
MAX_SCHEDULED_BACKUP_BYTES = 64 << 30
_GIB = 1 << 30


def is_reserved_backup_name(name: str) -> bool:
    """True for a directory name the platform owns inside the backup root (not a bundle)."""
    return name == QUARANTINE_DIR or STAGING_RE.fullmatch(name) is not None


# Keys added after policies were written: left out of the policy digest while unset (None).
OPTIONAL_DIGEST_KEYS = frozenset(
    {
        "maintenance_read_mib_per_second",
        "pressure_defer_max_minutes",
        "scheduled_backup_defer_live_hours",
    }
)


class RetentionPolicy(BaseModel):
    """Operator policy. Every knob is optional; with none set nothing is ever selected."""

    model_config = ConfigDict(extra="forbid", strict=True)

    backup_root: str | None = None  # directory holding one `tessera backup` bundle per child
    backup_keep_last: int | None = Field(default=None, ge=MIN_KEEP, le=10_000)
    backup_max_age_days: int | None = Field(default=None, ge=1, le=36_500)
    # Free space (bytes) on the backup_root filesystem below which the oldest backups beyond
    # the keep-last floor are selected, oldest first, until the threshold is met.
    disk_free_min_bytes: int | None = Field(default=None, ge=1)
    artifact_max_age_days: int | None = Field(default=None, ge=1, le=36_500)
    # Opt in: free the chunk bytes of large artifacts (for example weights archives) that no
    # manifest lists, whose lease is over and that are older than the operator's orphan age,
    # or whose every manifest was rejected. The quarantine row stays as evidence.
    reclaim_orphaned_large_artifacts: bool = False
    # Opt in: age out the repository's ``.pytest-tmp`` (one basetemp per test run). Each direct
    # child quiet for ``test_scratch_max_age_hours`` is selected; one changed within the last hour
    # is always kept. ``test_scratch_root`` defaults to ``<repository>/.pytest-tmp`` and must be a
    # directory literally named ``.pytest-tmp``; nothing outside it is ever classified.
    reclaim_test_scratch: bool = False
    test_scratch_max_age_hours: int = Field(default=24, ge=1, le=8760)
    test_scratch_root: str | None = None
    # The timer only reports (dry run) unless this is true; a person can always apply by hand.
    auto_apply: bool = False
    # One narrow class the timer applies without ``auto_apply`` (ADR 0289): when free space on
    # the backup filesystem is below ``disk_free_min_bytes``, every timer tick plans backups
    # only, under the ``backup_min_restorable`` floor, and applies that plan. Artifacts, large
    # artifacts and scratch are never touched by it. None: follow ``prune_enabled`` (so an
    # existing policy gains no deletion); ``true`` opts in; ``false`` leaves the tick a report.
    # An explicit ``scheduled_backup_prune: false`` always wins.
    disk_pressure_auto_apply: bool | None = None
    # How often the timer fully re-hashes every backup (restore's own validation) and receipts
    # which ones would no longer restore, including ones a plan never reads (young bundles).
    backup_verify_interval_hours: int = Field(default=24, ge=1, le=8760)
    timer_interval_seconds: int = Field(default=3600, ge=60, le=7 * 86_400)
    # Scheduled backups. Opt-in: only ``true`` turns them on, and it needs ``backup_root``.
    scheduled_backup: bool | None = None
    scheduled_backup_interval_hours: int = Field(default=24, ge=1, le=720)
    # ADR 0313: a timer pass skips (``recent_verified_backup``, counted like ``up_to_date``)
    # while the newest verified backup, a deploy's or a scheduled one, is younger than this many
    # hours (capped at the interval) and, when ``scheduled_backup_recent_max_events`` is set, at
    # most that many events behind the live watermark. 0 turns the skip off.
    scheduled_backup_recent_hours: int = Field(default=6, ge=0, le=168)
    scheduled_backup_recent_max_events: int | None = Field(default=None, ge=0, le=10_000_000)
    # None: the largest configurable size (the disk guard is what protects free space). An
    # explicit value uses the same 1 GiB to 64 GiB range as ``tessera backup --max-backup-bytes``.
    scheduled_backup_max_bytes: int | None = Field(
        default=None, ge=_GIB, le=MAX_SCHEDULED_BACKUP_BYTES
    )
    # Whether the scheduled pass prunes old backups. None: only when ``auto_apply`` is set or
    # ``scheduled_backup`` is explicitly true, so an existing policy never gains a deletion.
    scheduled_backup_prune: bool | None = None
    # Restorable current-schema backups the platform keeps whatever the other rules say.
    backup_min_restorable: int = Field(default=2, ge=2, le=100)
    # Keep the newest backup of each of the newest N UTC days; older ones beyond a day are thinned.
    backup_keep_daily: int | None = Field(default=None, ge=1, le=3650)
    # Move a backup that restore rejects aside (``.quarantine``) instead of deleting it.
    backup_quarantine: bool = True
    backup_quarantine_delete_after_days: int | None = Field(default=None, ge=1, le=3650)
    disk_backup_margin_bytes: int = Field(default=_GIB, ge=0)
    disk_warn_free_bytes: int = Field(default=5 * _GIB, ge=1)
    disk_floor_free_bytes: int = Field(default=_GIB, ge=1)
    # v0.149.0 maintenance pacing (storage_retention_pacing). Unset keys keep their defaults and
    # stay out of the policy digest (``OPTIONAL_DIGEST_KEYS``), so an existing file's digest holds.
    # Byte-rate limit of bundle reads while work is live, MiB/s (unset: 64; 0: unlimited; a
    # nonzero value below 48 is raised to 48 so a paced verification stays within its deadline).
    maintenance_read_mib_per_second: int | None = Field(default=None, ge=0, le=100_000)
    # How long a disk-pressure prune may be deferred while work is live (unset: 120; 0: never).
    pressure_defer_max_minutes: int | None = Field(default=None, ge=0, le=1440)
    # How long a timer scheduled backup may be deferred while work is live (unset: 6; 0: never).
    scheduled_backup_defer_live_hours: int | None = Field(default=None, ge=0, le=24)

    @model_validator(mode="after")
    def _check_scheduling(self) -> RetentionPolicy:
        if self.scheduled_backup is True and self.backup_root is None:
            raise ValueError("scheduled_backup needs backup_root")
        if self.disk_floor_free_bytes >= self.disk_warn_free_bytes:
            raise ValueError("disk_floor_free_bytes must be below disk_warn_free_bytes")
        return self


def scheduled_enabled(policy: RetentionPolicy) -> bool:
    """Scheduled backups run only when the policy turns them on (``scheduled_backup: true``,
    which needs a ``backup_root``). Unset means off, so an upgrade never starts taking backups
    that nothing prunes."""
    return policy.backup_root is not None and policy.scheduled_backup is True


def prune_enabled(policy: RetentionPolicy) -> bool:
    """The scheduled pass may delete old backups under the policy's rules."""
    if policy.scheduled_backup_prune is not None:
        return policy.scheduled_backup_prune
    return policy.auto_apply or policy.scheduled_backup is True


def disk_pressure_enabled(policy: RetentionPolicy) -> bool:
    """The timer may prune backups on its own when the backup filesystem is under pressure.

    Needs a ``backup_root`` and a ``disk_free_min_bytes`` threshold. An explicit
    ``scheduled_backup_prune: false`` always refuses; an explicit ``disk_pressure_auto_apply``
    decides next; unset, it follows ``prune_enabled`` so an existing policy gains no deletion."""
    if policy.backup_root is None or policy.disk_free_min_bytes is None:
        return False
    if policy.scheduled_backup_prune is False:
        return False
    if policy.disk_pressure_auto_apply is not None:
        return policy.disk_pressure_auto_apply
    return prune_enabled(policy)


def retention_rule_set(policy: RetentionPolicy) -> bool:
    """Some rule decides when a backup may be removed."""
    return any(
        value is not None
        for value in (
            policy.backup_keep_last,
            policy.backup_max_age_days,
            policy.backup_keep_daily,
        )
    )


@dataclass(frozen=True)
class Candidate:
    """One thing the policy would delete (or must keep), with why."""

    # unrestorable_backup, abandoned_incomplete: only listed under the explicit
    # remove-unrestorable flag
    kind: Literal[
        "backup",
        "unrestorable_backup",
        "abandoned_incomplete",
        "artifact",
        "large_artifact",
        "test_scratch",
    ]
    ref: str  # backup id, or artifact id (an unrestorable backup: its directory name)
    path: str  # backup directory (relative to backup_root) or object key; no absolute paths
    size_bytes: int
    # backup: manifest snapshot digest; artifact: object digest; unrestorable backup: the
    # directory's identity fingerprint (apply refuses if it changed)
    sha256: str
    created_at: str  # ISO-8601 UTC
    decision: Literal["delete", "keep"]
    reasons: list[str] = field(
        default_factory=list
    )  # e.g. ["max_age"], ["keep_last"], ["referenced"]
    project_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Plan:
    generated_at: str
    policy_digest: str
    candidates: list[Candidate]
    skipped: list[dict[str, Any]] = field(default_factory=list)  # unreadable/unverified items
    backups_only: bool = False
    remove_unrestorable: bool = False

    def deletions(self) -> list[Candidate]:
        return [c for c in self.candidates if c.decision == "delete"]

    def digest(self) -> str:
        """Stable digest of exactly what would be deleted, under which policy and options;
        apply must present it. It does not cover what is kept: the rules about survivors (the
        keep floor, two restorable backups before an unrestorable one is removed) are enforced
        by full re-hashes right before the first deletion, not by this digest."""
        import hashlib

        body = json.dumps(
            {
                "policy_digest": self.policy_digest,
                "backups_only": self.backups_only,
                "remove_unrestorable": self.remove_unrestorable,
                "deletions": [(c.kind, c.ref, c.size_bytes, c.sha256) for c in self.deletions()],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(body.encode()).hexdigest()

    def as_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "policy_digest": self.policy_digest,
            "plan_digest": self.digest(),
            "backups_only": self.backups_only,
            "remove_unrestorable": self.remove_unrestorable,
            "candidates": [c.as_dict() for c in self.candidates],
            "skipped": self.skipped,
        }


def receipt_dir(state_dir: Path) -> Path:
    return state_dir / RECEIPT_DIR
