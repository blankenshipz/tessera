"""The adapter contract at each level."""

from __future__ import annotations

import hashlib
import json

import pytest
from cascade_samples import (
    CANDIDATE,
    CONDITIONS,
    MLIP_METHOD,
    RELAXED,
    SCREEN,
    SPEC,
    cascade,
    decide,
    dft_method,
    hull,
    image,
    report,
    result,
    run,
    structure,
)
from tessera_materials_cascades import (
    CascadeRefused,
    JsonStageAdapter,
    StageAdapter,
    prepare_stage_input,
    reference_adapters,
)

ZERO = JsonStageAdapter(0)


def first_input(given=None, spec=SPEC):
    return prepare_stage_input(
        spec, level=0, candidate_id=CANDIDATE, structure=given or structure()
    )


def refusal(call, *args, **kwargs):
    with pytest.raises(CascadeRefused) as caught:
        call(*args, **kwargs)
    return caught.value.code


def refused_at(level, **changes):
    return refusal(run, level, {level: result(level, **changes)})


def test_there_is_one_adapter_per_level():
    adapters = reference_adapters()
    assert [adapter.level for adapter in adapters] == [0, 1, 2, 3, 4]
    assert all(isinstance(adapter, StageAdapter) for adapter in adapters)
    assert refusal(JsonStageAdapter, 5) == "materials_cascade_stage_input_invalid"


def test_requests_are_deterministic_and_self_describing():
    given = first_input()
    raw = ZERO.build_request(SPEC, given)
    assert raw == ZERO.build_request(SPEC, first_input())
    request = json.loads(raw)
    assert request["input_digest"] == given.digest
    assert request["stage"]["images"][0]["tool_name"] == "checks"


def test_a_passing_candidate_goes_through_all_five_levels():
    outputs = run(4)
    assert [item.outcome for item in outputs] == ["passed"] * 5
    assert outputs[4].metrics == {"materials.synthesis_phase_match": 1.0}
    assert outputs[2].risk_flags == ("rigid_framework",)


def test_malformed_candidates_are_refused_with_a_code():
    broken = structure().model_dump(mode="json")
    broken["sites"][0]["species"][0]["occupancy"] = 1.5
    for value in (broken, {}, None, "Zn O"):
        code = refusal(prepare_stage_input, SPEC, level=0, candidate_id=CANDIDATE, structure=value)
        assert code == "materials_cascade_candidate_malformed"


def test_a_level_above_zero_needs_a_promotion_to_it():
    build = {"candidate_id": CANDIDATE, "structure": structure()}
    decision = decide(run(0), 0)
    skipped = "materials_cascade_level_skipped"
    assert refusal(prepare_stage_input, SPEC, level=1, **build) == skipped
    assert refusal(prepare_stage_input, SPEC, level=2, promotion=decision, **build) == skipped
    held = decide(run(0, {0: result(0, well_formed=False)}), 0)
    assert refusal(prepare_stage_input, SPEC, level=1, promotion=held, **build) == skipped
    other = build | {"structure": RELAXED}
    code = refusal(prepare_stage_input, SPEC, level=1, promotion=decision, **other)
    assert code == "materials_cascade_stage_input_invalid"


def test_dft_needs_charge_and_spin():
    promoted = decide(run(2), 2)
    bare = RELAXED.model_copy(update={"spin_multiplicity": None})
    code = refusal(
        prepare_stage_input,
        SPEC,
        level=3,
        candidate_id=CANDIDATE,
        structure=bare,
        promotion=promoted,
    )
    assert code == "materials_cascade_stage_input_invalid"


@pytest.mark.parametrize(
    ("level", "changes", "code"),
    [
        (0, {"well_formed": False}, "rejected_malformed"),
        (0, {"duplicate_of": "cand-0"}, "rejected_duplicate"),
        (1, {"converged": False}, "rejected_not_converged"),
        (1, {"diverged": True}, "rejected_diverged"),
        (2, {"converged": False}, "rejected_not_converged"),
        (3, {"converged": False}, "rejected_not_converged"),
        (4, {"reconciled_state": "wrong_phase"}, "rejected_phase_not_confirmed"),
        (4, {"reconciled_state": "not_attempted"}, "rejected_phase_not_confirmed"),
    ],
)
def test_rejections_are_derived_from_the_values(level, changes, code):
    output = run(level, {level: result(level, **changes)})[-1]
    assert output.outcome == "rejected"
    assert output.codes == (f"materials_cascade_{code}",)


