"""An XRD interpretation: which pattern, measured how, fitted by what, and who disagrees.

The record stores an interpretation made elsewhere. Nothing here fits a pattern.
"""

from __future__ import annotations

import math
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StringConstraints, model_validator
from tessera_materials.types import Name, Text
from tessera_materials_structures.errors import coded

from .errors import XRD_DISAGREEMENT_INCOMPLETE, XRD_PHASES_INVALID, XRD_SETTINGS_INVALID
from .protocol import LabRecord, PhaseRef, PositiveFloat, RealSha256

FRACTION_TOLERANCE = 1e-6
Degrees = Annotated[float, Field(strict=True, ge=0, le=180, allow_inf_nan=False)]
# No user info and no query string: those are where credentials end up.
PatternUri = Annotated[
    str, StringConstraints(pattern=r"^[a-z][a-z0-9+.-]*://[^\s@?#]+$", max_length=1000)
]


class XRDInstrumentSettings(LabRecord):
    """The settings the pattern was measured with, as reported."""

    radiation_source: Text
    wavelength_angstrom: PositiveFloat
    two_theta_min_deg: Degrees
    two_theta_max_deg: Degrees
    step_size_deg: PositiveFloat
    temperature_k: PositiveFloat

    @model_validator(mode="after")
    def _range(self) -> XRDInstrumentSettings:
        width = self.two_theta_max_deg - self.two_theta_min_deg
        if width <= 0 or self.step_size_deg > width:
            raise coded(XRD_SETTINGS_INVALID, "the 2-theta range is empty or below one step")
        return self


class IdentifiedPhase(LabRecord):
    """``weight_fraction`` is None when the phase was identified but not quantified."""

    phase: PhaseRef
    weight_fraction: (
        Annotated[float, Field(strict=True, gt=0, le=1 + FRACTION_TOLERANCE, allow_inf_nan=False)]
        | None
    ) = None


class XRDFit(LabRecord):
    """Fit metrics as the interpreter reported them. ``r_wp`` and ``r_exp`` share one scale.

    Fractions may sum to less than one: the rest is amorphous or unidentified.
    """

    r_wp: PositiveFloat
    r_exp: PositiveFloat
    gof: PositiveFloat
    identified_phases: Annotated[tuple[IdentifiedPhase, ...], Field(max_length=64)]

    @model_validator(mode="after")
    def _phases(self) -> XRDFit:
        ids = [item.phase.phase_id for item in self.identified_phases]
        if len(set(ids)) != len(ids):
            raise coded(XRD_PHASES_INVALID, "a phase is identified twice")
        total = math.fsum(item.weight_fraction or 0 for item in self.identified_phases)
        if total > 1 + FRACTION_TOLERANCE:
            raise coded(XRD_PHASES_INVALID, f"weight fractions sum to {total:.6g}")
        return self


class XRDInterpretation(LabRecord):
    """A flagged disagreement needs notes and a reviewer; an unflagged one may carry neither
    competing phases nor notes, so a dissent cannot be recorded without raising the flag."""

    schema_version: Literal["1"] = "1"
    interpretation_id: Name
    item_id: Name
    pattern_digest: RealSha256
    pattern_uri: PatternUri | None = None
    instrument_settings: XRDInstrumentSettings
    fit: XRDFit
    interpreter: Name
    interpreter_version: Name
    disagreement_flag: StrictBool
    competing_phases: Annotated[tuple[PhaseRef, ...], Field(max_length=64)] = ()
    disagreement_notes: Text | None = None
    reviewer_id: Name | None = None

    @model_validator(mode="after")
    def _disagreement(self) -> XRDInterpretation:
        if self.disagreement_flag:
            if self.disagreement_notes is None or self.reviewer_id is None:
                raise coded(
                    XRD_DISAGREEMENT_INCOMPLETE, "a disagreement needs notes and a reviewer_id"
                )
        elif self.competing_phases or self.disagreement_notes is not None:
            raise coded(
                XRD_DISAGREEMENT_INCOMPLETE, "competing phases or notes need disagreement_flag"
            )
        return self

    @property
    def phases(self) -> tuple[PhaseRef, ...]:
        return tuple(item.phase for item in self.fit.identified_phases)
