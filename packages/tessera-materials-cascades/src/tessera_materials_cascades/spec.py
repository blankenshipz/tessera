"""The five-level cascade spec: pinned images, evaluator settings, risks and promotion rules.

The spec is data. A plan binds it by the sha256 of ``CascadeSpec.canonical_bytes()``; any change
to an image, setting, risk or threshold is another digest and so another cascade.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, Field, StrictBool, field_validator, model_validator
from tessera_materials import METRICS
from tessera_materials.objectives import AdsorptionConditions
from tessera_materials.plan import CascadeRef, HazardScreenPin
from tessera_materials.types import PLACEHOLDER_DIGEST, Name, Sha256, Text
from tessera_materials_structures import EnergyMethod
from tessera_materials_structures.errors import coded
from tessera_materials_structures.schema import Finite, Record

from .errors import (
    DFT_SETTINGS_INCOMPLETE,
    IMAGE_UNPINNED,
    POTENTIAL_ADAPTER_REQUIRED,
    RISK_MISSING,
    RULE_MALFORMED,
    SPEC_MALFORMED,
    validated,
)

FINAL_LEVEL_NUMBER = 4
Level = Annotated[int, Field(strict=True, ge=0, le=FINAL_LEVEL_NUMBER)]
Evaluator = Literal[
    "validity_screen",
    "mlip_relaxation",
    "adsorption_sampling",
    "dft_check",
    "synthesis_characterization",
]
Comparison = Literal["ge", "le"]
PotentialFamily = Literal["orb", "mattersim", "mace", "uma"]

# kUPS supports these directly. Orb and MatterSim need an adapter, which the stage must pin.
KUPS_NATIVE_POTENTIALS = frozenset({"mace", "uma"})
# Settings a DFT energy cannot be interpreted without.
DFT_CONVERGENCE_SETTINGS = (
    "energy_cutoff_ev",
    "kpoint_spacing_per_angstrom",
    "scf_tolerance_ev",
)

_IMAGE_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,254}")
_IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def _not_placeholder(value: str) -> str:
    if value == PLACEHOLDER_DIGEST:
        raise coded(SPEC_MALFORMED, "the placeholder digest pins nothing")
    return value


PinnedSha256 = Annotated[Sha256, AfterValidator(_not_placeholder)]


class CascadeRecord(Record):
    """An immutable record with a canonical byte form."""

    def canonical_bytes(self) -> bytes:
        """The file to store and deliver; its sha256 is ``digest``."""
        return json.dumps(
            self.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode()

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()


@dataclass(frozen=True)
class LevelDefinition:
    """What one level is. The package fixes these; a spec supplies the pins and bounds."""

    evaluator: Evaluator
    title: str
    typical_decision: str
    risk_id: str
    risk: str
    # Metric name to (unit, the only side a threshold may bound).
    metrics: dict[str, tuple[str, Comparison]]


def _vocabulary(*names: str) -> dict[str, tuple[str, Comparison]]:
    return {
        name: (METRICS[name].unit, "ge" if METRICS[name].direction == "maximize" else "le")
        for name in names
    }


LEVELS: tuple[LevelDefinition, ...] = (
    LevelDefinition(
        "validity_screen",
        "Validity, duplicate and hazard checks",
        "Reject malformed, duplicate or hazardous candidates.",
        "over_strict_filter",
        "Over-strict filters can remove valid disordered structures.",
        _vocabulary("materials.structural_validity", "materials.hazard_screen_pass"),
    ),
    LevelDefinition(
        "mlip_relaxation",
        "Relaxation with a machine-learned interatomic potential",
        "Reject unstable or diverged structures.",
        "outside_training_domain",
        "The potential may be used outside its training domain.",
        {
            **_vocabulary("materials.energy_above_hull"),
            "relaxation.max_force": ("eV/angstrom", "le"),
            "relaxation.volume_change": ("fraction", "le"),
        },
    ),
    LevelDefinition(
        "adsorption_sampling",
        "kUPS sampling and Widom insertion",
        "Rank uptake and selectivity.",
        "rigid_framework_or_potential_error",
        "A rigid framework or an error in the potential can change the ranking.",
        _vocabulary(
            "materials.adsorption_uptake",
            "materials.adsorption_selectivity",
            "materials.working_capacity",
        ),
    ),
    LevelDefinition(
        "dft_check",
        "DFT check of selected energies",
        "Check selected energies.",
        "systematic_functional_error",
        "The functional can carry a systematic error.",
        _vocabulary("materials.energy_above_hull"),
    ),
    LevelDefinition(
        "synthesis_characterization",
        "Synthesis and characterization",
        "Test the claim physically.",
        "wrong_phase_impurity_or_lab_difference",
        "The product may be the wrong phase or impure, and laboratories differ.",
        _vocabulary("materials.synthesis_phase_match"),
    ),
)


class PinnedStageImage(CascadeRecord):
    """The container image a stage runs in. The simulator is inside it, never imported here."""

    image_ref: str
    image_digest: str
    tool_name: Name
    tool_version: Name
    settings_digest: PinnedSha256

    @field_validator("image_ref")
    @classmethod
    def _ref(cls, value: str) -> str:
        if not _IMAGE_REF.fullmatch(value):
            raise coded(IMAGE_UNPINNED, "image_ref is a name without a digest or credentials")
        return value

    @field_validator("image_digest")
    @classmethod
    def _digest_pinned(cls, value: str) -> str:
        if not _IMAGE_DIGEST.fullmatch(value) or value.endswith(PLACEHOLDER_DIGEST):
            raise coded(IMAGE_UNPINNED, "image_digest must be sha256:<64 hex> of a real image")
        return value

    @field_validator("tool_version")
    @classmethod
    def _fixed_version(cls, value: str) -> str:
        if value.lower() in {"latest", "main", "master", "nightly"}:
            raise coded(IMAGE_UNPINNED, f"tool_version {value!r} names a moving target")
        return value

    @property
    def pinned_image(self) -> str:
        return f"{self.image_ref}@{self.image_digest}"


class PotentialPin(CascadeRecord):
    """A machine-learned potential, by the sha256 of its checkpoint."""

    family: PotentialFamily
    model_name: Name
    checkpoint_digest: PinnedSha256


class PotentialAdapterPin(CascadeRecord):
    """The code that lets the sampler use a potential it does not support itself."""

    name: Name
    version: Name
    adapter_digest: PinnedSha256


class RiskRecord(CascadeRecord):
    risk_id: Name
    statement: Text


class Threshold(CascadeRecord):
    metric: str
    comparison: Comparison
    bound: Finite
    unit: str

    def met_by(self, value: float) -> bool:
        return value >= self.bound if self.comparison == "ge" else value <= self.bound


class PromotionRule(CascadeRecord):
    """Every threshold must be met. ``rank_by`` orders candidates and never promotes one."""

    from_level: Annotated[int, Field(strict=True, ge=0, lt=FINAL_LEVEL_NUMBER)]
    to_level: Annotated[int, Field(strict=True, ge=1, le=FINAL_LEVEL_NUMBER)]
    thresholds: Annotated[tuple[Threshold, ...], Field(min_length=1, max_length=16)]
    rank_by: Annotated[tuple[str, ...], Field(max_length=8)] = ()

    @model_validator(mode="after")
    def _coherent(self) -> PromotionRule:
        if self.to_level != self.from_level + 1:
            raise coded(RULE_MALFORMED, "a rule promotes to the next level only")
        known = LEVELS[self.from_level].metrics
        names = [item.metric for item in self.thresholds]
        if len(set(names)) != len(names) or len(set(self.rank_by)) != len(self.rank_by):
            raise coded(RULE_MALFORMED, "a rule names each metric once")
        for name in (*names, *self.rank_by):
            if name not in known:
                raise coded(RULE_MALFORMED, f"level {self.from_level} does not measure {name!r}")
        for item in self.thresholds:
            if (item.unit, item.comparison) != known[item.metric]:
                unit, side = known[item.metric]
                raise coded(RULE_MALFORMED, f"{item.metric} is bounded with {side} in {unit}")
            if item.metric in METRICS and not METRICS[item.metric].admits(item.bound):
                raise coded(RULE_MALFORMED, f"{item.metric} cannot take the value {item.bound}")
        if self.from_level == 0:
            bounds = {item.metric: item.bound for item in self.thresholds}
            if bounds != dict.fromkeys(known, 1.0):
                raise coded(RULE_MALFORMED, "level 0 bounds validity and the hazard screen at 1")
        return self


class StageSpec(CascadeRecord):
    """One level: who evaluates it, with what, its main risk, and the rule for leaving it."""

    level: Level
    evaluator: Evaluator
    executor: Literal["stage_image", "external_lab"]
    typical_decision: Text
    risks: Annotated[tuple[RiskRecord, ...], Field(max_length=16)]
    images: Annotated[tuple[PinnedStageImage, ...], Field(max_length=8)] = ()
    potential: PotentialPin | None = None
    potential_adapter: PotentialAdapterPin | None = None
    energy_method: EnergyMethod | None = None
    adsorption_conditions: AdsorptionConditions | None = None
    requires_charge: StrictBool = False
    requires_spin: StrictBool = False
    promotion: PromotionRule | None = None

    @model_validator(mode="after")
    def _coherent(self) -> StageSpec:
        definition = LEVELS[self.level]
        if self.evaluator != definition.evaluator:
            raise coded(SPEC_MALFORMED, f"level {self.level} is {definition.evaluator}")
        ids = [risk.risk_id for risk in self.risks]
        if definition.risk_id not in ids or len(set(ids)) != len(ids):
            raise coded(
                RISK_MISSING, f"level {self.level} must record the risk {definition.risk_id} once"
            )
        self._check_execution()
        self._check_evaluator_pins()
        final = self.level == FINAL_LEVEL_NUMBER
        if final != (self.promotion is None) or (
            self.promotion is not None and self.promotion.from_level != self.level
        ):
            raise coded(RULE_MALFORMED, "each level but the last has its own promotion rule")
        return self

    def _check_execution(self) -> None:
        physical = self.level == FINAL_LEVEL_NUMBER
        if (self.executor == "external_lab") != physical:
            raise coded(SPEC_MALFORMED, "exactly the last level runs in an external lab")
        if physical and self.images:
            raise coded(SPEC_MALFORMED, "a physical level has no stage image")
        if not physical and not self.images:
            raise coded(IMAGE_UNPINNED, f"level {self.level} needs a pinned stage image")
        tools = [image.tool_name for image in self.images]
        if len(set(tools)) != len(tools):
            raise coded(SPEC_MALFORMED, "a stage lists each tool once")

    def _check_evaluator_pins(self) -> None:
        sampling = self.evaluator == "adsorption_sampling"
        for name, needed in (
            ("potential", sampling or self.evaluator == "mlip_relaxation"),
            ("energy_method", self.evaluator in ("mlip_relaxation", "dft_check")),
            ("adsorption_conditions", sampling),
        ):
            if (getattr(self, name) is not None) != needed:
                verb = "needs" if needed else "takes no"
                raise coded(SPEC_MALFORMED, f"{self.evaluator} {verb} {name}")
        if self.potential_adapter is not None and not sampling:
            raise coded(SPEC_MALFORMED, f"{self.evaluator} takes no potential_adapter")
        if sampling and self.potential is not None:
            native = self.potential.family in KUPS_NATIVE_POTENTIALS
            if not native and self.potential_adapter is None:
                raise coded(
                    POTENTIAL_ADAPTER_REQUIRED,
                    f"kUPS does not support {self.potential.family} itself; pin an adapter",
                )
            if native and self.potential_adapter is not None:
                raise coded(SPEC_MALFORMED, f"{self.potential.family} needs no adapter")
        method = self.energy_method
        if method is None:
            return
        if (method.code, method.code_version) not in {
            (image.tool_name, image.tool_version) for image in self.images
        }:
            raise coded(SPEC_MALFORMED, "energy_method names a code no stage image contains")
        if self.evaluator == "dft_check":
            for key in DFT_CONVERGENCE_SETTINGS:
                value = method.settings.get(key)
                if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
                    raise coded(DFT_SETTINGS_INCOMPLETE, f"DFT settings need a positive {key}")


class CascadeSpec(CascadeRecord):
    """All five levels, in order. ``hazard_screen`` must be the policy the plan pins."""

    schema_version: Literal["1"] = "1"
    cascade_id: Name
    cascade_version: Name
    hazard_screen: HazardScreenPin
    stages: Annotated[tuple[StageSpec, ...], Field(max_length=16)]

    @model_validator(mode="after")
    def _five_levels(self) -> CascadeSpec:
        if [stage.level for stage in self.stages] != list(range(len(LEVELS))):
            raise coded(SPEC_MALFORMED, "a cascade lists levels 0 to 4 once each, in order")
        if self.hazard_screen.policy_digest == PLACEHOLDER_DIGEST:
            raise coded(SPEC_MALFORMED, "hazard_screen pins the placeholder digest")
        return self

    def plan_reference(self) -> CascadeRef:
        """The ``cascade`` value for a Materials plan."""
        return CascadeRef(cascade_id=self.cascade_id, spec_digest=self.digest)


def load_cascade_spec(value: Any) -> CascadeSpec:
    """Validate a spec from its JSON bytes, text, mapping or model."""
    if isinstance(value, str | bytes):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            value = None
    return validated(CascadeSpec, value, SPEC_MALFORMED)
