from __future__ import annotations

import hashlib

import pytest
from pydantic import ValidationError
from tessera_materials_structures import (
    CifError,
    ImportedCif,
    import_cif,
    parse_cif_number,
    reduced_formula,
)

HEADER = """data_synthetic
_cell_length_a 5.640(1)
_cell_length_b 5.640(1)
_cell_length_c 5.640(1)
_cell_angle_alpha 90
_cell_angle_beta 90.00(2)
_cell_angle_gamma 90
"""
ATOMS = """loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
_atom_site_occupancy
_atom_site_disorder_group
"""


def cif(rows: str, extra: str = "", header: str = HEADER) -> bytes:
    return (header + extra + ATOMS + rows).encode()


def refused(data, **options) -> str:
    with pytest.raises(CifError) as caught:
        import_cif(data, **options)
    return caught.value.code


ORDERED = cif("Cs1 Cs 0 0 0 1 .\nCl1 Cl 0.5 0.5 0.5 1.0 .\n")


def test_an_ordered_cif_keeps_its_bytes_and_digest():
    data = ORDERED.replace(b"\n", b"\r\n") + b"# trailing comment\r\n"
    record = import_cif(data, source="unit test", generator="synthetic")
    assert record.original_bytes == data
    assert record.original_sha256 == hashlib.sha256(data).hexdigest()
    assert record.block_name == "synthetic"
    assert record.structure.lattice.a == 5.640
    assert not record.structure.is_disordered
    assert reduced_formula(record.structure) == "ClCs"
    assert record.structure.symmetry.computed_lattice_system == "cubic"
    assert record.structure.origin.generator == "synthetic"
    assert ImportedCif.model_validate_json(record.model_dump_json()) == record


def test_the_digest_cannot_be_forged():
    record = import_cif(ORDERED)
    with pytest.raises(ValidationError):
        ImportedCif(**(record.model_dump() | {"original_sha256": "0" * 64}))


def test_rows_on_one_position_become_one_disordered_site():
    record = import_cif(
        cif("M1 Fe3+ 0 0 0 0.50(2) 1\nM2 Co 1.0 0 0 0.3 2\nO1 O2- 0.5 0.5 0.5 0.9 .\n")
    )
    metal, oxygen = record.structure.sites
    assert [(s.symbol, s.occupancy, s.disorder_group) for s in metal.species] == [
        ("Fe", 0.5, "1"),
        ("Co", 0.3, "2"),
    ]
    assert metal.species[0].oxidation_state == 3
    assert metal.site_disorder_group is None
    assert metal.vacancy.occupancy == pytest.approx(0.2)
    assert oxygen.vacancy.occupancy == pytest.approx(0.1)
    assert oxygen.species[0].oxidation_state == -2
    one_group = import_cif(cif("O1 O 0 0 0 0.5 A\n")).structure.sites[0]
    assert one_group.site_disorder_group == "A"


def test_occupancy_above_one_is_refused():
    assert refused(cif("Fe1 Fe 0 0 0 1.2 .\n")) == "occupancy_exceeds_one"
    assert refused(cif("Fe1 Fe 0 0 0 0.6 1\nCo1 Co 0 0 0 0.6 2\n")) == "occupancy_exceeds_one"


def test_symmetry_operations_expand_the_asymmetric_unit():
    operations = "_symmetry_space_group_name_H-M 'F m m m'\nloop_\n_symmetry_equiv_pos_as_xyz\n"
    operations += "'x, y, z'\n'x, y+1/2, z+1/2'\n'x+1/2, y, z+1/2'\n'1/2+x, 1/2+y, z'\n'-x,-y,-z'\n"
    rows = "Na1 Na 0 0 0 1 .\nCl1 Cl 0.5 0.5 0.5 1 .\n"
    structure = import_cif(cif(rows, operations)).structure
    assert len(structure.sites) == 8
    assert [s.label for s in structure.sites[:4]] == ["Na1", "Na1_2", "Na1_3", "Na1_4"]
    assert structure.symmetry.generator_claimed_space_group == "F m m m"
    # Species listed on symmetry-equivalent positions meet on one site after expansion.
    mixed = "Fe1 Fe 0 0 0 0.5 .\nCo1 Co 0.5 0.5 0 0.5 .\n"
    assert all(len(s.species) == 2 for s in import_cif(cif(mixed, operations)).structure.sites)


