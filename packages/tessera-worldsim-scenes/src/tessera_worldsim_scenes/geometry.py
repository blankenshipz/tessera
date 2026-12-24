"""Exact overlap tests for placed boxes and spheres, in plain Python.

``penetration`` is the depth by which two shapes overlap: positive when they interpenetrate and
zero or negative when they touch or are apart. A negative value is not always the true distance.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace

from .models import AssetSpec, BoxCollider, Transform3D

Vec = tuple[float, float, float]
_PARALLEL = 1e-9


def finite(*values: float) -> bool:
    return all(math.isfinite(value) for value in values)


def add(a: Vec, b: Vec) -> Vec:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def sub(a: Vec, b: Vec) -> Vec:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def dot(a: Vec, b: Vec) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def cross(a: Vec, b: Vec) -> Vec:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def times(a: Vec, factor: float) -> Vec:
    return (a[0] * factor, a[1] * factor, a[2] * factor)


def norm(a: tuple[float, ...]) -> float:
    return math.hypot(*a)


def axes_of(rotation: tuple[float, float, float, float]) -> tuple[Vec, Vec, Vec]:
    """World directions of the local x, y and z axes for a (w, x, y, z) quaternion."""
    length = norm(rotation)
    w, x, y, z = (value / length for value in rotation)
    return (
        (1 - 2 * (y * y + z * z), 2 * (x * y + w * z), 2 * (x * z - w * y)),
        (2 * (x * y - w * z), 1 - 2 * (x * x + z * z), 2 * (y * z + w * x)),
        (2 * (x * z + w * y), 2 * (y * z - w * x), 1 - 2 * (x * x + y * y)),
    )


@dataclass(frozen=True)
class PlacedShape:
    """A box (``axes`` and ``half``) or, when ``radius`` is set, a sphere, in world space."""

    center: Vec
    axes: tuple[Vec, Vec, Vec]
    half: Vec
    radius: float | None = None

    def reach(self, axis: Vec) -> float:
        """Half the shape's extent along a unit axis."""
        if self.radius is not None:
            return self.radius
        return sum(h * abs(dot(a, axis)) for h, a in zip(self.half, self.axes, strict=True))

    def aabb(self) -> tuple[Vec, Vec]:
        reach = (self.reach((1, 0, 0)), self.reach((0, 1, 0)), self.reach((0, 0, 1)))
        return sub(self.center, reach), add(self.center, reach)

    def moved(self, offset: Vec) -> PlacedShape:
        return replace(self, center=add(self.center, offset))


def sphere(center: Vec, radius: float) -> PlacedShape:
    return PlacedShape(center, ((1, 0, 0), (0, 1, 0), (0, 0, 1)), (radius,) * 3, radius)


def place_box(center: Vec, half: Vec, transform: Transform3D) -> PlacedShape:
    axes = axes_of(transform.rotation)
    world = transform.position
    for axis, value, scale in zip(axes, center, transform.scale, strict=True):
        world = add(world, times(axis, value * scale))
    scaled = tuple(h * s for h, s in zip(half, transform.scale, strict=True))
    return PlacedShape(world, axes, scaled)


def place_colliders(asset: AssetSpec) -> list[PlacedShape]:
    """World-space colliders. A sphere needs a uniform scale (checked by ``validation``)."""
    placed = []
    for item in asset.collision:
        if isinstance(item, BoxCollider):
            placed.append(place_box(item.center, item.half_extents, asset.transform))
        else:
            box = place_box(item.center, (item.radius,) * 3, asset.transform)
            placed.append(sphere(box.center, box.half[0]))
    return placed


def _box_box(a: PlacedShape, b: PlacedShape) -> float:
    """Separating-axis test over the 15 candidate axes."""
    offset = sub(b.center, a.center)
    axes = [*a.axes, *b.axes]
    for u in a.axes:
        for v in b.axes:
            axis = cross(u, v)
            length = norm(axis)
            if length > _PARALLEL:
                axes.append(times(axis, 1 / length))
    return min(a.reach(axis) + b.reach(axis) - abs(dot(offset, axis)) for axis in axes)


def _sphere_box(ball: PlacedShape, box: PlacedShape) -> float:
    offset = sub(ball.center, box.center)
    outside = [abs(dot(offset, axis)) - h for axis, h in zip(box.axes, box.half, strict=True)]
    if max(outside) <= 0:
        return ball.radius - max(outside)
    return ball.radius - norm(tuple(max(value, 0.0) for value in outside))


def penetration(a: PlacedShape, b: PlacedShape) -> float:
    if a.radius is not None and b.radius is not None:
        return a.radius + b.radius - norm(sub(a.center, b.center))
    if a.radius is not None:
        return _sphere_box(a, b)
    if b.radius is not None:
        return _sphere_box(b, a)
    return _box_box(a, b)


def deepest(left: list[PlacedShape], right: list[PlacedShape]) -> float:
    """The largest penetration between two compounds."""
    return max((penetration(a, b) for a in left for b in right), default=-math.inf)


def union_aabb(shapes: list[PlacedShape]) -> tuple[Vec, Vec]:
    boxes = [shape.aabb() for shape in shapes]
    return (
        tuple(min(box[0][i] for box in boxes) for i in range(3)),
        tuple(max(box[1][i] for box in boxes) for i in range(3)),
    )


def inside(inner: tuple[Vec, Vec], outer: tuple[Vec, Vec], tolerance: float) -> bool:
    return all(
        inner[0][i] >= outer[0][i] - tolerance and inner[1][i] <= outer[1][i] + tolerance
        for i in range(3)
    )


def aabbs_meet(a: tuple[Vec, Vec], b: tuple[Vec, Vec]) -> bool:
    return all(a[0][i] <= b[1][i] and b[0][i] <= a[1][i] for i in range(3))
