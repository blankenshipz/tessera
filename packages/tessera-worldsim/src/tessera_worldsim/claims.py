"""Claim types and the evidence each one needs.

A ``WorldSimClaim`` cannot be constructed without evidence that fits it. The rules:

* Every claim needs a metric from its own battery, and every such metric given must meet its
  threshold, so a failed result cannot be hidden behind a passing one.
* Visual-quality metrics support no claim. They may be listed for context and are not counted.
* ``physical_accuracy`` needs real reference data of the kind the metric compares with, for
  either model class. A physics check is not enough: it shows a scene is usable, not accurate.
* ``robotics_stress_scene_eligibility`` needs a passing physics check of that exact scene for an
  explicit world. A learned renderer has no scene to check, so it needs physical-accuracy
  evidence against real reference data.

Evidence here is a declaration bound to digests. This package does not open the reports or
prove that a run happened; core receipts do that.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Literal

from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from ._base import Contract, Finite, Sha256, refusal
from .metrics import WORLDSIM_METRICS, Battery, MetricDefinition, ReferenceKind
from .worlds import DEFAULT_ROBOTICS_USE, ExplicitWorld, LearnedRenderer, RoboticsUse, World

ClaimType = Literal[
    "visual_consistency",
    "long_horizon_stability",
    "action_controllability",
    "physical_accuracy",
    "downstream_policy_value",
    "robotics_stress_scene_eligibility",
]
PhysicsCheck = Literal["import", "unit", "geometry", "collision", "solvability"]
REQUIRED_PHYSICS_CHECKS: tuple[PhysicsCheck, ...] = (
    "import",
    "unit",
    "geometry",
    "collision",
    "solvability",
)
PHYSICAL_CLAIMS: frozenset[ClaimType] = frozenset(
    {"physical_accuracy", "robotics_stress_scene_eligibility"}
)
_CLAIM_BATTERY: dict[ClaimType, Battery] = {
    "visual_consistency": "multi_view_consistency",
    "long_horizon_stability": "long_horizon_stability",
    "action_controllability": "action_response",
    "physical_accuracy": "physical_accuracy",
    "downstream_policy_value": "downstream_value",
}


def claim_battery(claim_type: ClaimType, model_class: str) -> Battery:
    """The battery whose metrics can support a claim about a model class."""
    if claim_type == "robotics_stress_scene_eligibility":
        return "scene_validity" if model_class == "explicit_world" else "physical_accuracy"
    return _CLAIM_BATTERY[claim_type]


class ReferenceUse(Contract):
    """The real reference data a metric was computed against."""

    kind: ReferenceKind
    digest: Sha256


class MetricEvidence(Contract):
    """One measured value, the threshold it was judged by, and the report it came from."""

    kind: Literal["metric"]
    metric: str
    value: Finite
    threshold: Finite
    samples: Annotated[int, Field(ge=1)]
    report_digest: Sha256
    reference: ReferenceUse | None = None

    @model_validator(mode="after")
    def _known_and_in_range(self) -> MetricEvidence:
        definition = WORLDSIM_METRICS.get(self.metric)
        if definition is None:
            raise refusal("metric_unknown", f"{self.metric!r} is not a worldsim metric")
        for label, number in (("value", self.value), ("threshold", self.threshold)):
            if not definition.in_range(number):
                raise refusal("metric_out_of_range", f"{self.metric} {label} is out of range")
        return self

    @property
    def definition(self) -> MetricDefinition:
        return WORLDSIM_METRICS[self.metric]

    @property
    def meets_threshold(self) -> bool:
        return self.definition.meets(self.value, self.threshold)


class PhysicsCheckOutcome(Contract):
    check: PhysicsCheck
    passed: bool


class PhysicsCheckEvidence(Contract):
    """The outcome of the scene checks for one exact scene."""

    kind: Literal["physics_check"]
    scene_digest: Sha256
    report_digest: Sha256
    outcomes: Annotated[list[PhysicsCheckOutcome], Field(min_length=1, max_length=5)]

    @model_validator(mode="after")
    def _one_outcome_per_check(self) -> PhysicsCheckEvidence:
        names = [item.check for item in self.outcomes]
        if len(set(names)) != len(names):
            raise refusal("physics_check_duplicate", "each check may be reported once")
        return self

    @property
    def passed(self) -> bool:
        """True only when every required check ran and passed."""
        passed = {item.check for item in self.outcomes if item.passed}
        return passed == set(REQUIRED_PHYSICS_CHECKS)


Evidence = Annotated[MetricEvidence | PhysicsCheckEvidence, Field(discriminator="kind")]


def _check_metrics(battery: Battery, metrics: Sequence[MetricEvidence]) -> None:
    supporting = [item for item in metrics if item.definition.battery == battery]
    if not supporting:
        raise refusal("claim_evidence_missing", f"the claim needs a {battery} metric")
    for item in supporting:
        needed = item.definition.reference_kind
        if needed is not None and (item.reference is None or item.reference.kind != needed):
            raise refusal("real_reference_required", f"{item.metric} needs {needed} data")
        if not item.meets_threshold:
            raise refusal("claim_threshold_not_met", f"{item.metric} misses its threshold")
    if battery == "long_horizon_stability" and not any(
        item.metric == "worldsim.failure_horizon" for item in supporting
    ):
        raise refusal("failure_horizon_required", "a stability claim must state a failure horizon")


def check_claim(
    claim_type: ClaimType,
    world: ExplicitWorld | LearnedRenderer,
    evidence: Sequence[MetricEvidence | PhysicsCheckEvidence],
) -> None:
    """Raise a coded ``ValueError`` unless the evidence supports the claim."""
    metrics = [item for item in evidence if isinstance(item, MetricEvidence)]
    checks = [item for item in evidence if isinstance(item, PhysicsCheckEvidence)]
    if (
        claim_type in PHYSICAL_CLAIMS
        and metrics
        and not checks
        and all(item.definition.battery == "visual_quality" for item in metrics)
    ):
        raise refusal(
            "visual_quality_is_not_physical_evidence",
            f"visual-quality metrics cannot support {claim_type}",
        )
    if claim_type == "robotics_stress_scene_eligibility" and isinstance(world, ExplicitWorld):
        if not checks:
            raise refusal("physics_check_required", "the scene needs a physics check")
        for item in checks:
            if item.scene_digest != world.scene_digest:
                raise refusal("physics_check_scene_mismatch", "the check is of another scene")
            if not item.passed:
                raise refusal("physics_check_not_passed", "a required check failed or did not run")
        return
    _check_metrics(claim_battery(claim_type, world.model_class), metrics)


class WorldSimClaim(Contract):
    """A claim about one world, valid only with evidence that supports it."""

    claim_type: ClaimType
    world: World
    evidence: Annotated[list[Evidence], Field(min_length=1, max_length=64)]

    @model_validator(mode="after")
    def _supported(self) -> WorldSimClaim:
        check_claim(self.claim_type, self.world, self.evidence)
        return self


def permitted_robotics_use(
    world: ExplicitWorld | LearnedRenderer,
    evidence: Sequence[MetricEvidence | PhysicsCheckEvidence] = (),
) -> RoboticsUse | Literal["physics_stress_scene"]:
    """How a robotics program may use a world, given the evidence so far."""
    try:
        check_claim("robotics_stress_scene_eligibility", world, evidence)
    except PydanticCustomError:
        return DEFAULT_ROBOTICS_USE[world.model_class]
    return "physics_stress_scene"
