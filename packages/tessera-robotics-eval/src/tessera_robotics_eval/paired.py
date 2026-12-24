"""Paired, interleaved A/B comparison of two policies with cluster-robust intervals."""

from __future__ import annotations

import math
from collections.abc import Callable, Hashable, Mapping, Sequence
from itertools import combinations
from statistics import fmean
from typing import Annotated, Literal

from pydantic import Field, model_validator
from tessera_robotics.models import (
    Finite,
    Fraction,
    Identifier,
    Sha256,
    StrictModel,
    require_unique,
)

from tessera_robotics_eval._stats import require_open_unit, student_t_critical
from tessera_robotics_eval.contracts import (
    EpisodeEvalRecord,
    EvaluationLevel,
    NonNegative,
    PinnedSha256,
    Progress,
)

ClusterAxis = Literal["site", "object", "session"]
ALL_CLUSTER_AXES: tuple[ClusterAxis, ...] = ("site", "object", "session")


class PairedABProtocol(StrictModel):
    """The trial order fixed before any trial runs.

    ``interleaved_schedule`` lists ``(pair_id, policy_digest)`` in run order. The two trials of a
    pair run back to back, one per policy, so drift over the day affects both policies alike.
    """

    protocol_id: Identifier
    policy_a_digest: Sha256
    policy_b_digest: Sha256
    interleaved_schedule: Annotated[
        tuple[Annotated[tuple[Identifier, Sha256], Field(strict=False)], ...],
        Field(strict=False, min_length=4, max_length=100_000),
    ]
    cluster_axes: Annotated[
        tuple[ClusterAxis, ...], Field(strict=False, min_length=1, max_length=3)
    ]
    blind_operator: bool
    sealed_protocol_sha256: PinnedSha256

    @model_validator(mode="after")
    def _interleaved(self) -> PairedABProtocol:
        policies = {self.policy_a_digest, self.policy_b_digest}
        if len(policies) != 2:
            raise ValueError("policy_a_digest and policy_b_digest must differ")
        require_unique(self.cluster_axes, "cluster_axes")
        assigned = [policy for _, policy in self.interleaved_schedule]
        if not set(assigned) <= policies:
            raise ValueError("interleaved_schedule names a policy that is not under test")
        if assigned.count(self.policy_a_digest) != assigned.count(self.policy_b_digest):
            raise ValueError("interleaved_schedule must assign both policies equally often")
        firsts, seconds = self.interleaved_schedule[::2], self.interleaved_schedule[1::2]
        for (pair, policy), (other_pair, other_policy) in zip(firsts, seconds, strict=True):
            if pair != other_pair or policy == other_policy:
                raise ValueError(
                    "interleaved_schedule must run each pair back to back, once per policy"
                )
        require_unique(tuple(pair for pair, _ in firsts), "interleaved_schedule pair ids")
        return self


class PairedTrialResult(StrictModel):
    """Both episodes of one pair. Success is read from the records, so help always counts."""

    pair_id: Identifier
    record_a: EpisodeEvalRecord
    record_b: EpisodeEvalRecord

    @property
    def site_id(self) -> str:
        return self.record_a.site_id

    @property
    def object_id(self) -> str:
        return self.record_a.object_id

    @property
    def session_id(self) -> str:
        return self.record_a.session_id

    @model_validator(mode="after")
    def _matched(self) -> PairedTrialResult:
        a, b = self.record_a, self.record_b
        for name in ("level", "task_id", "site_id", "object_id", "session_id"):
            if getattr(a, name) != getattr(b, name):
                raise ValueError(f"paired episodes must share {name}")
        if a.level == 0:
            raise ValueError("offline replay supports action error only, never task outcomes")
        if a.episode_id == b.episode_id:
            raise ValueError("paired episodes must be two different episodes")
        if a.policy_digest == b.policy_digest:
            raise ValueError("paired episodes must run two different policies")
        return self


ClusterKeyFn = Callable[[PairedTrialResult], Hashable]


def _known_axes(axes: Sequence[ClusterAxis]) -> tuple[ClusterAxis, ...]:
    if not axes or not set(axes) <= set(ALL_CLUSTER_AXES) or len(set(axes)) != len(axes):
        raise ValueError("cluster axes must be a non-empty subset of site, object and session")
    return tuple(axes)


def cluster_key_for(axes: Sequence[ClusterAxis]) -> ClusterKeyFn:
    """The one-way cluster key of a single axis, for example ``("site",)``.

    Several axes are refused. Their combination would be a finer key, which treats pairs that
    share only a site as independent. Pass them to ``evaluate_paired_ab`` as ``cluster_axes``.
    """
    if len(_known_axes(axes)) != 1:
        raise ValueError("cluster axes cannot be combined into one key: use cluster_axes")
    name = f"{axes[0]}_id"
    return lambda pair: getattr(pair, name)


class PairedDifference(StrictModel):
    """``difference`` is policy B minus policy A. The error and interval are None with only one
    cluster, because one cluster says nothing about variation between clusters."""

    mean_a: Progress
    mean_b: Progress
    difference: Finite
    standard_error: NonNegative | None
    ci_low: Finite | None
    ci_high: Finite | None


