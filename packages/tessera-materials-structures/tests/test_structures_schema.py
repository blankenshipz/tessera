from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError
from tessera_materials_structures import (
    Lattice,
    Origin,
    Site,
    Structure,
    StructuresError,
    check_derivation,
    lattice_system,
    require_evaluator_inputs,
    structure_digest,
    symmetry_record,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def lattice(a=4.0, b=None, c=None, alpha=90.0, beta=90.0, gamma=90.0, **units):
    units = {"length_unit": "angstrom", "angle_unit": "degree"} | units
    return Lattice(a=a, b=b or a, c=c or a, alpha=alpha, beta=beta, gamma=gamma, **units)


def site(label="Fe1", xyz=(0.0, 0.0, 0.0), species=(("Fe", 1.0),), **extra):
    listed = [{"symbol": s, "occupancy": o} for s, o in species]
    return Site(label=label, fractional_coordinates=xyz, species=listed, **extra)


def structure(sites, structure_id="s1", parent=None, method=None, **extra):
    cell = lattice()
    return Structure(
        structure_id=structure_id,
        lattice=cell,
        sites=sites,
        periodicity=(True, True, True),
        symmetry=symmetry_record(cell),
        origin=Origin(
            source="synthetic",
            created_at=NOW,
            parent_structure_id=parent,
            enumeration_method=method,
        ),
        **extra,
    )


def code(caught) -> str:
    return caught.value.errors()[0]["type"]


def test_volume_and_vectors():
    assert lattice(2.0, 3.0, 4.0).volume == pytest.approx(24)
    cell = lattice(3.0, 3.0, 5.0, gamma=120.0)
    assert cell.volume == pytest.approx(45 * 3**0.5 / 2)
    (a, _, _), (_, b, _), (_, _, c) = cell.vectors
    assert a * b * c == pytest.approx(cell.volume)


@pytest.mark.parametrize(
    "bad",
    [
        {"a": -1.0},
        {"a": 0.0},
        {"a": float("nan")},
        {"alpha": 180.0},
        {"alpha": 0.0},
        {"length_unit": "nm"},
        {"angle_unit": "radian"},
        {"alpha": 30.0, "beta": 30.0, "gamma": 90.0},
        {"a": 0.01},
    ],
)
def test_bad_lattices_are_refused(bad):
    with pytest.raises(ValidationError):
        lattice(**bad)


def test_units_must_be_stated():
    with pytest.raises(ValidationError):
        Lattice(a=1.0, b=1.0, c=1.0, alpha=90.0, beta=90.0, gamma=90.0)


def test_a_partial_site_gets_an_explicit_vacancy():
    partial = site(species=(("Fe", 0.5), ("Co", 0.25)))
    assert partial.vacancy.occupancy == pytest.approx(0.25)
    assert partial.vacancy.source == "computed"
    assert partial.is_disordered
    assert site().vacancy is None
    assert Site.model_validate_json(partial.model_dump_json()) == partial
    declared = site(species=(("Fe", 0.9),), vacancy={"occupancy": 0.1, "source": "declared"})
    assert declared.vacancy.source == "declared"


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"species": (("Fe", 0.6), ("Co", 0.5))}, "occupancy_exceeds_one"),
        ({"species": (("Fe", 1.001),)}, "occupancy_exceeds_one"),
        ({"species": (("Xx", 1.0),)}, "species_symbol_invalid"),
        ({"species": (("fe", 1.0),)}, "species_symbol_invalid"),
        ({"species": (("Fe", 0.5), ("Fe", 0.5))}, "site_species_repeated"),
        (
            {"species": (("Fe", 0.5),), "vacancy": {"occupancy": 0.2, "source": "declared"}},
            "vacancy_mismatch",
        ),
    ],
)
def test_site_refusals(changes, expected):
    with pytest.raises(ValidationError) as caught:
        site(**changes)
    assert code(caught) == expected


def test_float_rounding_in_a_full_site_is_not_a_vacancy():
    assert site(species=(("Fe", 0.1), ("Co", 0.2), ("Ni", 0.7))).vacancy is None


