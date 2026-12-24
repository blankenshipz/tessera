"""XRD interpretation records."""

from __future__ import annotations

import pytest
from lab_samples import OTHER, TARGET, THIRD, dump, xrd
from tessera_materials_lab import LabRefused, XRDInterpretation
from tessera_materials_lab.errors import validated


def refused(value):
    with pytest.raises(LabRefused) as caught:
        validated(XRDInterpretation, value)
    return caught.value.code


def test_an_interpretation_round_trips():
    record = validated(XRDInterpretation, xrd())
    assert record.phases == (TARGET,)
    assert record.fit.identified_phases[0].weight_fraction == 0.9
    assert validated(XRDInterpretation, dump(record)).digest == record.digest


@pytest.mark.parametrize(
    "changes",
    [
        {"two_theta_min_deg": 90.0},
        {"two_theta_max_deg": 181.0},
        {"step_size_deg": 86.0},
        {"step_size_deg": 0.0},
        {"wavelength_angstrom": -1.0},
        {"temperature_k": float("nan")},
    ],
)
def test_impossible_settings_are_refused(changes):
    value = xrd()
    value["instrument_settings"] |= changes
    assert refused(value).startswith("materials_lab_")


@pytest.mark.parametrize(
    "field", ["pattern_digest", "instrument_settings", "fit", "interpreter_version"]
)
def test_required_metadata(field):
    value = xrd()
    del value[field]
    assert refused(value) == "materials_lab_record_malformed"


def test_weight_fractions_sum_to_at_most_one():
    assert validated(XRDInterpretation, xrd(((TARGET, 0.7), (OTHER, 0.3))))
    assert validated(XRDInterpretation, xrd(((TARGET, 0.1), (OTHER, 0.2), (THIRD, 0.7))))
    assert refused(xrd(((TARGET, 0.7), (OTHER, 0.31)))) == "materials_lab_xrd_phases_invalid"
    assert refused(xrd(((TARGET, 0.4), (TARGET, 0.4)))) == "materials_lab_xrd_phases_invalid"


def test_a_disagreement_is_recorded_in_full():
    given = {
        "disagreement_flag": True,
        "competing_phases": [dump(OTHER)],
        "disagreement_notes": "A second reading fits another phase.",
        "reviewer_id": "reviewer-1",
    }
    record = validated(XRDInterpretation, xrd(**given))
    assert record.disagreement_flag and record.competing_phases == (OTHER,)
    incomplete = "materials_lab_xrd_disagreement_incomplete"
    for field in ("disagreement_notes", "reviewer_id"):
        assert refused(xrd(**given | {field: None})) == incomplete
    assert refused(xrd(**given | {"disagreement_flag": False})) == incomplete


@pytest.mark.parametrize(
    "uri",
    ["pattern.xy", "https://user:secret@example.test/p", "https://example.test/p?token=x"],
)
def test_a_pattern_uri_carries_no_credentials(uri):
    assert refused(xrd(pattern_uri=uri)) == "materials_lab_record_malformed"


def test_instrument_settings_are_data_but_commands_are_refused():
    code = refused(xrd(instrument_command="start"))
    assert code == "materials_lab_instrument_command_refused"
