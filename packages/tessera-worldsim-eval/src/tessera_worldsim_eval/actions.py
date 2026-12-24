"""Action response: whether a commanded motion has the effect it declares.

A command no larger than the tolerances is refused. A world that ignores every command would
pass on such a sample, so it cannot tell a controllable world from a frozen one.
"""

from __future__ import annotations

import math
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator
from tessera_worldsim import refusal

from ._base import (
    Count,
    EvalModel,
    Fraction,
    Name,
    NonNegative,
    Positive,
    Rotation,
    Vector3,
    distance,
    mean,
    require_unique,
    share,
)

_STILL = (0.0, 0.0, 0.0)
_IDENTITY = (1.0, 0.0, 0.0, 0.0)


class Motion(EvalModel):
    """A pose change in the frame the motion starts from: metres and a (w, x, y, z) quaternion."""

    translation_m: Vector3
    rotation: Rotation


class ActionSample(EvalModel):
    action_id: Name
    kind: Literal["camera_motion", "agent_motion"]
    commanded: Motion
    observed: Motion


class ActionResponseInputs(EvalModel):
    position_tolerance_m: Positive
    angular_tolerance_rad: Annotated[Positive, Field(lt=math.pi)]
    actions: Annotated[tuple[ActionSample, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _commands_can_fail(self) -> ActionResponseInputs:
        require_unique((item.action_id for item in self.actions), "action ids")
        for item in self.actions:
            if (
                distance(item.commanded.translation_m, _STILL) <= self.position_tolerance_m
                and rotation_angle(_IDENTITY, item.commanded.rotation) <= self.angular_tolerance_rad
            ):
                raise refusal(
                    "action_below_tolerance",
                    f"{item.action_id}: no response at all would pass for this command",
                )
        return self


class ActionScore(EvalModel):
    action_id: Name
    position_error_m: NonNegative
    angular_error_rad: NonNegative
    # Cosine between the two translations. None when the command does not translate beyond the
    # tolerance; zero when it does and nothing moved.
    direction_cosine: Annotated[float, Field(ge=-1, le=1)] | None
    # Largest error as a fraction of the command, over the parts commanded beyond tolerance.
    relative_error: NonNegative
    compliant: bool


class ActionResponseResult(EvalModel):
    samples: Count
    mean_position_error_m: NonNegative
    max_position_error_m: NonNegative
    mean_angular_error_rad: NonNegative
    max_angular_error_rad: NonNegative
    directional_correlation: Annotated[float, Field(ge=-1, le=1)] | None
    directional_samples: Count
    mean_relative_error: NonNegative
    compliance_rate: Fraction
    actions: tuple[ActionScore, ...]


def rotation_angle(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    """The angle in radians, from 0 to pi, between two (w, x, y, z) rotations."""
    aw, ax, ay, az = a
    bw, bx, by, bz = b
    # conjugate(a) * b; atan2 stays accurate for small angles, where acos does not.
    vector = math.hypot(
        aw * bx - ax * bw - ay * bz + az * by,
        aw * by + ax * bz - ay * bw - az * bx,
        aw * bz - ax * by + ay * bx - az * bw,
    )
    return 2 * math.atan2(vector, abs(aw * bw + ax * bx + ay * by + az * bz))


def _cosine(commanded: Vector3, observed: Vector3) -> float:
    size = distance(commanded, _STILL) * distance(observed, _STILL)
    if size == 0:
        return 0.0
    dot = math.fsum(a * b for a, b in zip(commanded, observed, strict=True))
    return max(-1.0, min(1.0, dot / size))


def _score(item: ActionSample, inputs: ActionResponseInputs) -> ActionScore:
    commanded, observed = item.commanded, item.observed
    position = distance(commanded.translation_m, observed.translation_m)
    angular = rotation_angle(commanded.rotation, observed.rotation)
    length = distance(commanded.translation_m, _STILL)
    angle = rotation_angle(_IDENTITY, commanded.rotation)
    translates = length > inputs.position_tolerance_m
    relative = [position / length] if translates else []
    if angle > inputs.angular_tolerance_rad:
        relative.append(angular / angle)
    return ActionScore(
        action_id=item.action_id,
        position_error_m=position,
        angular_error_rad=angular,
        direction_cosine=(
            _cosine(commanded.translation_m, observed.translation_m) if translates else None
        ),
        relative_error=max(relative),
        compliant=(
            position <= inputs.position_tolerance_m and angular <= inputs.angular_tolerance_rad
        ),
    )


def evaluate_action_response(inputs: ActionResponseInputs | dict[str, Any]) -> ActionResponseResult:
    """Compare each commanded camera or agent motion with the motion observed."""
    inputs = ActionResponseInputs.model_validate(inputs)
    scores = tuple(_score(item, inputs) for item in inputs.actions)
    positions = [item.position_error_m for item in scores]
    angles = [item.angular_error_rad for item in scores]
    cosines = [item.direction_cosine for item in scores if item.direction_cosine is not None]
    return ActionResponseResult(
        samples=len(scores),
        mean_position_error_m=mean(positions),
        max_position_error_m=max(positions),
        mean_angular_error_rad=mean(angles),
        max_angular_error_rad=max(angles),
        directional_correlation=mean(cosines) if cosines else None,
        directional_samples=len(cosines),
        mean_relative_error=mean([item.relative_error for item in scores]),
        compliance_rate=share([item.compliant for item in scores]),
        actions=scores,
    )