def test_two_sites_may_not_share_a_position_even_across_the_cell_edge():
    pair = [site("A", (0.0, 0.0, 0.0), (("Fe", 0.5),)), site("B", (0.9999, 0.0, 1.0))]
    with pytest.raises(ValidationError) as caught:
        structure(pair)
    assert code(caught) == "sites_coincide"


def test_an_ordered_approximation_links_its_parent_and_method():
    good = structure([site()], "child", "s1", "supercell", representation="ordered_approximation")
    check_derivation(good, structure([site(species=(("Fe", 0.5), ("Co", 0.5)))]))
    for parent, method in ((None, "supercell"), ("s1", None), (None, None)):
        with pytest.raises(ValidationError) as caught:
            structure([site()], "child", parent, method, representation="ordered_approximation")
        assert code(caught) == "ordered_approximation_unlinked"
    with pytest.raises(ValidationError) as caught:
        structure([site()], "child", "s1", "supercell")
    assert code(caught) == "ordered_approximation_undeclared"
    with pytest.raises(ValidationError) as caught:
        structure(
            [site(species=(("Fe", 0.5),))],
            "child",
            "s1",
            "supercell",
            representation="ordered_approximation",
        )
    assert code(caught) == "ordered_approximation_disordered"


def test_silently_dropping_partial_occupancy_is_refused():
    parent = structure([site(species=(("Fe", 0.5),))])
    with pytest.raises(StructuresError) as caught:
        check_derivation(structure([site()], "child", "s1"), parent)
    assert caught.value.code == "partial_occupancy_dropped"
    with pytest.raises(StructuresError) as caught:
        check_derivation(structure([site()], "child"), parent)
    assert caught.value.code == "parent_link_mismatch"


def test_charge_and_spin_are_required_only_when_asked():
    bare = structure([site()])
    require_evaluator_inputs(bare)
    for need, expected in (("charge", "charge_required"), ("spin", "spin_required")):
        with pytest.raises(StructuresError) as caught:
            require_evaluator_inputs(bare, **{need: True})
        assert caught.value.code == expected
    full = structure([site()], charge=0.0, spin_multiplicity=1)
    require_evaluator_inputs(full, charge=True, spin=True)


def test_round_trip_and_digest():
    first = structure([site(species=(("Fe", 0.5),))])
    assert Structure.model_validate_json(first.model_dump_json()) == first
    assert structure_digest(first) == structure_digest(
        structure([site(species=(("Fe", 0.5),))], "other")
    )
    assert structure_digest(first) != structure_digest(structure([site()]))


@pytest.mark.parametrize(
    ("cell", "system"),
    [
        ({}, "cubic"),
        ({"c": 5.0}, "tetragonal"),
        ({"a": 5.0, "b": 4.0, "c": 4.0}, "tetragonal"),
        ({"b": 5.0, "c": 6.0}, "orthorhombic"),
        ({"c": 6.0, "gamma": 120.0}, "hexagonal"),
        ({"alpha": 60.0, "beta": 60.0, "gamma": 60.0}, "rhombohedral"),
        ({"b": 5.0, "c": 6.0, "beta": 100.0}, "monoclinic"),
        ({"b": 5.0, "c": 6.0, "alpha": 80.0, "beta": 100.0, "gamma": 95.0}, "triclinic"),
    ],
)
def test_lattice_systems(cell, system):
    assert lattice_system(lattice(**cell)) == system


def test_a_claimed_space_group_stays_a_claim():
    record = symmetry_record(
        lattice(b=5.0, c=6.0), claimed_space_group="F m -3 m", claimed_number=225
    )
    assert record.generator_claimed_space_group == "F m -3 m"
    assert record.claim_status == "unverified"
    assert record.computed_space_group is None
    assert record.computed_lattice_system == "orthorhombic"
    assert record.claim_matches_cell_metric is False
    assert record.tool_version == "tessera-materials-structures/0.1.0"
    assert record.length_tolerance_angstrom == 0.01
    assert symmetry_record(lattice(), claimed_number=225).claim_matches_cell_metric is True
    loose = symmetry_record(lattice(4.0, 4.05, 4.0), length_tolerance=0.1)
    assert (loose.computed_lattice_system, loose.length_tolerance_angstrom) == ("cubic", 0.1)
