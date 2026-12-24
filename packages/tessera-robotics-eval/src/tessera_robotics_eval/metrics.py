"""Outcome, latency and recovery reports, and the physical task horizon fit.

Each report covers one policy at one evaluation level. Pooling policies or levels would give a
rate that describes neither, so mixed records are refused.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from statistics import fmean
from typing import Annotated

from pydantic import Field
from tessera_robotics.models import Fraction, Positive, Sha256, StrictModel, Text

from tessera_robotics_eval._stats import percentile, require_open_unit, student_t_critical
from tessera_robotics_eval.contracts import (
    EpisodeEvalRecord,
    EvaluationLevel,
    NonNegative,
    Progress,
    Seconds,
)

SECONDS_PER_HOUR = 3600
# Log-odds are infinite at 0 and 1, so progress is held this far away from both.
PROGRESS_CLIP = 0.01

EpisodeCount = Annotated[int, Field(ge=1)]


class _Report(StrictModel):
    policy_digest: Sha256
    level: EvaluationLevel
    episode_count: EpisodeCount


class OutcomeMetricsReport(_Report):
    """Autonomous success and assisted completion are always separate and never overlap.

    Time to completion and throughput cover all completed episodes, assisted ones included.
    Throughput counts episode time only, not resets. Interventions and safety stops are counts
    per episode, so those rates may exceed 1.
    """

    autonomous_success_rate: Progress
    assisted_completion_rate: Progress
    mean_fractional_progress: Progress
    mean_time_to_completion_s: Positive | None
    throughput_per_hour: NonNegative
    intervention_rate: NonNegative
    safety_stop_rate: NonNegative


class LatencyMetricsReport(_Report):
    """The p95 values are taken across per-episode values, so they do not show the tail of
    single control steps. The deadline miss rate is pooled over all control steps."""

    mean_observation_age_ms: NonNegative
    p95_observation_age_ms: NonNegative
    mean_inference_time_ms: NonNegative
    p95_inference_time_ms: NonNegative
    mean_chunk_overlap_steps: NonNegative
    deadline_miss_rate: Progress
    mean_chunk_join_discontinuity: NonNegative


class RecoveryMetricsReport(_Report):
    """Recovery rates are None when no failure was detected."""

    failures_detected: int
    recovered_without_help: int
    recovered_with_help: int
    unrecovered_failures: int
    autonomous_recovery_rate: Progress | None
    assisted_recovery_rate: Progress | None


def _one_policy_one_level(
    records: Iterable[EpisodeEvalRecord],
) -> tuple[Sequence[EpisodeEvalRecord], dict[str, object]]:
    items = tuple(records)
    if not items:
        raise ValueError("metrics need at least one episode record")
    if len({item.episode_id for item in items}) != len(items):
        raise ValueError("episode records must have unique episode_id")
    if len({item.level for item in items}) != 1:
        raise ValueError("episode records must share one evaluation level")
    if len({item.policy_digest for item in items}) != 1:
        raise ValueError("episode records must share one policy_digest")
    return items, {
        "policy_digest": items[0].policy_digest,
        "level": items[0].level,
        "episode_count": len(items),
    }


def compute_outcome_metrics(records: Iterable[EpisodeEvalRecord]) -> OutcomeMetricsReport:
    items, header = _one_policy_one_level(records)
    if items[0].level == 0:
        raise ValueError("offline replay supports action error only, never task outcomes")
    count = len(items)
    completed = [item.duration_s for item in items if item.completed_task]
    hours = math.fsum(item.duration_s for item in items) / SECONDS_PER_HOUR
    return OutcomeMetricsReport(
        **header,
        autonomous_success_rate=sum(item.autonomous_success for item in items) / count,
        assisted_completion_rate=sum(item.assisted_completion for item in items) / count,
        mean_fractional_progress=fmean(item.fractional_progress for item in items),
        mean_time_to_completion_s=fmean(completed) if completed else None,
        throughput_per_hour=len(completed) / hours,
        intervention_rate=sum(len(item.interventions) for item in items) / count,
        safety_stop_rate=sum(len(item.safety_stops) for item in items) / count,
    )


def compute_latency_metrics(records: Iterable[EpisodeEvalRecord]) -> LatencyMetricsReport:
    items, header = _one_policy_one_level(records)
    ages = [item.observation_age_ms for item in items]
    inference = [item.inference_time_ms for item in items]
    return LatencyMetricsReport(
        **header,
        mean_observation_age_ms=fmean(ages),
        p95_observation_age_ms=percentile(ages, 0.95),
        mean_inference_time_ms=fmean(inference),
        p95_inference_time_ms=percentile(inference, 0.95),
        mean_chunk_overlap_steps=fmean(item.chunk_overlap_steps for item in items),
        deadline_miss_rate=sum(item.deadline_misses for item in items)
        / sum(item.total_control_steps for item in items),
        mean_chunk_join_discontinuity=fmean(item.chunk_join_discontinuity for item in items),
    )


def compute_recovery_metrics(records: Iterable[EpisodeEvalRecord]) -> RecoveryMetricsReport:
    items, header = _one_policy_one_level(records)
    if items[0].level == 0:
        raise ValueError("offline replay supports action error only, never failure recovery")
    failures = sum(item.failures_detected for item in items)
    alone = sum(item.recovered_without_help for item in items)
    helped = sum(item.recovered_with_help for item in items)
    return RecoveryMetricsReport(
        **header,
        failures_detected=failures,
        recovered_without_help=alone,
        recovered_with_help=helped,
        unrecovered_failures=sum(item.unrecovered_failures for item in items),
        autonomous_recovery_rate=alone / failures if failures else None,
        assisted_recovery_rate=helped / failures if failures else None,
    )


class HorizonPoint(StrictModel):
    """Progress on one task against the time an expert needs for it. ``weight`` is relative."""

    expert_time_s: Seconds
    fractional_progress: Progress
    weight: Annotated[float, Field(ge=1e-9, le=1e9, allow_inf_nan=False)] = 1.0


class PhysicalHorizonFit(StrictModel):
    """The expert time at which fitted progress falls to ``progress_threshold``.

    Both CI bounds are None when the slope is not significant: the data then does not bound the
    horizon. One bound is None if it is too large or small to represent.
    """

    estimated_horizon_s: Positive
    ci_low_s: Positive | None
    ci_high_s: Positive | None
    confidence_level: Fraction
    progress_threshold: Fraction
    progress_definition: Text
    expert_time_source: Text
    sample_count: Annotated[int, Field(ge=3)]
    # Points at or near 0 or 1, whose log-odds were limited by PROGRESS_CLIP.
    clipped_count: Annotated[int, Field(ge=0)]
    # True when the horizon lies outside the expert times that were measured.
    extrapolated: bool


def _seconds(log_seconds: float) -> float | None:
    try:
        seconds = math.exp(log_seconds)
    except OverflowError:
        return None
    return seconds if 0 < seconds < math.inf else None


def fit_physical_horizon(
    points: list[HorizonPoint],
    progress_definition: str,
    expert_time_source: str,
    progress_threshold: float = 0.5,
    confidence_level: float = 0.95,
) -> PhysicalHorizonFit:
    """Weighted least squares of the log-odds of progress on log expert time.

    The interval is Fieller's, with Student's t on n - 2 degrees of freedom, and treats points as
    independent. Raises ``ValueError`` if progress does not fall as expert time grows.
    """
    require_open_unit(progress_threshold, "progress_threshold")
    require_open_unit(confidence_level, "confidence_level")
    if len(points) < 3:
        raise ValueError("a horizon fit needs at least three points")
    if len({point.expert_time_s for point in points}) < 2:
        raise ValueError("a horizon fit needs at least two distinct expert times")

    def log_odds(progress: float) -> float:
        return math.log(progress / (1 - progress))

    clipped = [
        min(max(point.fractional_progress, PROGRESS_CLIP), 1 - PROGRESS_CLIP) for point in points
    ]
    if len(set(clipped)) == 1:
        raise ValueError("progress does not fall with expert time, so there is no horizon")
    # Relative weights: scaling them to a mean of 1 avoids overflow and changes nothing else.
    scale = fmean(point.weight for point in points)
    weights = [point.weight / scale for point in points]
    xs = [math.log(point.expert_time_s) for point in points]
    ys = [log_odds(progress) for progress in clipped]
    total = math.fsum(weights)
    x_mean = math.fsum(w * x for w, x in zip(weights, xs, strict=True)) / total
    y_mean = math.fsum(w * y for w, y in zip(weights, ys, strict=True)) / total
    sxx = math.fsum(w * (x - x_mean) ** 2 for w, x in zip(weights, xs, strict=True))
    sxy = math.fsum(
        w * (x - x_mean) * (y - y_mean) for w, x, y in zip(weights, xs, ys, strict=True)
    )
    if sxx <= 0:
        raise ValueError("a horizon fit needs weight on at least two distinct expert times")
    slope = sxy / sxx
    if slope >= 0:
        raise ValueError("progress does not fall with expert time, so there is no horizon")
    target = log_odds(progress_threshold) - y_mean
    horizon = _seconds(x_mean + target / slope)
    if horizon is None:
        raise ValueError("progress barely changes with expert time, so the horizon is undefined")

    residual = math.fsum(
        w * (y - y_mean - slope * (x - x_mean)) ** 2
        for w, x, y in zip(weights, xs, ys, strict=True)
    )
    # Fieller: all x with (target - slope * x)^2 <= t^2 * Var(fitted value at x), x centred.
    spread = student_t_critical(confidence_level, len(points) - 2) ** 2 * (
        residual / (len(points) - 2)
    )
    lead = slope**2 - spread / sxx
    low = high = None
    if lead > 0:
        root = math.sqrt(max(0.0, (slope * target) ** 2 - lead * (target**2 - spread / total)))
        low = _seconds(x_mean + (slope * target - root) / lead)
        high = _seconds(x_mean + (slope * target + root) / lead)
    times = [point.expert_time_s for point in points]
    return PhysicalHorizonFit(
        estimated_horizon_s=horizon,
        ci_low_s=low,
        ci_high_s=high,
        confidence_level=confidence_level,
        progress_threshold=progress_threshold,
        progress_definition=progress_definition,
        expert_time_source=expert_time_source,
        sample_count=len(points),
        clipped_count=sum(
            point.fractional_progress != used for point, used in zip(points, clipped, strict=True)
        ),
        extrapolated=not min(times) <= horizon <= max(times),
    )
