"""Batch experience campaigns: collect, label, admit, retrain, evaluate, one round at a time.

A campaign is a plan for offline retraining. No policy is updated online, and the two flags that
say so cannot be turned off.
"""

from __future__ import annotations

from typing import Annotated, Literal, get_args

from pydantic import AfterValidator, Field, field_validator, model_validator
from tessera_robotics.models import (
    PLACEHOLDER_DIGEST,
    FrozenDict,
    Identifier,
    Sha256,
    StrictModel,
    Text,
)
from tessera_robotics_datasets.schema import Count, PositiveCount

ExperienceRoundStage = Literal["collect", "label", "admit", "retrain", "evaluate"]
ROUND_STAGE_ORDER: tuple[ExperienceRoundStage, ...] = get_args(ExperienceRoundStage)


def _not_placeholder(value: str) -> str:
    if value == PLACEHOLDER_DIGEST:
        raise ValueError("a pinned digest must not be the all-zero placeholder")
    return value


PinnedSha256 = Annotated[Sha256, AfterValidator(_not_placeholder)]
Weight = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class RewardDefinition(StrictModel):
    """A reward, pinned by the digest of its specification. ``progress_weights`` maps progress
    milestones to their weight."""

    reward_id: Identifier
    version: Identifier
    specification_sha256: PinnedSha256
    description: Text
    progress_weights: Annotated[
        dict[Identifier, Weight], Field(min_length=1, max_length=64), AfterValidator(FrozenDict)
    ]

    @field_validator("progress_weights")
    @classmethod
    def _some_weight(cls, value: dict[str, float]) -> dict[str, float]:
        if not any(value.values()):
            raise ValueError("progress_weights needs at least one positive weight")
        return value


class ExperienceRoundSpec(StrictModel):
    """One batch round. ``stages`` must be all five stages, in order."""

    round_index: Count
    base_policy_digest: PinnedSha256
    target_episode_count: PositiveCount
    stages: Annotated[tuple[ExperienceRoundStage, ...], Field(strict=False)]
    online_control_plane_updates_forbidden: Literal[True] = True

    @field_validator("stages")
    @classmethod
    def _batch_order(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != ROUND_STAGE_ORDER:
            raise ValueError(f"stages must be exactly {' -> '.join(ROUND_STAGE_ORDER)}")
        return value


class ExperienceCampaignSpec(StrictModel):
    """Rounds are numbered from 0 without gaps."""

    campaign_id: Identifier
    experiment_version: PositiveCount
    reward: RewardDefinition
    rounds: Annotated[
        tuple[ExperienceRoundSpec, ...], Field(strict=False, min_length=1, max_length=1024)
    ]
    holdout_protocol_sha256: PinnedSha256
    online_updates_allowed: Literal[False] = False

    @model_validator(mode="after")
    def _numbered_rounds(self) -> ExperienceCampaignSpec:
        if [item.round_index for item in self.rounds] != list(range(len(self.rounds))):
            raise ValueError("rounds must be numbered 0, 1, 2, ... in order")
        return self


RewardField = Literal["reward_id", "version", "specification_sha256", "progress_weights"]


class RewardVersionCheck(StrictModel):
    """``passed`` is False if the reward changed without a higher ``experiment_version``, or if
    the version went down."""

    passed: bool
    reward_changed: bool
    changed_fields: tuple[RewardField, ...]
    previous_experiment_version: int
    next_experiment_version: int
    message: str


def check_reward_change_versioning(
    prev_campaign: ExperienceCampaignSpec, next_campaign: ExperienceCampaignSpec
) -> RewardVersionCheck:
    """Refuse a changed reward under the same experiment version.

    Results under two rewards are not comparable, so they may not share a version. Every reward
    field counts except ``description``.
    """
    if prev_campaign.campaign_id != next_campaign.campaign_id:
        raise ValueError("reward versioning compares two specs of the same campaign_id")
    before, after = prev_campaign.experiment_version, next_campaign.experiment_version
    changed = tuple(
        name
        for name in get_args(RewardField)
        if getattr(prev_campaign.reward, name) != getattr(next_campaign.reward, name)
    )
    passed = after > before if changed else after >= before
    if passed:
        message = "experiment_version is consistent with the reward"
    elif after < before:
        message = "experiment_version must not go down"
    else:
        message = f"reward changed ({', '.join(changed)}) without a higher experiment_version"
    return RewardVersionCheck(
        passed=passed,
        reward_changed=bool(changed),
        changed_fields=changed,
        previous_experiment_version=before,
        next_experiment_version=after,
        message=message,
    )
