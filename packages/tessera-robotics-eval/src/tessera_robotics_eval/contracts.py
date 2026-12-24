"""The evaluation ladder, harness contracts and episode records.

Everything here describes an evaluation. Nothing here runs one: a real-cell contract names the
cell, the owner's release and the pinned protocol, and the local cell executes and enforces it.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, Field, model_validator
from tessera_robotics.models import (
    PLACEHOLDER_DIGEST,
    Identifier,
    SafetyEnvelopeDefinition,
    Sha256,
    StrictModel,
    Text,
    require_unique,
)
from tessera_robotics_datasets.schema import Count, PositiveCount, TimestampNs

EvaluationLevel = Literal[0, 1, 2, 3, 4]
EvaluationLevelName = Literal[
    "offline_replay",
    "colocated_simulation",
    "randomized_stress_scenes",
    "physical_robot_cell",
    "sealed_open_world",
]
EVALUATION_LEVEL_NAMES: dict[EvaluationLevel, EvaluationLevelName] = {
    0: "offline_replay",
    1: "colocated_simulation",
    2: "randomized_stress_scenes",
    3: "physical_robot_cell",
    4: "sealed_open_world",
}


def _not_placeholder(value: str) -> str:
    if value == PLACEHOLDER_DIGEST:
        raise ValueError("a pinned digest must not be the all-zero placeholder")
    return value


PinnedSha256 = Annotated[Sha256, AfterValidator(_not_placeholder)]
NonNegative = Annotated[float, Field(ge=0, allow_inf_nan=False)]
# Bounds far beyond any real evaluation, so that sums and rates over records stay finite.
Seconds = Annotated[float, Field(ge=1e-3, le=1e7, allow_inf_nan=False)]
Milliseconds = Annotated[float, Field(ge=0, le=1e9, allow_inf_nan=False)]
Seed = Annotated[int, Field(ge=0, le=2**64 - 1)]
Progress = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]

ClaimKind = Literal[
    "logged_action_error",
    "simulated_task_success",
    "simulated_robustness",
    "site_robot_protocol_success",
    "declared_population_generalization",
]


class ClaimScope(StrictModel):
    """What evidence from one level may be used to claim, and what it may not."""

    level: EvaluationLevel
    name: EvaluationLevelName
    supported_claims: tuple[ClaimKind, ...]
    supports_task_success: bool
    supports_physical_success: bool
    supported: Text
    not_supported: Text

    def supports(self, claim: ClaimKind) -> bool:
        return claim in self.supported_claims


def _scope(
    level: EvaluationLevel,
    claims: tuple[ClaimKind, ...],
    supported: str,
    not_supported: str,
) -> ClaimScope:
    return ClaimScope(
        level=level,
        name=EVALUATION_LEVEL_NAMES[level],
        supported_claims=claims,
        supports_task_success=level >= 1,
        supports_physical_success=level >= 3,
        supported=supported,
        not_supported=not_supported,
    )


_CLAIM_SCOPES: dict[int, ClaimScope] = {
    scope.level: scope
    for scope in (
        _scope(
            0,
            ("logged_action_error",),
            "Action error against logged data.",
            "Task success of any kind: the policy never acted.",
        ),
        _scope(
            1,
            ("simulated_task_success",),
            "Task success in the named simulator, version and scenes.",
            "Robustness outside those scenes, or success on a physical robot.",
        ),
        _scope(
            2,
            ("simulated_task_success", "simulated_robustness"),
            "Simulated success and robustness over the declared randomization.",
            "Success on a physical robot.",
        ),
        _scope(
            3,
            ("site_robot_protocol_success",),
            "Success at this site, on this robot, under this protocol.",
            "Generalization to other sites, robots, objects or protocols.",
        ),
        _scope(
            4,
            ("site_robot_protocol_success", "declared_population_generalization"),
            "Generalization to the declared unseen population the sealed protocol samples.",
            "Generalization beyond that declared population.",
        ),
    )
}


def supported_claim_scope(level: EvaluationLevel) -> ClaimScope:
    """The claims a result at ``level`` supports. Physical claims never follow from simulation."""
    if type(level) is not int or level not in _CLAIM_SCOPES:
        raise ValueError(f"unknown evaluation level {level!r}")
    return _CLAIM_SCOPES[level]


class SimulationHarnessContract(StrictModel):
    """Levels 0 to 2. ``domain_randomization_digest`` is required at level 2."""

    harness_id: Identifier
    level: Literal[0, 1, 2]
    simulator_name: Text
    simulator_version: Text
    physics_dt_s: Annotated[float, Field(ge=1e-9, le=60, allow_inf_nan=False)]
    seed_list: Annotated[tuple[Seed, ...], Field(strict=False, min_length=1, max_length=100_000)]
    domain_randomization_digest: PinnedSha256 | None = None
    scene_digests: Annotated[
        tuple[PinnedSha256, ...], Field(strict=False, min_length=1, max_length=100_000)
    ]
    motion_commands_forbidden: Literal[True] = True

    @model_validator(mode="after")
    def _consistent(self) -> SimulationHarnessContract:
        if len(set(self.seed_list)) != len(self.seed_list):
            raise ValueError("seed_list must be unique: a repeated seed is not a new trial")
        require_unique(self.scene_digests, "scene_digests")
        if self.level == 2 and self.domain_randomization_digest is None:
            raise ValueError("level 2 needs a domain_randomization_digest")
        return self


class RealCellHarnessContract(StrictModel):
    """Levels 3 and 4: a description of trials that the local cell runs under its own authority.

    The interlock, the stop authority and ``local_estop_verified`` have no default: whoever writes
    the contract must state them. ``check_harness_envelope`` compares the contract with the
    safety envelope it names.
    """

    harness_id: Identifier
    level: Literal[3, 4]
    site_id: Identifier
    cell_id: Identifier
    robot_model: Text
    robot_unit_id: Identifier
    safety_envelope_id: Identifier
    owner_release_id: Identifier
    protocol_artifact_sha256: PinnedSha256
    local_interlock_required: Literal[True]
    local_estop_authority: Text
    local_estop_verified: Literal[True]
    motion_commands_forbidden: Literal[True] = True


EnvelopeIssueCode = Literal[
    "envelope_id_mismatch",
    "robot_model_mismatch",
    "estop_authority_mismatch",
    "interlock_not_required",
]


class EnvelopeIssue(StrictModel):
    code: EnvelopeIssueCode
    message: str


class EnvelopeCheckReport(StrictModel):
    """Whether two declarations agree. It does not show that a cell enforces either one."""

    passed: bool
    issues: tuple[EnvelopeIssue, ...]


def check_harness_envelope(
    harness: RealCellHarnessContract, envelope: SafetyEnvelopeDefinition
) -> EnvelopeCheckReport:
    """Check that ``envelope`` is the one the harness names, for the same robot model and the same
    local stop authority, and that both require the local interlock."""
    issues: list[EnvelopeIssue] = []

    def check(ok: bool, code: EnvelopeIssueCode, message: str) -> None:
        if not ok:
            issues.append(EnvelopeIssue(code=code, message=message))

    check(
        harness.safety_envelope_id == envelope.envelope_id,
        "envelope_id_mismatch",
        "the harness names a different safety envelope",
    )
    check(
        harness.robot_model == envelope.robot_model,
        "robot_model_mismatch",
        "the envelope was declared for a different robot model",
    )
    check(
        harness.local_estop_authority == envelope.local_estop_authority,
        "estop_authority_mismatch",
        "the harness and the envelope name different stop authorities",
    )
    # The models already refuse this. Checked again because model_copy skips validation.
    check(
        harness.local_interlock_required is True and envelope.local_interlock_required is True,
        "interlock_not_required",
        "both must require the local interlock",
    )
    return EnvelopeCheckReport(passed=not issues, issues=tuple(issues))


class HumanInterventionRecord(StrictModel):
    intervention_id: Identifier
    episode_id: Identifier
    operator_id: Identifier
    start_timestamp_ns: TimestampNs
    end_timestamp_ns: TimestampNs
    reason: Text
    recovery_outcome: Literal["recovered_with_help", "aborted", "handed_back"]

    @model_validator(mode="after")
    def _ordered(self) -> HumanInterventionRecord:
        if self.end_timestamp_ns < self.start_timestamp_ns:
            raise ValueError("end_timestamp_ns must not be before start_timestamp_ns")
        return self


class SafetyStopRecord(StrictModel):
    """One safety stop. ``cleared_by`` and ``cleared_at_ns`` are both None while uncleared."""

    stop_id: Identifier
    episode_id: Identifier
    timestamp_ns: TimestampNs
    trigger_source: Literal[
        "local_estop",
        "force_limit",
        "speed_limit",
        "workspace_interlock",
        "operator_stop",
        "watchdog",
    ]
    severity: Literal["minor", "major", "critical"]
    cleared_by: Identifier | None = None
    cleared_at_ns: TimestampNs | None = None

    @model_validator(mode="after")
    def _clearance(self) -> SafetyStopRecord:
        if (self.cleared_by is None) != (self.cleared_at_ns is None):
            raise ValueError("cleared_by and cleared_at_ns must be set together")
        if self.cleared_at_ns is not None and self.cleared_at_ns < self.timestamp_ns:
            raise ValueError("cleared_at_ns must not be before timestamp_ns")
        return self


class EpisodeEvalRecord(StrictModel):
    """The outcome of one evaluated episode.

    ``autonomous_success`` is derived and cannot be supplied. ``observation_age_ms`` and
    ``inference_time_ms`` are one summary value per episode, not per-step samples.

    Each intervention marked ``recovered_with_help`` counts as at least one helped failure, so
    ``recovered_with_help`` may not be lower than their number. If one failure took several
    interventions, mark only the one that recovered it. Interventions do not name the failure they
    helped with, so help marked ``handed_back`` or ``aborted`` cannot be matched to a count.
    """

    episode_id: Identifier
    policy_digest: Sha256
    level: EvaluationLevel
    task_id: Identifier
    site_id: Identifier
    object_id: Identifier
    session_id: Identifier
    completed_task: bool
    fractional_progress: Progress
    duration_s: Seconds
    interventions: Annotated[tuple[HumanInterventionRecord, ...], Field(strict=False)] = ()
    safety_stops: Annotated[tuple[SafetyStopRecord, ...], Field(strict=False)] = ()
    failures_detected: Count
    recovered_without_help: Count
    recovered_with_help: Count
    unrecovered_failures: Count
    observation_age_ms: Milliseconds
    inference_time_ms: Milliseconds
    chunk_overlap_steps: Count
    deadline_misses: Count
    total_control_steps: PositiveCount
    chunk_join_discontinuity: Annotated[float, Field(ge=0, le=1e12, allow_inf_nan=False)]

    @property
    def autonomous_success(self) -> bool:
        """Completed with no human intervention and no safety stop."""
        return self.completed_task and not self.interventions and not self.safety_stops

    @property
    def assisted_completion(self) -> bool:
        """Completed, but with an intervention or a safety stop."""
        return self.completed_task and not self.autonomous_success

    @model_validator(mode="after")
    def _consistent(self) -> EpisodeEvalRecord:
        require_unique(tuple(i.intervention_id for i in self.interventions), "intervention ids")
        require_unique(tuple(s.stop_id for s in self.safety_stops), "safety stop ids")
        if any(item.episode_id != self.episode_id for item in self.interventions) or any(
            item.episode_id != self.episode_id for item in self.safety_stops
        ):
            raise ValueError("interventions and safety_stops must name this episode_id")
        if self.level == 0 and (self.completed_task or self.fractional_progress > 0):
            raise ValueError("offline replay executes nothing, so it has no completion or progress")
        if self.level == 0 and (
            self.interventions
            or self.safety_stops
            or self.failures_detected
            or self.recovered_without_help
            or self.recovered_with_help
            or self.unrecovered_failures
        ):
            raise ValueError(
                "offline replay executes nothing, so it has no failures, recoveries,"
                " interventions or safety stops"
            )
        if self.completed_task and self.fractional_progress != 1:
            raise ValueError("a completed task must have fractional_progress 1")
        outcomes = self.recovered_without_help + self.recovered_with_help
        if outcomes + self.unrecovered_failures != self.failures_detected:
            raise ValueError("every detected failure needs exactly one recovery outcome")
        # Otherwise unlogged help would leave the episode looking autonomous.
        if self.recovered_with_help and not self.interventions:
            raise ValueError("recovered_with_help needs a logged intervention")
        # Otherwise a recovery with help could be counted as an autonomous one.
        helped = sum(item.recovery_outcome == "recovered_with_help" for item in self.interventions)
        if self.recovered_with_help < helped:
            raise ValueError(
                f"{helped} interventions recovered with help, so recovered_with_help must be at"
                f" least {helped}"
            )
        if self.deadline_misses > self.total_control_steps:
            raise ValueError("deadline_misses must not exceed total_control_steps")
        return self
