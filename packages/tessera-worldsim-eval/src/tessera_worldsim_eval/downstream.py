"""Downstream value: does using generated scenes help a policy on real sealed tasks?

Two arms run the same real tasks: a policy built without generated scenes and one built with
them. Success inside generated scenes is not downstream value. An invalid scene is evidence about
the scene, so an evaluation that counted one as a policy result is refused.
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, model_validator
from tessera_worldsim import canonical_digest, refusal
from tessera_worldsim_scenes import Disposition

from ._base import Count, Digest, EvalModel, Finite, Fraction, Name, mean, require_unique, share

# The id core gives a sealed-holdout claim.
SealedClaimId = Annotated[str, Field(pattern=r"^holdout_claim_[0-9a-f]{32}$")]


class TaskTrial(EvalModel):
    """One attempt at one task. ``task_metrics`` holds any further scores, such as seconds."""

    trial_id: Name
    task_id: Name
    environment: Literal["real", "generated"]
    success: StrictBool
    task_metrics: dict[Name, Finite] = {}


class PolicyArm(EvalModel):
    policy_digest: Digest
    trials: Annotated[tuple[TaskTrial, ...], Field(min_length=1)]


class GeneratedSceneUse(EvalModel):
    """One use of a generated scene to train or stress-test the policy.

    ``policy_outcome`` is ``not_counted`` for a training scene and for any discarded scene.
    """

    use_id: Name
    scene_digest: Digest
    disposition: Disposition
    policy_outcome: Literal["success", "failure", "not_counted"]


class DownstreamInputs(EvalModel):
    # These two are optional only so that leaving one out gives a stable refusal code.
    sealed_protocol_digest: Digest | None = None
    sealed_claim_id: SealedClaimId | None = None
    # The sealed real-task snapshot, as the plan pins it.
    task_data_digest: Digest
    # Whether the scenes trained the policy or stress-tested it. The two answer different questions.
    scene_use: Literal["augmentation", "stress_testing"]
    without_scenes: PolicyArm
    with_scenes: PolicyArm
    generated_scenes: tuple[GeneratedSceneUse, ...] = ()

    @model_validator(mode="after")
    def _sealed_and_fair(self) -> DownstreamInputs:
        for name in ("sealed_protocol_digest", "sealed_claim_id"):
            if getattr(self, name) is None:
                raise refusal("sealed_evaluation_required", f"downstream value needs {name}")
        for item in self.generated_scenes:
            if item.disposition is Disposition.ACCEPTED or item.policy_outcome == "not_counted":
                continue
            if item.policy_outcome == "failure":
                raise refusal(
                    "invalid_scene_counted_as_policy_failure",
                    f"{item.use_id}: a discarded scene says nothing about the policy",
                )
            raise refusal(
                "invalid_scene_counted_as_policy_success",
                f"{item.use_id}: a discarded scene says nothing about the policy",
            )
        require_unique((item.use_id for item in self.generated_scenes), "scene use ids")
        arms = (self.without_scenes.trials, self.with_scenes.trials)
        trials = [trial for arm in arms for trial in arm]
        require_unique((trial.trial_id for trial in trials), "trial ids")
        if any(trial.environment != "real" for trial in trials):
            raise refusal("real_task_required", "both arms must run on real tasks")
        # Otherwise a change of tasks could pass for a change of policy.
        if Counter(t.task_id for t in arms[0]) != Counter(t.task_id for t in arms[1]):
            raise refusal("task_arms_unmatched", "both arms need the same trials of each task")
        if any(trial.task_metrics.keys() != trials[0].task_metrics.keys() for trial in trials):
            raise refusal("task_metrics_incomplete", "every trial must report the same metrics")
        return self


class TaskMetricEffect(EvalModel):
    metric: Name
    mean_without_scenes: Finite
    mean_with_scenes: Finite
    # With minus without. Whether higher is better depends on the metric.
    delta: Finite


class DownstreamResult(EvalModel):
    sealed_protocol_digest: Digest
    sealed_claim_id: SealedClaimId
    task_data_digest: Digest
    scene_use: Literal["augmentation", "stress_testing"]
    policy_digest_without_scenes: Digest
    policy_digest_with_scenes: Digest
    # Which tasks were run and how often each, the same for both arms. Success rates over other
    # tasks or repeats are not comparable.
    task_trials_digest: Digest
    tasks: Count
    trials_without_scenes: Count
    trials_with_scenes: Count
    success_rate_without_scenes: Fraction
    success_rate_with_scenes: Fraction
    # With minus without. An effect size, not a significance test.
    success_delta: Annotated[Finite, Field(ge=-1, le=1)]
    task_metrics: tuple[TaskMetricEffect, ...]
    scenes_accepted: Count
    scenes_discarded: Count
    # Policy failures inside accepted generated scenes. Context only.
    generated_scene_failures: Count


def evaluate_downstream_value(inputs: DownstreamInputs | dict[str, Any]) -> DownstreamResult:
    """Compare a policy with and without generated scenes on the same real sealed tasks."""
    inputs = DownstreamInputs.model_validate(inputs)
    without, with_scenes = inputs.without_scenes, inputs.with_scenes
    rates = [share([trial.success for trial in arm.trials]) for arm in (without, with_scenes)]
    # Validation made sure that both arms have the same trials of each task. So a change is taken
    # over the trials and divided once: a difference of two rounded means could differ between
    # equal changes.
    trials = len(without.trials)
    gained = sum(t.success for t in with_scenes.trials) - sum(t.success for t in without.trials)
    effects = []
    for name in sorted(without.trials[0].task_metrics):
        before, after = (
            [trial.task_metrics[name] for trial in arm.trials] for arm in (without, with_scenes)
        )
        effects.append(
            TaskMetricEffect(
                metric=name,
                mean_without_scenes=mean(before),
                mean_with_scenes=mean(after),
                delta=math.fsum([*after, *(-value for value in before)]) / trials,
            )
        )
    task_trials = Counter(trial.task_id for trial in without.trials)
    scenes = inputs.generated_scenes
    accepted = sum(item.disposition is Disposition.ACCEPTED for item in scenes)
    return DownstreamResult(
        sealed_protocol_digest=inputs.sealed_protocol_digest,
        sealed_claim_id=inputs.sealed_claim_id,
        task_data_digest=inputs.task_data_digest,
        scene_use=inputs.scene_use,
        policy_digest_without_scenes=without.policy_digest,
        policy_digest_with_scenes=with_scenes.policy_digest,
        task_trials_digest=canonical_digest(sorted([*row] for row in task_trials.items())),
        tasks=len(task_trials),
        trials_without_scenes=len(without.trials),
        trials_with_scenes=len(with_scenes.trials),
        success_rate_without_scenes=rates[0],
        success_rate_with_scenes=rates[1],
        success_delta=gained / trials,
        task_metrics=tuple(effects),
        scenes_accepted=accepted,
        scenes_discarded=len(scenes) - accepted,
        generated_scene_failures=sum(item.policy_outcome == "failure" for item in scenes),
    )
