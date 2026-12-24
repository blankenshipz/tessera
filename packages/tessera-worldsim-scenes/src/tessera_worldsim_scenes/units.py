"""Explicit units: SI recognition and conversion from a declared unit.

A unit is never guessed. An absent unit is ``unit_missing`` and an unknown one is
``unit_ambiguous``; neither can be converted.
"""

from __future__ import annotations

from tessera_worldsim import refusal

from .models import BoundingBox3D, PhysicalParameter, PhysicsParameters, SceneSpec, SceneUnits

LENGTH = {"m": 1.0, "cm": 0.01, "mm": 0.001, "in": 0.0254, "ft": 0.3048}
MASS = {"kg": 1.0, "g": 0.001, "lb": 0.45359237}
TIME = {"s": 1.0, "ms": 0.001, "min": 60.0}
_DIMENSIONLESS = {"1": 1.0}
SCENE_UNIT_TABLES = {"length": LENGTH, "mass": MASS, "time": TIME}
SI_UNITS = SceneUnits(length="m", mass="kg", time="s")
# Accepted units of each physical parameter, as factors to the SI unit (the one with factor 1).
PARAMETER_UNITS: dict[str, dict[str, float]] = {
    "mass": MASS,
    "static_friction": _DIMENSIONLESS,
    "dynamic_friction": _DIMENSIONLESS,
    "restitution": _DIMENSIONLESS,
    "stiffness": {"N/m": 1.0, "N/mm": 1000.0, "kN/m": 1000.0},
    "damping": {"N*s/m": 1.0, "N*s/mm": 1000.0},
    "density": {"kg/m^3": 1.0, "g/cm^3": 1000.0},
}


def unit_problem(unit: str | None, table: dict[str, float]) -> str | None:
    """Why a unit is not the SI unit of its table, as an issue code, or None."""
    if unit is None or not unit.strip():
        return "unit_missing"
    if unit not in table:
        return "unit_ambiguous"
    return None if table[unit] == 1.0 else "unit_not_si"


def factor_to_si(unit: str | None, table: dict[str, float], what: str) -> float:
    """The multiplier to SI. Raises a coded ``ValueError`` when the source unit is not explicit."""
    problem = unit_problem(unit, table)
    if problem in ("unit_missing", "unit_ambiguous"):
        raise refusal(problem, f"{what} has no convertible unit")
    return table[unit]


def _parameter_to_si(name: str, item: PhysicalParameter) -> PhysicalParameter:
    table = PARAMETER_UNITS[name]
    factor = factor_to_si(item.unit, table, name)
    changes = {
        key: number * factor
        for key in ("value", "low", "high")
        if (number := getattr(item, key)) is not None
    }
    si_unit = next(unit for unit, value in table.items() if value == 1.0)
    return item.model_copy(update={**changes, "unit": si_unit})


def _scaled(values, factor: float) -> tuple[float, ...]:
    return tuple(value * factor for value in values)


def convert_scene_to_si(scene: SceneSpec) -> SceneSpec:
    """The same scene in metres, kilograms and seconds.

    Every scene unit and every declared parameter unit must be explicit. Asset-local geometry
    stays in the asset file's coordinates and the asset's ``scale`` changes instead, so the
    referenced file still matches its placement. The result is a new scene with a new digest.
    """
    units = scene.units or SceneUnits()
    factors = {
        name: factor_to_si(getattr(units, name), table, f"scene {name}")
        for name, table in SCENE_UNIT_TABLES.items()
    }
    length = factors["length"]

    def box(value: BoundingBox3D | None) -> BoundingBox3D | None:
        if value is None:
            return None
        return BoundingBox3D(
            minimum=_scaled(value.minimum, length), maximum=_scaled(value.maximum, length)
        )

    def physics(value: PhysicsParameters | None) -> PhysicsParameters | None:
        if value is None:
            return None
        changes = {
            name: _parameter_to_si(name, item)
            for name in PARAMETER_UNITS
            if (item := getattr(value, name)) is not None
        }
        return value.model_copy(update=changes)

    assets = tuple(
        asset.model_copy(
            update={
                "transform": asset.transform.model_copy(
                    update={
                        "position": _scaled(asset.transform.position, length),
                        "scale": _scaled(asset.transform.scale, length),
                    }
                ),
                "physics": physics(asset.physics),
            }
        )
        for asset in scene.assets
    )
    cameras = tuple(
        camera.model_copy(
            update={
                "transform": camera.transform.model_copy(
                    update={"position": _scaled(camera.transform.position, length)}
                ),
                "near": camera.near * length,
                "far": camera.far * length,
            }
        )
        for camera in scene.cameras
    )
    spawns = tuple(
        spawn.model_copy(
            update={
                "position": _scaled(spawn.position, length),
                "clearance_radius": spawn.clearance_radius * length,
            }
        )
        for spawn in scene.spawn_poses
    )
    gravity = scene.gravity
    return scene.model_copy(
        update={
            "units": SI_UNITS,
            "gravity": None if gravity is None else _scaled(gravity, length / factors["time"] ** 2),
            "scene_bounds": box(scene.scene_bounds),
            "workspace": box(scene.workspace),
            "assets": assets,
            "cameras": cameras,
            "spawn_poses": spawns,
        }
    )
