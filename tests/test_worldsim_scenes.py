"""Scene schema, checks, disposition, conversion and holdout lineage."""

from __future__ import annotations

import copy
import math
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

REPO = Path(__file__).resolve().parents[1]
for _src in sorted(REPO.glob("packages/tessera-worldsim*/src")):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

from tessera_worldsim import ExplicitWorld, WorldSimClaim, permitted_robotics_use  # noqa: E402
from tessera_worldsim_scenes import (  # noqa: E402
    Disposition,
    PhysicalParameter,
    SceneSpec,
    SceneValidationResult,
    SourceCapture,
    convert_scene_to_si,
    holdout_leakage_problems,
    inherit_lineage,
    physics_check_evidence,
    require_no_holdout_leakage,
    scene_digest,
    validate_scene,
)
from tessera_worldsim_scenes.geometry import penetration, place_box, sphere  # noqa: E402
from tessera_worldsim_scenes.models import Transform3D  # noqa: E402

A, B = "a" * 64, "b" * 64
CAPTURE = SourceCapture(capture_id="kitchen", digest=B, group_key="site-1")
UPRIGHT = [1.0, 0.0, 0.0, 0.0]
NAN, INF = math.nan, math.inf


def parameter(value, unit="1", provenance="assumed", **extra):
    return {"value": value, "unit": unit, "provenance": provenance, **extra}


def box_asset(name, body_type, position, half, physics=None):
    return {
        "asset_id": name,
        "body_type": body_type,
        "asset_format": "usdz",
        "asset_digest": A,
        "geometry_ref": f"meshes/{name}",
        "transform": {"position": position, "rotation": UPRIGHT},
        "bounds": {"minimum": [-h for h in half], "maximum": list(half)},
        "collision": [{"shape": "box", "center": [0, 0, 0], "half_extents": list(half)}],
        "physics": physics,
    }


@pytest.fixture
def payload():
    """A 10 cm cube at rest on a floor slab, in SI units."""
    cube = {
        "mass": parameter(0.5, "kg", "measured", source="scale reading"),
        "static_friction": parameter(0.6),
        "dynamic_friction": parameter(0.5, provenance="randomized", low=0.4, high=0.6),
    }
    return {
        "format": "tessera-worldsim-scene-v1",
        "scene_id": "scene-1",
        "lineage": inherit_lineage(CAPTURE).model_dump(),
        "units": {"length": "m", "mass": "kg", "time": "s"},
        "gravity": [0, 0, -9.81],
        "scene_bounds": {"minimum": [-3, -3, -1], "maximum": [3, 3, 3]},
        "workspace": {"minimum": [-1, -1, 0], "maximum": [1, 1, 1]},
        "assets": [
            box_asset("floor", "static", [0, 0, -0.05], [2, 2, 0.05]),
            box_asset("cube", "dynamic", [0.3, 0, 0.05], [0.05, 0.05, 0.05], cube),
        ],
        "cameras": [
            {
                "camera_id": "front",
                "transform": {"position": [0, -1, 1], "rotation": UPRIGHT},
                "width_px": 640,
                "height_px": 480,
                "fx": 500,
                "fy": 500,
                "cx": 320,
                "cy": 240,
                "near": 0.1,
                "far": 10,
            }
        ],
        "spawn_poses": [{"spawn_id": "start", "position": [-0.5, 0, 0.3], "clearance_radius": 0.2}],
        "target_asset_ids": ["cube"],
    }


def put(payload, path, value):
    """Set (or, for ``...``, delete) one dotted path."""
    *parents, last = [int(part) if part.isdigit() else part for part in path.split(".")]
    node = payload
    for part in parents:
        node = node[part]
    if value is ...:
        del node[last]
    else:
        node[last] = value
    return payload


def assert_discarded(result, code):
    assert code in result.codes, result.issues
    assert result.status == "invalid_scene"
    assert result.disposition is Disposition.INVALID_SCENE_DISCARDED
    assert result.counts_as_policy_failure is False


