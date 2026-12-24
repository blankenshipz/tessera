"""The two world-model classes and what each needs for a replay.

An ``explicit_world`` is an exportable scene. Its state is the scene, so the scene digest is the
whole replay anchor. A ``learned_renderer`` has no exportable state: a rollout can be repeated
only from the seed, input frames, actions and model together. The contracts share no replay
fields, so one class can never be recorded with the other's anchor.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from ._base import Contract, Finite, Sha256, Text, refusal
from .digests import canonical_digest
from .metrics import Battery

ModelClass = Literal["explicit_world", "learned_renderer"]
RoboticsUse = Literal["physics_scene_after_checks", "visual_variation_only"]

# The battery a plan for each class must select.
PRIMARY_BATTERY: dict[ModelClass, Battery] = {
    "explicit_world": "scene_validity",
    "learned_renderer": "long_horizon_stability",
}
# The use each class has by default. A claim with evidence is needed to go further.
DEFAULT_ROBOTICS_USE: dict[ModelClass, RoboticsUse] = {
    "explicit_world": "physics_scene_after_checks",
    "learned_renderer": "visual_variation_only",
}


class ExplicitWorld(Contract):
    """An exported scene; reloading ``scene_digest`` replays it."""

    model_class: Literal["explicit_world"]
    scene_digest: Sha256
    scene_format: Text


class WorldAction(Contract):
    """One commanded camera or agent motion at a time from the rollout start."""

    elapsed_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    kind: Literal["camera_motion", "agent_motion"]
    values: Annotated[list[Finite], Field(min_length=1, max_length=64)]


def actions_digest(actions: list[WorldAction]) -> str:
    """Digest of an ordered action sequence (an empty one is a rollout with no commands)."""
    return canonical_digest([action.model_dump(mode="json") for action in actions])


class LearnedRenderer(Contract):
    """One rollout of a frame-generating model, with everything its replay needs.

    Actions are given as a digest, as the inline sequence, or as both when they agree.
    ``model_context_digest`` pins any context beyond the input frames, such as a prompt.
    """

    model_class: Literal["learned_renderer"]
    seed: Annotated[int, Field(ge=0, lt=2**64)]
    input_frames: Annotated[list[Sha256], Field(min_length=1, max_length=4096)]
    model_digest: Sha256
    actions_digest: Sha256 | None = None
    actions: Annotated[list[WorldAction], Field(max_length=100_000)] | None = None
    model_context_digest: Sha256 | None = None

    @model_validator(mode="after")
    def _actions_are_pinned(self) -> LearnedRenderer:
        if self.actions is None:
            if self.actions_digest is None:
                raise refusal(
                    "replay_actions_missing", "a rollout needs actions or an actions_digest"
                )
            return self
        times = [action.elapsed_seconds for action in self.actions]
        if times != sorted(times):
            raise refusal("replay_actions_unordered", "actions must be in time order")
        if self.actions_digest not in (None, actions_digest(self.actions)):
            raise refusal(
                "replay_actions_mismatch", "actions_digest does not match the inline actions"
            )
        return self


World = Annotated[ExplicitWorld | LearnedRenderer, Field(discriminator="model_class")]


def replay_anchor(world: ExplicitWorld | LearnedRenderer) -> dict[str, Any]:
    """The values that must be equal for a replay to be the same world."""
    if isinstance(world, ExplicitWorld):
        return {"model_class": world.model_class, "scene_digest": world.scene_digest}
    actions = world.actions_digest
    if world.actions is not None:
        actions = actions_digest(world.actions)
    return {
        "model_class": world.model_class,
        "seed": world.seed,
        "input_frames": list(world.input_frames),
        "actions_digest": actions,
        "model_digest": world.model_digest,
        "model_context_digest": world.model_context_digest,
    }


def replay_digest(world: ExplicitWorld | LearnedRenderer) -> str:
    """Identity of a replay. Inline actions and their digest give the same value."""
    return canonical_digest(replay_anchor(world))


def replay_mismatches(
    expected: ExplicitWorld | LearnedRenderer, observed: ExplicitWorld | LearnedRenderer
) -> list[str]:
    """The anchor fields on which two worlds differ; empty when one replays the other."""
    left, right = replay_anchor(expected), replay_anchor(observed)
    if left["model_class"] != right["model_class"]:
        return ["model_class"]
    return [key for key, value in left.items() if right[key] != value]
