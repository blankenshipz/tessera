"""The ``worldsim.*`` metric vocabulary.

Every metric belongs to one battery, and a claim is supported only by metrics of the battery it
names. The ``visual_quality`` battery supports no claim: a sharp or pleasing image says nothing
about geometry, contact or motion.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

Battery = Literal[
    "scene_validity",
    "multi_view_consistency",
    "long_horizon_stability",
    "action_response",
    "physical_accuracy",
    "downstream_value",
    "visual_quality",
]
ReferenceKind = Literal["real_trajectory", "real_contact", "real_rest_state", "real_task"]


@dataclass(frozen=True)
class MetricDefinition:
    name: str
    display_name: str
    unit: str
    battery: Battery
    direction: Literal["lower", "higher"]
    minimum: float = 0.0
    maximum: float = math.inf
    # The kind of real-world reference without which a value of this metric proves nothing.
    reference_kind: ReferenceKind | None = None

    def in_range(self, value: float) -> bool:
        return math.isfinite(value) and self.minimum <= value <= self.maximum

    def meets(self, value: float, threshold: float) -> bool:
        return value <= threshold if self.direction == "lower" else value >= threshold


_DEFINITIONS = (
    MetricDefinition(
        "worldsim.geometry_error", "Geometry error", "metre", "scene_validity", "lower"
    ),
    MetricDefinition(
        "worldsim.scale_error", "Relative scale error", "fraction", "scene_validity", "lower"
    ),
    MetricDefinition(
        "worldsim.collision_validity",
        "Collision-valid scene share",
        "fraction",
        "scene_validity",
        "higher",
        maximum=1.0,
    ),
    MetricDefinition(
        "worldsim.reprojection_error",
        "Multi-view reprojection error",
        "pixel",
        "multi_view_consistency",
        "lower",
    ),
    MetricDefinition(
        "worldsim.depth_agreement",
        "Multi-view depth agreement",
        "fraction",
        "multi_view_consistency",
        "higher",
        maximum=1.0,
    ),
    MetricDefinition(
        "worldsim.object_permanence",
        "Object permanence on view return",
        "fraction",
        "multi_view_consistency",
        "higher",
        maximum=1.0,
    ),
    MetricDefinition(
        "worldsim.failure_horizon",
        "Failure horizon",
        "second",
        "long_horizon_stability",
        "higher",
    ),
    MetricDefinition(
        "worldsim.persistence_drift",
        "Persistence drift rate",
        "fraction per second",
        "long_horizon_stability",
        "lower",
    ),
    MetricDefinition(
        "worldsim.action_response_error",
        "Action response error",
        "fraction of commanded motion",
        "action_response",
        "lower",
    ),
    MetricDefinition(
        "worldsim.action_response_rate",
        "Actions with the declared effect",
        "fraction",
        "action_response",
        "higher",
        maximum=1.0,
    ),
    MetricDefinition(
        "worldsim.trajectory_error",
        "Trajectory error against recording",
        "metre",
        "physical_accuracy",
        "lower",
        reference_kind="real_trajectory",
    ),
    MetricDefinition(
        "worldsim.contact_agreement",
        "Contact agreement with recording",
        "fraction",
        "physical_accuracy",
        "higher",
        maximum=1.0,
        reference_kind="real_contact",
    ),
    MetricDefinition(
        "worldsim.rest_state_error",
        "Rest-state error against recording",
        "metre",
        "physical_accuracy",
        "lower",
        reference_kind="real_rest_state",
    ),
    MetricDefinition(
        "worldsim.downstream_success_delta",
        "Policy success change on real sealed tasks",
        "success-rate difference",
        "downstream_value",
        "higher",
        minimum=-1.0,
        maximum=1.0,
        reference_kind="real_task",
    ),
    MetricDefinition(
        "worldsim.psnr",
        "PSNR (visual only)",
        "decibel",
        "visual_quality",
        "higher",
        minimum=-math.inf,
    ),
    MetricDefinition(
        "worldsim.ssim",
        "SSIM (visual only)",
        "index",
        "visual_quality",
        "higher",
        minimum=-1.0,
        maximum=1.0,
    ),
    MetricDefinition(
        "worldsim.lpips", "LPIPS (visual only)", "distance", "visual_quality", "lower"
    ),
    MetricDefinition(
        "worldsim.visual_appeal",
        "Rated visual appeal (visual only)",
        "fraction",
        "visual_quality",
        "higher",
        maximum=1.0,
    ),
)
WORLDSIM_METRICS: dict[str, MetricDefinition] = {item.name: item for item in _DEFINITIONS}
VISUAL_ONLY_METRICS = frozenset(
    item.name for item in _DEFINITIONS if item.battery == "visual_quality"
)
