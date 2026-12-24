"""Objective templates. A template fixes the metrics, units and directions; the plan states
every constraint bound and, for adsorption, the conditions the numbers refer to.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import Field, model_validator

from tessera_control.research_models import StrictResearchRequest

from .types import Finite, Name, OmitNone, Positive
from .vocabulary import METRICS, Direction

Comparison = Literal["ge", "le"]
TemplateName = Literal[
    "gas_adsorption_capture", "thermodynamic_discovery", "synthesizable_framework"
]


@dataclass(frozen=True)
class MetricSpec:
    """A metric to optimize, with the unit and direction its definition fixes."""

    metric: str

    @property
    def unit(self) -> str:
        return METRICS[self.metric].unit

    @property
    def direction(self) -> Direction:
        return METRICS[self.metric].direction


@dataclass(frozen=True)
class ConstraintSpec:
    """A metric the plan must bound. The side is fixed; the plan supplies the number."""

    metric: str
    comparison: Comparison

    @property
    def unit(self) -> str:
        return METRICS[self.metric].unit


@dataclass(frozen=True)
class ObjectiveTemplate:
    name: str
    version: str
    display_name: str
    objectives: tuple[MetricSpec, ...]
    constraints: tuple[ConstraintSpec, ...]
    needs_adsorption_conditions: bool = False

    @property
    def metrics(self) -> tuple[str, ...]:
        return tuple(item.metric for item in (*self.objectives, *self.constraints))


_VALID = ConstraintSpec("materials.structural_validity", "ge")
_HAZARD = ConstraintSpec("materials.hazard_screen_pass", "ge")
_HULL = ConstraintSpec("materials.energy_above_hull", "le")

TEMPLATES: dict[str, ObjectiveTemplate] = {
    item.name: item
    for item in (
        ObjectiveTemplate(
            name="gas_adsorption_capture",
            version="1",
            display_name="Gas adsorption and capture",
            objectives=(
                MetricSpec("materials.working_capacity"),
                MetricSpec("materials.adsorption_selectivity"),
                MetricSpec("materials.adsorption_uptake"),
            ),
            constraints=(_HULL, _VALID, _HAZARD),
            needs_adsorption_conditions=True,
        ),
        ObjectiveTemplate(
            name="thermodynamic_discovery",
            version="1",
            display_name="Thermodynamic discovery",
            objectives=(
                MetricSpec("materials.energy_above_hull"),
                MetricSpec("materials.novelty_rate"),
            ),
            constraints=(_VALID, _HAZARD),
        ),
        ObjectiveTemplate(
            name="synthesizable_framework",
            version="1",
            display_name="Synthesizable framework",
            objectives=(
                MetricSpec("materials.synthesis_phase_match"),
                MetricSpec("materials.working_capacity"),
            ),
            constraints=(_HULL, _VALID, _HAZARD),
            needs_adsorption_conditions=True,
        ),
    )
}


class ConstraintBound(StrictResearchRequest):
    metric: str
    comparison: Comparison
    bound: Finite
    unit: str


class AdsorptionConditions(StrictResearchRequest):
    """Uptake, selectivity and working capacity mean nothing without these."""

    adsorbate: Name
    competing_adsorbate: Name
    adsorbate_mole_fraction: Annotated[float, Field(gt=0, lt=1, allow_inf_nan=False)]
    adsorption_temperature_k: Positive
    adsorption_pressure_bar: Positive
    desorption_temperature_k: Positive
    desorption_pressure_bar: Positive


class PlannedObjective(OmitNone):
    """A template with every bound the plan commits to before results exist."""

    template: TemplateName
    template_version: Literal["1"]
    constraints: Annotated[list[ConstraintBound], Field(min_length=1, max_length=16)]
    adsorption_conditions: AdsorptionConditions | None = None

    @model_validator(mode="after")
    def _matches_template(self) -> PlannedObjective:
        template = TEMPLATES[self.template]
        required = {item.metric: item for item in template.constraints}
        given = [item.metric for item in self.constraints]
        if sorted(given) != sorted(required):
            raise ValueError(
                f"objective {template.name} needs exactly one bound for each of"
                f" {', '.join(sorted(required))}"
            )
        for item in self.constraints:
            spec = required[item.metric]
            if (item.comparison, item.unit) != (spec.comparison, spec.unit):
                raise ValueError(
                    f"{item.metric} must be bounded with {spec.comparison} in {spec.unit}"
                )
            if not METRICS[item.metric].admits(item.bound):
                raise ValueError(f"{item.metric} cannot take the value {item.bound}")
            if item.metric == _HAZARD.metric and item.bound != 1:
                raise ValueError("materials.hazard_screen_pass must be bounded at 1")
        if template.needs_adsorption_conditions != (self.adsorption_conditions is not None):
            needs = "needs" if template.needs_adsorption_conditions else "takes no"
            raise ValueError(f"objective {template.name} {needs} adsorption_conditions")
        return self

    @property
    def metrics(self) -> tuple[str, ...]:
        return TEMPLATES[self.template].metrics