class PairedABReport(StrictModel):
    """``cluster_counts`` gives the clusters on each axis. ``cluster_count`` is the smallest count
    above one, which sets the degrees of freedom, or 1 if no axis varies.

    The interval says nothing about variation along ``single_cluster_axes``. With one site, it
    holds for that site only.
    """

    policy_a_digest: Sha256
    policy_b_digest: Sha256
    level: EvaluationLevel
    autonomous_success: PairedDifference
    fractional_progress: PairedDifference
    confidence_level: Fraction
    pair_count: Annotated[int, Field(ge=1)]
    cluster_count: Annotated[int, Field(ge=1)]
    cluster_counts: dict[str, Annotated[int, Field(ge=1)]]
    single_cluster_axes: tuple[str, ...]


def _one_way_variance(residuals: Sequence[float], keys: Sequence[Hashable]) -> float:
    """Cluster-robust variance of the mean. Every key set here has at least two clusters."""
    sums: dict[Hashable, float] = {}
    for key, residual in zip(keys, residuals, strict=True):
        sums[key] = sums.get(key, 0.0) + residual
    squares = math.fsum(value**2 for value in sums.values())
    return len(sums) / (len(sums) - 1) * squares / len(residuals) ** 2


def _multiway_variance(residuals: Sequence[float], axes: Sequence[Sequence[Hashable]]) -> float:
    """Cameron, Gelbach and Miller's multiway variance: one-way variances over every combination
    of axes, added for an odd number of axes and subtracted for an even one.

    That sum can be too small, even negative, with few clusters. So it is never taken below the
    largest variance of a single axis.
    """
    total = 0.0
    for size in range(1, len(axes) + 1):
        for chosen in combinations(axes, size):
            variance = _one_way_variance(residuals, list(zip(*chosen, strict=True)))
            total += variance if size % 2 else -variance
    return max(total, *(_one_way_variance(residuals, axis) for axis in axes))


def _paired_difference(
    values: Sequence[tuple[float, float]],
    varying: Sequence[Sequence[Hashable]],
    clusters: int,
    confidence_level: float,
) -> PairedDifference:
    differences = [b - a for a, b in values]
    mean = fmean(differences)
    error = low = high = None
    if varying:
        error = math.sqrt(_multiway_variance([value - mean for value in differences], varying))
        margin = student_t_critical(confidence_level, clusters - 1) * error
        low, high = mean - margin, mean + margin
    return PairedDifference(
        mean_a=fmean(a for a, _ in values),
        mean_b=fmean(b for _, b in values),
        difference=mean,
        standard_error=error,
        ci_low=low,
        ci_high=high,
    )


def evaluate_paired_ab(
    pairs: list[PairedTrialResult],
    cluster_key_fn: ClusterKeyFn | None = None,
    confidence_level: float = 0.95,
    *,
    cluster_axes: Sequence[ClusterAxis] | None = None,
) -> PairedABReport:
    """Paired differences with a cluster-robust error and a t interval.

    Pairs that share a site, an object or a session are treated as dependent (multiway
    clustering). ``cluster_axes`` selects other axes, for example a protocol's.
    ``cluster_key_fn`` replaces them with one custom key. The degrees of freedom are the smallest
    number of clusters on an axis, minus one. An axis with a single cluster shows no variation, so
    it is left out and listed in ``single_cluster_axes``.
    """
    require_open_unit(confidence_level, "confidence_level")
    if cluster_key_fn is not None and cluster_axes is not None:
        raise ValueError("give cluster_key_fn or cluster_axes, not both")
    if not pairs:
        raise ValueError("a paired comparison needs at least one pair")
    require_unique(tuple(pair.pair_id for pair in pairs), "pair ids")
    require_unique(
        tuple(r.episode_id for pair in pairs for r in (pair.record_a, pair.record_b)),
        "paired episode ids",
    )
    first = pairs[0]
    header = (first.record_a.policy_digest, first.record_b.policy_digest, first.record_a.level)
    for pair in pairs:
        if (
            pair.record_a.policy_digest,
            pair.record_b.policy_digest,
            pair.record_a.level,
        ) != header:
            raise ValueError("all pairs must compare the same policy A and B at one level")
    key_fns: Mapping[str, ClusterKeyFn] = (
        {"custom": cluster_key_fn}
        if cluster_key_fn is not None
        else {
            axis: cluster_key_for((axis,))
            for axis in _known_axes(ALL_CLUSTER_AXES if cluster_axes is None else cluster_axes)
        }
    )
    keys = {axis: [key_fn(pair) for pair in pairs] for axis, key_fn in key_fns.items()}
    counts = {axis: len(set(values)) for axis, values in keys.items()}
    varying = [keys[axis] for axis, count in counts.items() if count > 1]
    clusters = min((count for count in counts.values() if count > 1), default=1)
    success = [
        (float(p.record_a.autonomous_success), float(p.record_b.autonomous_success)) for p in pairs
    ]
    progress = [(p.record_a.fractional_progress, p.record_b.fractional_progress) for p in pairs]
    return PairedABReport(
        policy_a_digest=header[0],
        policy_b_digest=header[1],
        level=header[2],
        autonomous_success=_paired_difference(success, varying, clusters, confidence_level),
        fractional_progress=_paired_difference(progress, varying, clusters, confidence_level),
        confidence_level=confidence_level,
        pair_count=len(pairs),
        cluster_count=clusters,
        cluster_counts=counts,
        single_cluster_axes=tuple(axis for axis, count in counts.items() if count == 1),
    )
