"""The reference gas-adsorption cascade.

The package fixes the levels, their evaluators, risks and which metrics are bounded. The caller
supplies every image, checkpoint, method, condition and bound: the package has no real digest to
offer, and a default threshold would be a scientific choice made for the plan.
"""

from __future__ import annotations

from collections.abc import Sequence

from tessera_materials.objectives import AdsorptionConditions
from tessera_materials.plan import HazardScreenPin
from tessera_materials_structures import EnergyMethod
from tessera_materials_structures.schema import Finite

from .contracts import NonNegative
from .spec import (
    FINAL_LEVEL_NUMBER,
    LEVELS,
    CascadeRecord,
    CascadeSpec,
    PinnedStageImage,
    PotentialAdapterPin,
    PotentialPin,
    PromotionRule,
    RiskRecord,
    StageSpec,
    Threshold,
    load_cascade_spec,
)


class GasAdsorptionThresholds(CascadeRecord):
    """Every bound of the reference cascade. None has a default."""

    relaxation_max_force_ev_per_angstrom: NonNegative
    relaxation_max_volume_change_fraction: NonNegative
    relaxation_max_energy_above_hull_ev_per_atom: Finite
    min_uptake_mol_per_kg: NonNegative
    min_selectivity: NonNegative
    min_working_capacity_mol_per_kg: Finite
    dft_max_energy_above_hull_ev_per_atom: Finite


def _rule(level: int, bounds: dict[str, float], rank_by: tuple[str, ...] = ()) -> PromotionRule:
    known = LEVELS[level].metrics
    return PromotionRule(
        from_level=level,
        to_level=level + 1,
        thresholds=tuple(
            Threshold(metric=name, unit=known[name][0], comparison=known[name][1], bound=bound)
            for name, bound in bounds.items()
        ),
        rank_by=rank_by,
    )


def gas_adsorption_cascade(
    *,
    validity_image: PinnedStageImage,
    relaxation_image: PinnedStageImage,
    relaxation_potential: PotentialPin,
    relaxation_method: EnergyMethod,
    sampling_images: Sequence[PinnedStageImage],
    sampling_potential: PotentialPin,
    sampling_adapter: PotentialAdapterPin | None = None,
    conditions: AdsorptionConditions,
    dft_image: PinnedStageImage,
    dft_method: EnergyMethod,
    hazard_screen: HazardScreenPin,
    thresholds: GasAdsorptionThresholds,
    cascade_id: str = "gas-adsorption-reference",
    cascade_version: str = "1",
) -> CascadeSpec:
    """A complete five-level spec. Bind it to a plan with ``spec.plan_reference()``.

    ``sampling_images`` is one image holding kUPS and widom, or one for each.
    ``sampling_adapter`` is required for an Orb or MatterSim ``sampling_potential``.
    """
    uptake, selectivity, capacity = LEVELS[2].metrics
    rules = {
        0: _rule(0, dict.fromkeys(LEVELS[0].metrics, 1.0)),
        1: _rule(
            1,
            {
                "relaxation.max_force": thresholds.relaxation_max_force_ev_per_angstrom,
                "relaxation.volume_change": thresholds.relaxation_max_volume_change_fraction,
                "materials.energy_above_hull": (
                    thresholds.relaxation_max_energy_above_hull_ev_per_atom
                ),
            },
        ),
        2: _rule(
            2,
            {
                uptake: thresholds.min_uptake_mol_per_kg,
                selectivity: thresholds.min_selectivity,
                capacity: thresholds.min_working_capacity_mol_per_kg,
            },
            rank_by=(uptake, selectivity),
        ),
        3: _rule(
            3, {"materials.energy_above_hull": thresholds.dft_max_energy_above_hull_ev_per_atom}
        ),
    }
    pins = {
        0: {"images": (validity_image,)},
        1: {
            "images": (relaxation_image,),
            "potential": relaxation_potential,
            "energy_method": relaxation_method,
        },
        2: {
            "images": tuple(sampling_images),
            "potential": sampling_potential,
            "potential_adapter": sampling_adapter,
            "adsorption_conditions": conditions,
        },
        3: {
            "images": (dft_image,),
            "energy_method": dft_method,
            "requires_charge": True,
            "requires_spin": True,
        },
        4: {},
    }
    stages = [
        StageSpec.model_construct(
            level=level,
            evaluator=definition.evaluator,
            executor="external_lab" if level == FINAL_LEVEL_NUMBER else "stage_image",
            typical_decision=definition.typical_decision,
            risks=(RiskRecord(risk_id=definition.risk_id, statement=definition.risk),),
            promotion=rules.get(level),
            **pins[level],
        )
        for level, definition in enumerate(LEVELS)
    ]
    # Built unchecked and validated once as a whole, so every problem is a coded refusal.
    return load_cascade_spec(
        CascadeSpec.model_construct(
            cascade_id=cascade_id,
            cascade_version=cascade_version,
            hazard_screen=hazard_screen,
            stages=tuple(stages),
        )
    )
