"""The plan format: what is evaluated, by which metrics and thresholds, against which data.

A plan is the ``worldsim`` extension of a governed plan experiment. Locking it fixes the
thresholds and reference data before any result exists.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, model_validator

from ._base import Contract, Finite, Identifier, Sha256, Text, refusal
from .claims import ClaimType, MetricEvidence, PhysicsCheckEvidence, WorldSimClaim, claim_battery
from .digests import canonical_digest
from .metrics import WORLDSIM_METRICS, Battery, ReferenceKind
from .worlds import PRIMARY_BATTERY, LearnedRenderer, ModelClass, World, replay_digest

PLAN_FORMAT = "tessera-worldsim-plan-v1"


class ReferencePin(Contract):
    """A dataset snapshot of real reference data. A sealed one is a holdout."""

    name: Identifier
    kind: ReferenceKind
    snapshot_id: Text
    digest: Sha256
    sealed: bool


class PlannedMetric(Contract):
    metric: str
    threshold: Finite


class BatterySelection(Contract):
    """One battery, its metrics with thresholds, and the reference pins it reads."""

    battery: Battery
    metrics: Annotated[list[PlannedMetric], Field(min_length=1, max_length=32)]
    references: Annotated[list[Identifier], Field(max_length=32)] = []  # noqa: RUF012

    @model_validator(mode="after")
    def _metrics_belong(self) -> BatterySelection:
        names = [item.metric for item in self.metrics]
        if len(set(names)) != len(names) or len(set(self.references)) != len(self.references):
            raise refusal("plan_duplicate_entry", f"{self.battery} repeats a metric or reference")
        for item in self.metrics:
            definition = WORLDSIM_METRICS.get(item.metric)
            if definition is None:
                raise refusal("metric_unknown", f"{item.metric!r} is not a worldsim metric")
            if definition.battery != self.battery:
                raise refusal(
                    "metric_battery_mismatch",
                    f"{item.metric} belongs to {definition.battery}, not {self.battery}",
                )
            if not definition.in_range(item.threshold):
                raise refusal("metric_out_of_range", f"{item.metric} threshold is out of range")
        return self


class WorldSimPlan(Contract):
    format: Literal["tessera-worldsim-plan-v1"]
    model_class: ModelClass
    worlds: Annotated[list[World], Field(min_length=1, max_length=1024)]
    batteries: Annotated[list[BatterySelection], Field(min_length=1, max_length=7)]
    reference_pins: Annotated[list[ReferencePin], Field(max_length=64)] = []  # noqa: RUF012
    intended_claims: Annotated[list[ClaimType], Field(max_length=6)] = []  # noqa: RUF012

    @model_validator(mode="after")
    def _consistent(self) -> WorldSimPlan:
        if any(world.model_class != self.model_class for world in self.worlds):
            raise refusal("plan_model_class_mismatch", "every world must be of the plan's class")
        pins = {pin.name: pin for pin in self.reference_pins}
        batteries = {item.battery: item for item in self.batteries}
        for label, entries, unique in (
            ("worlds", self.worlds, {replay_digest(world) for world in self.worlds}),
            ("batteries", self.batteries, batteries),
            ("reference_pins", self.reference_pins, pins),
            ("intended_claims", self.intended_claims, set(self.intended_claims)),
        ):
            if len(unique) != len(entries):
                raise refusal("plan_duplicate_entry", f"{label} must be unique")

        primary = PRIMARY_BATTERY[self.model_class]
        if primary not in batteries:
            raise refusal("plan_primary_battery_missing", f"{self.model_class} needs {primary}")
        if self.model_class == "learned_renderer" and "scene_validity" in batteries:
            raise refusal(
                "plan_battery_not_applicable", "a learned renderer has no exportable scene to test"
            )
        for selection in self.batteries:
            self._check_references(selection, pins)
        for claim_type in self.intended_claims:
            needed = claim_battery(claim_type, self.model_class)
            if needed not in batteries:
                raise refusal("plan_claim_battery_missing", f"{claim_type} needs {needed}")
        self._check_seals()
        return self

    @staticmethod
    def _check_references(selection: BatterySelection, pins: dict[str, ReferencePin]) -> None:
        unknown = [name for name in selection.references if name not in pins]
        if unknown:
            raise refusal("plan_reference_unknown", f"no reference pin named {unknown[0]!r}")
        cited = [pins[name] for name in selection.references]
        for item in selection.metrics:
            needed = WORLDSIM_METRICS[item.metric].reference_kind
            if needed is not None and not any(pin.kind == needed for pin in cited):
                raise refusal("real_reference_required", f"{item.metric} needs a {needed} pin")
        if selection.battery == "downstream_value" and not all(
            pin.sealed for pin in cited if pin.kind == "real_task"
        ):
            raise refusal("plan_real_task_not_sealed", "downstream value needs sealed real tasks")

    def _check_seals(self) -> None:
        sealed = {pin.digest for pin in self.reference_pins if pin.sealed}
        if sealed & {pin.digest for pin in self.reference_pins if not pin.sealed}:
            raise refusal("plan_reference_seal_conflict", "one digest is both sealed and open")
        for world in self.worlds:
            if isinstance(world, LearnedRenderer) and sealed & set(world.input_frames):
                raise refusal("plan_sealed_reference_leak", "a sealed reference is a model input")


def plan_digest(plan: WorldSimPlan) -> str:
    return canonical_digest(plan)


def plan_sealed_inputs(extension: dict) -> list[dict]:
    """Core plan-seal hook: the snapshots one plan extension pins as sealed.

    Pure over the extension. ``[]`` when nothing is sealed. An extension that is not a valid
    plan raises, so core fails closed.
    """
    plan = WorldSimPlan.model_validate(extension)
    return [
        {"name": pin.name, "snapshot_id": pin.snapshot_id, "digest": pin.digest}
        for pin in plan.reference_pins
        if pin.sealed
    ]


def check_claim_against_plan(plan: WorldSimPlan, claim: WorldSimClaim) -> None:
    """Raise a coded ``ValueError`` unless the claim is one the plan declared.

    The world must be a planned one, each claim-battery metric must be planned with the same
    threshold, every planned metric of that battery must be reported, and real reference data
    must be pinned by the battery. Physics checks have no plan threshold; ``check_claim`` binds
    them to the scene.
    """
    if claim.claim_type not in plan.intended_claims:
        raise refusal("claim_not_planned", f"the plan does not intend {claim.claim_type}")
    if replay_digest(claim.world) not in {replay_digest(world) for world in plan.worlds}:
        raise refusal("claim_world_not_planned", "the plan does not evaluate this world")
    needed = claim_battery(claim.claim_type, plan.model_class)
    if any(isinstance(item, PhysicsCheckEvidence) for item in claim.evidence) and (
        needed == "scene_validity"
    ):
        return
    selection = next(item for item in plan.batteries if item.battery == needed)
    planned = {item.metric: item.threshold for item in selection.metrics}
    allowed = {
        (pin.kind, pin.digest) for pin in plan.reference_pins if pin.name in selection.references
    }
    reported = [
        item
        for item in claim.evidence
        if isinstance(item, MetricEvidence) and item.definition.battery == needed
    ]
    for item in reported:
        if item.metric not in planned:
            raise refusal("claim_metric_not_planned", f"{item.metric} is not in the plan")
        if item.threshold != planned[item.metric]:
            raise refusal("claim_threshold_changed", f"{item.metric} threshold differs")
        if item.reference and (item.reference.kind, item.reference.digest) not in allowed:
            raise refusal(
                "claim_reference_not_planned", f"{item.metric} used an unpinned reference"
            )
    unreported = sorted(set(planned) - {item.metric for item in reported})
    if unreported:
        raise refusal("claim_metric_unreported", f"the plan also measures {unreported[0]}")
