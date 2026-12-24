"""The robotics plan experiment format: strict, frozen, declarative models.

A plan declares what will be measured, under which safety limits, and how data is split. It holds
no motion command and cannot authorise one: the safety envelope is a declaration that the local
robot cell enforces, never this package.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, NoReturn

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

ROBOTICS_METRIC_CATEGORIES: dict[str, tuple[str, str]] = {
    "robotics.task_success": ("Task success", "fraction"),
    "robotics.fractional_progress": ("Fractional progress", "fraction"),
    "robotics.time_to_completion": ("Time to completion", "seconds"),
    "robotics.throughput": ("Throughput", "tasks per hour"),
    "robotics.intervention_rate": ("Intervention rate", "interventions per episode"),
    "robotics.safety_stop_rate": ("Safety stop rate", "stops per episode"),
    "robotics.control_latency_ms": ("Control latency", "milliseconds"),
    "robotics.deadline_miss_rate": ("Deadline miss rate", "fraction"),
    "robotics.recovery_rate": ("Autonomous recovery rate", "fraction"),
    "robotics.physical_horizon": ("Physical task horizon", "seconds"),
}
# The only metrics an offline replay can measure: the policy never acts, so nothing else happened.
OFFLINE_REPLAY_METRICS = frozenset({"robotics.control_latency_ms", "robotics.deadline_miss_rate"})
# Any other metric is an outcome. An outcome is only readable next to the help and the stops behind
# it, so a stage that measures one must measure these too.
ACCOUNTING_METRICS = frozenset({"robotics.intervention_rate", "robotics.safety_stop_rate"})
# Marks a digest nobody has filled in yet; a configured plan may not carry it.
PLACEHOLDER_DIGEST = "0" * 64


def _require_utf8(value: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("text must be valid UTF-8, without lone surrogates") from None
    return value


# For text with no other constraint: a plain ``str`` field accepts a lone surrogate, which no JSON
# response can carry. ``Text``, ``Identifier`` and ``Sha256`` refuse one already.
Utf8 = Annotated[str, AfterValidator(_require_utf8)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
# Group and artifact ids are compared exactly, so they allow no whitespace.
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,199}$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Finite = Annotated[float, Field(allow_inf_nan=False)]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Fraction = Annotated[float, Field(gt=0, le=1, allow_inf_nan=False)]
SplitAxis = Literal["task", "scene", "object", "cell", "capture_session"]


class StrictModel(BaseModel):
    """Unknown keys and type coercion are refused. Tuple fields opt out of strictness on the
    container only, because JSON has arrays and no tuples."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class FrozenDict(dict):
    """A dict that refuses changes, for mapping fields of frozen models. It equals and
    serializes like a plain dict. Values must be immutable themselves."""

    def _refuse(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        raise TypeError("this mapping is frozen")

    __setitem__ = __delitem__ = __ior__ = _refuse
    clear = pop = popitem = setdefault = update = _refuse

    def __hash__(self) -> int:  # type: ignore[override]
        return hash(frozenset(self.items()))

    def __copy__(self) -> FrozenDict:
        return self

    def __deepcopy__(self, _memo: Any) -> FrozenDict:
        return self

    def __reduce__(self) -> tuple[Any, ...]:
        return FrozenDict, (dict(self),)


def require_other_source(session: str, source: str | None) -> None:
    """Refuse a generated scene that names its own capture session as its source: that hides where
    it came from."""
    if source == session:
        raise ValueError("the source capture session must differ from the item's own session")


def require_unique(values: tuple[str, ...], what: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"{what} must be unique")


class ProgressMilestone(StrictModel):
    name: Identifier
    fractional_progress: Fraction
    criterion: Text


class TaskSuccessDefinition(StrictModel):
    task_id: Identifier
    description: Text
    binary_success_criteria: Annotated[
        tuple[Text, ...], Field(strict=False, min_length=1, max_length=32)
    ]
    progress_milestones: Annotated[
        tuple[ProgressMilestone, ...], Field(strict=False, min_length=1, max_length=64)
    ]
    max_episode_seconds: Positive
    # Fixed: autonomous success never allows an intervention, so a plan cannot say otherwise.
    requires_zero_human_intervention: Literal[True] = True
    reset_procedure: Text

    @field_validator("progress_milestones")
    @classmethod
    def _increasing(cls, value: tuple[ProgressMilestone, ...]) -> tuple[ProgressMilestone, ...]:
        require_unique(tuple(item.name for item in value), "progress_milestones names")
        steps = [item.fractional_progress for item in value]
        if any(later <= earlier for earlier, later in zip(steps, steps[1:], strict=False)):
            raise ValueError("progress_milestones must have strictly increasing progress")
        return value


class WorkspaceBounds(StrictModel):
    """Axis-aligned ``(min, max)`` limits in metres, in the robot base frame."""

    x: Annotated[tuple[Finite, Finite], Field(strict=False)]
    y: Annotated[tuple[Finite, Finite], Field(strict=False)]
    z: Annotated[tuple[Finite, Finite], Field(strict=False)]

    @field_validator("x", "y", "z")
    @classmethod
    def _ordered(cls, value: tuple[float, float]) -> tuple[float, float]:
        if value[0] >= value[1]:
            raise ValueError("workspace bounds need min below max")
        return value


class SafetyEnvelopeDefinition(StrictModel):
    """Declared limits. The local cell enforces them; the two flags cannot be turned off."""

    envelope_id: Identifier
    robot_model: Text
    workspace_bounds_m: WorkspaceBounds
    max_end_effector_speed_mps: Positive
    max_joint_velocity_rad_s: Positive
    max_force_n: Positive
    max_torque_nm: Positive
    max_session_duration_s: Positive
    local_estop_authority: Text
    local_interlock_required: bool = True
    motion_commands_forbidden: bool = True

    @field_validator("local_interlock_required", "motion_commands_forbidden")
    @classmethod
    def _always_true(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("this safety invariant must be true and cannot be disabled")
        return value


class GroupDisjointSplitPolicy(StrictModel):
    """No group may appear in two splits, on any of ``disjoint_axes``.

    A generated scene always belongs to the capture session it was generated from. So
    ``allow_generated_scene_in_source_holdout`` may only be false, and ``capture_session`` must
    be a disjoint axis: without it that lineage would go unchecked. ``min_holdout_groups`` is the
    number of distinct holdout groups needed on each disjoint axis.
    """

    disjoint_axes: Annotated[tuple[SplitAxis, ...], Field(strict=False, min_length=1, max_length=5)]
    min_holdout_groups: Annotated[int, Field(ge=1, le=1_000_000)]
    allow_generated_scene_in_source_holdout: bool = False

    @model_validator(mode="after")
    def _generated_scenes_follow_source(self) -> GroupDisjointSplitPolicy:
        require_unique(self.disjoint_axes, "disjoint_axes")
        if self.allow_generated_scene_in_source_holdout:
            raise ValueError("generated scenes must share their source capture group key")
        if "capture_session" not in self.disjoint_axes:
            raise ValueError(
                "disjoint_axes must include capture_session, the group key generated scenes"
                " share with their source capture"
            )
        return self


class TimestampSyncPolicy(StrictModel):
    """The limits every episode's sync check must use. A plan states them before data is seen."""

    max_clock_skew_ms: Annotated[float, Field(ge=0, le=1e6, allow_inf_nan=False)]
    max_dropped_frame_ratio: Annotated[float, Field(ge=0, lt=1, allow_inf_nan=False)]
    max_jitter_ms: Annotated[float, Field(ge=0, le=1e6, allow_inf_nan=False)]


class SealedProtocolHoldout(StrictModel):
    """The holdout protocol, pinned by artifact id and digest, revealed after policy freeze.

    A holdout that pins no artifact is unsealed. It parses, so a draft can be written, but the
    instance-config hook refuses it unless ``seal_waiver`` states why nothing is sealed.
    """

    protocol_artifact_id: Identifier | None = None
    protocol_sha256: Sha256 | None = None
    tasks: Annotated[tuple[Identifier, ...], Field(strict=False, min_length=1, max_length=256)]
    site_selection_rule: Text
    object_set_id: Identifier
    reset_procedure: Text
    scoring_rubric_sha256: Sha256
    reveal_after_policy_freeze: bool = True
    seal_waiver: Text | None = None

    @model_validator(mode="after")
    def _consistent(self) -> SealedProtocolHoldout:
        require_unique(self.tasks, "sealed_holdout.tasks")
        if (self.protocol_artifact_id is None) != (self.protocol_sha256 is None):
            raise ValueError("protocol_artifact_id and protocol_sha256 must be set together")
        if self.seal_waiver is not None and self.protocol_sha256 is not None:
            raise ValueError("seal_waiver excludes a pinned protocol")
        if not self.reveal_after_policy_freeze and self.seal_waiver is None:
            raise ValueError("a protocol revealed before policy freeze needs a seal_waiver")
        return self


class EvaluationStage(StrictModel):
    """One rung of the ladder. ``real_robot`` describes trials run by a local operator.

    ``offline_replay`` scores logged data and never acts, so it may only measure latency and
    deadline misses, and may not use the sealed holdout. In the other settings the policy acts, so a
    stage that measures an outcome must also measure interventions and safety stops.
    """

    stage_id: Identifier
    setting: Literal["offline_replay", "simulation", "real_robot"]
    description: Text
    task_ids: Annotated[tuple[Identifier, ...], Field(strict=False, min_length=1, max_length=256)]
    min_episodes_per_task: Annotated[int, Field(ge=1, le=1_000_000)]
    metrics: Annotated[tuple[Identifier, ...], Field(strict=False, min_length=1, max_length=64)]
    uses_sealed_holdout: bool = False

    @model_validator(mode="after")
    def _outcomes_are_accounted_for(self) -> EvaluationStage:
        outcomes = sorted(set(self.metrics) - OFFLINE_REPLAY_METRICS)
        if self.setting != "offline_replay":
            missing = sorted(ACCOUNTING_METRICS - set(self.metrics))
            if outcomes and missing:
                raise ValueError(f"a stage that measures {outcomes} must also measure {missing}")
            return self
        if outcomes:
            raise ValueError(f"an offline_replay stage cannot measure {outcomes}: nothing acted")
        if self.uses_sealed_holdout:
            raise ValueError("an offline_replay stage may not use the sealed holdout")
        return self


class RoboticsExperiment(StrictModel):
    """The ``robotics`` extension of a plan experiment."""

    status: Literal["EXAMPLE", "LOCKED", "DRAFT"]
    title: Text
    task_definitions: Annotated[
        tuple[TaskSuccessDefinition, ...], Field(strict=False, min_length=1, max_length=256)
    ]
    safety_envelope: SafetyEnvelopeDefinition
    split_policy: GroupDisjointSplitPolicy
    timestamp_sync: TimestampSyncPolicy
    sealed_holdout: SealedProtocolHoldout
    evaluation_ladder: Annotated[
        tuple[EvaluationStage, ...], Field(strict=False, min_length=1, max_length=32)
    ]
    required_metrics: Annotated[
        tuple[Identifier, ...], Field(strict=False, min_length=1, max_length=64)
    ]

    @model_validator(mode="after")
    def _references_resolve(self) -> RoboticsExperiment:
        tasks = tuple(task.task_id for task in self.task_definitions)
        require_unique(tasks, "task_definitions task_id")
        require_unique(self.required_metrics, "required_metrics")
        unknown = set(self.required_metrics) - set(ROBOTICS_METRIC_CATEGORIES)
        if unknown:
            raise ValueError(f"unknown required_metrics: {sorted(unknown)}")
        if not set(self.sealed_holdout.tasks) <= set(tasks):
            raise ValueError("sealed_holdout.tasks must name task_definitions")
        require_unique(
            tuple(stage.stage_id for stage in self.evaluation_ladder), "evaluation_ladder stage_id"
        )
        for stage in self.evaluation_ladder:
            require_unique(stage.task_ids, "evaluation_ladder task_ids")
            require_unique(stage.metrics, "evaluation_ladder metrics")
            if not set(stage.task_ids) <= set(tasks):
                raise ValueError("evaluation_ladder task_ids must name task_definitions")
            if stage.uses_sealed_holdout and not set(stage.task_ids) <= set(
                self.sealed_holdout.tasks
            ):
                raise ValueError("a sealed-holdout stage may only use sealed_holdout.tasks")
        measured = {metric for stage in self.evaluation_ladder for metric in stage.metrics}
        if measured != set(self.required_metrics):
            raise ValueError("evaluation_ladder metrics must cover exactly required_metrics")
        if any(stage.uses_sealed_holdout for stage in self.evaluation_ladder[:-1]):
            raise ValueError("only the last evaluation_ladder stage may use the sealed holdout")
        if self.sealed_holdout.seal_waiver is not None and any(
            stage.uses_sealed_holdout for stage in self.evaluation_ladder
        ):
            raise ValueError("a plan with a seal_waiver has no sealed holdout for a stage to use")
        return self
