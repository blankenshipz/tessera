"""Match every planned item to exactly one state.

An item starts unreconciled and moves once, to one of six final states. There is no way back and
no second entry. A batch with items still open is reported as incomplete, never as failed items.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated, Any, Literal, get_args

from pydantic import Field, field_validator, model_validator
from tessera_materials.hazard import Instant
from tessera_materials.types import Name, Text
from tessera_materials_structures.errors import coded

from .errors import (
    ITEM_ALREADY_RECONCILED,
    ITEM_REPEATED,
    ITEM_UNKNOWN,
    ITEMS_MISSING,
    PHASE_EVIDENCE_MISSING,
    RECEIPT_MISMATCH,
    STATE_INVALID,
    STATE_PHASES_DISAGREE,
    LabRefused,
    validated,
)
from .protocol import (
    MAX_BATCH_ITEMS,
    LabProtocol,
    LabRecord,
    PhaseRef,
    RealSha256,
    SynthesisBatchRequest,
    check_protocol,
)
from .xrd import XRDInterpretation

ReconciledState = Literal[
    "not_attempted",
    "synthesis_failed",
    "wrong_phase",
    "mixed_phase",
    "target_phase",
    "inconclusive",
]
RECONCILED_STATES: tuple[str, ...] = get_args(ReconciledState)
# The states in which the product's phases are known.
IDENTIFIED_STATES = frozenset({"wrong_phase", "mixed_phase", "target_phase"})


class LabReceipt(LabRecord):
    """Where an entry came from. ``receipt_digest`` is the sha256 of the laboratory's own
    signed file; checking that signature is up to the instance."""

    lab_id: Name
    receipt_digest: RealSha256
    signed_at: Instant
    operator_id: Name
    notes: Text | None = None


class ItemReconciliation(LabRecord):
    """One item's final state. ``identified_phases`` is empty unless the state identifies any."""

    item_id: Name
    state: ReconciledState
    identified_phases: Annotated[tuple[PhaseRef, ...], Field(max_length=64)] = ()
    xrd: XRDInterpretation | None = None
    # Other characterization files, by sha256.
    evidence_digests: Annotated[tuple[RealSha256, ...], Field(max_length=64)] = ()
    receipt: LabReceipt

    @field_validator("state", mode="before")
    @classmethod
    def _known_state(cls, value: Any) -> Any:
        if not isinstance(value, str) or value not in RECONCILED_STATES:
            raise coded(STATE_INVALID, f"state must be one of {', '.join(RECONCILED_STATES)}")
        return value

    @model_validator(mode="after")
    def _state_agrees(self) -> ItemReconciliation:
        ids = {phase.phase_id for phase in self.identified_phases}
        if len(ids) != len(self.identified_phases):
            raise coded(STATE_PHASES_DISAGREE, "a phase is identified twice")
        if self.xrd is not None and self.xrd.item_id != self.item_id:
            raise coded(STATE_PHASES_DISAGREE, "the XRD interpretation covers another item")
        if self.state not in IDENTIFIED_STATES:
            if ids:
                raise coded(STATE_PHASES_DISAGREE, f"{self.state} identifies no phase")
            return self
        count = len(ids)
        fits = {"target_phase": count == 1, "mixed_phase": count > 1, "wrong_phase": count > 0}
        if not fits[self.state]:
            raise coded(STATE_PHASES_DISAGREE, f"{self.state} cannot list {count} phases")
        if self.xrd is None and not self.evidence_digests:
            raise coded(PHASE_EVIDENCE_MISSING, f"{self.state} needs characterization evidence")
        if self.xrd is not None and set(self.xrd.phases) != set(self.identified_phases):
            raise coded(STATE_PHASES_DISAGREE, "the XRD interpretation identifies other phases")
        return self


class PlannedTarget(LabRecord):
    item_id: Name
    target_phase: PhaseRef


