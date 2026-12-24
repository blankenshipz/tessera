"""Stage adapters: turn a candidate into the bytes a stage reads, and check what it wrote.

An adapter runs nothing. The instance executes the pinned image, or a laboratory does the work,
and the adapter validates the JSON that comes back.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Protocol, runtime_checkable

from tessera_materials_structures import (
    Structure,
    StructuresError,
    chemical_system,
    require_evaluator_inputs,
    structure_digest,
)

from .contracts import StageInput, StageOutput, StageReport, ValidityResult, check_output
from .errors import (
    CANDIDATE_MALFORMED,
    DISORDER_DROPPED,
    LEVEL_SKIPPED,
    STAGE_INPUT_INVALID,
    STAGE_OUTPUT_INVALID,
    STAGE_OUTPUT_MISMATCH,
    CascadeRefused,
    validated,
)
from .promotion import PromotionDecision
from .spec import LEVELS, CascadeSpec, load_cascade_spec

MAX_REPORT_BYTES = 10_000_000


def prepare_stage_input(
    spec: CascadeSpec,
    *,
    level: int,
    candidate_id: str,
    structure: Any,
    promotion: PromotionDecision | None = None,
) -> StageInput:
    """Build a stage input. Every level above 0 needs the decision that promoted the candidate."""
    spec = load_cascade_spec(spec)
    if type(level) is not int or not 0 <= level < len(LEVELS):
        raise CascadeRefused(STAGE_INPUT_INVALID, "there is no such level")
    structure = validated(Structure, structure, CANDIDATE_MALFORMED)
    if level == 0:
        if promotion is not None:
            raise CascadeRefused(STAGE_INPUT_INVALID, "level 0 follows no promotion")
    elif promotion is None:
        raise CascadeRefused(LEVEL_SKIPPED, f"level {level} needs a promotion from {level - 1}")
    else:
        promotion = validated(PromotionDecision, promotion, STAGE_INPUT_INVALID)
        if not promotion.advance or promotion.to_level != level:
            raise CascadeRefused(LEVEL_SKIPPED, f"the decision does not promote to level {level}")
        if (promotion.spec_digest, promotion.candidate_id, promotion.next_structure_digest) != (
            spec.digest,
            candidate_id,
            structure_digest(structure),
        ):
            raise CascadeRefused(
                STAGE_INPUT_INVALID, "the decision covers another spec, candidate or structure"
            )
    stage_input = validated(
        StageInput,
        {
            "spec_digest": spec.digest,
            "stage_digest": spec.stages[level].digest,
            "level": level,
            "candidate_id": candidate_id,
            "structure": structure.model_dump(mode="json"),
            "prior_output_digest": promotion.output_digest if promotion else None,
        },
        STAGE_INPUT_INVALID,
    )
    _check_input(spec, stage_input)
    return stage_input


def _check_input(spec: CascadeSpec, stage_input: StageInput) -> None:
    stage = spec.stages[stage_input.level]
    if (stage_input.spec_digest, stage_input.stage_digest) != (spec.digest, stage.digest):
        raise CascadeRefused(STAGE_INPUT_INVALID, "the input belongs to another spec")
    if (stage_input.level == 0) != (stage_input.prior_output_digest is None):
        raise CascadeRefused(LEVEL_SKIPPED, "every level above 0 follows from an earlier output")
    try:
        require_evaluator_inputs(
            stage_input.structure, charge=stage.requires_charge, spin=stage.requires_spin
        )
    except StructuresError as error:
        raise CascadeRefused(STAGE_INPUT_INVALID, str(error)) from error


@runtime_checkable
class StageAdapter(Protocol):
    """What the cascade needs from an adapter. Both methods are pure and deterministic."""

    level: int

    def build_request(self, spec: CascadeSpec, stage_input: StageInput) -> bytes:
        """The bytes to deliver to the stage."""
        ...

    def read_output(self, spec: CascadeSpec, stage_input: StageInput, raw: bytes) -> StageOutput:
        """The validated output, or ``CascadeRefused``."""
        ...


class JsonStageAdapter:
    """The reference adapter: canonical JSON in, one ``StageReport`` JSON document out.

    The level 4 request is a document for people to review. It is not a laboratory order; that
    needs its own protocol, hazard screen and owner release.
    """

    def __init__(self, level: int) -> None:
        if type(level) is not int or not 0 <= level < len(LEVELS):
            raise CascadeRefused(STAGE_INPUT_INVALID, "there is no such level")
        self.level = level

    def _checked(self, spec: CascadeSpec, stage_input: StageInput) -> tuple[Any, StageInput]:
        spec = load_cascade_spec(spec)
        stage_input = validated(StageInput, stage_input, STAGE_INPUT_INVALID)
        if stage_input.level != self.level:
            raise CascadeRefused(STAGE_INPUT_INVALID, f"this adapter serves level {self.level}")
        _check_input(spec, stage_input)
        return spec, stage_input

    def build_request(self, spec: CascadeSpec, stage_input: StageInput) -> bytes:
        spec, stage_input = self._checked(spec, stage_input)
        return json.dumps(
            {
                "schema_version": "1",
                "input_digest": stage_input.digest,
                "input": stage_input.model_dump(mode="json"),
                "stage": spec.stages[self.level].model_dump(mode="json"),
                "hazard_screen": spec.hazard_screen.model_dump(mode="json"),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode()

    def read_output(self, spec: CascadeSpec, stage_input: StageInput, raw: bytes) -> StageOutput:
        spec, stage_input = self._checked(spec, stage_input)
        if len(raw) > MAX_REPORT_BYTES:
            raise CascadeRefused(STAGE_OUTPUT_INVALID, "the stage report is too large")
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError):
            raise CascadeRefused(STAGE_OUTPUT_INVALID, "the stage report is not JSON") from None
        report = validated(StageReport, value, STAGE_OUTPUT_INVALID)
        if report.input_digest != stage_input.digest:
            raise CascadeRefused(STAGE_OUTPUT_MISMATCH, "the report answers another input")
        output = validated(
            StageOutput,
            {
                "spec_digest": spec.digest,
                "stage_digest": stage_input.stage_digest,
                "level": self.level,
                "candidate_id": stage_input.candidate_id,
                "structure_digest": structure_digest(stage_input.structure),
                "prior_output_digest": stage_input.prior_output_digest,
                "report_digest": hashlib.sha256(raw).hexdigest(),
                "report": report.model_dump(mode="json"),
            },
            STAGE_OUTPUT_INVALID,
        )
        check_output(spec, output)
        result = report.result
        if isinstance(result, ValidityResult):
            if result.chemical_system != chemical_system(stage_input.structure):
                raise CascadeRefused(STAGE_OUTPUT_MISMATCH, "chemical_system is not the input's")
            if result.disordered != stage_input.structure.is_disordered:
                raise CascadeRefused(
                    DISORDER_DROPPED, "the stage misreports whether the candidate is disordered"
                )
        return output


def reference_adapters() -> tuple[JsonStageAdapter, ...]:
    """One adapter for each level, in order."""
    return tuple(JsonStageAdapter(level) for level in range(len(LEVELS)))