def test_valid_scene_passes_every_check(payload):
    result = validate_scene(payload)
    assert result.issues == ()
    assert result.is_valid and result.disposition is Disposition.ACCEPTED
    assert {item.status for item in result.checks} == {"passed"}
    assert result.counts_as_policy_failure is False
    assert result.scene_digest == scene_digest(SceneSpec.model_validate(payload))
    # Gaps that do not block are still visible.
    assert "assets.cube.physics.restitution" in result.undeclared_parameters
    assert "assets.floor.physics.static_friction" in result.undeclared_parameters


CUBE = "assets.1"


@pytest.mark.parametrize(
    ("path", "value", "code"),
    [
        # import
        ("assets", [], "scene_empty"),
        (f"{CUBE}.asset_id", "floor", "duplicate_id"),
        (f"{CUBE}.asset_format", "exe", "asset_format_unsupported"),
        (f"{CUBE}.asset_digest", ..., "asset_digest_missing"),
        (f"{CUBE}.asset_digest", "abc", "asset_digest_invalid"),
        (f"{CUBE}.geometry_ref", " ", "geometry_ref_missing"),
        ("cameras.0.fx", 0, "camera_intrinsics_invalid"),
        ("cameras.0.cx", 900, "camera_intrinsics_invalid"),
        ("cameras.0.far", 0.05, "camera_intrinsics_invalid"),
        ("cameras.0.transform.rotation", [2, 0, 0, 0], "camera_extrinsics_invalid"),
        ("cameras.0.transform.position", [NAN, 0, 0], "camera_extrinsics_invalid"),
        ("target_asset_ids", ["ghost"], "target_unknown"),
        ("allowed_static_overlaps", [["floor", "cube"]], "allowed_overlap_invalid"),
        # units
        ("units", ..., "unit_missing"),
        ("units.length", ..., "unit_missing"),
        ("units.length", "units", "unit_ambiguous"),
        ("units.length", "cm", "unit_not_si"),
        (f"{CUBE}.physics.mass.unit", ..., "unit_missing"),
        (f"{CUBE}.physics.mass.unit", "g", "unit_not_si"),
        # geometry
        (f"{CUBE}.transform.position", [NAN, 0, 0], "non_finite_coordinate"),
        (f"{CUBE}.transform.rotation", [0, 0, 0, 0], "rotation_not_unit"),
        (f"{CUBE}.transform.scale", [1, 0, 1], "scale_not_positive"),
        (f"{CUBE}.bounds", ..., "bounds_missing"),
        (f"{CUBE}.bounds.maximum", [-0.05, 0.05, 0.05], "degenerate_bounds"),
        (f"{CUBE}.bounds.maximum", [INF, 0.05, 0.05], "non_finite_coordinate"),
        ("workspace", ..., "bounds_missing"),
        ("spawn_poses.0.clearance_radius", -1, "clearance_negative"),
        # collision
        (f"{CUBE}.collision", [], "collision_geometry_missing"),
        (f"{CUBE}.collision.0.half_extents", [0, 0.1, 0.1], "collision_geometry_degenerate"),
        (f"{CUBE}.collision.0.center", [NAN, 0, 0], "non_finite_coordinate"),
        (f"{CUBE}.transform.position", [0.3, 0, 0.0], "interpenetration"),
        (f"{CUBE}.transform.position", [5, 0, 0.05], "out_of_bounds"),
        # solvability
        (f"{CUBE}.physics", None, "mass_missing"),
        (f"{CUBE}.physics.mass", ..., "mass_missing"),
        (f"{CUBE}.physics.mass.value", 0, "mass_invalid"),
        (f"{CUBE}.physics.mass.value", INF, "mass_invalid"),
        (f"{CUBE}.physics.static_friction", ..., "static_friction_missing"),
        (f"{CUBE}.physics.dynamic_friction", ..., "dynamic_friction_missing"),
        (f"{CUBE}.physics.static_friction.value", -0.1, "static_friction_invalid"),
        (f"{CUBE}.physics.static_friction.value", 0.1, "friction_inconsistent"),
        (f"{CUBE}.physics.restitution", parameter(1.5), "restitution_invalid"),
        (f"{CUBE}.physics.dynamic_friction.low", 0.55, "parameter_range_invalid"),
        (f"{CUBE}.physics.dynamic_friction.low", ..., "parameter_range_invalid"),
        ("gravity", ..., "gravity_missing"),
        ("gravity", [0, 0, 0], "gravity_invalid"),
        ("gravity", [0, 0, -981], "gravity_invalid"),
        (f"{CUBE}.transform.position", [0.3, 0, 0.5], "body_unsupported"),
        (f"{CUBE}.transform.position", [1.5, 0, 0.05], "target_unreachable"),
        ("spawn_poses", [], "spawn_pose_missing"),
        ("spawn_poses.0.position", [-0.5, 0, 0.1], "spawn_pose_blocked"),
        ("spawn_poses.0.position", [-1.5, 0, 0.3], "spawn_pose_unreachable"),
        ("workspace.maximum", [1, 1, 9], "workspace_out_of_bounds"),
        # schema
        ("lineage", ..., "lineage_missing"),
        ("group_key", "site-2", "schema_invalid"),
        (f"{CUBE}.physics.mass.provenance", ..., "provenance_missing"),
        (f"{CUBE}.physics.mass.provenance", "guessed", "provenance_invalid"),
    ],
)
def test_each_defect_discards_the_scene_without_a_policy_failure(payload, path, value, code):
    assert_discarded(validate_scene(put(payload, path, value)), code)


