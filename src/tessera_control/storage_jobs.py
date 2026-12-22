"""Platform-owned storage jobs: interfaces and a reconcile dry run (lane 4).

Nothing here schedules itself, is registered with a timer, or is run by the API; an operator
calls these explicitly. The one job with a scheduled entry point is
``StageOutputPlacementJob``, through ``storage_placement_run`` (``tessera storage
placement-run`` and its example timer); the others are interfaces, dry runs or explicit
clean-up. No job deletes, tombstones or rewrites a published object; ``settle_uncertain``
only resolves publishes that never became live.

* ``ScrubJob``: re-reads references at ``sha256`` level in bounded batches and marks
  mismatches ``degraded`` (``verify_remote_references`` already implements one batch).
* ``ReconcileJob``: compares the reference rows with a backend's inventory.
  ``reconcile_dry_run`` is implemented: it lists ``missing`` (a live reference with no
  object), ``size_mismatch`` and ``orphan`` (an object under the profile's prefix that no
  reference or artifact placement names). It reads the backend listing only. References
  whose publish failed without proof that nothing was left behind are ``unconfirmed``.
* ``settle_uncertain``: resolves those, and stale open uploads, for one profile.
* ``LicenceCancelPlan``: for a cancelled licence, which references its policy's
  ``on_cancel`` would keep or tombstone, and which are still locked (``retain_until``).
* ``StageOutputPlacementJob``: places a bounded batch of succeeded stage outputs on the
  ``artifact_large`` profile and reads each back hashed (``stage_output_storage``). Unplaced
  when no profile is configured; ``storage_placement_run`` calls ``run_batch`` in bounded
  runs, never inside a campaign runner tick.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .storage_refs import (
    LIVE_REF_STATES,
    UNCONFIRMED_ABORTS_FROM,
    StorageRef,
    live_references,
)
from .store import LOCAL_ORG_ID

MAX_FINDINGS = 1000


class ScrubJob(Protocol):
    """Verify a bounded batch of references (hashed reads). Returns a report; never
    deletes. ``cursor`` lets a caller continue where the last batch stopped."""

    def run_batch(self, *, limit: int, cursor: str | None = None) -> dict[str, Any]: ...


class StageOutputPlacementJob:
    """The stage-output placement job (``ScrubJob``-shaped ``run_batch``): one bounded,
    idempotent batch per call, continuing from ``cursor`` (the report's ``next_cursor``)."""

    def __init__(
        self,
        state_dir: Path,
        *,
        org_id: str = LOCAL_ORG_ID,
        registry: Any = None,
        verify: str = "sha256",
    ):
        self.state_dir = Path(state_dir)
        self.org_id = org_id
        self.registry = registry
        self.verify = verify

    def run_batch(self, *, limit: int, cursor: str | None = None) -> dict[str, Any]:
        from .stage_output_storage import place_stage_outputs

        return place_stage_outputs(
            self.state_dir,
            org_id=self.org_id,
            limit=limit,
            verify=self.verify,
            registry=self.registry,
            cursor=cursor,
        )


class ReconcileJob(Protocol):
    """Compare references with backend inventory. ``apply`` is intentionally absent until
    an owner-approved repair policy exists."""

    def dry_run(self, profile_id: str) -> ReconcileReport: ...


@dataclass
class ReconcileReport:
    profile_id: str
    backend_kind: str
    references: int = 0
    objects: int = 0
    missing: list[str] = field(default_factory=list)  # reference ids
    size_mismatch: list[str] = field(default_factory=list)  # reference ids
    orphans: list[str] = field(default_factory=list)  # opaque object keys (never names)
    unconfirmed: list[str] = field(default_factory=list)  # reference ids (failed publishes)
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return not (self.missing or self.size_mismatch or self.orphans or self.unconfirmed)

    def to_json(self) -> dict[str, Any]:
        return {
            "backend_kind": self.backend_kind,
            "dry_run": True,
            "missing": self.missing,
            "objects": self.objects,
            "ok": self.ok,
            "orphans": self.orphans,
            "profile_id": self.profile_id,
            "references": self.references,
            "size_mismatch": self.size_mismatch,
            "truncated": self.truncated,
            "unconfirmed": self.unconfirmed,
        }


def _note(target: list[str], value: str, report: ReconcileReport) -> None:
    if len(target) < MAX_FINDINGS:
        target.append(value)
    else:
        report.truncated = True


def _artifact_keys(connection: sqlite3.Connection, backend_kind: str) -> set[tuple[str, ...]]:
    try:
        rows = connection.execute(
            "SELECT tenant_namespace, project_namespace, object_key "
            "FROM project_artifact_placements WHERE backend_kind=?",
            (backend_kind,),
        ).fetchall()
    except sqlite3.OperationalError:
        return set()
    return {tuple(row) for row in rows}


def reconcile_dry_run(connection: sqlite3.Connection, registry, profile_id: str) -> ReconcileReport:
    """References for ``profile_id`` against its backend's listing. Read-only both ways."""
    backend = registry.backend(profile_id)
    report = ReconcileReport(profile_id=profile_id, backend_kind=backend.kind)
    expected: dict[tuple[str, str, str], StorageRef] = {}
    for ref in live_references(connection):
        if ref.profile_id == profile_id and ref.backend_kind == backend.kind:
            expected[(ref.tenant_namespace, ref.project_namespace, ref.object_key)] = ref
    # publishing rows may legitimately have an object (or a pending upload) already
    publishing = {
        tuple(row)
        for row in connection.execute(
            "SELECT tenant_namespace, project_namespace, object_key FROM storage_object_refs "
            "WHERE profile_id=? AND backend_kind=? AND state='publishing'",
            (profile_id, backend.kind),
        )
    }
    artifacts = _artifact_keys(connection, backend.kind)
    report.references = len(expected)
    seen: set[tuple[str, str, str]] = set()
    for tenant, project, key, size in backend.inventory():
        report.objects += 1
        name = (tenant, project, key)
        ref = expected.get(name)
        if ref is None:
            if name not in publishing and name not in artifacts:
                _note(report.orphans, key, report)
            continue
        seen.add(name)
        if size != ref.size:
            _note(report.size_mismatch, ref.ref_id, report)
    for name, ref in expected.items():
        if name not in seen:
            _note(report.missing, ref.ref_id, report)
    for (ref_id,) in connection.execute(
        f"SELECT r.ref_id {UNCONFIRMED_ABORTS_FROM} AND r.profile_id=? AND r.backend_kind=? "
        "ORDER BY r.ref_id",
        (profile_id, backend.kind),
    ):
        _note(report.unconfirmed, ref_id, report)
    return report


def settle_uncertain(state_dir: Path, registry, profile_id: str) -> list[dict[str, str]]:
    """Resolve one profile's stale open uploads and unconfirmed aborts
    (``StoragePublisher.settle_stale_uploads``). An ``uncertain`` outcome stays tracked."""
    from .storage_publish import StoragePublisher

    return StoragePublisher(Path(state_dir), registry).settle_stale_uploads(profile_id=profile_id)


def licence_cancel_plan(
    connection: sqlite3.Connection, licence_label: str, now: str, org_id: str = "org_local"
):
    """Dry run for a cancelled licence: what the approved (or revoked) policy's ``on_cancel``
    asks for. Lists reference ids only; changes nothing. ``held`` references (restored but
    not yet verified) are listed apart: ``verify-refs --release-held`` releases them.
    ``unconfirmed`` lists publishes in progress or failed without proof of absence: a copy may
    exist, so the licence is not cleared while any remains."""
    from .licensed_admission import cancelling_policy

    found = cancelling_policy(connection, licence_label, org_id)
    marks = ",".join("?" for _ in LIVE_REF_STATES)
    rows = connection.execute(
        f"SELECT ref_id, retain_until, held FROM storage_object_refs WHERE org_id=? "
        f"AND licence_label=? AND state IN ({marks}) ORDER BY ref_id",
        (org_id, licence_label, *sorted(LIVE_REF_STATES)),
    ).fetchall()
    unconfirmed = connection.execute(
        "SELECT ref_id FROM storage_object_refs WHERE org_id=? AND licence_label=? "
        "AND state='publishing' ORDER BY ref_id",
        (org_id, licence_label),
    ).fetchall()
    action = "tombstone" if found["policy"]["on_cancel"] == "delete" else "keep"
    plan = {"licence_label": licence_label, "on_cancel": found["policy"]["on_cancel"]}
    plan["policy_digest"] = found["digest"]
    plan["policy_status"] = found["status"]
    plan["dry_run"] = True
    plan[action] = [row[0] for row in rows if not row[2]]
    plan["held"] = [row[0] for row in rows if row[2]]
    plan["unconfirmed"] = [row[0] for row in unconfirmed]
    plan["locked_until"] = {row[0]: row[1] for row in rows if row[1] and row[1] > now}
    return plan
