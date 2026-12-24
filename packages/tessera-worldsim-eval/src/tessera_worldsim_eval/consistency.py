"""Multi-view consistency: reprojection, depth agreement and object permanence.

These scores say whether views agree with one another. Views can agree and still be wrong, so
nothing here is evidence of physical accuracy.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field, model_validator
from tessera_worldsim import refusal

from ._base import (
    Count,
    EvalModel,
    Fraction,
    Name,
    NonNegative,
    Positive,
    Vector2,
    distance,
    mean,
    percentile,
    require_unique,
    rmse,
    share,
)


class PixelCorrespondence(EvalModel):
    """Where a point should appear in a view, and where it does. The caller does the projection."""

    expected_px: Vector2
    observed_px: Vector2


class DepthPair(EvalModel):
    """Two depths of one surface point, in metres, brought into the same view."""

    reference_m: Positive
    observed_m: Positive


class PixelBox(EvalModel):
    minimum: Vector2
    maximum: Vector2

    @model_validator(mode="after")
    def _has_area(self) -> PixelBox:
        if any(high <= low for low, high in zip(self.minimum, self.maximum, strict=True)):
            raise refusal("box_degenerate", "a box needs a positive width and height")
        return self


class ObjectRevisit(EvalModel):
    """One object after the camera left a view and came back.

    ``observed`` is ``None`` when the object is gone. That is a result, so report it.
    """

    object_id: Name
    revisit_id: Name
    expected: PixelBox
    observed: PixelBox | None


class MultiViewInputs(EvalModel):
    """Samples and the tolerances they are judged by. An unmeasured part is left empty."""

    correspondences: tuple[PixelCorrespondence, ...] = ()
    depth_pairs: tuple[DepthPair, ...] = ()
    # Largest relative depth error of an inlier.
    depth_inlier_tolerance: Positive | None = None
    revisits: tuple[ObjectRevisit, ...] = ()
    # Smallest IoU at which an object counts as still there.
    permanence_min_iou: Annotated[Positive, Field(le=1)] | None = None

    @model_validator(mode="after")
    def _complete(self) -> MultiViewInputs:
        if not (self.correspondences or self.depth_pairs or self.revisits):
            raise refusal("samples_missing", "multi-view consistency needs at least one sample")
        if self.depth_pairs and self.depth_inlier_tolerance is None:
            raise refusal("tolerance_missing", "depth pairs need depth_inlier_tolerance")
        if self.revisits and self.permanence_min_iou is None:
            raise refusal("tolerance_missing", "revisits need permanence_min_iou")
        require_unique(((r.object_id, r.revisit_id) for r in self.revisits), "object revisits")
        return self


class ReprojectionScore(EvalModel):
    samples: Count
    mean_px: NonNegative
    max_px: NonNegative
    p95_px: NonNegative


class DepthScore(EvalModel):
    samples: Count
    rmse_m: NonNegative
    abs_rel_error: NonNegative
    inlier_rate: Fraction


class PermanenceScore(EvalModel):
    samples: Count
    # Share of revisits on which the object is there at all.
    presence_ratio: Fraction
    # A missing object has IoU zero.
    mean_iou: Fraction
    # Share of revisits on which the object is there and in place.
    permanence_rate: Fraction


class MultiViewResult(EvalModel):
    """A part without samples is ``None``, never a perfect or a zero score."""

    reprojection: ReprojectionScore | None
    depth: DepthScore | None
    permanence: PermanenceScore | None


def box_iou(a: PixelBox, b: PixelBox) -> float:
    overlap = [
        max(0.0, min(a.maximum[i], b.maximum[i]) - max(a.minimum[i], b.minimum[i])) for i in (0, 1)
    ]
    shared = overlap[0] * overlap[1]
    areas = [
        (box.maximum[0] - box.minimum[0]) * (box.maximum[1] - box.minimum[1]) for box in (a, b)
    ]
    return min(1.0, shared / (areas[0] + areas[1] - shared))


def _reprojection(inputs: MultiViewInputs) -> ReprojectionScore | None:
    errors = [distance(item.expected_px, item.observed_px) for item in inputs.correspondences]
    if not errors:
        return None
    return ReprojectionScore(
        samples=len(errors),
        mean_px=mean(errors),
        max_px=max(errors),
        p95_px=percentile(errors, 95),
    )


def _depth(inputs: MultiViewInputs) -> DepthScore | None:
    if not inputs.depth_pairs:
        return None
    errors = [abs(item.observed_m - item.reference_m) for item in inputs.depth_pairs]
    relative = [
        error / item.reference_m for error, item in zip(errors, inputs.depth_pairs, strict=True)
    ]
    return DepthScore(
        samples=len(errors),
        rmse_m=rmse(errors),
        abs_rel_error=mean(relative),
        inlier_rate=share([error <= inputs.depth_inlier_tolerance for error in relative]),
    )


def _permanence(inputs: MultiViewInputs) -> PermanenceScore | None:
    if not inputs.revisits:
        return None
    overlaps = [
        0.0 if item.observed is None else box_iou(item.expected, item.observed)
        for item in inputs.revisits
    ]
    return PermanenceScore(
        samples=len(overlaps),
        presence_ratio=share([item.observed is not None for item in inputs.revisits]),
        mean_iou=mean(overlaps),
        permanence_rate=share([overlap >= inputs.permanence_min_iou for overlap in overlaps]),
    )


def evaluate_multiview_consistency(inputs: MultiViewInputs | dict[str, Any]) -> MultiViewResult:
    """Score how well views of one world agree, including after leaving and returning."""
    inputs = MultiViewInputs.model_validate(inputs)
    return MultiViewResult(
        reprojection=_reprojection(inputs),
        depth=_depth(inputs),
        permanence=_permanence(inputs),
    )
