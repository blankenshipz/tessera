"""Long-horizon stability: drift curves and the failure horizon.

The failure horizon is the first *sampled* time at which an active threshold is breached. The
true onset lies between ``last_stable_seconds`` and that time, so sample densely enough for the
horizon you want to state. The first sample must be at 0 s, because nothing is known about the time
before it. A rollout that stops early without a breach is refused: it did not
show stability over the horizon it was meant to cover.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator
from tessera_worldsim import refusal

from ._base import EvalModel, Fraction, NonNegative, Positive, require_increasing
from .consistency import MultiViewResult

DriftMetric = Literal["reprojection_error_px", "depth_abs_rel_error", "object_permanence"]
DRIFT_METRICS: tuple[DriftMetric, ...] = (
    "reprojection_error_px",
    "depth_abs_rel_error",
    "object_permanence",
)


class DriftSample(EvalModel):
    """The consistency of the world at one time since the rollout started."""

    elapsed_seconds: NonNegative
    reprojection_error_px: NonNegative | None = None
    depth_abs_rel_error: NonNegative | None = None
    object_permanence: Fraction | None = None


class DriftThresholds(EvalModel):
    """Limits that still pass when met exactly. ``None`` leaves a metric out of the horizon."""

    max_reprojection_error_px: NonNegative | None = None
    max_depth_abs_rel_error: NonNegative | None = None
    min_object_permanence: Fraction | None = None

    @model_validator(mode="after")
    def _one_active(self) -> DriftThresholds:
        if not self.active:
            raise refusal("threshold_missing", "a failure horizon needs at least one threshold")
        return self

    @property
    def active(self) -> dict[DriftMetric, float]:
        limits = (
            self.max_reprojection_error_px,
            self.max_depth_abs_rel_error,
            self.min_object_permanence,
        )
        return {
            name: limit
            for name, limit in zip(DRIFT_METRICS, limits, strict=True)
            if limit is not None
        }


class LongHorizonInputs(EvalModel):
    horizon_seconds: Positive
    thresholds: DriftThresholds
    samples: Annotated[tuple[DriftSample, ...], Field(min_length=2)]

    @model_validator(mode="after")
    def _curves_are_whole(self) -> LongHorizonInputs:
        require_increasing([item.elapsed_seconds for item in self.samples], "drift samples")
        if self.samples[0].elapsed_seconds != 0:
            raise refusal("horizon_start_not_covered", "the first drift sample must be at 0 s")
        if self.samples[-1].elapsed_seconds > self.horizon_seconds:
            raise refusal("sample_after_horizon", "a sample lies beyond horizon_seconds")
        for name in DRIFT_METRICS:
            given = sum(getattr(item, name) is not None for item in self.samples)
            # A gap could hide a breach, so a curve is sampled at every time or not at all.
            if 0 < given < len(self.samples) or (not given and name in self.thresholds.active):
                raise refusal("drift_curve_incomplete", f"{name} is missing from a sample")
        return self


class DriftPoint(DriftSample):
    breached: tuple[DriftMetric, ...]


class DriftArea(EvalModel):
    """Trapezoid area under one drift curve. Object permanence is integrated as its loss."""

    metric: DriftMetric
    area: NonNegative
    # The area divided by the sampled duration, in the metric's own unit.
    time_mean: NonNegative


class LongHorizonResult(EvalModel):
    horizon_seconds: Positive
    observed_seconds: NonNegative
    thresholds: DriftThresholds
    curve: tuple[DriftPoint, ...]
    # None means no breach up to horizon_seconds. It does not mean the world never fails.
    failure_horizon_seconds: NonNegative | None
    # The metrics breached at the failure horizon.
    failed_metrics: tuple[DriftMetric, ...]
    # The last sample before the failure; None when the first sample already fails.
    last_stable_seconds: NonNegative | None
    areas: tuple[DriftArea, ...]
    # Net object permanence lost per second from the first sample to the last; a gain is zero.
    permanence_loss_per_second: NonNegative | None

    @property
    def stable(self) -> bool:
        return self.failure_horizon_seconds is None


def drift_sample(elapsed_seconds: float, result: MultiViewResult) -> DriftSample:
    """A drift sample from the multi-view result measured at one time."""
    return DriftSample(
        elapsed_seconds=elapsed_seconds,
        reprojection_error_px=result.reprojection and result.reprojection.mean_px,
        depth_abs_rel_error=result.depth and result.depth.abs_rel_error,
        object_permanence=result.permanence and result.permanence.permanence_rate,
    )


def _breaches(sample: DriftSample, active: dict[DriftMetric, float]) -> tuple[DriftMetric, ...]:
    return tuple(
        name
        for name, limit in active.items()
        if (
            getattr(sample, name) < limit
            if name == "object_permanence"
            else getattr(sample, name) > limit
        )
    )


def _area(name: DriftMetric, samples: Sequence[DriftSample]) -> DriftArea:
    times = [item.elapsed_seconds for item in samples]
    values = [getattr(item, name) for item in samples]
    if name == "object_permanence":
        values = [1 - value for value in values]
    area = math.fsum(
        (times[i + 1] - times[i]) * (values[i] + values[i + 1]) / 2 for i in range(len(times) - 1)
    )
    return DriftArea(metric=name, area=area, time_mean=area / (times[-1] - times[0]))


def evaluate_long_horizon_stability(
    inputs: LongHorizonInputs | dict[str, Any],
) -> LongHorizonResult:
    """Build the drift curves and find the first sampled time a threshold is breached."""
    inputs = LongHorizonInputs.model_validate(inputs)
    samples, active = inputs.samples, inputs.thresholds.active
    curve = tuple(
        DriftPoint(**item.model_dump(), breached=_breaches(item, active)) for item in samples
    )
    failed = next((index for index, point in enumerate(curve) if point.breached), None)
    if failed is None and samples[-1].elapsed_seconds < inputs.horizon_seconds:
        raise refusal(
            "horizon_not_covered", "no breach was seen, but the samples stop before the horizon"
        )
    before = curve if failed is None else curve[:failed]
    first, last = samples[0], samples[-1]
    loss = None
    if first.object_permanence is not None:
        lost = first.object_permanence - last.object_permanence
        loss = max(0.0, lost) / (last.elapsed_seconds - first.elapsed_seconds)
    return LongHorizonResult(
        horizon_seconds=inputs.horizon_seconds,
        observed_seconds=last.elapsed_seconds,
        thresholds=inputs.thresholds,
        curve=curve,
        failure_horizon_seconds=None if failed is None else curve[failed].elapsed_seconds,
        failed_metrics=() if failed is None else curve[failed].breached,
        last_stable_seconds=before[-1].elapsed_seconds if before else None,
        areas=tuple(
            _area(name, samples) for name in DRIFT_METRICS if getattr(first, name) is not None
        ),
        permanence_loss_per_second=loss,
    )
