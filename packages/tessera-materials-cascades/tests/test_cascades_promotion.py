"""The locked rule: what advances, what is held, and what is refused outright."""

from __future__ import annotations

import subprocess
import sys
from datetime import timedelta

import pytest
from cascade_samples import (
    NOW,
    POLICY,
    SCREEN,
    SPEC,
    SUBJECT,
    cascade,
    clearance,
    decide,
    release,
    result,
    run,
)
from tessera_materials import HazardSubject, evaluate_hazard_screen
from tessera_materials_cascades import (
    LEVELS,
    CascadeRefused,
    HazardEvidence,
    PromotionDecision,
    rank_candidates,
)
from tessera_materials_cascades.errors import validated


def refusal(call, *args, **kwargs):
    with pytest.raises(CascadeRefused) as caught:
        call(*args, **kwargs)
    return caught.value.code


@pytest.mark.parametrize("level", range(4))
def test_a_candidate_that_meets_the_rule_advances_with_its_risks(level):
    outputs = run(level)
    extra = clearance(outputs[-1]) if level == 3 else {}
    decision = decide(outputs, level, **extra)
    assert decision.advance and decision.reasons == ()
    assert decision.rule_digest == SPEC.stages[level].promotion.digest
    assert [risk.risk_id for risk in decision.risks] == [LEVELS[level].risk_id]
    assert decision == decide(outputs, level, **extra)


@pytest.mark.parametrize(
    ("level", "changes", "metric"),
    [
        (1, {"max_force_ev_per_angstrom": 0.051}, "relaxation.max_force"),
        (1, {"volume_change_fraction": 0.5}, "relaxation.volume_change"),
        (2, {"uptake_mol_per_kg": 1.9}, "materials.adsorption_uptake"),
        (2, {"selectivity": 49.9}, "materials.adsorption_selectivity"),
    ],
)
def test_a_missed_threshold_holds_the_candidate(level, changes, metric):
    decision = decide(run(level, {level: result(level, **changes)}), level)
    assert not decision.advance
    assert [reason.code for reason in decision.reasons] == ["materials_cascade_threshold_not_met"]
    assert decision.reasons[0].detail.startswith(metric)


def test_a_bound_is_inclusive():
    body = result(2, uptake_mol_per_kg=2.0, selectivity=50.0, working_capacity_mol_per_kg=1.0)
    assert decide(run(2, {2: body}), 2).advance


def test_an_unlocked_spec_or_rule_is_refused():
    outputs, code = run(1), "materials_cascade_unlocked_promotion"
    looser = cascade({"relaxation_max_force_ev_per_angstrom": 9.0})
    assert refusal(decide, outputs, 1, locked_spec_digest="1" * 64) == code
    assert refusal(decide, outputs, 1, looser, locked_spec_digest=SPEC.digest) == code
    assert refusal(decide, outputs, 1, rule_digest=looser.stages[1].promotion.digest) == code
    assert refusal(decide, outputs, 1, rule_digest=SPEC.stages[0].promotion.digest) == code


def test_outputs_made_under_another_spec_are_refused():
    looser = cascade({"min_uptake_mol_per_kg": 0.0})
    assert refusal(decide, run(1), 1, looser) == "materials_cascade_stage_output_mismatch"


@pytest.mark.parametrize("target", [0, 1, 3, 4, 5, True])
def test_a_skipped_level_is_refused(target):
    assert refusal(decide, run(1), 1, to_level=target) == "materials_cascade_level_skipped"


def test_nothing_follows_the_last_level():
    assert refusal(decide, run(4), 4) == "materials_cascade_final_level"


@pytest.mark.parametrize("missing", [0, 1, 2])
def test_every_earlier_output_is_needed(missing):
    outputs = run(2)
    del outputs[missing]
    assert refusal(decide, outputs, 2) == "materials_cascade_level_skipped"


def test_repeated_outputs_are_refused():
    outputs = run(1)
    assert refusal(decide, [*outputs, outputs[1]], 1) == "materials_cascade_output_repeated"


def test_the_chain_must_be_unbroken():
    outputs = run(2)
    other = run(1, {1: result(1, max_force_ev_per_angstrom=0.02)})[1]
    mismatch = "materials_cascade_stage_output_mismatch"
    assert refusal(decide, [outputs[0], other, outputs[2]], 2) == mismatch
    swapped = outputs[2].model_copy(update={"structure_digest": "1" * 64})
    assert refusal(decide, [*outputs[:2], swapped], 2) == mismatch


def test_an_earlier_level_that_did_not_pass_is_refused():
    held = run(1, {1: result(1, max_force_ev_per_angstrom=1.0)})
    later = run(2)[2].model_copy(
        update={
            "prior_output_digest": held[1].digest,
            "structure_digest": held[1].next_structure_digest,
        }
    )
    assert refusal(decide, [*held, later], 2) == "materials_cascade_level_not_passed"


