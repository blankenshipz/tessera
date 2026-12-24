"""Element symbols. ``D`` and ``T`` are accepted as species and count as hydrogen."""

from __future__ import annotations

ELEMENT_SYMBOLS = frozenset(
    """
    H He Li Be B C N O F Ne Na Mg Al Si P S Cl Ar K Ca Sc Ti V Cr Mn Fe Co Ni Cu Zn Ga Ge As
    Se Br Kr Rb Sr Y Zr Nb Mo Tc Ru Rh Pd Ag Cd In Sn Sb Te I Xe Cs Ba La Ce Pr Nd Pm Sm Eu
    Gd Tb Dy Ho Er Tm Yb Lu Hf Ta W Re Os Ir Pt Au Hg Tl Pb Bi Po At Rn Fr Ra Ac Th Pa U Np
    Pu Am Cm Bk Cf Es Fm Md No Lr Rf Db Sg Bh Hs Mt Ds Rg Cn Nh Fl Mc Lv Ts Og
    """.split()
)
ISOTOPE_ELEMENTS = {"D": "H", "T": "H"}
SPECIES_SYMBOLS = ELEMENT_SYMBOLS | frozenset(ISOTOPE_ELEMENTS)


def element_of(symbol: str) -> str:
    """The element a species symbol counts as (``D`` is ``H``)."""
    return ISOTOPE_ELEMENTS.get(symbol, symbol)