def test_density_never_stands_in_for_a_missing_mass(payload):
    put(payload, f"{CUBE}.physics.mass", ...)
    put(payload, f"{CUBE}.physics.density", parameter(1000.0, "kg/m^3"))
    scene = SceneSpec.model_validate(payload)
    assert_discarded(validate_scene(scene), "mass_missing")
    assert scene.assets[1].physics.mass is None


def test_checks_that_could_not_run_are_not_reported_as_passed(payload):
    put(payload, "units.length", ...)
    status = {item.check: item.status for item in validate_scene(payload).checks}
    assert status["unit"] == "failed"
    assert status["collision"] == status["solvability"] == "not_run"
    broken = validate_scene({"scene_id": "x"})
    assert broken.scene_id == "x" and broken.scene_digest is None
    assert {item.status for item in broken.checks if item.check != "schema"} == {"not_run"}


def test_a_result_cannot_contradict_its_checks(payload):
    discarded = validate_scene(put(payload, f"{CUBE}.physics", None)).model_dump()
    SceneValidationResult.model_validate(discarded)
    for change in (
        {"status": "valid"},
        {"disposition": Disposition.ACCEPTED},
        {"counts_as_policy_failure": True},
    ):
        with pytest.raises(ValidationError):
            SceneValidationResult.model_validate(discarded | change)


@pytest.mark.parametrize("provenance", ["measured", "assumed", "randomized"])
def test_provenance_tags(provenance):
    assert PhysicalParameter(value=1.0, unit="kg", provenance=provenance).provenance == provenance
    with pytest.raises(ValidationError):
        PhysicalParameter(value=1.0, unit="kg")


# -- collision and rest geometry ---------------------------------------------------------


def test_static_overlap_needs_a_declaration(payload):
    payload["assets"].append(box_asset("wall", "static", [0, 1, 0.45], [1, 0.05, 0.5]))
    assert_discarded(validate_scene(copy.deepcopy(payload)), "interpenetration")
    payload["allowed_static_overlaps"] = [["wall", "floor"]]
    assert validate_scene(payload).is_valid


