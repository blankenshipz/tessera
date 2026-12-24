"""Checks on thermodynamic and novelty *claims*. Nothing here decides that a material is stable.

A stability label is only accepted together with its energy above hull, method, reference
phases, reference-set version, corrections and uncertainty. Energies from different methods
share a hull only through a declared correction. Novelty is always relative to a dated
reference set.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import Annotated, Any, Literal, TypeVar

from pydantic import Field, StrictBool, StrictInt, StrictStr, ValidationError, model_validator

from .errors import StructuresError, coded, first_problem
from .schema import Finite, Record, Text

Uncertainty = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
Setting = StrictBool | StrictInt | Finite | StrictStr


class ThermodynamicClaimError(StructuresError):
    """A thermodynamic or novelty claim is incomplete or inconsistent."""


class EnergyMethod(Record):
    """The code, functional and settings behind an energy. Any difference is another method."""

    code: Text
    code_version: Text
    functional: Text
    settings: Annotated[dict[Text, Setting], Field(min_length=1, max_length=128)]

    @property
    def method_id(self) -> str:
        encoded = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()


class ReferencePhase(Record):
    phase_id: Text
    formula: Text
    energy_ev_per_atom: Finite
    method: EnergyMethod


class CorrectionRecord(Record):
    """A declared mapping of energies from one method onto another."""

    scheme: Text
    version: Text
    from_method_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    to_method_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

    @model_validator(mode="after")
    def _two_methods(self) -> CorrectionRecord:
        if self.from_method_id == self.to_method_id:
            raise coded("correction_same_method", "a correction maps between two methods")
        return self


class HullClaim(Record):
    """An energy above hull with everything needed to interpret it.

    ``corrections`` must be given even when empty. A negative value means the candidate lies
    below a hull built without it.
    """

    candidate_id: Text
    energy_above_hull_ev_per_atom: Finite
    uncertainty_ev_per_atom: Uncertainty
    method: EnergyMethod
    reference_phases: Annotated[tuple[ReferencePhase, ...], Field(min_length=1, max_length=10_000)]
    reference_set_version: Text
    corrections: Annotated[tuple[CorrectionRecord, ...], Field(max_length=64)]

    @model_validator(mode="after")
    def _one_energy_scale(self) -> HullClaim:
        ids = [phase.phase_id for phase in self.reference_phases]
        if len(set(ids)) != len(ids):
            raise coded("reference_phase_repeated", "reference phase ids must be unique")
        target = self.method.method_id
        corrected = {c.from_method_id for c in self.corrections if c.to_method_id == target}
        for phase in self.reference_phases:
            if phase.method.method_id not in corrected | {target}:
                raise coded(
                    "hull_methods_mixed",
                    f"reference phase {phase.phase_id} uses another method and no declared"
                    " correction maps it onto the claim's method",
                )
        return self


class StabilityClaim(Record):
    """A label that cannot exist without its hull claim and the threshold it is judged by."""

    label: Literal["stable", "metastable", "unstable"]
    threshold_ev_per_atom: Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
    hull: HullClaim

    @model_validator(mode="before")
    @classmethod
    def _not_bare(cls, value: Any) -> Any:
        if isinstance(value, str) or (isinstance(value, dict) and value.get("hull") is None):
            raise coded(
                "stability_label_bare",
                "a stability label needs energy above hull, method, references and uncertainty",
            )
        return value

    @model_validator(mode="after")
    def _label_agrees(self) -> StabilityClaim:
        below = self.hull.energy_above_hull_ev_per_atom <= self.threshold_ev_per_atom
        if below != (self.label == "stable"):
            raise coded(
                "stability_label_inconsistent",
                f"label {self.label!r} disagrees with the energy above hull and the threshold",
            )
        return self

    @property
    def threshold_within_uncertainty(self) -> bool:
        """True when the uncertainty reaches the threshold, so the label could flip."""
        gap = abs(self.hull.energy_above_hull_ev_per_atom - self.threshold_ev_per_atom)
        return gap <= self.hull.uncertainty_ev_per_atom


class NoveltyClaim(Record):
    """Whether a candidate was found in one dated reference set; nothing wider."""

    candidate_id: Text
    found_in_reference_set: StrictBool
    reference_set_id: Text
    reference_set_version: Text
    reference_set_date: date
    matching_method: Text

    @model_validator(mode="before")
    @classmethod
    def _against_a_set(cls, value: Any) -> Any:
        needed = ("reference_set_version", "reference_set_date")
        if isinstance(value, str) or (
            isinstance(value, dict) and any(value.get(key) is None for key in needed)
        ):
            raise coded(
                "novelty_reference_missing", "novelty needs a dated, versioned reference set"
            )
        return value

    @property
    def statement(self) -> str:
        """The only wording this claim supports."""
        found = "found" if self.found_in_reference_set else "not found"
        return (
            f"{self.candidate_id} was {found} in {self.reference_set_id}"
            f" {self.reference_set_version} (dated {self.reference_set_date.isoformat()})"
            f" using {self.matching_method}"
        )


Claim = TypeVar("Claim", HullClaim, StabilityClaim, NoveltyClaim)


def validate_claim(model: type[Claim], value: Any) -> Claim:
    """Validate a claim, raising ``ThermodynamicClaimError`` with a stable code."""
    try:
        return model.model_validate(value)
    except ValidationError as error:
        raise ThermodynamicClaimError(*first_problem(error)) from error