def test_a_space_group_without_operations_is_not_guessed():
    claim = "_space_group_name_H-M_alt 'F m -3 m'\n_space_group_IT_number 225\n"
    rows = "Na1 Na 0 0 0 1 .\n"
    assert refused(cif(rows, claim)) == "cif_symmetry_operations_missing"
    hall = "_space_group_name_Hall '-F 4 2 3'\n"
    assert refused(cif(rows, hall)) == "cif_symmetry_operations_missing"
    record = import_cif(cif(rows, claim), sites_are_full_cell=True)
    symmetry = record.structure.symmetry
    assert symmetry.generator_claimed_space_group == "F m -3 m"
    assert symmetry.generator_claimed_space_group_number == 225
    assert symmetry.computed_space_group is None
    assert symmetry.claim_matches_cell_metric is True
    assert len(import_cif(cif(rows, "_symmetry_space_group_name_H-M 'P 1'\n")).structure.sites) == 1


def test_missing_columns_text_fields_and_comments():
    text = HEADER.lower().replace("data_synthetic", "DATA_x") + (
        "_publ_section_title\n;\nA 'quoted' _title loop_\n;\n"
        "_chemical_name 'it's fine' # comment\n"
        "LOOP_\n_atom_site_label\n_atom_site_fract_x\n_atom_site_fract_y\n_atom_site_fract_z\n"
        "Zn1 0 0 0\nO1A 0.5 0.5 0.5\nCA1 0.25 .25 -0.25\n"
    )
    structure = import_cif(text).structure
    assert [s.species[0].symbol for s in structure.sites] == ["Zn", "O", "C"]
    assert all(s.species[0].occupancy == 1 for s in structure.sites)
    assert structure.sites[2].fractional_coordinates == (0.25, 0.25, 0.75)


@pytest.mark.parametrize(
    ("text", "value", "uncertainty"),
    [
        ("5.432(1)", 5.432, 0.001),
        ("90", 90.0, None),
        ("-0.25(12)", -0.25, 0.12),
        ("120(2)", 120.0, 2.0),
        (".5", 0.5, None),
        ("1.5e1(2)", 15.0, 1.0 * 2),
    ],
)
def test_numbers(text, value, uncertainty):
    parsed = parse_cif_number(text)
    assert parsed[0] == pytest.approx(value)
    assert parsed[1] == (None if uncertainty is None else pytest.approx(uncertainty))


ROW = "Fe1 Fe 0 0 0 1 .\n"


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"", "cif_malformed"),
        (b"\xff\xfe\x00", "cif_malformed"),
        (b"just words", "cif_malformed"),
        (HEADER.encode(), "cif_atom_sites_missing"),
        (cif("Fe1 Fe 0 0 0 1\n"), "cif_malformed"),
        (cif(ROW + "'open quote\n"), "cif_malformed"),
        (cif(ROW, "_title\n;\nnever closed\n"), "cif_malformed"),
        (cif(ROW, "_cell_length_a 5\n"), "cif_malformed"),
        (cif(ROW) + cif(ROW), "cif_multiple_blocks"),
        (cif(ROW, header=HEADER.replace("_cell_length_c 5.640(1)\n", "")), "cif_cell_missing"),
        (cif(ROW, header=HEADER.replace("5.640(1)", "?", 1)), "cif_cell_missing"),
        (cif(ROW, header=HEADER.replace("5.640(1)", "five", 1)), "cif_number_invalid"),
        (cif(ROW, header=HEADER.replace("5.640(1)", "-5", 1)), "greater_than"),
        (cif("Fe1 Fe ? 0 0 1 .\n"), "cif_number_invalid"),
        (cif("Fe1 Fe 0 0 0 ? .\n"), "cif_occupancy_unknown"),
        (cif("Fe1 Fe 0 0 0 0 .\n"), "greater_than"),
        (cif("Q1 Qq 0 0 0 1 .\n"), "species_symbol_invalid"),
        (cif(ROW, "_space_group_IT_number 231\n"), "cif_space_group_invalid"),
        (cif(ROW, "loop_\n_symmetry_equiv_pos_as_xyz\nx,y\n"), "cif_symmetry_operation_invalid"),
        (
            cif(ROW, "loop_\n_symmetry_equiv_pos_as_xyz\nx,y,z\nx,x,z\n"),
            "cif_symmetry_operation_invalid",
        ),
        (
            cif(ROW, "loop_\n_symmetry_equiv_pos_as_xyz\nx,y,z/0\n"),
            "cif_symmetry_operation_invalid",
        ),
        (
            cif(ROW, "loop_\n_symmetry_equiv_pos_as_xyz\n-x,-y,-z\n"),
            "cif_symmetry_operation_invalid",
        ),
    ],
)
def test_malformed_files_are_refused_with_a_code(data, expected):
    assert refused(data) == expected