def test_a_failing_hazard_screen_rejects_at_level_zero():
    failing = SCREEN.model_dump(mode="json") | {
        "outcome": "failed",
        "findings": [{"rule_id": "review-pair", "effect": "review", "reason": "Synthetic."}],
    }
    output = run(0, {0: result(0, hazard_screen=failing)})[-1]
    assert output.codes == ("materials_cascade_rejected_hazard",)


def test_losing_a_disordered_candidate_to_the_filter_is_counted_apart():
    given = first_input(structure(occupancy=0.5))
    raw = report(given, body=result(0, disordered=True, disorder_supported=False))
    output = ZERO.read_output(SPEC, given, raw)
    assert output.codes == ("materials_cascade_rejected_disorder_unsupported",)
    assert output.risk_flags == ("unsupported_disorder",)
    silent = report(given, body=result(0, disordered=False))
    assert refusal(ZERO.read_output, SPEC, given, silent) == "materials_cascade_disorder_dropped"


@pytest.mark.parametrize("domain", ["outside", "unknown"])
def test_use_outside_the_training_domain_is_flagged(domain):
    output = run(1, {1: result(1, training_domain=domain)})[-1]
    assert output.risk_flags == (f"training_domain_{domain}",)


@pytest.mark.parametrize(
    ("level", "changes"),
    [
        (0, {"chemical_system": "C-O"}),
        (0, {"hazard_screen": SCREEN.model_dump(mode="json") | {"policy_digest": "1" * 64}}),
        (0, {"hazard_screen": SCREEN.model_dump(mode="json") | {"candidate_id": "cand-2"}}),
        (1, {"hull": hull(dft_method())}),
        (1, {"hull": hull(MLIP_METHOD, candidate="cand-2")}),
        (2, {"conditions": CONDITIONS | {"adsorption_pressure_bar": 2.0}}),
        (3, {"hull": hull(dft_method(energy_cutoff_ev=400.0))}),
    ],
)
def test_results_from_other_settings_or_candidates_are_refused(level, changes):
    assert refused_at(level, **changes) == "materials_cascade_stage_output_mismatch"


@pytest.mark.parametrize(
    ("level", "changes"),
    [
        (0, {"well_formed": "yes"}),
        (0, {"chemical_system": "Zn-O"}),
        (1, {"max_force_ev_per_angstrom": float("nan")}),
        (1, {"hull": None}),
        (2, {"uptake_mol_per_kg": -1.0}),
        (2, {"verdict": "promote"}),
        (4, {"reconciled_state": "success"}),
        (4, {"phase_match_fraction": 1.2}),
    ],
)
def test_malformed_results_are_refused(level, changes):
    assert refused_at(level, **changes) == "materials_cascade_stage_output_invalid"


def test_a_result_of_another_level_is_refused():
    assert refusal(run, 0, {0: result(4)}) == "materials_cascade_stage_output_invalid"


def test_the_report_must_answer_this_input_in_the_pinned_image():
    given = first_input()
    mismatch = "materials_cascade_stage_output_mismatch"
    assert refusal(ZERO.read_output, SPEC, given, report(given, input_digest="1" * 64)) == mismatch
    for images in ([], [image("checks", fill="9").model_dump(mode="json")]):
        assert refusal(ZERO.read_output, SPEC, given, report(given, images=images)) == mismatch


def test_unreadable_reports_are_refused():
    given = first_input()
    for raw in (b"", b"{", b"[]", b"\xff", report(given, result=None)):
        code = refusal(ZERO.read_output, SPEC, given, raw)
        assert code == "materials_cascade_stage_output_invalid"


def test_a_stage_failure_is_not_a_rejection():
    given = first_input()
    failure = {"code": "materials_cascade_stage_timed_out", "detail": "Out of time."}
    raw = report(given, result=None, failure=failure)
    output = ZERO.read_output(SPEC, given, raw)
    assert (output.outcome, output.codes) == ("failed", (failure["code"],))
    assert output.metrics == {}
    assert output.report_digest == hashlib.sha256(raw).hexdigest()
    decision = decide([output], 0)
    assert not decision.advance and decision.reasons[0].code == failure["code"]


def test_an_adapter_refuses_other_levels_and_specs():
    given = first_input()
    invalid = "materials_cascade_stage_input_invalid"
    assert refusal(JsonStageAdapter(1).build_request, SPEC, given) == invalid
    assert refusal(ZERO.build_request, cascade(cascade_version="2"), given) == invalid
