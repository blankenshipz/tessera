"""Coded refusals, and the one way this package validates untrusted values."""

from __future__ import annotations

from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError
from tessera_materials import MaterialsRefused
from tessera_materials_structures.errors import first_problem

# Spec
SPEC_MALFORMED = "materials_cascade_spec_malformed"
IMAGE_UNPINNED = "materials_cascade_image_unpinned"
RISK_MISSING = "materials_cascade_risk_missing"
RULE_MALFORMED = "materials_cascade_rule_malformed"
POTENTIAL_ADAPTER_REQUIRED = "materials_cascade_potential_adapter_required"
DFT_SETTINGS_INCOMPLETE = "materials_cascade_dft_settings_incomplete"

# Stage input and output
CANDIDATE_MALFORMED = "materials_cascade_candidate_malformed"
STAGE_INPUT_INVALID = "materials_cascade_stage_input_invalid"
STAGE_OUTPUT_INVALID = "materials_cascade_stage_output_invalid"
STAGE_OUTPUT_MISMATCH = "materials_cascade_stage_output_mismatch"
DISORDER_DROPPED = "materials_cascade_disorder_dropped"

# Promotion refusals
UNLOCKED_PROMOTION = "materials_cascade_unlocked_promotion"
LEVEL_SKIPPED = "materials_cascade_level_skipped"
LEVEL_NOT_PASSED = "materials_cascade_level_not_passed"
FINAL_LEVEL = "materials_cascade_final_level"
OUTPUT_REPEATED = "materials_cascade_output_repeated"
HAZARD_UNSCREENED = "materials_cascade_hazard_unscreened"
OWNER_RELEASE_REQUIRED = "materials_cascade_owner_release_required"
OWNER_RELEASE_MISMATCH = "materials_cascade_owner_release_mismatch"
OWNER_RELEASE_EXPIRED = "materials_cascade_owner_release_expired"

# Reasons a candidate does not advance: recorded on a decision, not raised
THRESHOLD_NOT_MET = "materials_cascade_threshold_not_met"
REJECTED_MALFORMED = "materials_cascade_rejected_malformed"
REJECTED_DUPLICATE = "materials_cascade_rejected_duplicate"
REJECTED_HAZARD = "materials_cascade_rejected_hazard"
# Kept apart from "malformed" so that losses to an over-strict filter can be counted.
REJECTED_DISORDER_UNSUPPORTED = "materials_cascade_rejected_disorder_unsupported"
REJECTED_NOT_CONVERGED = "materials_cascade_rejected_not_converged"
REJECTED_DIVERGED = "materials_cascade_rejected_diverged"
REJECTED_PHASE_NOT_CONFIRMED = "materials_cascade_rejected_phase_not_confirmed"

Model = TypeVar("Model", bound=BaseModel)


class CascadeRefused(MaterialsRefused):
    """The cascade spec, stage record or promotion is refused."""


def validated(model: type[Model], value: Any, fallback: str) -> Model:
    """Validate ``value``, raising ``CascadeRefused``.

    An instance is dumped and validated again: a copy can carry changes no validator saw.
    A plain pydantic error has no code of this package, so it is reported as ``fallback``.
    """
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json", warnings=False)
    try:
        return model.model_validate(value)
    except ValidationError as error:
        code, detail = first_problem(error)
        if not code.startswith("materials_"):
            code = fallback
        raise CascadeRefused(code, detail[:400]) from None
