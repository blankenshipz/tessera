"""Typed scene schema.

The schema records what a scene states, including gaps: a missing mass, unit or gravity is
``None`` here and an issue in ``validation``. Nothing is defaulted, inferred or imputed. The one
rule the schema itself enforces on physics is that every parameter carries its provenance.

Frames: ``Transform3D`` maps asset-local coordinates to the world as
``rotation * (scale * local) + position``. Asset-local values (``bounds`` and ``collision``) are
in the asset file's own coordinates; ``scale`` brings them to the scene length unit. All other
lengths are in the scene length unit.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt
from tessera_worldsim import canonical_digest

SCENE_FORMAT = "tessera-worldsim-scene-v1"

Provenance = Literal["measured", "assumed", "randomized"]
Name = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^\S(.*\S)?$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Vector3 = tuple[StrictFloat, StrictFloat, StrictFloat]
# (w, x, y, z)
Quaternion = tuple[StrictFloat, StrictFloat, StrictFloat, StrictFloat]


class SceneModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Transform3D(SceneModel):
    position: Vector3
    rotation: Quaternion
    scale: Vector3 = (1.0, 1.0, 1.0)


class BoundingBox3D(SceneModel):
    """Axis-aligned box."""

    minimum: Vector3
    maximum: Vector3


class PhysicalParameter(SceneModel):
    """One physical value with an explicit unit and where the value came from.

    ``provenance`` is required and has no default. ``low`` and ``high`` give the range a value
    was drawn from or is known within.
    """

    value: StrictFloat
    unit: str | None = None
    provenance: Provenance
    source: Name | None = None
    low: StrictFloat | None = None
    high: StrictFloat | None = None


class PhysicsParameters(SceneModel):
    """The declared parameters of one body. ``None`` means not declared, never a default."""

    mass: PhysicalParameter | None = None
    static_friction: PhysicalParameter | None = None
    dynamic_friction: PhysicalParameter | None = None
    restitution: PhysicalParameter | None = None
    stiffness: PhysicalParameter | None = None
    damping: PhysicalParameter | None = None
    density: PhysicalParameter | None = None


class BoxCollider(SceneModel):
    """A box aligned to the asset's axes."""

    shape: Literal["box"]
    center: Vector3
    half_extents: Vector3


class SphereCollider(SceneModel):
    shape: Literal["sphere"]
    center: Vector3
    radius: StrictFloat


Collider = Annotated[BoxCollider | SphereCollider, Field(discriminator="shape")]


class AssetSpec(SceneModel):
    """One body. ``collision`` is a compound of boxes and spheres.

    Mesh colliders are not accepted: without a physics engine their overlap cannot be decided,
    so the exporter supplies a primitive decomposition.
    """

    asset_id: Name
    body_type: Literal["static", "dynamic"]
    asset_format: str
    asset_digest: str | None = None
    geometry_ref: str | None = None
    transform: Transform3D
    bounds: BoundingBox3D | None = None
    collision: Annotated[tuple[Collider, ...], Field(max_length=256)] = ()
    physics: PhysicsParameters | None = None
    # A dynamic body that starts at rest must be supported. False declares a deliberate drop.
    starts_at_rest: StrictBool = True


class CameraSpec(SceneModel):
    """A pinhole camera. Focal lengths and the principal point are in pixels."""

    camera_id: Name
    transform: Transform3D
    width_px: StrictInt
    height_px: StrictInt
    fx: StrictFloat
    fy: StrictFloat
    cx: StrictFloat
    cy: StrictFloat
    near: StrictFloat
    far: StrictFloat


class SceneUnits(SceneModel):
    length: str | None = None
    mass: str | None = None
    time: str | None = None


class SpawnPose(SceneModel):
    """A start position with the clear radius the robot needs around it."""

    spawn_id: Name
    position: Vector3
    clearance_radius: StrictFloat


class SourceCaptureLineage(SceneModel):
    """The capture a scene was generated from, and the holdout group it inherits."""

    source_capture_id: Name
    source_capture_digest: Digest
    group_key: Name


class SceneSpec(SceneModel):
    format: Literal["tessera-worldsim-scene-v1"]
    scene_id: Name
    lineage: SourceCaptureLineage
    units: SceneUnits | None = None
    # Acceleration in scene length and time units.
    gravity: Vector3 | None = None
    scene_bounds: BoundingBox3D | None = None
    workspace: BoundingBox3D | None = None
    assets: Annotated[tuple[AssetSpec, ...], Field(max_length=2000)] = ()
    cameras: Annotated[tuple[CameraSpec, ...], Field(max_length=2000)] = ()
    spawn_poses: Annotated[tuple[SpawnPose, ...], Field(max_length=2000)] = ()
    # Assets the task needs the robot to reach.
    target_asset_ids: Annotated[tuple[Name, ...], Field(max_length=2000)] = ()
    # Pairs of static assets that overlap on purpose, such as a wall set into a floor.
    allowed_static_overlaps: Annotated[tuple[tuple[Name, Name], ...], Field(max_length=2000)] = ()

    @property
    def group_key(self) -> str:
        """The source capture's group key. A scene has no group key of its own."""
        return self.lineage.group_key


def scene_digest(scene: SceneSpec) -> str:
    """Canonical digest of a scene. Raises ``ValueError`` when a number is not finite."""
    return canonical_digest(scene)
