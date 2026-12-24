"""Property assays, bound to the phase that was actually identified.

An assay states which phase it is about. ``bind_assay`` checks that statement against the item's
reconciled state. It never fills in or changes the attribution.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, model_validator
from tessera_materials import METRICS
from tessera_materials.types import Name, Text
from tessera_materials_structures.errors import coded
from tessera_materials_structures.schema import Finite

from .errors import (
    ASSAY_BATCH_MISMATCH,
    ASSAY_ITEM_UNRECONCILED,
    ASSAY_MIXTURE_UNDECLARED,
    ASSAY_PHASE_MISMATCH,
    ASSAY_PHASE_UNIDENTIFIED,
    ASSAY_TARGET_REFUSED,
    ASSAY_UNIT_MISMATCH,
    ITEM_UNKNOWN,
    RECORD_MALFORMED,
    LabRefused,
    validated,
)
from .protocol import LabRecord, PhaseRef, RealSha256
from .reconciliation import IDENTIFIED_STATES, BatchReconciliation, LabReceipt


class PropertyAssay(LabRecord):
    """One measured value.

    ``attributed_phase_id`` is the phase the value is reported for. For a product with several
    phases it is the primary one, ``mixed_phase_attribution`` is true and ``phase_mixture``
    lists every identified phase.
    """

    schema_version: Literal["1"] = "1"
    assay_id: Name
    batch_digest: RealSha256
    item_id: Name
    property_name: Name
    value: Finite
    uncertainty: Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
    unit: Text
    conditions: Text
    attributed_phase_id: Name
    mixed_phase_attribution: StrictBool = False
    phase_mixture: Annotated[tuple[Name, ...], Field(max_length=64)] = ()
    data_digest: RealSha256
    receipt: LabReceipt

    @model_validator(mode="after")
    def _coherent(self) -> PropertyAssay:
        metric = METRICS.get(self.property_name)
        if metric is not None and self.unit != metric.unit:
            raise coded(ASSAY_UNIT_MISMATCH, f"{metric.name} is reported in {metric.unit}")
        if metric is not None and not metric.admits(self.value):
            raise coded(RECORD_MALFORMED, f"{metric.name} cannot take the value {self.value}")
        if len(set(self.phase_mixture)) != len(self.phase_mixture):
            raise coded(ASSAY_MIXTURE_UNDECLARED, "phase_mixture lists a phase twice")
        if self.mixed_phase_attribution != bool(self.phase_mixture):
            raise coded(
                ASSAY_MIXTURE_UNDECLARED,
                "mixed_phase_attribution and phase_mixture are given together or not at all",
            )
        return self


class BoundAssay(LabRecord):
    """An assay whose attribution agrees with the reconciled state. Made by ``bind_assay``."""

    assay: PropertyAssay
    state: Literal["wrong_phase", "mixed_phase", "target_phase"]
    phase: PhaseRef
    mixture: tuple[PhaseRef, ...]
    planned_target: PhaseRef
    reconciliation_digest: RealSha256
    # The XRD interpretation and other files that identified the phases.
    phase_evidence_digests: Annotated[tuple[RealSha256, ...], Field(min_length=1)]

    @property
    def measures_pure_target(self) -> bool:
        """True only when the value is evidence about the planned target phase alone."""
        return self.state == "target_phase"


def bind_assay(assay: Any, reconciliation: BatchReconciliation) -> BoundAssay:
    """Bind an assay to its item's identified phase, or refuse it with a code."""
    assay = validated(PropertyAssay, assay)
    return bind_checked_assay(assay, validated(BatchReconciliation, reconciliation))


def bind_checked_assay(
    assay: Any,
    reconciliation: BatchReconciliation,
    reconciliation_digest: str | None = None,
) -> BoundAssay:
    """``bind_assay`` for a ``reconciliation`` that the caller has already validated.

    A reader that binds many assays to one batch validates it once and passes it here, with
    its digest if it has already computed it. The assay itself is validated again.
    """
    assay = validated(PropertyAssay, assay)
    item, claimed = assay.item_id, assay.attributed_phase_id
    if assay.batch_digest != reconciliation.batch_digest:
        raise LabRefused(ASSAY_BATCH_MISMATCH, "the assay belongs to another batch")
    if assay.receipt.lab_id != reconciliation.lab_id:
        raise LabRefused(ASSAY_BATCH_MISMATCH, "the assay is from another laboratory")
    target, entry = reconciliation.target(item), reconciliation.entry(item)
    if target is None:
        raise LabRefused(ITEM_UNKNOWN, f"{item} is not in the batch")
    if entry is None:
        raise LabRefused(ASSAY_ITEM_UNRECONCILED, f"{item} has no reconciled state yet")
    if entry.state not in IDENTIFIED_STATES:
        raise LabRefused(
            ASSAY_PHASE_UNIDENTIFIED, f"{item} is {entry.state}: no phase can carry an assay"
        )

    phases = {phase.phase_id: phase for phase in entry.identified_phases}
    phase = phases.get(claimed)
    if entry.state == "wrong_phase" and claimed == target.phase_id:
        raise LabRefused(
            ASSAY_TARGET_REFUSED, f"{item} is wrong_phase: the target phase was not made"
        )
    if phase is None:
        raise LabRefused(ASSAY_PHASE_MISMATCH, f"{claimed} was not identified in {item}")
    if len(phases) > 1 and set(assay.phase_mixture) != set(phases):
        raise LabRefused(
            ASSAY_MIXTURE_UNDECLARED,
            f"{item} holds several phases: declare all of {', '.join(sorted(phases))}",
        )
    if len(phases) == 1 and assay.mixed_phase_attribution:
        raise LabRefused(ASSAY_PHASE_MISMATCH, f"{item} is one phase, not a mixture")
    xrd = (entry.xrd.digest,) if entry.xrd is not None else ()
    return BoundAssay(
        assay=assay,
        state=entry.state,
        phase=phase,
        mixture=entry.identified_phases if len(phases) > 1 else (),
        planned_target=target,
        reconciliation_digest=(
            reconciliation.digest if reconciliation_digest is None else reconciliation_digest
        ),
        phase_evidence_digests=(*xrd, *entry.evidence_digests),
    )