def test_a_wall_does_not_hold_up_a_body(payload):
    payload["assets"].append(box_asset("wall", "static", [0.4, 0, 0.5], [0.05, 0.5, 0.5]))
    put(payload, f"{CUBE}.transform.position", [0.3, 0, 0.5])
    assert_discarded(validate_scene(copy.deepcopy(payload)), "body_unsupported")
    put(payload, f"{CUBE}.starts_at_rest", False)
    assert validate_scene(payload).is_valid


def test_rotated_boxes_are_tested_exactly():
    half = math.pi / 8
    turned = Transform3D(position=(1.3, 1.3, 0.0), rotation=(math.cos(half), 0, 0, math.sin(half)))
    still = Transform3D(position=(0, 0, 0), rotation=(1, 0, 0, 0))
    a, b = (place_box((0, 0, 0), (1, 1, 1), item) for item in (still, turned))
    # Corner to face: sqrt(2) + 1 along the diagonal against a centre distance of 1.3 * sqrt(2).
    assert penetration(a, b) == pytest.approx(math.sqrt(2) + 1 - 1.3 * math.sqrt(2))
    far = b.moved((0.5, 0.5, 0.0))
    assert penetration(a, far) < 0  # their axis-aligned boxes still overlap


def test_sphere_overlap_depths():
    box = place_box((0, 0, 0), (1, 1, 1), Transform3D(position=(0, 0, 0), rotation=(1, 0, 0, 0)))
    assert penetration(sphere((1.5, 0, 0), 1.0), box) == pytest.approx(0.5)
    assert penetration(box, sphere((0.5, 0, 0), 0.1)) == pytest.approx(0.6)
    assert penetration(sphere((2, 2, 0), 1.0), box) == pytest.approx(1 - math.sqrt(2))
    assert penetration(sphere((0, 0, 0), 1.0), sphere((1.5, 0, 0), 1.0)) == pytest.approx(0.5)


def test_sphere_collider_needs_a_uniform_scale(payload):
    ball = [{"shape": "sphere", "center": [0, 0, 0], "radius": 0.05}]
    put(payload, f"{CUBE}.collision", ball)
    assert validate_scene(copy.deepcopy(payload)).is_valid
    put(payload, f"{CUBE}.transform.scale", [1, 1, 1.01])
    assert_discarded(validate_scene(payload), "sphere_scale_not_uniform")


# -- unit conversion ---------------------------------------------------------------------


def test_conversion_from_declared_units_gives_a_valid_scene(payload):
    si = SceneSpec.model_validate(payload)
    payload["units"] = {"length": "cm", "mass": "g", "time": "s"}
    payload["gravity"] = [0, 0, -981]
    for box in (payload["scene_bounds"], payload["workspace"]):
        for corner in box:
            box[corner] = [value * 100 for value in box[corner]]
    for item in (*payload["assets"], payload["cameras"][0]):
        transform = item["transform"]
        transform["position"] = [value * 100 for value in transform["position"]]
    for asset in payload["assets"]:  # asset files stay in metres
        asset["transform"]["scale"] = [100, 100, 100]
    payload["cameras"][0] |= {"near": 10, "far": 1000}
    payload["spawn_poses"][0] |= {"position": [-50, 0, 30], "clearance_radius": 20}
    payload["assets"][1]["physics"]["mass"] |= {"value": 500, "unit": "g", "low": 490, "high": 510}

    source = SceneSpec.model_validate(payload)
    assert_discarded(validate_scene(source), "unit_not_si")
    converted = convert_scene_to_si(source)
    assert validate_scene(converted).is_valid
    assert converted.gravity == pytest.approx(si.gravity)
    assert converted.assets[1].transform.position == pytest.approx(si.assets[1].transform.position)
    assert converted.assets[1].transform.scale == pytest.approx((1, 1, 1))
    assert converted.assets[1].bounds == source.assets[1].bounds
    mass = converted.assets[1].physics.mass
    assert (mass.value, mass.low, mass.high) == pytest.approx((0.5, 0.49, 0.51))
    assert (mass.unit, mass.provenance) == ("kg", "measured")


