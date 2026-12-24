"""The scene checks and the disposition of a scene that fails one.

``validate_scene`` runs five checks in order: import, unit, geometry, collision, solvability. A
check that needs sound input from an earlier one is reported ``not_run``, never passed. A scene
that fails is discarded as invalid. That says something about the scene and nothing about a
policy, so ``counts_as_policy_failure`` is always false.

Limits: colliders are boxes and spheres, reach is a workspace box, and support means contact
below the body. Balance, joint limits and motion planning are not checked.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Literal

from pydantic import ValidationError, model_validator
from tessera_worldsim import (
    REQUIRED_PHYSICS_CHECKS,
    PhysicsCheckEvidence,
    PhysicsCheckOutcome,
    canonical_digest,
    refusal,
)

from .geometry import (
    PlacedShape,
    aabbs_meet,
    deepest,
    finite,
    inside,
    norm,
    place_box,
    place_colliders,
    sphere,
    times,
    union_aabb,
)
from .models import (
    AssetSpec,
    BoundingBox3D,
    BoxCollider,
    CameraSpec,
    SceneModel,
    SceneSpec,
    SceneUnits,
    Transform3D,
    scene_digest,
)
from .units import PARAMETER_UNITS, SCENE_UNIT_TABLES, unit_problem

ASSET_FORMATS = frozenset(
    {"usd", "usda", "usdc", "usdz", "gltf", "glb", "obj", "ply", "stl", "urdf", "mjcf"}
)
REQUIRED_DYNAMIC_PARAMETERS = ("mass", "static_friction", "dynamic_friction")
MIN_EXTENT_M = 1e-6
QUATERNION_TOLERANCE = 1e-4
# Overlap up to this depth is resting contact, not interpenetration.
CONTACT_TOLERANCE_M = 1e-3
# A resting body must meet a support within this distance along gravity.
REST_GAP_M = 2e-3
# Wide enough for the Moon and Jupiter; narrow enough to catch 981 (centimetres).
GRAVITY_RANGE = (0.1, 30.0)
_SHA256 = re.compile(r"[0-9a-f]{64}")

CheckName = Literal["schema", "import", "unit", "geometry", "collision", "solvability"]
CheckStatus = Literal["passed", "failed", "not_run"]
CHECKS: tuple[CheckName, ...] = ("schema", *REQUIRED_PHYSICS_CHECKS)


class Disposition(StrEnum):
    ACCEPTED = "accepted"
    INVALID_SCENE_DISCARDED = "invalid_scene_discarded"


class SceneIssue(SceneModel):
    """``code`` is stable; ``path`` names the scene element; ``message`` is for people."""

    check: CheckName
    code: str
    path: str
    message: str


class CheckOutcome(SceneModel):
    check: CheckName
    status: CheckStatus


class SceneValidationResult(SceneModel):
    status: Literal["valid", "invalid_scene"]
    disposition: Disposition
    counts_as_policy_failure: Literal[False] = False
    scene_id: str | None
    # None when the input is not a scene or holds a non-finite number.
    scene_digest: str | None
    checks: tuple[CheckOutcome, ...]
    issues: tuple[SceneIssue, ...]
    # Physical parameters the scene does not state and does not need here. A simulator would
    # fill these with its own defaults, so they are listed instead of passing unseen.
    undeclared_parameters: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _consistent(self) -> SceneValidationResult:
        clean = (
            not self.issues
            and self.scene_digest is not None
            and tuple(item.check for item in self.checks) == CHECKS
            and all(item.status == "passed" for item in self.checks)
        )
        accepted = self.disposition is Disposition.ACCEPTED
        if (self.status == "valid") != clean or accepted != clean:
            raise refusal("result_inconsistent", "status must follow from the checks and issues")
        return self

    @property
    def is_valid(self) -> bool:
        return self.status == "valid"

    @property
    def codes(self) -> frozenset[str]:
        return frozenset(issue.code for issue in self.issues)


def _boxed(value: BoundingBox3D) -> tuple:
    return value.minimum, value.maximum


class _Run:
    """One validation: collects issues and what later checks may rely on."""

    def __init__(self, scene: SceneSpec) -> None:
        self.scene = scene
        self.issues: list[SceneIssue] = []
        self.undeclared: list[str] = []
        self.shapes: dict[str, list[PlacedShape]] = {}

    def report(self, check: CheckName, code: str, path: str, message: str) -> None:
        self.issues.append(SceneIssue(check=check, code=code, path=path, message=message))

    def failed(self, *checks: CheckName) -> bool:
        return any(issue.check in checks for issue in self.issues)

    # -- import ------------------------------------------------------------------------

    def check_import(self) -> None:
        scene = self.scene
        if not scene.assets:
            self.report("import", "scene_empty", "assets", "the scene has no assets")
        for group, ids in (
            ("assets", [item.asset_id for item in scene.assets]),
            ("cameras", [item.camera_id for item in scene.cameras]),
            ("spawn_poses", [item.spawn_id for item in scene.spawn_poses]),
        ):
            for name in sorted({name for name in ids if ids.count(name) > 1}):
                self.report("import", "duplicate_id", f"{group}.{name}", "the id is not unique")
        for asset in scene.assets:
            path = f"assets.{asset.asset_id}"
            if asset.asset_format not in ASSET_FORMATS:
                self.report("import", "asset_format_unsupported", path, "unknown asset format")
            if asset.asset_digest is None:
                self.report("import", "asset_digest_missing", path, "the asset has no digest")
            elif _SHA256.fullmatch(asset.asset_digest) is None:
                self.report("import", "asset_digest_invalid", path, "not a sha256 hex digest")
            if asset.geometry_ref is None or not asset.geometry_ref.strip():
                self.report("import", "geometry_ref_missing", path, "the asset has no geometry")
        for camera in scene.cameras:
            self._check_camera(camera)
        known = {asset.asset_id: asset for asset in scene.assets}
        for name in scene.target_asset_ids:
            if name not in known:
                self.report("import", "target_unknown", f"assets.{name}", "no such target asset")
        for pair in scene.allowed_static_overlaps:
            bodies = [known.get(name) for name in pair]
            if pair[0] == pair[1] or any(b is None or b.body_type != "static" for b in bodies):
                self.report(
                    "import",
                    "allowed_overlap_invalid",
                    "allowed_static_overlaps",
                    "an allowed overlap names two different static assets",
                )

    def _check_camera(self, camera: CameraSpec) -> None:
        path = f"cameras.{camera.camera_id}"
        numbers = (camera.fx, camera.fy, camera.cx, camera.cy, camera.near, camera.far)
        if not (
            finite(*numbers)
            and camera.width_px > 0
            and camera.height_px > 0
            and camera.fx > 0
            and camera.fy > 0
            and 0 <= camera.cx <= camera.width_px
            and 0 <= camera.cy <= camera.height_px
            and 0 < camera.near < camera.far
        ):
            self.report(
                "import", "camera_intrinsics_invalid", path, "resolution, focal or clip values"
            )
        transform = camera.transform
        if self._transform_code(transform) or transform.scale != (1.0, 1.0, 1.0):
            self.report(
                "import", "camera_extrinsics_invalid", path, "needs a finite, unscaled rigid pose"
            )

    # -- units -------------------------------------------------------------------------

    def check_units(self) -> None:
        units = self.scene.units or SceneUnits()
        for name, table in SCENE_UNIT_TABLES.items():
            self._check_unit(getattr(units, name), table, f"units.{name}")
        for asset in self.scene.assets:
            for name, item in self._declared(asset):
                path = f"assets.{asset.asset_id}.physics.{name}"
                self._check_unit(item.unit, PARAMETER_UNITS[name], path)

    def _check_unit(self, unit: str | None, table: dict[str, float], path: str) -> None:
        code = unit_problem(unit, table)
        if code is not None:
            self.report("unit", code, path, f"an explicit SI unit is required, found {unit!r}")

    @staticmethod
    def _declared(asset: AssetSpec) -> list:
        if asset.physics is None:
            return []
        pairs = ((name, getattr(asset.physics, name)) for name in PARAMETER_UNITS)
        return [(name, item) for name, item in pairs if item is not None]

    # -- geometry ----------------------------------------------------------------------

    @staticmethod
    def _transform_code(transform: Transform3D) -> str | None:
        if not finite(*transform.position, *transform.rotation, *transform.scale):
            return "non_finite_coordinate"
        if abs(norm(transform.rotation) - 1) > QUATERNION_TOLERANCE:
            return "rotation_not_unit"
        return None if min(transform.scale) > 0 else "scale_not_positive"

    def _check_box(self, box: BoundingBox3D | None, path: str, scale=(1.0, 1.0, 1.0)) -> None:
        if box is None:
            self.report("geometry", "bounds_missing", path, "a bounding box is required")
        elif not finite(*box.minimum, *box.maximum):
            self.report("geometry", "non_finite_coordinate", path, "a coordinate is not finite")
        elif any(
            (high - low) * factor < MIN_EXTENT_M
            for low, high, factor in zip(box.minimum, box.maximum, scale, strict=True)
        ):
            self.report("geometry", "degenerate_bounds", path, "the box has no volume")

    def check_geometry(self) -> None:
        for asset in self.scene.assets:
            path = f"assets.{asset.asset_id}"
            code = self._transform_code(asset.transform)
            if code is not None:
                self.report("geometry", code, f"{path}.transform", "the transform is not usable")
            self._check_box(
                asset.bounds, f"{path}.bounds", (1.0,) * 3 if code else asset.transform.scale
            )
        self._check_box(self.scene.scene_bounds, "scene_bounds")
        self._check_box(self.scene.workspace, "workspace")
        for spawn in self.scene.spawn_poses:
            path = f"spawn_poses.{spawn.spawn_id}"
            if not finite(*spawn.position, spawn.clearance_radius):
                self.report("geometry", "non_finite_coordinate", path, "a value is not finite")
            elif spawn.clearance_radius < 0:
                self.report("geometry", "clearance_negative", path, "clearance is below zero")

    # -- collision ---------------------------------------------------------------------

    def check_collision(self) -> None:
        """Needs SI units and sound geometry."""
        scene = self.scene
        for asset in scene.assets:
            path = f"assets.{asset.asset_id}"
            if self._colliders_sound(asset, f"{path}.collision"):
                self.shapes[asset.asset_id] = place_colliders(asset)
            box = asset.bounds
            half = times(tuple(b - a for a, b in zip(box.minimum, box.maximum, strict=True)), 0.5)
            center = times(tuple(a + b for a, b in zip(box.minimum, box.maximum, strict=True)), 0.5)
            shapes = [
                place_box(center, half, asset.transform),
                *self.shapes.get(asset.asset_id, []),
            ]
            if not inside(union_aabb(shapes), _boxed(scene.scene_bounds), CONTACT_TOLERANCE_M):
                self.report("collision", "out_of_bounds", path, "the asset leaves the scene bounds")

        allowed = {frozenset(pair) for pair in scene.allowed_static_overlaps}
        boxes = {name: union_aabb(shapes) for name, shapes in self.shapes.items()}
        names = list(self.shapes)
        for index, left in enumerate(names):
            for right in names[index + 1 :]:
                if frozenset((left, right)) in allowed or not aabbs_meet(boxes[left], boxes[right]):
                    continue
                depth = deepest(self.shapes[left], self.shapes[right])
                if depth > CONTACT_TOLERANCE_M:
                    self.report(
                        "collision",
                        "interpenetration",
                        f"assets.{left}|{right}",
                        f"the bodies overlap by {depth:.4g} m at the start",
                    )

    def _colliders_sound(self, asset: AssetSpec, path: str) -> bool:
        if not asset.collision:
            self.report("collision", "collision_geometry_missing", path, "no collider is declared")
            return False
        scale = asset.transform.scale
        for index, item in enumerate(asset.collision):
            is_box = isinstance(item, BoxCollider)
            sizes = item.half_extents if is_box else (item.radius,) * 3
            code = None
            if not finite(*item.center, *sizes):
                code = "non_finite_coordinate"
            elif min(2 * h * s for h, s in zip(sizes, scale, strict=True)) < MIN_EXTENT_M:
                code = "collision_geometry_degenerate"
            elif not is_box and not math.isclose(min(scale), max(scale), rel_tol=1e-6):
                code = "sphere_scale_not_uniform"
            if code is not None:
                self.report("collision", code, f"{path}.{index}", "the collider is not usable")
                return False
        return True

    # -- solvability -------------------------------------------------------------------

    def check_parameters(self) -> None:
        """Presence and values of physical parameters. Independent of every other check."""
        for asset in self.scene.assets:
            path = f"assets.{asset.asset_id}.physics"
            declared = dict(self._declared(asset))
            required = REQUIRED_DYNAMIC_PARAMETERS if asset.body_type == "dynamic" else ()
            for name in PARAMETER_UNITS:
                if name in declared:
                    self._check_parameter(name, declared[name], f"{path}.{name}")
                elif name in required:
                    self.report(
                        "solvability",
                        f"{name}_missing",
                        f"{path}.{name}",
                        "a dynamic body must declare this; it is never filled in",
                    )
                else:
                    self.undeclared.append(f"{path}.{name}")
            low, high = declared.get("dynamic_friction"), declared.get("static_friction")
            if low is not None and high is not None and low.value > high.value:
                self.report(
                    "solvability", "friction_inconsistent", path, "dynamic exceeds static friction"
                )

    def _check_parameter(self, name: str, item, path: str) -> None:
        numbers = [item.value, *(v for v in (item.low, item.high) if v is not None)]
        positive = name in ("mass", "density", "stiffness")
        if (
            not finite(*numbers)
            or min(numbers) < 0
            or (positive and min(numbers) == 0)
            or (name == "restitution" and max(numbers) > 1)
        ):
            self.report("solvability", f"{name}_invalid", path, "the value is not physical")
        elif (item.low is None) != (item.high is None) or (
            item.low is not None and not item.low <= item.value <= item.high
        ):
            self.report(
                "solvability", "parameter_range_invalid", path, "needs low <= value <= high"
            )

    def check_statics(self) -> None:
        """Reach and spawn poses. Needs SI units, sound geometry and collision."""
        scene = self.scene
        workspace, bounds = _boxed(scene.workspace), _boxed(scene.scene_bounds)
        if not inside(workspace, bounds, CONTACT_TOLERANCE_M):
            self.report(
                "solvability", "workspace_out_of_bounds", "workspace", "outside the scene bounds"
            )
        for name in scene.target_asset_ids:
            low, high = union_aabb(self.shapes[name])
            center = tuple((a + b) / 2 for a, b in zip(low, high, strict=True))
            if not inside((center, center), workspace, 0.0):
                self.report(
                    "solvability", "target_unreachable", f"assets.{name}", "outside the workspace"
                )
        if not scene.spawn_poses:
            self.report("solvability", "spawn_pose_missing", "spawn_poses", "no spawn pose")
        for spawn in scene.spawn_poses:
            path = f"spawn_poses.{spawn.spawn_id}"
            if not inside((spawn.position, spawn.position), workspace, 0.0):
                self.report("solvability", "spawn_pose_unreachable", path, "outside the workspace")
            body = [sphere(spawn.position, spawn.clearance_radius)]
            if any(deepest(body, item) > CONTACT_TOLERANCE_M for item in self.shapes.values()):
                self.report("solvability", "spawn_pose_blocked", path, "a collider is in the way")

    def check_gravity(self) -> None:
        """Gravity and the rest state it implies. Needs the same as ``check_statics``."""
        gravity = self.scene.gravity
        if gravity is None:
            self._report_gravity_missing()
        elif not finite(*gravity):
            self.report("solvability", "gravity_invalid", "gravity", "gravity is not finite")
        elif not GRAVITY_RANGE[0] <= norm(gravity) <= GRAVITY_RANGE[1]:
            self.report("solvability", "gravity_invalid", "gravity", "implausible magnitude")
        else:
            step = times(gravity, REST_GAP_M / norm(gravity))
            for asset in self.scene.assets:
                if asset.body_type == "dynamic" and asset.starts_at_rest:
                    self._check_support(asset.asset_id, step)

    def _check_support(self, name: str, step) -> None:
        lowered = [shape.moved(step) for shape in self.shapes[name]]
        for other, shapes in self.shapes.items():
            # Moving along gravity must press into the support; sliding down a wall does not.
            if other != name and deepest(lowered, shapes) > max(
                deepest(self.shapes[name], shapes) + 1e-9, 0.0
            ):
                return
        self.report(
            "solvability", "body_unsupported", f"assets.{name}", "at rest with nothing beneath it"
        )

    # -- all ---------------------------------------------------------------------------

    def run(self) -> SceneValidationResult:
        not_run: set[CheckName] = set()
        self.check_import()
        self.check_units()
        self.check_geometry()
        unique = not any(issue.code == "duplicate_id" for issue in self.issues)
        if unique and not self.failed("unit", "geometry"):
            self.check_collision()
        else:
            not_run.add("collision")
        self.check_parameters()
        if "collision" in not_run or self.failed("import", "collision"):
            not_run.add("solvability")
            if self.scene.gravity is None:
                self._report_gravity_missing()
        else:
            self.check_statics()
            self.check_gravity()
        try:
            digest = scene_digest(self.scene)
        except ValueError:
            digest = None
        return _result(self.scene.scene_id, digest, self.issues, not_run, tuple(self.undeclared))

    def _report_gravity_missing(self) -> None:
        self.report("solvability", "gravity_missing", "gravity", "gravity must be stated")


def _result(
    scene_id: str | None,
    digest: str | None,
    issues: list[SceneIssue],
    not_run: set[CheckName],
    undeclared: tuple[str, ...] = (),
) -> SceneValidationResult:
    failed = {issue.check for issue in issues}
    checks = tuple(
        CheckOutcome(
            check=name,
            status="failed" if name in failed else "not_run" if name in not_run else "passed",
        )
        for name in CHECKS
    )
    return SceneValidationResult(
        status="invalid_scene" if issues else "valid",
        disposition=Disposition.INVALID_SCENE_DISCARDED if issues else Disposition.ACCEPTED,
        scene_id=scene_id,
        scene_digest=digest,
        checks=checks,
        issues=tuple(issues),
        undeclared_parameters=undeclared,
    )


def _schema_code(item: Mapping[str, Any]) -> str:
    location = item["loc"]
    if location and location[-1] == "provenance":
        return "provenance_missing" if item["type"] == "missing" else "provenance_invalid"
    if location and location[0] == "lineage":
        return "lineage_missing" if item["type"] == "missing" else "lineage_invalid"
    return "schema_invalid"


def validate_scene(scene: SceneSpec | Mapping[str, Any]) -> SceneValidationResult:
    """Check a scene, or a raw payload that should be one.

    A payload that does not fit the schema is an invalid scene too, with ``schema`` issues.
    """
    if not isinstance(scene, SceneSpec):
        payload = scene
        try:
            scene = SceneSpec.model_validate(payload)
        except ValidationError as error:
            issues = [
                SceneIssue(
                    check="schema",
                    code=_schema_code(item),
                    path=".".join(str(part) for part in item["loc"]),
                    message=item["msg"],
                )
                for item in error.errors(include_input=False, include_url=False)
            ]
            name = payload.get("scene_id") if isinstance(payload, Mapping) else None
            return _result(
                name if isinstance(name, str) else None, None, issues, set(REQUIRED_PHYSICS_CHECKS)
            )
    return _Run(scene).run()


def physics_check_evidence(result: SceneValidationResult) -> PhysicsCheckEvidence:
    """Claim evidence for the scene this result is about, passing or not.

    Raises a coded ``ValueError`` when the result has no scene digest to bind to.
    """
    if result.scene_digest is None:
        raise refusal("scene_digest_missing", "the result is not bound to a scene digest")
    status = {item.check: item.status for item in result.checks}
    return PhysicsCheckEvidence(
        kind="physics_check",
        scene_digest=result.scene_digest,
        report_digest=canonical_digest(result),
        outcomes=[
            PhysicsCheckOutcome(check=name, passed=status[name] == "passed")
            for name in REQUIRED_PHYSICS_CHECKS
        ],
    )