@pytest.fixture(scope="module")
def ready():
    return run(3)


def test_physical_work_needs_a_hazard_screen(ready):
    signed = release(ready[-1])
    code = "materials_cascade_hazard_unscreened"
    assert refusal(decide, ready, 3) == code
    assert refusal(decide, ready, 3, owner_release=signed) == code


def bad_screens():
    helium = HazardSubject(candidate_id="cand-1", elements=["O", "Zn", "He", "Ne"])
    failed = evaluate_hazard_screen(helium, POLICY, now=NOW)
    partial = HazardSubject(candidate_id="cand-1", elements=["O"])
    other = HazardSubject(candidate_id="cand-2", elements=["O", "Zn"])
    return {
        "missing": (None, SUBJECT, NOW),
        "failed": (failed, helium, NOW),
        "expired": (SCREEN, SUBJECT, NOW + timedelta(days=31)),
        "omits an element": (evaluate_hazard_screen(partial, POLICY, now=NOW), partial, NOW),
        "other candidate": (evaluate_hazard_screen(other, POLICY, now=NOW), other, NOW),
    }


@pytest.mark.parametrize("name", list(bad_screens()))
def test_a_screen_that_does_not_pass_blocks_physical_work(ready, name):
    screen, subject, at = bad_screens()[name]
    hazard = HazardEvidence(screen=screen, subject=subject, policy=POLICY)
    signed = release(ready[-1], expires_at="2026-12-01T00:00:00Z")
    code = refusal(decide, ready, 3, hazard=hazard, owner_release=signed, now=at)
    assert code == "materials_cascade_hazard_unscreened"


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        (None, "owner_release_required"),
        ({"candidate_id": "cand-2"}, "owner_release_mismatch"),
        ({"output_digest": "1" * 64}, "owner_release_mismatch"),
        ({"spec_digest": "1" * 64}, "owner_release_mismatch"),
        ({"released_at": "2026-06-02T00:00:00Z"}, "owner_release_mismatch"),
        ({"expires_at": "2026-06-01T00:00:00Z"}, "owner_release_expired"),
    ],
)
def test_physical_work_needs_a_current_release_of_this_evidence(ready, changes, code):
    given = clearance(ready[-1])
    given["owner_release"] = None if changes is None else release(ready[-1], **changes)
    assert refusal(decide, ready, 3, **given) == f"materials_cascade_{code}"


def test_only_the_owner_role_can_release(ready):
    given = clearance(ready[-1])
    given["owner_release"] = given["owner_release"].model_copy(update={"role": "agent"})
    assert refusal(decide, ready, 3, **given) == "materials_cascade_owner_release_required"


def test_an_owner_release_does_not_override_the_rule():
    body = result(3)
    body["hull"]["energy_above_hull_ev_per_atom"] = 0.5
    outputs = run(3, {3: body})
    decision = decide(outputs, 3, **clearance(outputs[-1]))
    assert not decision.advance and decision.owner_release_digest is None


def test_an_edited_decision_is_refused():
    held = decide(run(1, {1: result(1, converged=False)}), 1)
    forged = held.model_copy(update={"advance": True})
    code = refusal(validated, PromotionDecision, forged, "fallback")
    assert code == "materials_cascade_unlocked_promotion"


def test_ranking_orders_and_drops_what_the_rule_holds():
    base = run(2)[2]

    def candidate(name, uptake, selectivity=100.0):
        body = base.report.result.model_copy(
            update={"uptake_mol_per_kg": uptake, "selectivity": selectivity}
        )
        report = base.report.model_copy(update={"result": body})
        return base.model_copy(update={"candidate_id": name, "report": report})

    pool = [candidate("b", 3.0), candidate("a", 3.0), candidate("c", 5.0), candidate("d", 1.0)]
    assert rank_candidates(SPEC, pool) == ["c", "a", "b"]
    assert rank_candidates(SPEC, pool[::-1]) == ["c", "a", "b"]
    assert refusal(rank_candidates, SPEC, run(1)[1:]) == "materials_cascade_rule_malformed"


def test_no_simulator_is_imported():
    code = (
        "import sys, tessera_materials_cascades\n"
        "heavy = {'pymatgen', 'ase', 'jax', 'torch', 'scipy', 'numpy', 'orb_models', 'mace'}\n"
        "sys.exit(bool(heavy & set(sys.modules)))"
    )
    path = [p for p in sys.path if p]
    command = [sys.executable, "-c", f"import sys; sys.path[:0] = {path!r}\n{code}"]
    assert subprocess.run(command, check=False).returncode == 0
