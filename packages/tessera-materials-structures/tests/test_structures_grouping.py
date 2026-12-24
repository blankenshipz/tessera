from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tessera_materials_structures import (
    Lattice,
    MatchTolerances,
    Origin,
    Structure,
    StructuresError,
    chemical_system,
    composition,
    composition_key,
    group_polymorphs,
    is_duplicate,
    polymorph_group,
    reduced_formula,
    structural_fingerprint,
    symmetry_record,
)


def build(name, cell, atoms):
    """``cell`` is lengths plus optional angles; ``atoms`` is ``(species, xyz)`` pairs."""
    a, b, c, *angles = cell
    alpha, beta, gamma = angles or (90.0, 90.0, 90.0)
    lattice = Lattice(
        a=a,
        b=b,
        c=c,
        alpha=alpha,
        beta=beta,
        gamma=gamma,
        length_unit="angstrom",
        angle_unit="degree",
    )
    sites = []
    for number, (species, xyz) in enumerate(atoms):
        shares = species if isinstance(species, dict) else {species: 1.0}
        sites.append(
            {
                "label": f"s{number}",
                "fractional_coordinates": xyz,
                "species": [{"symbol": s, "occupancy": o} for s, o in shares.items()],
            }
        )
    return Structure(
        structure_id=name,
        lattice=lattice,
        sites=sites,
        periodicity=(True, True, True),
        symmetry=symmetry_record(lattice),
        origin=Origin(source="synthetic", created_at=datetime(2026, 1, 1, tzinfo=UTC)),
    )


CORNER, CENTRE = (0.0, 0.0, 0.0), (0.5, 0.5, 0.5)
CSCL = build("cscl", (4.0, 4.0, 4.0), [("Cs", CORNER), ("Cl", CENTRE)])
# Same crystal: shifted origin, swapped order, doubled along c, slightly strained.
SHIFTED = build("shifted", (4.0, 4.0, 4.0), [("Cl", (0.6, 0.1, 0.3)), ("Cs", (0.1, 0.6, 0.8))])
DOUBLED = build(
    "doubled",
    (4.02, 4.02, 8.04),
    [("Cs", CORNER), ("Cs", (0.0, 0.0, 0.5)), ("Cl", (0.5, 0.5, 0.25)), ("Cl", (0.5, 0.5, 0.75))],
)
# Rock-salt form of the same composition, as a primitive cell of equal volume per atom.
EDGE = (4 * 4.0**3) ** (1 / 3) / 2**0.5
ROCKSALT = build("rocksalt", (EDGE, EDGE, EDGE, 60.0, 60.0, 60.0), [("Cs", CORNER), ("Cl", CENTRE)])


def test_keys():
    zinc = build("z", (6.0, 6.0, 6.0), [("Zn", CORNER), ("O", CENTRE), ("C", (0.2, 0.2, 0.2))])
    assert chemical_system(zinc) == "C-O-Zn"
    assert reduced_formula(DOUBLED) == reduced_formula(CSCL) == "ClCs"
    assert composition_key(DOUBLED) == composition_key(CSCL) == "Cl:0.5000|Cs:0.5000"
    assert polymorph_group(ROCKSALT) == polymorph_group(CSCL)
    heavy = build("d", (4.0, 4.0, 4.0), [("D", CORNER), ("H", CENTRE)])
    assert composition(heavy) == {"H": 2.0}


def test_disordered_formulas():
    mixed = build("m", (4.0, 4.0, 4.0), [({"Fe": 0.5, "Co": 0.5}, CORNER), ("O", CENTRE)])
    assert reduced_formula(mixed) == "CoFeO2"
    vacant = build("v", (4.0, 4.0, 4.0), [({"Fe": 0.75}, CORNER), ("O", CENTRE)])
    assert reduced_formula(vacant) == "Fe3O4"
    odd = build("odd", (4.0, 4.0, 4.0), [({"Fe": 0.98765}, CORNER), ("O", CENTRE)])
    assert reduced_formula(odd).startswith("Fe")


def test_duplicates_ignore_origin_order_and_supercell():
    assert is_duplicate(CSCL, CSCL)
    assert is_duplicate(CSCL, SHIFTED)
    assert is_duplicate(CSCL, DOUBLED) and is_duplicate(DOUBLED, CSCL)
    assert structural_fingerprint(CSCL).digest == structural_fingerprint(SHIFTED).digest


def test_different_crystals_are_not_duplicates():
    assert not is_duplicate(CSCL, ROCKSALT)
    assert not is_duplicate(CSCL, build("x", (4.0, 4.0, 4.0), [("Cs", CORNER), ("Br", CENTRE)]))
    moved = build("moved", (4.0, 4.0, 4.0), [("Cs", CORNER), ("Cl", (0.4, 0.5, 0.5))])
    assert not is_duplicate(CSCL, moved)
    partial = build("p", (4.0, 4.0, 4.0), [({"Cs": 0.5}, CORNER), ({"Cl": 0.5}, CENTRE)])
    assert not is_duplicate(CSCL, partial)


def test_tolerances_are_configurable():
    swollen = build("swollen", (4.1, 4.1, 4.1), [("Cs", CORNER), ("Cl", CENTRE)])
    assert not is_duplicate(CSCL, swollen)
    assert is_duplicate(
        CSCL, swollen, MatchTolerances(volume_per_atom_relative=0.1, distance_angstrom=0.2)
    )


def test_polymorph_grouping_does_not_depend_on_order():
    other = build("other", (4.0, 4.0, 4.0), [("Na", CORNER), ("Cl", CENTRE)])
    expected = {
        "polymorph:Cl:0.5000|Cs:0.5000": [["cscl", "doubled", "shifted"], ["rocksalt"]],
        "polymorph:Cl:0.5000|Na:0.5000": [["other"]],
    }
    structures = [CSCL, ROCKSALT, other, DOUBLED, SHIFTED]
    assert group_polymorphs(structures) == expected
    assert group_polymorphs(structures[::-1]) == expected
    with pytest.raises(StructuresError):
        group_polymorphs([CSCL, CSCL])
