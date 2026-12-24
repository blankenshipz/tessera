"""Physical accuracy: predicted motion, contact and rest against a real recording.

The reference must be a real capture, named and pinned by digest. A simulator's or a model's own
output is refused as a reference: agreeing with yourself is not physical truth. ``origin`` is the
caller's declaration; this package does not open the recording.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, Field, model_validator
from tessera_worldsim import canonical_digest, refusal

from ._base import (
    Count,
    Digest,
    EvalModel,
    Fraction,
    Name,
    NonNegative,
    Vector3,
    distance,
    mean,
    require_increasing,
    require_unique,
    rmse,
)

_STILL = (0.0, 0.0, 0.0)
# Subtracting two times can miss the true offset by a rounding error. Without this allowance, two
# contacts that are both exactly the tolerance away could be judged differently.
_TIME_ROUNDING_SECONDS = 1e-9


def _sorted_unique(names: tuple[str, ...]) -> tuple[str, ...]:
    if list(names) != sorted(set(names)):
        raise refusal("report_inconsistent", "body_ids must be sorted and unique")
    return names


# The bodies a score covers, in one order, so that equal sets are equal values.
BodyIds = Annotated[tuple[Name, ...], Field(min_length=1), AfterValidator(_sorted_unique)]


class TrajectorySample(EvalModel):
    elapsed_seconds: NonNegative
    predicted_m: Vector3
    recorded_m: Vector3


class Trajectory(EvalModel):
    """One body's positions, predicted and recorded at the same times in the same frame."""

    body_id: Name
    samples: Annotated[tuple[TrajectorySample, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _ordered(self) -> Trajectory:
        require_increasing([item.elapsed_seconds for item in self.samples], "trajectory samples")
        return self


class ContactEvent(EvalModel):
    """The start of contact between two bodies, in either order."""

    elapsed_seconds: NonNegative
    bodies: tuple[Name, Name]

    @model_validator(mode="after")
    def _two_bodies(self) -> ContactEvent:
        if self.bodies[0] == self.bodies[1]:
            raise refusal("contact_with_itself", "a contact needs two different bodies")
        return self


class ContactComparison(EvalModel):
    """All contact events of a recording. Empty lists state that there were none."""

    time_tolerance_seconds: NonNegative
    predicted: tuple[ContactEvent, ...]
    recorded: tuple[ContactEvent, ...]


class RestState(EvalModel):
    """One body once the recording has settled."""

    body_id: Name
    predicted_m: Vector3
    recorded_m: Vector3
    predicted_velocity_mps: Vector3
    recorded_velocity_mps: Vector3


class PhysicalAccuracyInputs(EvalModel):
    # These three are optional only so that leaving one out gives a stable refusal code.
    reference_origin: Literal["real_recording", "synthetic"] | None = None
    reference_data_digest: Digest | None = None
    source_capture_id: Name | None = None
    # The output being judged.
    predicted_data_digest: Digest
    trajectories: tuple[Trajectory, ...] = ()
    contacts: ContactComparison | None = None
    rest_states: tuple[RestState, ...] = ()

    @model_validator(mode="after")
    def _judged_by_real_data(self) -> PhysicalAccuracyInputs:
        if self.reference_origin == "synthetic":
            raise refusal(
                "synthetic_reference_refused", "synthetic data is not a physical reference"
            )
        for name in ("reference_origin", "reference_data_digest", "source_capture_id"):
            if getattr(self, name) is None:
                raise refusal("real_reference_required", f"physical accuracy needs {name}")
        if self.reference_data_digest == self.predicted_data_digest:
            raise refusal("self_reference_refused", "the prediction and the reference are the same")
        if not (self.trajectories or self.contacts or self.rest_states):
            raise refusal("samples_missing", "physical accuracy needs at least one comparison")
        require_unique((item.body_id for item in self.trajectories), "trajectory bodies")
        require_unique((item.body_id for item in self.rest_states), "rest-state bodies")
        return self


class TrajectoryScore(EvalModel):
    body_ids: BodyIds
    # Digest of each body's sample times. Error grows with time, so scores over different times
    # are not comparable.
    sample_times_digest: Digest
    # Digest of every body's recorded positions with their times. The same recording can give other
    # values, such as another point on the body, and scores against those are not comparable.
    recorded_values_digest: Digest
    bodies: Count
    samples: Count
    mean_error_m: NonNegative
    rmse_m: NonNegative
    max_error_m: NonNegative
    # Mean over bodies of the error at each body's last sample.
    mean_final_error_m: NonNegative


class ContactScore(EvalModel):
    """Precision, recall or F1 is ``None`` when there is no event it could be computed from."""

    # The tolerance events were matched with. Scores with different ones are not comparable.
    time_tolerance_seconds: NonNegative
    # Digest of the recorded events, whatever their order. Scores against different events are not
    # comparable either.
    recorded_events_digest: Digest
    matched: Count
    unmatched_predicted: Count
    unmatched_recorded: Count
    precision: Fraction | None
    recall: Fraction | None
    f1: Fraction | None
    # Over matched events only.
    mean_timing_error_seconds: NonNegative | None


class RestStateScore(EvalModel):
    body_ids: BodyIds
    # Digest of every body's recorded position and velocity. A body can settle more than once in a
    # recording, and scores against different rest states are not comparable.
    recorded_values_digest: Digest
    samples: Count
    mean_position_error_m: NonNegative
    max_position_error_m: NonNegative
    mean_velocity_error_mps: NonNegative
    # Speed the prediction still has when the recording has settled.
    max_predicted_speed_mps: NonNegative


class PhysicalAccuracyResult(EvalModel):
    reference_origin: Literal["real_recording"]
    reference_data_digest: Digest
    source_capture_id: Name
    predicted_data_digest: Digest
    trajectory: TrajectoryScore | None
    contact: ContactScore | None
    rest_state: RestStateScore | None


def _rows_digest(rows: Iterable[tuple[Any, Sequence[float]]]) -> str:
    """Digest of (key, numbers) rows, whatever their order. Adding 0.0 turns -0.0 into 0.0."""
    return canonical_digest(sorted([key, [value + 0.0 for value in row]] for key, row in rows))


def _trajectory(items: tuple[Trajectory, ...]) -> TrajectoryScore | None:
    if not items:
        return None
    errors = [
        [distance(sample.predicted_m, sample.recorded_m) for sample in item.samples]
        for item in items
    ]
    pooled = [error for row in errors for error in row]
    return TrajectoryScore(
        body_ids=tuple(sorted(item.body_id for item in items)),
        sample_times_digest=_rows_digest(
            (item.body_id, [sample.elapsed_seconds for sample in item.samples]) for item in items
        ),
        recorded_values_digest=_rows_digest(
            (item.body_id, [sample.elapsed_seconds, *sample.recorded_m])
            for item in items
            for sample in item.samples
        ),
        bodies=len(items),
        samples=len(pooled),
        mean_error_m=mean(pooled),
        rmse_m=rmse(pooled),
        max_error_m=max(pooled),
        mean_final_error_m=mean([row[-1] for row in errors]),
    )


def _times_by_pair(events: tuple[ContactEvent, ...]) -> dict[tuple[str, ...], list[float]]:
    times: dict[tuple[str, ...], list[float]] = {}
    for event in events:
        times.setdefault(tuple(sorted(event.bodies)), []).append(event.elapsed_seconds)
    return {pair: sorted(values) for pair, values in times.items()}


def _contact(item: ContactComparison | None) -> ContactScore | None:
    if item is None:
        return None
    predicted, recorded = _times_by_pair(item.predicted), _times_by_pair(item.recorded)
    offsets: list[float] = []
    for pair, left in predicted.items():
        right = recorded.get(pair, [])
        i = j = 0
        # Both lists are sorted and share one tolerance, so taking the earliest possible match
        # gives the largest one-to-one matching.
        while i < len(left) and j < len(right):
            offset = left[i] - right[j]
            if abs(offset) <= item.time_tolerance_seconds + _TIME_ROUNDING_SECONDS:
                offsets.append(abs(offset))
                i, j = i + 1, j + 1
            elif offset < 0:
                i += 1
            else:
                j += 1
    matched, guessed, real = len(offsets), len(item.predicted), len(item.recorded)
    return ContactScore(
        time_tolerance_seconds=item.time_tolerance_seconds,
        recorded_events_digest=_rows_digest(recorded.items()),
        matched=matched,
        unmatched_predicted=guessed - matched,
        unmatched_recorded=real - matched,
        precision=matched / guessed if guessed else None,
        recall=matched / real if real else None,
        f1=2 * matched / (guessed + real) if guessed + real else None,
        mean_timing_error_seconds=mean(offsets) if offsets else None,
    )


def _rest_state(items: tuple[RestState, ...]) -> RestStateScore | None:
    if not items:
        return None
    positions = [distance(item.predicted_m, item.recorded_m) for item in items]
    return RestStateScore(
        body_ids=tuple(sorted(item.body_id for item in items)),
        recorded_values_digest=_rows_digest(
            (item.body_id, [*item.recorded_m, *item.recorded_velocity_mps]) for item in items
        ),
        samples=len(items),
        mean_position_error_m=mean(positions),
        max_position_error_m=max(positions),
        mean_velocity_error_mps=mean(
            [distance(item.predicted_velocity_mps, item.recorded_velocity_mps) for item in items]
        ),
        max_predicted_speed_mps=max(
            distance(item.predicted_velocity_mps, _STILL) for item in items
        ),
    )


def evaluate_physical_accuracy(
    inputs: PhysicalAccuracyInputs | dict[str, Any],
) -> PhysicalAccuracyResult:
    """Score predictions against a real recording. Refuses any other reference."""
    inputs = PhysicalAccuracyInputs.model_validate(inputs)
    return PhysicalAccuracyResult(
        reference_origin=inputs.reference_origin,
        reference_data_digest=inputs.reference_data_digest,
        source_capture_id=inputs.source_capture_id,
        predicted_data_digest=inputs.predicted_data_digest,
        trajectory=_trajectory(inputs.trajectories),
        contact=_contact(inputs.contacts),
        rest_state=_rest_state(inputs.rest_states),
    )