class BatchReconciliation(LabRecord):
    """The planned items of one released batch and the entries recorded so far.

    Immutable: ``settle`` returns a new record. Every version is validated as a whole, so the
    counts and the complete flag are always derived from valid entries.
    """

    schema_version: Literal["1"] = "1"
    batch_id: Name
    lab_id: Name
    batch_digest: RealSha256
    protocol_digest: RealSha256
    released_at: Instant
    planned: Annotated[tuple[PlannedTarget, ...], Field(min_length=1, max_length=MAX_BATCH_ITEMS)]
    entries: tuple[ItemReconciliation, ...] = ()

    @model_validator(mode="after")
    def _one_state_each(self) -> BatchReconciliation:
        targets = {item.item_id: item.target_phase for item in self.planned}
        if len(targets) != len(self.planned):
            raise coded(ITEM_REPEATED, "planned item ids must be unique")
        seen = set()
        for entry in self.entries:
            target = targets.get(entry.item_id)
            if target is None:
                raise coded(ITEM_UNKNOWN, f"{entry.item_id} is not in the batch")
            if entry.item_id in seen:
                raise coded(ITEM_ALREADY_RECONCILED, f"{entry.item_id} already has a state")
            seen.add(entry.item_id)
            made = any(phase.same_phase(target) for phase in entry.identified_phases)
            if (entry.state == "target_phase" and not made) or (
                entry.state == "wrong_phase" and made
            ):
                raise coded(
                    STATE_PHASES_DISAGREE,
                    f"{entry.item_id} is {entry.state} but its phases say otherwise",
                )
            if entry.receipt.lab_id != self.lab_id:
                raise coded(RECEIPT_MISMATCH, "the receipt is from another laboratory")
            if entry.receipt.signed_at < self.released_at:
                raise coded(RECEIPT_MISMATCH, "the receipt is older than the owner release")
        return self

    @property
    def counts(self) -> dict[str, int]:
        """Items per state, all six listed. Open items are in ``missing_item_ids``."""
        found = dict.fromkeys(RECONCILED_STATES, 0)
        for entry in self.entries:
            found[entry.state] += 1
        return found

    @property
    def missing_item_ids(self) -> tuple[str, ...]:
        done = {entry.item_id for entry in self.entries}
        return tuple(item.item_id for item in self.planned if item.item_id not in done)

    @property
    def complete(self) -> bool:
        return not self.missing_item_ids

    def entry(self, item_id: str) -> ItemReconciliation | None:
        return next((entry for entry in self.entries if entry.item_id == item_id), None)

    def target(self, item_id: str) -> PhaseRef | None:
        return next((item.target_phase for item in self.planned if item.item_id == item_id), None)

    def settle(self, entry: Any) -> BatchReconciliation:
        """Give one open item its final state."""
        entry = validated(ItemReconciliation, entry)
        return validated(
            BatchReconciliation, self.model_copy(update={"entries": (*self.entries, entry)})
        )

    def require_complete(self) -> BatchReconciliation:
        checked = validated(BatchReconciliation, self)
        if not checked.complete:
            shown = ", ".join(checked.missing_item_ids[:10])
            raise LabRefused(
                ITEMS_MISSING, f"{len(checked.missing_item_ids)} items have no state: {shown}"
            )
        return checked

    def summary(self) -> BatchSummary:
        checked = validated(BatchReconciliation, self)
        return BatchSummary(
            batch_id=checked.batch_id,
            batch_digest=checked.batch_digest,
            protocol_digest=checked.protocol_digest,
            reconciliation_digest=checked.digest,
            planned=len(checked.planned),
            reconciled=len(checked.entries),
            counts=checked.counts,
            missing_item_ids=checked.missing_item_ids,
            complete=checked.complete,
        )


class BatchSummary(LabRecord):
    """Counts for reading. ``BatchReconciliation`` is the record."""

    batch_id: Name
    batch_digest: RealSha256
    protocol_digest: RealSha256
    reconciliation_digest: RealSha256
    planned: int
    reconciled: int
    counts: dict[ReconciledState, int]
    missing_item_ids: tuple[str, ...]
    complete: bool


def open_reconciliation(request: Any, protocol: LabProtocol) -> BatchReconciliation:
    """Start with every planned item open. ``request`` must run under ``protocol``.

    This does not repeat the hazard and expiry checks of ``require_released_batch``: results
    come back after a screen may have expired, and they must still be recorded.
    """
    request = validated(SynthesisBatchRequest, request)
    check_protocol(request, validated(LabProtocol, protocol))
    batch = request.batch
    return BatchReconciliation(
        batch_id=batch.batch_id,
        lab_id=batch.lab_id,
        batch_digest=batch.digest,
        protocol_digest=batch.protocol_digest,
        released_at=request.owner_release.released_at,
        planned=tuple(
            PlannedTarget(item_id=item.item_id, target_phase=item.target_phase)
            for item in batch.items
        ),
    )


def reconcile_batch(
    request: Any, protocol: LabProtocol, entries: Iterable[Any]
) -> BatchReconciliation:
    """Match all entries at once. A missing, repeated or unknown item refuses the whole batch."""
    opened = open_reconciliation(request, protocol)
    checked = tuple(validated(ItemReconciliation, entry) for entry in entries)
    return opened.model_copy(update={"entries": checked}).require_complete()
