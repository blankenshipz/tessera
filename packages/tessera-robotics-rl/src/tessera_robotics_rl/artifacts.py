"""Value-function and advantage-label artifacts, and the lineage check between them."""

from __future__ import annotations

from collections.abc import Set
from typing import Annotated, Literal

from pydantic import Field, model_validator
from tessera_robotics.models import Identifier, StrictModel, Text, require_unique
from tessera_robotics_datasets.schema import Count, PositiveCount

from tessera_robotics_rl.campaigns import PinnedSha256


class ValueFunctionArtifact(StrictModel):
    """``trained_offline`` has no default: it must be stated."""

    artifact_id: Identifier
    schema_version: Literal["1"] = "1"
    round_index: Count
    model_digest: PinnedSha256
    training_dataset_digests: Annotated[
        tuple[PinnedSha256, ...], Field(strict=False, min_length=1, max_length=10_000)
    ]
    calibration_brier_score: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)] | None = None
    eval_spearman_rho: Annotated[float, Field(ge=-1, le=1, allow_inf_nan=False)] | None = None
    sha256: PinnedSha256
    trained_offline: Literal[True]

    @model_validator(mode="after")
    def _distinct_datasets(self) -> ValueFunctionArtifact:
        require_unique(self.training_dataset_digests, "training_dataset_digests")
        return self


class AdvantageLabelArtifact(StrictModel):
    """Labels for a batch of episodes, bound to the value function that produced them."""

    artifact_id: Identifier
    schema_version: Literal["1"] = "1"
    round_index: Count
    episode_ids: Annotated[tuple[Identifier, ...], Field(strict=False, min_length=1)]
    value_function_artifact_id: Identifier
    value_function_sha256: PinnedSha256
    label_method: Text
    positive_fraction: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
    label_count: PositiveCount
    sha256: PinnedSha256
    provenance_digest: PinnedSha256

    @model_validator(mode="after")
    def _labels_cover_episodes(self) -> AdvantageLabelArtifact:
        require_unique(self.episode_ids, "episode_ids")
        if self.label_count < len(self.episode_ids):
            raise ValueError("label_count must be at least one per labeled episode")
        return self


LineageIssueCode = Literal[
    "value_function_id_mismatch",
    "value_function_sha256_mismatch",
    "round_mismatch",
    "episode_not_admitted",
    "holdout_episode_labeled",
    "holdout_episode_admitted",
    "holdout_check_incomplete",
]


class LineageIssue(StrictModel):
    code: LineageIssueCode
    message: str
    episode_ids: tuple[str, ...] = ()


class LineageCheckReport(StrictModel):
    """``holdout_checked`` is False when no holdout episode ids were given. ``passed`` then says
    nothing about holdout leakage beyond the admission list itself. An empty set of ids checks
    nothing, so it is reported as an issue."""

    passed: bool
    holdout_checked: bool
    issues: tuple[LineageIssue, ...]


def validate_artifact_lineage(
    value_fn: ValueFunctionArtifact,
    advantage: AdvantageLabelArtifact,
    admitted_episode_ids: Set[str],
    *,
    holdout_episode_ids: Set[str] | None = None,
) -> LineageCheckReport:
    """Check that labels name this value function and round, and only admitted episodes.

    Pass ``holdout_episode_ids`` to also check that no sealed-holdout episode was labeled or
    admitted. Digests are compared as declared, not recomputed from files.
    """
    issues: list[LineageIssue] = []

    def add(code: LineageIssueCode, message: str, episodes: Set[str] = frozenset()) -> None:
        issues.append(LineageIssue(code=code, message=message, episode_ids=tuple(sorted(episodes))))

    if advantage.value_function_artifact_id != value_fn.artifact_id:
        add("value_function_id_mismatch", "labels name a different value function artifact")
    if advantage.value_function_sha256 != value_fn.sha256:
        add("value_function_sha256_mismatch", "labels are bound to a different sha256")
    if advantage.round_index != value_fn.round_index:
        add("round_mismatch", "labels and value function belong to different rounds")
    labeled = set(advantage.episode_ids)
    if missing := labeled - admitted_episode_ids:
        add("episode_not_admitted", "labeled episodes were not admitted", missing)
    holdout = holdout_episode_ids or frozenset()
    if leaked := labeled & holdout:
        add("holdout_episode_labeled", "sealed holdout episodes were labeled", leaked)
    if leaked := holdout & admitted_episode_ids:
        add("holdout_episode_admitted", "sealed holdout episodes were admitted", leaked)
    if holdout_episode_ids is not None and not holdout:
        add("holdout_check_incomplete", "holdout_episode_ids is empty, so nothing was compared")
    return LineageCheckReport(
        passed=not issues, holdout_checked=bool(holdout), issues=tuple(issues)
    )
