"""Coded refusals, and the one way this package validates untrusted values.

Hazard-screen refusals keep the ``materials_hazard_*`` codes of ``tessera-materials``.
"""

from __future__ import annotations

from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError
from tessera_materials import MaterialsRefused
from tessera_materials_structures.errors import first_problem

# Protocol and batch
RECORD_MALFORMED = "materials_lab_record_malformed"
INSTRUMENT_COMMAND = "materials_lab_instrument_command_refused"
ITEM_REPEATED = "materials_lab_item_repeated"
HAZARD_SUBJECT_INCOMPLETE = "materials_lab_hazard_subject_incomplete"
PROTOCOL_MISMATCH = "materials_lab_protocol_mismatch"
OWNER_RELEASE_REQUIRED = "materials_lab_owner_release_required"
OWNER_RELEASE_MISMATCH = "materials_lab_owner_release_mismatch"
OWNER_RELEASE_EXPIRED = "materials_lab_owner_release_expired"
OWNER_RELEASE_NOT_YET_VALID = "materials_lab_owner_release_not_yet_valid"

# Reconciliation
STATE_INVALID = "materials_lab_state_invalid"
ITEM_UNKNOWN = "materials_lab_item_unknown"
ITEM_ALREADY_RECONCILED = "materials_lab_item_already_reconciled"
ITEMS_MISSING = "materials_lab_items_missing"
STATE_PHASES_DISAGREE = "materials_lab_state_phases_disagree"
PHASE_EVIDENCE_MISSING = "materials_lab_phase_evidence_missing"
RECEIPT_MISMATCH = "materials_lab_receipt_mismatch"

# XRD
XRD_SETTINGS_INVALID = "materials_lab_xrd_settings_invalid"
XRD_PHASES_INVALID = "materials_lab_xrd_phases_invalid"
XRD_DISAGREEMENT_INCOMPLETE = "materials_lab_xrd_disagreement_incomplete"

# Assays
ASSAY_UNIT_MISMATCH = "materials_lab_assay_unit_mismatch"
ASSAY_BATCH_MISMATCH = "materials_lab_assay_batch_mismatch"
ASSAY_ITEM_UNRECONCILED = "materials_lab_assay_item_unreconciled"
ASSAY_PHASE_UNIDENTIFIED = "materials_lab_assay_phase_unidentified"
ASSAY_TARGET_REFUSED = "materials_lab_assay_target_attribution_refused"
ASSAY_PHASE_MISMATCH = "materials_lab_assay_phase_mismatch"
ASSAY_MIXTURE_UNDECLARED = "materials_lab_assay_mixture_undeclared"

Model = TypeVar("Model", bound=BaseModel)


class LabRefused(MaterialsRefused):
    """The protocol, batch, reconciliation, interpretation or assay is refused."""


def validated(model: type[Model], value: Any) -> Model:
    """Validate ``value``, raising ``LabRefused``.

    An instance is dumped and validated again: a copy can carry changes no validator saw.
    A plain pydantic error has no code of this package; it is ``materials_lab_record_malformed``.
    """
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json", warnings=False)
    try:
        return model.model_validate(value)
    except ValidationError as error:
        code, detail = first_problem(error)
        if not code.startswith("materials_"):
            code = RECORD_MALFORMED
        raise LabRefused(code, detail[:400]) from None