@pytest.mark.parametrize(
    ("path", "value", "code"),
    [
        ("units", ..., "unit_missing"),
        ("units.length", "unit", "unit_ambiguous"),
        (f"{CUBE}.physics.mass.unit", ..., "unit_missing"),
    ],
)
def test_conversion_never_guesses_a_unit(payload, path, value, code):
    scene = SceneSpec.model_validate(put(payload, path, value))
    with pytest.raises(ValueError) as caught:
        convert_scene_to_si(scene)
    assert caught.value.type == code


# -- claim evidence ----------------------------------------------------------------------


def test_only_a_valid_scene_supports_stress_eligibility(payload):
    result = validate_scene(payload)
    world = ExplicitWorld(
        model_class="explicit_world", scene_digest=result.scene_digest, scene_format="usdz"
    )
    WorldSimClaim(
        claim_type="robotics_stress_scene_eligibility",
        world=world,
        evidence=[physics_check_evidence(result)],
    )
    failed = validate_scene(put(payload, f"{CUBE}.physics", None))
    evidence = physics_check_evidence(failed)
    assert not evidence.passed
    bad = world.model_copy(update={"scene_digest": failed.scene_digest})
    assert permitted_robotics_use(bad, [evidence]) == "physics_scene_after_checks"
    with pytest.raises(ValueError, match="not bound"):
        physics_check_evidence(validate_scene({}))


# -- lineage and holdout -----------------------------------------------------------------

OTHER = SourceCapture(capture_id="garage", digest=A, group_key="site-2")


def problems(scene, captures=(CAPTURE, OTHER), scene_split="holdout", **capture_splits):
    return [
        item.code
        for item in holdout_leakage_problems(
            [scene],
            captures,
            scene_splits={"scene-1": scene_split} if scene_split else {},
            capture_splits={"kitchen": "holdout", "garage": "train"} | capture_splits,
        )
    ]


def test_scene_inherits_its_capture_group(payload):
    scene = SceneSpec.model_validate(payload)
    assert scene.group_key == CAPTURE.group_key
    assert scene.lineage.source_capture_digest == CAPTURE.digest
    assert problems(scene) == []


def test_scene_outside_its_capture_split_is_leakage(payload):
    scene = SceneSpec.model_validate(payload)
    assert problems(scene, scene_split="train") == ["holdout_leakage"]
    with pytest.raises(ValueError) as caught:
        require_no_holdout_leakage(
            [scene],
            [CAPTURE],
            scene_splits={"scene-1": "train"},
            capture_splits={"kitchen": "holdout"},
        )
    assert caught.value.type == "holdout_leakage"


def test_a_scene_cannot_leave_the_holdout_by_stating_another_group(payload):
    scene = SceneSpec.model_validate(put(payload, "lineage.group_key", "site-2"))
    assert problems(scene, scene_split="train") == ["group_key_not_inherited", "holdout_leakage"]


def test_leakage_check_fails_closed(payload):
    scene = SceneSpec.model_validate(payload)
    assert problems(scene, scene_split=None) == ["split_unassigned"]
    assert problems(scene, captures=(OTHER,)) == ["source_capture_unknown"]
    sibling = SourceCapture(capture_id="garage", digest=A, group_key="site-1")
    assert problems(scene, captures=(CAPTURE, sibling)) == [
        "group_split_conflict",
        "holdout_leakage",
    ]
    copied = SourceCapture(capture_id="garage", digest=B, group_key="site-2")
    assert problems(scene, captures=(CAPTURE, copied)) == ["capture_group_conflict"]
    changed = SceneSpec.model_validate(put(payload, "lineage.source_capture_digest", A))
    assert problems(changed) == ["source_capture_digest_mismatch"]
