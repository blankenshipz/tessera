"""The ``materials.*`` metric vocabulary with units and directions, and domain constants."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

MODULE_ID = "tessera.materials"
NAMESPACE = "materials"

Direction = Literal["minimize", "maximize"]


@dataclass(frozen=True)
class MetricDefinition:
    """One metric category. ``lower`` and ``upper`` bound the values it can take."""

    name: str
    display_name: str
    unit: str
    direction: Direction
    lower: float | None = None
    upper: float | None = None

    def admits(self, value: float) -> bool:
        return (self.lower is None or value >= self.lower) and (
            self.upper is None or value <= self.upper
        )


METRICS: dict[str, MetricDefinition] = {
    item.name: item
    for item in (
        # Negative when a candidate lies below a hull that was built without it.
        MetricDefinition("materials.energy_above_hull", "Energy above hull", "eV/atom", "minimize"),
        MetricDefinition(
            "materials.adsorption_uptake", "Adsorption uptake", "mol/kg", "maximize", 0
        ),
        MetricDefinition(
            "materials.adsorption_selectivity", "Adsorption selectivity", "ratio", "maximize", 0
        ),
        MetricDefinition("materials.working_capacity", "Working capacity", "mol/kg", "maximize"),
        MetricDefinition(
            "materials.synthesis_phase_match",
            "Synthesis phase match",
            "fraction",
            "maximize",
            0,
            1,
        ),
        MetricDefinition(
            "materials.structural_validity", "Structural validity", "fraction", "maximize", 0, 1
        ),
        # The share absent from the plan's dated reference set, never "new to science".
        MetricDefinition("materials.novelty_rate", "Novelty rate", "fraction", "maximize", 0, 1),
        MetricDefinition(
            "materials.hazard_screen_pass", "Hazard screen pass", "fraction", "maximize", 0, 1
        ),
    )
}

ELEMENT_SYMBOLS = frozenset(
    """
    H He Li Be B C N O F Ne Na Mg Al Si P S Cl Ar K Ca Sc Ti V Cr Mn Fe Co Ni Cu Zn Ga Ge As
    Se Br Kr Rb Sr Y Zr Nb Mo Tc Ru Rh Pd Ag Cd In Sn Sb Te I Xe Cs Ba La Ce Pr Nd Pm Sm Eu
    Gd Tb Dy Ho Er Tm Yb Lu Hf Ta W Re Os Ir Pt Au Hg Tl Pb Bi Po At Rn Fr Ra Ac Th Pa U Np
    Pu Am Cm Bk Cf Es Fm Md No Lr Rf Db Sg Bh Hs Mt Ds Rg Cn Nh Fl Mc Lv Ts Og
    """.split()
)


def is_chemical_system(value: str) -> bool:
    """True for sorted, unique element symbols joined by ``-``, for example ``C-O-Zn``."""
    symbols = value.split("-")
    return symbols == sorted(set(symbols)) and ELEMENT_SYMBOLS.issuperset(symbols)
