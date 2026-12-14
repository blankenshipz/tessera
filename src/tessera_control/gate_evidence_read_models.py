"""Output models for the split-lock and attempt split-binding reads.

``gate_evidence_api`` returns these payloads as plain dicts; the tool manifest uses these
models to describe them, and tests validate real payloads against them (extra fields are
refused) so the description cannot drift from what the routes return.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LeakageAuditOut(_Strict):
    id: str
    lock_id: str
    kind: str
    reference_lock_id: str | None
    eval_partitions: list[str]
    reference_partitions: list[str]
    key_overlap_count: int
    group_overlap_count: int
    overlap_sample: Any = None  # owner only on the enrolled-agent read
    status: str
    audit_digest: str
    created_at: str


class SplitLockOut(_Strict):
    id: str
    project_id: str
    name: str
    membership_digest: str
    partitions: Any
    member_count: int
    dataset_snapshot_id: str | None
    created_at: str
    created_by_principal_id: str | None = None  # owner only on the enrolled-agent read
    leakage_audits: list[LeakageAuditOut]
    scientific_validity: str


class AttemptSplitBindingOut(_Strict):
    attempt_id: str
    project_id: str
    split_lock_id: str
    seed: int | None
    metrics: Any
    membership_digest: str
    attempt_state_at_binding: str
    bound_at: str
    bound_by_principal_id: str
    split_lock_ids: list[str] | None = None
