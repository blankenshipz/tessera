"""What goes into a stage and what may come out of it.

Whether a result passed is derived from its values, never read from a flag the stage sets.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StrictBool, model_validator
from tessera_materials import HazardScreenResult
from tessera_materials.objectives import AdsorptionConditions
from tessera_materials.types import Name, Sha256, Text
from tessera_materials.vocabulary import is_chemical_system
from tessera_materials_structures import HullClaim, Structure
from tessera_materials_structures.errors import coded
from tessera_materials_structures.schema import Finite

from .errors import (
    REJECTED_DISORDER_UNSUPPORTED,
    REJECTED_DIVERGED,
    REJECTED_DUPLICATE,
    REJECTED_HAZARD,
    REJECTED_MALFORMED,
    REJECTED_NOT_CONVERGED,
    REJECTED_PHASE_NOT_CONFIRMED,
    STAGE_OUTPUT_INVALID,
    STAGE_OUTPUT_MISMATCH,
    CascadeRefused,
)
from .spec import LEVELS, CascadeRecord, CascadeSpec, Level, PinnedStageImage

NonNegative = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
Share = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]


class StageInput(CascadeRecord):
    """One candidate at one level, tied to the spec and to the output it was promoted on."""

    schema_version: Literal["1"] = "1"
    spec_digest: Sha256
    stage_digest: Sha256
    level: Level
    candidate_id: Name
    structure: Structure
    prior_output_digest: Sha256 | None = None


class ValidityResult(CascadeRecord):
    """Level 0. ``hazard_screen`` is the record itself, not a summary of it."""

    evaluator: Literal["validity_screen"] = "validity_screen"
    well_formed: StrictBool
    duplicate_of: Name | None = None
    chemical_system: str
    disordered: StrictBool
    disorder_supported: StrictBool
    hazard_screen: HazardScreenResult

    @model_validator(mode="after")
    def _system(self) -> ValidityResult:
        if not is_chemical_system(self.chemical_system):
            raise coded(STAGE_OUTPUT_INVALID, "chemical_system is not sorted element symbols")
        return self

    def rejections(self) -> tuple[str, ...]:
        found = []
        if not self.well_formed:
            found.append(REJECTED_MALFORMED)
        if self.duplicate_of is not None:
            found.append(REJECTED_DUPLICATE)
        if self.disordered and not self.disorder_supported:
            found.append(REJECTED_DISORDER_UNSUPPORTED)
        if self.hazard_screen.outcome != "passed":
            found.append(REJECTED_HAZARD)
        return tuple(found)

    def metrics(self) -> dict[str, float]:
        return {
            "materials.structural_validity": float(self.well_formed),
            "materials.hazard_screen_pass": float(self.hazard_screen.outcome == "passed"),
        }

    def risk_flags(self) -> tuple[str, ...]:
        return ("unsupported_disorder",) if self.disordered and not self.disorder_supported else ()


class RelaxationResult(CascadeRecord):
    """Level 1. The next levels run on the relaxed structure, named here by its digest."""

    evaluator: Literal["mlip_relaxation"] = "mlip_relaxation"
    converged: StrictBool
    diverged: StrictBool
    max_force_ev_per_angstrom: NonNegative
    # Absolute relative change of the cell volume.
    volume_change_fraction: NonNegative
    relaxed_structure_digest: Sha256
    training_domain: Literal["inside", "outside", "unknown"]
    hull: HullClaim

    def rejections(self) -> tuple[str, ...]:
        found = [] if self.converged else [REJECTED_NOT_CONVERGED]
        return tuple([*found, REJECTED_DIVERGED] if self.diverged else found)

    def metrics(self) -> dict[str, float]:
        return {
            "materials.energy_above_hull": self.hull.energy_above_hull_ev_per_atom,
            "relaxation.max_force": self.max_force_ev_per_angstrom,
            "relaxation.volume_change": self.volume_change_fraction,
        }

    def risk_flags(self) -> tuple[str, ...]:
        if self.training_domain == "inside":
            return ()
        return (f"training_domain_{self.training_domain}",)


class AdsorptionResult(CascadeRecord):
    """Level 2. Numbers hold only under ``conditions``."""

    evaluator: Literal["adsorption_sampling"] = "adsorption_sampling"
    converged: StrictBool
    framework: Literal["rigid", "flexible"]
    conditions: AdsorptionConditions
    uptake_mol_per_kg: NonNegative
    uptake_uncertainty_mol_per_kg: NonNegative
    selectivity: NonNegative
    selectivity_uncertainty: NonNegative
    working_capacity_mol_per_kg: Finite

    def rejections(self) -> tuple[str, ...]:
        return () if self.converged else (REJECTED_NOT_CONVERGED,)

    def metrics(self) -> dict[str, float]:
        return {
            "materials.adsorption_uptake": self.uptake_mol_per_kg,
            "materials.adsorption_selectivity": self.selectivity,
            "materials.working_capacity": self.working_capacity_mol_per_kg,
        }

    def risk_flags(self) -> tuple[str, ...]:
        return ("rigid_framework",) if self.framework == "rigid" else ()


class DftResult(CascadeRecord):
    """Level 3. The hull claim carries its method, references and uncertainty."""

    evaluator: Literal["dft_check"] = "dft_check"
    converged: StrictBool
    hull: HullClaim

    def rejections(self) -> tuple[str, ...]:
        return () if self.converged else (REJECTED_NOT_CONVERGED,)

    def metrics(self) -> dict[str, float]:
        return {"materials.energy_above_hull": self.hull.energy_above_hull_ev_per_atom}

    def risk_flags(self) -> tuple[str, ...]:
        return ()


class SynthesisResult(CascadeRecord):
    """Level 4. Only ``target_phase`` tests the claim on the material it was made about."""

    evaluator: Literal["synthesis_characterization"] = "synthesis_characterization"
    reconciled_state: Literal[
        "not_attempted",
        "synthesis_failed",
        "wrong_phase",
        "mixed_phase",
        "target_phase",
        "inconclusive",
    ]
    phase_match_fraction: Share
    receipt_digest: Sha256

    def rejections(self) -> tuple[str, ...]:
        return () if self.reconciled_state == "target_phase" else (REJECTED_PHASE_NOT_CONFIRMED,)

    def metrics(self) -> dict[str, float]:
        return {"materials.synthesis_phase_match": self.phase_match_fraction}

    def risk_flags(self) -> tuple[str, ...]:
        return () if self.reconciled_state == "target_phase" else (self.reconciled_state,)


StageResult = Annotated[
    ValidityResult | RelaxationResult | AdsorptionResult | DftResult | SynthesisResult,
    Field(discriminator="evaluator"),
]


class StageFailure(CascadeRecord):
    """The stage gave no result. That says nothing about the candidate."""

    code: Literal[
        "materials_cascade_stage_crashed",
        "materials_cascade_stage_timed_out",
        "materials_cascade_stage_out_of_memory",
        "materials_cascade_stage_unsupported_input",
    ]
    detail: Text


class StageReport(CascadeRecord):
    """The JSON a stage writes. ``images`` is what it says it ran in; the execution receipt,
    not this report, is the evidence for that."""

    schema_version: Literal["1"] = "1"
    input_digest: Sha256
    images: tuple[PinnedStageImage, ...] = ()
    result: StageResult | None = None
    failure: StageFailure | None = None

    @model_validator(mode="after")
    def _one_ending(self) -> StageReport:
        if (self.result is None) == (self.failure is None):
            raise coded(STAGE_OUTPUT_INVALID, "a stage reports a result or a failure, not both")
        return self


class StageOutput(CascadeRecord):
    """A report checked against its input and stage. ``report_digest`` is of the raw bytes."""

    schema_version: Literal["1"] = "1"
    spec_digest: Sha256
    stage_digest: Sha256
    level: Level
    candidate_id: Name
    structure_digest: Sha256
    prior_output_digest: Sha256 | None = None
    report_digest: Sha256
    report: StageReport

    @model_validator(mode="after")
    def _right_evaluator(self) -> StageOutput:
        result = self.report.result
        if result is not None and result.evaluator != LEVELS[self.level].evaluator:
            raise coded(STAGE_OUTPUT_INVALID, f"level {self.level} got a {result.evaluator} result")
        return self

    @property
    def outcome(self) -> Literal["passed", "rejected", "failed"]:
        """``passed`` means the evaluator found no reason to reject. Thresholds come later."""
        if self.report.failure is not None:
            return "failed"
        return "rejected" if self.codes else "passed"

    @property
    def codes(self) -> tuple[str, ...]:
        if self.report.failure is not None:
            return (self.report.failure.code,)
        return self.report.result.rejections() if self.report.result is not None else ()

    @property
    def metrics(self) -> dict[str, float]:
        return self.report.result.metrics() if self.report.result is not None else {}

    @property
    def risk_flags(self) -> tuple[str, ...]:
        return self.report.result.risk_flags() if self.report.result is not None else ()

    @property
    def next_structure_digest(self) -> str:
        """The structure the next level must evaluate."""
        result = self.report.result
        if isinstance(result, RelaxationResult):
            return result.relaxed_structure_digest
        return self.structure_digest


def _mismatch(detail: str) -> CascadeRefused:
    return CascadeRefused(STAGE_OUTPUT_MISMATCH, detail)


def check_output(spec: CascadeSpec, output: StageOutput) -> None:
    """Refuse an output that was not made by the pinned stage for its own candidate."""
    stage = spec.stages[output.level]
    if (output.spec_digest, output.stage_digest) != (spec.digest, stage.digest):
        raise _mismatch(f"the level {output.level} output belongs to another spec")
    reported = sorted(image.digest for image in output.report.images)
    if reported != sorted(image.digest for image in stage.images):
        raise _mismatch(f"level {output.level} did not run in the pinned images")
    result = output.report.result
    if isinstance(result, ValidityResult):
        screen, pin = result.hazard_screen, spec.hazard_screen
        if screen.candidate_id != output.candidate_id:
            raise _mismatch("the hazard screen covers another candidate")
        if (screen.policy_id, screen.policy_version, screen.policy_digest) != (
            pin.policy_id,
            pin.policy_version,
            pin.policy_digest,
        ):
            raise _mismatch("the hazard screen was not made under the pinned policy")
    elif isinstance(result, RelaxationResult | DftResult):
        if result.hull.candidate_id != output.candidate_id:
            raise _mismatch("the hull claim covers another candidate")
        if stage.energy_method is None or result.hull.method != stage.energy_method:
            raise _mismatch(f"level {output.level} did not use the pinned energy method")
    elif isinstance(result, AdsorptionResult) and result.conditions != stage.adsorption_conditions:
        raise _mismatch("sampling did not use the pinned adsorption conditions")
