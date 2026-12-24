"""Cascade admission and deterministic promotion on synthetic candidate sets."""

import hashlib
import json
import math
import random
import re
import time
from collections import Counter
from fractions import Fraction
from itertools import product
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from tessera_control import fidelity_cascade
from tessera_control.candidate_sets import (
    ALL_CANDIDATE_OUTCOMES,
    CandidateEstimate,
    CandidateIdentityError,
    CandidateRow,
    CandidateSetVerificationError,
    FidelityMixingError,
    build_candidate_set,
    compute_digest,
    serialize_candidate_set,
    verify_candidate_set,
)
from tessera_control.fidelity_cascade import (
    AuditNonceError,
    CandidateSetDisputedError,
    CascadeAdmissionError,
    CascadePromotionError,
    CascadeSpec,
    ExternalProposalError,
    FidelityLevel,
    LevelCapExceededError,
    PromotionConstraint,
    PromotionRecord,
    PromotionRecordVerificationError,
    PromotionRule,
    QuantitySpec,
    UnevaluatedFractionExceededError,
    attach_cascade_to_plan_payload,
    cascade_digest,
    commit_audit_nonce,
    compute_promotion_id,
    execute_promotion,
    recomputation_sample_digest,
    replay_promotion_from_bytes,
    rule_digest,
    select_recomputation_sample,
    validate_cascade_admission,
    verify_audit_nonce,
    verify_promotion_record,
    verify_recomputation,
)
from tessera_control.store import canonical_digest
from tessera_control.tool_registry_models import canonical_json_bytes

REJECTED = ("infeasible", "out_of_domain", "diverged", "not_converged")
UNINFORMATIVE = ("infrastructure_failed", "not_evaluated")
METHODS = ("threshold", "top_k", "pareto_rank", "diverse_top_k", "external_proposal")
TIE_BREAKS = ("candidate_id_asc", "content_digest_asc", "seeded_random")
STAGES = ("screen", "refine", "confirm")
# "score" is maximized and "cost" is minimized.
UNITS = {"score": "eV", "cost": "s"}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


NONCE = sha("audit nonce")


def level(level_id="low", rank=0, stage_key="screen", **extra):
    fields = {
        "estimates": [
            QuantitySpec(quantity="score", unit="eV"),
            QuantitySpec(quantity="cost", unit="s", higher_is_better=False),
        ],
        "oracle_ref": "synthetic-oracle",
        "unit_cost_cents": 10,
        "max_candidates": 100,
        "max_cents": 1000,
    }
    return FidelityLevel(level_id=level_id, rank=rank, stage_key=stage_key, **(fields | extra))


def make_rule(method="top_k", **extra):
    """Build a valid rule, with the audit and the unevaluated limit off unless a test asks."""
    fields = {
        "from_level": "low",
        "to_level": "high",
        "quota": 3,
        "audit_fraction": 0.0,
        "max_unevaluated_fraction": 1.0,
    }
    if method in ("top_k", "diverse_top_k"):
        fields["objective_quantities"] = ["score"]
    if method == "pareto_rank":
        fields["objective_quantities"] = ["score", "cost"]
    if method == "diverse_top_k":
        fields["diversity_group_key"] = "family"
    if method == "threshold":
        fields["constraints"] = [bound("score", "ge", 0.0)]
    return PromotionRule(method=method, **(fields | extra))


def bound(quantity, operator, threshold):
    return PromotionConstraint(quantity=quantity, operator=operator, threshold=threshold)


def make_cascade(*rules, low=None, high=None):
    return CascadeSpec(
        cascade_id="cascade-1",
        levels=[low or level(), high or level("high", 1, "refine")],
        rules=list(rules) or [make_rule()],
    )


def row(candidate_id, score=None, cost=None, *, outcome="evaluated", family=None, **extra):
    values = {"score": score, "cost": cost}
    return CandidateRow(
        candidate_id=candidate_id,
        content_digest=extra.pop("content_digest", sha(candidate_id)),
        outcome=outcome,
        group_keys={} if family is None else {"family": family},
        estimates={
            name: CandidateEstimate(quantity=name, unit=UNITS[name], level_id="low", value=value)
            for name, value in values.items()
            if value is not None
        },
        **extra,
    )


def make_sent(rows, **extra):
    """Build the set a server sends to a stage: the same candidates, without any results."""
    unevaluated = [
        item.model_copy(update={"outcome": "not_evaluated", "estimates": {}}) for item in rows
    ]
    fields = {"set_id": "sent", "level_id": "low", "stage_key": "screen"}
    return build_candidate_set(rows=unevaluated, **(fields | extra))


def make_set(rows, *, sent=None, **extra):
    """Build a stage's answer to ``sent``, or to a sent set with exactly the same candidates."""
    rows = list(rows)
    fields = {"set_id": "screened", "level_id": "low", "stage_key": "screen"} | extra
    sent = sent or make_sent(rows, level_id=fields["level_id"], stage_key=fields["stage_key"])
    return build_candidate_set(rows=rows, **({"parent_set_digest": sent.content_digest} | fields))


def sent_for(source):
    """Rebuild the sent set that ``make_set`` assumed when it was given none."""
    return make_sent(source.rows, level_id=source.level_id, stage_key=source.stage_key)


def commit(rule, *, low=None, high=None, nonce=NONCE):
    return commit_audit_nonce(
        nonce,
        cascade_digest=cascade_digest(make_cascade(rule, low=low, high=high)),
        from_level=rule.from_level,
        to_level=rule.to_level,
    )


def sample_for(rule, source, *, low=None, high=None, nonce=NONCE, **extra):
    """Choose the recomputation sample for a set that has every sent candidate."""
    fields = {
        "server_sent_set": extra.get("server_sent_set") or sent_for(source),
        "audit_nonce": nonce,
        "expected_audit_nonce_commitment": commit(rule, low=low, high=high, nonce=nonce),
    }
    return select_recomputation_sample(
        make_cascade(rule, low=low, high=high), rule, source, **fields | extra
    )


def rerun(source, rows):
    """Build the set that a second attempt returns for the candidates sent to the first."""
    return make_set(rows, set_id="recomputed", parent_set_digest=source.parent_set_digest)


def subset(source, candidate_ids, change=None, *, sent=None):
    """Repeat some rows of a set exactly, as an honest and perfectly repeatable level would."""
    originals = {item.candidate_id: item for item in [*(sent.rows if sent else ()), *source.rows]}
    rows = [originals[key].model_copy(deep=True) for key in candidate_ids]
    for item in rows:
        if change is not None:
            change(item)
    return rerun(source, rows)


def evidence(rule, source, *, low=None, high=None, nonce=NONCE, **extra):
    """Return the arguments of an honest promotion, unless a test overrides them."""
    selecting = {
        name: extra[name]
        for name in (
            "server_sent_set",
            "expected_input_set_digest",
            "expected_promotion_id",
            "external_proposed_ids",
        )
        if name in extra
    }
    sample = sample_for(rule, source, low=low, high=high, nonce=nonce, **selecting)
    sent = extra.get("server_sent_set") or sent_for(source)
    sampled = sample.candidate_ids
    fields = {
        "server_sent_set": sent,
        "promoting_stage_key": "screen",
        "promoting_attempt_id": "attempt-1",
        "promoting_stage_output_digest": source.content_digest,
        "audit_nonce": nonce,
        "expected_audit_nonce_commitment": commit(rule, low=low, high=high, nonce=nonce),
        "recomputed_set": subset(source, sampled, sent=sent) if sampled else None,
        "recomputation_attempt_id": "recompute-1" if sampled else None,
    }
    return fields | extra


def promote(rule, rows, *, low=None, high=None, nonce=NONCE, **extra):
    """Promote with honest evidence, unless a test says otherwise."""
    source = rows if hasattr(rows, "content_digest") else make_set(rows)
    fields = evidence(rule, source, low=low, high=high, nonce=nonce, **extra)
    return execute_promotion(make_cascade(rule, low=low, high=high), rule, source, **fields)


def replay(rule, raw, fields, *, high=None):
    """Replay from stored bytes, given the arguments of the original promotion."""
    fields = dict(fields)
    recomputed = fields.pop("recomputed_set")
    fields["raw_recomputed_set_bytes"] = recomputed and serialize_candidate_set(recomputed)
    fields["raw_server_sent_set_bytes"] = serialize_candidate_set(fields.pop("server_sent_set"))
    return replay_promotion_from_bytes(make_cascade(rule, high=high), rule, raw, **fields)


def committed(cascade, nonces):
    """Commit one nonce for each rule, keyed by the rule's destination."""
    return {
        rule.to_level: commit_audit_nonce(
            nonces[rule.to_level],
            cascade_digest=cascade_digest(cascade),
            from_level=rule.from_level,
            to_level=rule.to_level,
        )
        for rule in cascade.rules
    }


def check_record(record, rule, *, high=None, **extra):
    """Verify a record against the commitment made for its rule, not the one it contains."""
    fields = {"expected_audit_nonce_commitment": commit(rule, high=high)}
    verify_promotion_record(record, **(fields | extra))


def admit(cascade, **extra):
    nonces = {rule.to_level: sha(rule.to_level) for rule in cascade.rules}
    fields = {
        "valid_stage_keys": STAGES,
        "campaign_budget_cents": 2000,
        "final_stage_keys": (),
        "audit_nonces": nonces,
        "audit_nonce_commitments": committed(cascade, nonces),
    }
    validate_cascade_admission(cascade, **(fields | extra))


# Plan digests


def test_absent_cascade_leaves_plan_digests_unchanged():
    payload = {"objective": "screen", "max_cost_cents": 500, "stages": [{"key": "a"}]}
    before = json.dumps(payload)
    attached = attach_cascade_to_plan_payload(payload, None)
    assert "cascade_spec" not in attached
    assert canonical_digest(attached) == canonical_digest(payload)
    assert json.dumps(payload) == before


def test_attached_cascade_is_bound_by_the_plan_digest():
    payload = {"objective": "screen"}
    first = attach_cascade_to_plan_payload(payload, make_cascade())
    second = attach_cascade_to_plan_payload(payload, make_cascade(make_rule(quota=4)))
    assert payload == {"objective": "screen"}
    digests = {canonical_digest(item) for item in (payload, first, second)}
    assert len(digests) == 3
    assert CascadeSpec.model_validate(first["cascade_spec"]) == make_cascade()
    assert canonical_digest(attach_cascade_to_plan_payload(first, None)) == canonical_digest(
        payload
    )


def test_plan_payload_writes_cascade_numbers_as_decimal_strings():
    rule = make_rule(
        "threshold",
        constraints=[bound("score", "ge", 1e-07)],
        recomputation_tie_band={"score": 2.0},
    )
    spec = attach_cascade_to_plan_payload({}, make_cascade(rule))["cascade_spec"]
    written = spec["rules"][0]
    assert written["constraints"][0]["threshold"] == "0.0000001"
    assert (written["audit_fraction"], written["recomputation_tie_band"]) == ("0", {"score": "2"})
    assert spec["levels"][0]["estimates"][0]["replay_tolerance"] == "0"
    # The plain repository digest of the plan section is therefore the cascade's own digest.
    assert canonical_digest(spec) == cascade_digest(make_cascade(rule))
    assert CascadeSpec.model_validate_json(json.dumps(spec)) == make_cascade(rule)


def test_rule_and_cascade_digests_survive_a_json_round_trip():
    cascade = make_cascade(make_rule("pareto_rank", seed=7))
    restored = CascadeSpec.model_validate_json(cascade.model_dump_json())
    assert cascade_digest(restored) == cascade_digest(cascade)
    assert rule_digest(restored.rules[0]) == rule_digest(cascade.rules[0])
    assert rule_digest(make_rule(seed=1)) != rule_digest(make_rule(seed=2))


# Admission


@pytest.mark.parametrize("method", METHODS)
def test_each_method_can_be_admitted(method):
    admit(make_cascade(make_rule(method)))


@pytest.mark.parametrize("ranks", [(1, 1), (2, 1)])
def test_ranks_must_strictly_increase(ranks):
    cascade = make_cascade(low=level(rank=ranks[0]), high=level("high", ranks[1], "refine"))
    with pytest.raises(CascadeAdmissionError, match="strictly increase"):
        admit(cascade)


def test_level_and_stage_identities_must_be_unique():
    with pytest.raises(CascadeAdmissionError, match="unique level_id"):
        admit(make_cascade(high=level("low", 1, "refine")))
    with pytest.raises(CascadeAdmissionError, match="unique stage_key"):
        admit(make_cascade(high=level("high", 1, "screen")))


def test_stages_must_exist_and_final_stages_cannot_feed_levels():
    with pytest.raises(CascadeAdmissionError, match="unknown stage 'refine'"):
        admit(make_cascade(), valid_stage_keys=["screen"])
    with pytest.raises(CascadeAdmissionError, match="final stage 'screen' cannot feed"):
        admit(make_cascade(), final_stage_keys=["screen"])
    admit(make_cascade(), final_stage_keys=["refine"])


def test_campaign_budget_is_enforced_to_the_cent():
    admit(make_cascade(), campaign_budget_cents=2000)
    with pytest.raises(CascadeAdmissionError, match="total 2000 cents, over .* 1999"):
        admit(make_cascade(), campaign_budget_cents=1999)


def test_stage_exposure_cap_is_enforced_to_the_cent():
    admit(make_cascade(), stage_exposure_caps={"screen": 1000, "refine": 1000})
    with pytest.raises(CascadeAdmissionError, match="'high' max_cents 1000 exceeds .* 999"):
        admit(make_cascade(), stage_exposure_caps={"refine": 999})
    with pytest.raises(CascadeAdmissionError, match="exposure cap 0"):
        admit(make_cascade(), stage_exposure_caps={"refine": 0})


def test_quota_must_fit_the_destination_level():
    admit(make_cascade(high=level("high", 1, "refine", max_candidates=3, max_cents=30)))
    with pytest.raises(CascadeAdmissionError, match="quota 3 exceeds the 2 candidate cap"):
        admit(make_cascade(high=level("high", 1, "refine", max_candidates=2)))
    with pytest.raises(CascadeAdmissionError, match="quota 3 costs 30 cents, over the 29 cent"):
        admit(make_cascade(high=level("high", 1, "refine", max_cents=29)))


@pytest.mark.parametrize(
    ("method", "fields", "message"),
    [
        ("threshold", {"constraints": []}, "at least one constraint"),
        ("threshold", {"objective_quantities": ["score"]}, "accepts no objective"),
        ("top_k", {"objective_quantities": []}, "exactly one objective"),
        ("top_k", {"objective_quantities": ["score", "cost"]}, "exactly one objective"),
        ("diverse_top_k", {"objective_quantities": []}, "exactly one objective"),
        ("diverse_top_k", {"diversity_group_key": None}, "diversity_group_key"),
        ("pareto_rank", {"objective_quantities": []}, "at least one objective"),
        ("top_k", {"objective_quantities": ["mass"]}, "does not estimate"),
        ("external_proposal", {"constraints": [bound("mass", "ge", 0.0)]}, "does not estimate"),
    ],
)
def test_method_requirements_hold_at_admission_and_execution(method, fields, message):
    rule = make_rule(method, **fields)
    with pytest.raises(CascadeAdmissionError, match=message):
        admit(make_cascade(rule))
    with pytest.raises(CascadePromotionError, match=message):
        promote(rule, [row("a", 1.0, 1.0)])


def test_rules_must_connect_known_levels_upwards():
    with pytest.raises(CascadeAdmissionError, match="unknown level 'absent'"):
        admit(make_cascade(make_rule(to_level="absent")))
    for source, target in (("high", "low"), ("low", "low")):
        with pytest.raises(CascadeAdmissionError, match="higher rank"):
            admit(make_cascade(make_rule(from_level=source, to_level=target)))


def test_only_one_rule_may_target_a_level():
    with pytest.raises(CascadeAdmissionError, match="more than one rule"):
        admit(make_cascade(make_rule(seed=1), make_rule(seed=2)))


@pytest.mark.parametrize(
    "fields",
    [
        {"quota": 0},
        {"quota": 1.0},
        {"audit_fraction": 1.01},
        {"audit_fraction": -0.01},
        {"audit_fraction": math.nan},
        {"audit_min_candidates": -1},
        {"objective_quantities": ["score", "score"]},
        {"method": "best_guess"},
        {"tie_break": "random"},
        {"on_missing": "ignore"},
        {"diversity_group_key": " "},
        {"seed": -(2**63) - 1},
        {"seed": 2**63},
        {"max_unevaluated_fraction": 1.01},
        {"max_unevaluated_fraction": -0.01},
        {"max_unevaluated_fraction": "5%"},
        {"audit_fraction": "0.020"},
        {"recomputation_tie_band": {"score": -0.1}},
        {"recomputation_tie_band": {"score": math.inf}},
    ],
)
def test_malformed_rules_are_refused(fields):
    with pytest.raises(ValidationError):
        PromotionRule(**(make_rule().model_dump() | fields))


@pytest.mark.parametrize("seed", [-(2**63), 2**63 - 1])
def test_seed_accepts_the_whole_signed_64_bit_range(seed):
    rule = make_rule(seed=seed)
    assert PromotionRule.model_validate_json(rule.model_dump_json()).seed == seed


def test_malformed_cascades_are_refused():
    with pytest.raises(ValidationError):
        CascadeSpec(cascade_id="c", levels=[level()], rules=[make_rule()])
    with pytest.raises(ValidationError):
        CascadeSpec(cascade_id="c", levels=[level(), level("high", 1, "refine")], rules=[])
    with pytest.raises(ValidationError, match="unique quantities"):
        level(estimates=[QuantitySpec(quantity="score", unit="eV")] * 2)
    with pytest.raises(ValidationError):
        QuantitySpec(quantity="score", unit="eV", replay_tolerance=-0.1)
    with pytest.raises(ValidationError):
        bound("score", "ge", math.inf)


def test_final_stage_keys_cannot_be_forgotten():
    with pytest.raises(TypeError, match="final_stage_keys"):
        validate_cascade_admission(
            make_cascade(),
            valid_stage_keys=STAGES,
            campaign_budget_cents=2000,
            audit_nonces={"high": NONCE},
            audit_nonce_commitments=committed(make_cascade(), {"high": NONCE}),
        )


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"final_stage_keys": ["refnie"]}, "final_stage_keys has unknown stages ['refnie']"),
        ({"stage_exposure_caps": {"refnie": 1}}, "exposure_caps has unknown stages ['refnie']"),
        ({"valid_stage_keys": "screen refine"}, "valid_stage_keys must be a collection"),
        ({"final_stage_keys": "confirm"}, "final_stage_keys must be a collection"),
        ({"final_stage_keys": b"confirm"}, "final_stage_keys must be a collection"),
        ({"valid_stage_keys": ["screen", "refine", 3]}, "must contain only strings"),
    ],
)
def test_stage_key_arguments_are_checked(fields, message):
    with pytest.raises(CascadeAdmissionError, match=re.escape(message)):
        admit(make_cascade(), **fields)


@pytest.mark.parametrize("cents", [math.nan, math.inf, 5000.0, "5000", True, -1, None])
def test_money_limits_must_be_non_negative_integers(cents):
    with pytest.raises(CascadeAdmissionError, match="campaign_budget_cents must be"):
        admit(make_cascade(), campaign_budget_cents=cents)
    with pytest.raises(CascadeAdmissionError, match="cap for 'refine' must be"):
        admit(make_cascade(), stage_exposure_caps={"refine": cents})


def test_every_later_level_needs_a_rule():
    levels = [level(), level("high", 1, "refine"), level("top", 2, "confirm")]
    first, second = make_rule(), make_rule(from_level="high", to_level="top")

    def cascade(*rules):
        return CascadeSpec(cascade_id="c", levels=levels, rules=list(rules))

    admit(cascade(first, second), campaign_budget_cents=3000)
    with pytest.raises(CascadeAdmissionError, match="no rule promotes to level 'top'"):
        admit(cascade(first), campaign_budget_cents=3000)
    with pytest.raises(CascadeAdmissionError, match="no rule promotes to level 'high'"):
        admit(cascade(second), campaign_budget_cents=3000)


@pytest.mark.parametrize(("minimum", "reserve"), [(0, 1), (1, 1), (4, 4)])
def test_admission_reserves_room_for_an_enabled_audit(minimum, reserve):
    rule = make_rule(audit_fraction=0.02, audit_min_candidates=minimum)
    needed = 3 + reserve

    def check(**caps):
        admit(make_cascade(rule, high=level("high", 1, "refine", **caps)))

    check(max_candidates=needed, max_cents=needed * 10)
    with pytest.raises(CascadeAdmissionError, match=f"audit reserve {reserve} exceeds"):
        check(max_candidates=needed - 1)
    with pytest.raises(CascadeAdmissionError, match=f"audit reserve {reserve} costs"):
        check(max_cents=needed * 10 - 1)


@pytest.mark.parametrize("value", ["true", 1, None])
def test_flags_must_be_booleans(value):
    with pytest.raises(ValidationError):
        QuantitySpec(quantity="score", unit="eV", higher_is_better=value)
    with pytest.raises(ValidationError):
        CascadeSpec.model_validate(make_cascade().model_dump() | {"allow_budget_rollover": value})


# Threshold


@pytest.mark.parametrize(
    ("operator", "expected"),
    [("ge", ("b", "c")), ("gt", ("c",)), ("le", ("a", "b")), ("lt", ("a",))],
)
def test_threshold_operators_treat_the_boundary_correctly(operator, expected):
    rule = make_rule("threshold", constraints=[bound("score", operator, 2.0)])
    result = promote(rule, [row("a", 1.0), row("b", 2.0), row("c", 3.0)])
    assert result.primary_candidate_ids == expected


def test_threshold_requires_every_constraint_and_obeys_quota():
    rule = make_rule(
        "threshold", quota=2, constraints=[bound("score", "ge", 1.0), bound("cost", "lt", 5.0)]
    )
    rows = [
        row("a", 1.0, 5.0),
        row("b", 0.0, 1.0),
        row("c", 1.0, 1.0),
        row("d", 9.0, 1.0),
        row("e", 9.0, 1.0),
    ]
    assert promote(rule, rows).primary_candidate_ids == ("c", "d")


@pytest.mark.parametrize(
    ("tie_break", "expected"), [("candidate_id_asc", "a"), ("content_digest_asc", "c")]
)
def test_threshold_overflow_is_settled_by_the_tie_break_alone(tie_break, expected):
    rows = [
        row(name, score, content_digest=digit * 64)
        for name, score, digit in (("a", 1.0, "3"), ("b", 9.0, "2"), ("c", 2.0, "1"))
    ]
    rule = make_rule("threshold", quota=1, tie_break=tie_break)
    assert promote(rule, rows).primary_candidate_ids == (expected,)


def test_money_for_missing_survivors_stays_unspent():
    rule = make_rule("threshold", quota=50, constraints=[bound("score", "ge", 2.0)])
    result = promote(rule, [row("a", 1.0), row("b", 2.0), row("c", 3.0)])
    assert (result.spent_cents, result.unspent_cents) == (20, 980)
    assert result.record.estimated_next_level_cost_cents == 20
    assert result.record.unspent_level_cents == 980


def test_no_survivors_is_a_valid_empty_promotion():
    rule = make_rule("threshold", constraints=[bound("score", "ge", 99.0)])
    result = promote(rule, [row("a", 1.0)])
    assert result.promoted_set.rows == []
    assert (result.spent_cents, result.unspent_cents) == (0, 1000)
    verify_candidate_set(result.promoted_set)


# Top k


@pytest.mark.parametrize(("quantity", "expected"), [("score", ("d", "c")), ("cost", ("a", "b"))])
def test_top_k_follows_the_declared_direction(quantity, expected):
    rows = [row(name, float(index), float(index)) for index, name in enumerate("abcd")]
    rule = make_rule(quota=2, objective_quantities=[quantity])
    assert promote(rule, rows).primary_candidate_ids == expected


def test_top_k_applies_constraints_first():
    rule = make_rule(quota=1, constraints=[bound("cost", "le", 1.0)])
    rows = [row("a", 1.0, 1.0), row("b", 9.0, 2.0)]
    assert promote(rule, rows).primary_candidate_ids == ("a",)


def test_deterministic_tie_breaks():
    # Content digests run opposite to candidate ids, so the two policies must disagree.
    rows = [
        row(name, 1.0, content_digest=digit * 64)
        for name, digit in zip("abcd", "4321", strict=True)
    ]
    by_id = promote(make_rule(quota=2), rows)
    by_digest = promote(make_rule(quota=2, tie_break="content_digest_asc"), rows)
    assert by_id.primary_candidate_ids == ("a", "b")
    assert by_digest.primary_candidate_ids == ("d", "c")


def test_seeded_tie_break_ignores_row_order_and_varies_with_the_seed():
    rows = [row(f"c{index}", 1.0) for index in range(12)]

    def picks(seed, ordered):
        rule = make_rule(quota=4, tie_break="seeded_random", seed=seed)
        return promote(rule, ordered).primary_candidate_ids

    assert picks(1, rows) == picks(1, rows[::-1])
    assert len({picks(seed, rows) for seed in range(8)}) > 1


@pytest.mark.parametrize("tie_break", TIE_BREAKS)
def test_tie_breaks_never_override_the_objective(tie_break):
    rows = [row("a", 1.0), row("b", 1.0), row("z", 2.0)]
    result = promote(make_rule(quota=2, tie_break=tie_break), rows)
    assert result.primary_candidate_ids[0] == "z"


# Pareto rank


def test_pareto_fronts_respect_mixed_directions():
    rows = [
        row("best-score", 10.0, 10.0),
        row("best-cost", 1.0, 1.0),
        row("second", 9.0, 10.0),
        row("third", 8.0, 11.0),
    ]
    for quota, expected in ((2, {"best-score", "best-cost"}), (3, {"second"}), (4, {"third"})):
        picks = promote(make_rule("pareto_rank", quota=quota), rows).primary_candidate_ids
        assert expected <= set(picks)
        assert len(picks) == quota


def test_pareto_crowding_prefers_isolated_points():
    # One front with interior crowding distances 0.4 for b, 1.0 for c and 1.6 for d.
    rows = [
        row(name, value, value)
        for name, value in zip("abcde", (0.0, 1.0, 2.0, 6.0, 10.0), strict=True)
    ]
    result = promote(make_rule("pareto_rank", quota=5), rows)
    assert result.primary_candidate_ids == ("a", "e", "d", "c", "b")


def test_pareto_duplicates_share_a_rank_and_use_the_tie_break():
    rows = [row("b", 5.0, 1.0), row("a", 5.0, 1.0), row("c", 4.0, 2.0)]
    result = promote(make_rule("pareto_rank"), rows)
    assert result.primary_candidate_ids == ("a", "b", "c")


@pytest.mark.parametrize("dimensions", [1, 2, 3, 4, 5])
def test_pareto_selection_matches_exhaustive_fronts(dimensions, monkeypatch):
    # A small batch makes the many-objective path cross batch boundaries.
    monkeypatch.setattr(fidelity_cascade, "_PARETO_BATCH", 7)
    names = [f"q{index}" for index in range(dimensions)]
    low = level(
        estimates=[
            QuantitySpec(quantity=name, unit="1", higher_is_better=index % 2 == 0)
            for index, name in enumerate(names)
        ]
    )
    for seed in range(10):
        rng = random.Random(seed)
        # A small grid makes duplicates and shared coordinates common.
        values = {f"c{index:02d}": [float(rng.randint(0, 4)) for _ in names] for index in range(25)}
        oriented = {
            key: [-value if axis % 2 == 0 else value for axis, value in enumerate(point)]
            for key, point in values.items()
        }
        fronts, remaining = {}, set(oriented)
        while remaining:
            front = {
                key
                for key in remaining
                if not any(
                    oriented[other] != oriented[key]
                    and all(a <= b for a, b in zip(oriented[other], oriented[key], strict=True))
                    for other in remaining
                )
            }
            fronts |= dict.fromkeys(front, max(fronts.values(), default=-1) + 1)
            remaining -= front
        rows = [
            CandidateRow(
                candidate_id=key,
                content_digest=sha(key),
                outcome="evaluated",
                estimates={
                    name: CandidateEstimate(quantity=name, unit="1", level_id="low", value=value)
                    for name, value in zip(names, point, strict=True)
                },
            )
            for key, point in values.items()
        ]
        rule = make_rule("pareto_rank", quota=25, objective_quantities=names)
        result = promote(rule, rows, low=low)
        ranks = [fronts[key] for key in result.primary_candidate_ids]
        assert ranks == sorted(fronts.values())


# Diverse top k


def test_diverse_top_k_prevents_a_group_monopoly():
    rows = [
        *(row(f"a{index}", 100.0 - index, family="a") for index in range(5)),
        row("b0", 2.0, family="b"),
        row("b1", 1.0, family="b"),
        row("c0", 3.0, family="c"),
    ]
    assert promote(make_rule(quota=3), rows).primary_candidate_ids == ("a0", "a1", "a2")
    result = promote(make_rule("diverse_top_k", quota=6), rows)
    assert result.primary_candidate_ids == ("a0", "c0", "b0", "a1", "b1", "a2")


def test_diverse_top_k_pools_candidates_without_a_group():
    rows = [row("x", 9.0), row("y", 8.0), row("a", 1.0, family="a")]
    result = promote(make_rule("diverse_top_k", quota=2), rows)
    assert result.primary_candidate_ids == ("x", "a")


def test_a_group_with_a_reserved_looking_name_is_still_its_own_group():
    rows = [
        row("x", 9.0, family="__missing__"),
        row("y", 8.0, family="__missing__"),
        row("none", 1.0),
    ]
    result = promote(make_rule("diverse_top_k", quota=2), rows)
    assert result.primary_candidate_ids == ("x", "none")


def test_padded_diversity_key_still_separates_groups():
    rows = [row("x", 9.0, family="a"), row("y", 8.0, family="a"), row("z", 1.0, family="b")]
    rule = make_rule("diverse_top_k", quota=2, diversity_group_key=" family ")
    assert promote(rule, rows).primary_candidate_ids == ("x", "z")


def test_diverse_top_k_handles_uneven_groups_in_exact_order():
    rows = [
        *(row(f"big{index}", 100.0 - index, family="big") for index in range(4)),
        *(row(f"solo{index}", 50.0 - index, family=f"solo{index}") for index in range(5)),
    ]
    expected = ("big0", "solo0", "solo1", "solo2", "solo3", "solo4", "big1", "big2", "big3")
    for quota in (3, 7, 9):
        result = promote(make_rule("diverse_top_k", quota=quota), rows)
        assert result.primary_candidate_ids == expected[:quota]


def test_round_robin_stays_fast_with_one_large_group_and_many_singletons():
    # Visiting every group on every turn would take 400 million steps here.
    size = 20_000
    big = [SimpleNamespace(group_keys={"family": "big"}) for _ in range(size)]
    solo = [SimpleNamespace(group_keys={"family": f"solo{index}"}) for index in range(size)]
    started = time.process_time()
    ordered = fidelity_cascade._round_robin([*big, *solo], "family")
    elapsed = time.process_time() - started
    expected = [big[0], *solo, *big[1:]]
    assert list(map(id, ordered)) == list(map(id, expected))
    assert elapsed < 2


# External proposals


PROPOSAL_ROWS = [
    row("a", 5.0),
    row("b", 4.0),
    row("c", 3.0),
    row("weak", 0.0),
    row("silent"),
    row("infra", outcome="infrastructure_failed"),
    row("skipped", outcome="not_evaluated"),
    row("diverged", outcome="diverged"),
]


def proposal_rule(**extra):
    fields = {"quota": 2, "constraints": [bound("score", "ge", 1.0)]}
    return make_rule("external_proposal", **(fields | extra))


@pytest.mark.parametrize("proposed", [("c", "a"), ("b",), ()])
def test_valid_proposal_is_promoted_in_the_given_order(proposed):
    result = promote(proposal_rule(), PROPOSAL_ROWS, external_proposed_ids=proposed)
    assert result.primary_candidate_ids == proposed


@pytest.mark.parametrize(
    ("proposed", "message"),
    [
        (["a", "rogue"], "'rogue' is not in the set"),
        (["a", "a"], "must be unique"),
        (["a", "b", "c"], "exceed the quota of 2"),
        (["infra"], "outcome 'infrastructure_failed'"),
        (["skipped"], "outcome 'not_evaluated'"),
        (["diverged"], "outcome 'diverged'"),
        (["a", "weak"], "does not satisfy"),
        (["silent"], r"no estimate for \['score'\]"),
        (None, "requires proposed candidate ids"),
    ],
)
def test_invalid_proposal_is_refused_whole(proposed, message):
    with pytest.raises(ExternalProposalError, match=message):
        promote(proposal_rule(), PROPOSAL_ROWS, external_proposed_ids=proposed)


def test_other_methods_refuse_proposals():
    with pytest.raises(ExternalProposalError, match="does not accept"):
        promote(make_rule(), [row("a", 1.0)], external_proposed_ids=["a"])


@pytest.mark.parametrize("on_missing", ["block", "exclude"])
def test_proposed_rows_need_every_declared_objective(on_missing):
    rule = proposal_rule(objective_quantities=["cost"], on_missing=on_missing)
    rows = [row("full", 5.0, 1.0), row("partial", 5.0)]
    assert promote(rule, rows, external_proposed_ids=["full"]).primary_candidate_ids == ("full",)
    with pytest.raises(ExternalProposalError, match=r"'partial' has no estimate for \['cost'\]"):
        promote(rule, rows, external_proposed_ids=["partial"])


@pytest.mark.parametrize("on_missing", ["block", "exclude"])
def test_wrong_unit_on_an_unproposed_row_refuses_the_proposal(on_missing):
    rule = proposal_rule(on_missing=on_missing)
    wrong = row("b", 4.0)
    wrong.estimates["score"].unit = "meV"
    with pytest.raises(CascadePromotionError, match="'b' reports 'score' in 'meV'"):
        promote(rule, [row("a", 5.0), wrong], external_proposed_ids=["a"])
    # A missing estimate on an unproposed row is not checked.
    result = promote(rule, [row("a", 5.0), row("b")], external_proposed_ids=["a"])
    assert result.primary_candidate_ids == ("a",)


@pytest.mark.parametrize("proposed", ["ab", b"ab", {"a", "b"}, ["a", 1]])
def test_proposal_must_be_an_ordered_collection_of_strings(proposed):
    with pytest.raises(ExternalProposalError, match="proposed candidate ids must"):
        promote(proposal_rule(), PROPOSAL_ROWS, external_proposed_ids=proposed)


def test_each_proposal_has_its_own_identity():
    def run(*proposed):
        return promote(proposal_rule(), PROPOSAL_ROWS, external_proposed_ids=proposed)

    results = [run("a"), run("b"), run("a", "b"), run("b", "a"), run()]
    assert len({item.record.promotion_id for item in results}) == len(results)
    assert len({item.promoted_set.set_id for item in results}) == len(results)
    assert run("a") == results[0]
    assert results[2].record.external_proposal_digest == compute_digest(
        {"external_proposed_ids": ["a", "b"]}
    )
    assert promote(make_rule(), PROPOSAL_ROWS[:4]).record.external_proposal_digest is None


def test_only_the_first_submission_is_accepted_under_a_commitment():
    """A swapped or reordered proposal changes what is sampled, so it is another submission."""
    rule, cascade = proposal_rule(), make_cascade(proposal_rule())
    source = make_set(PROPOSAL_ROWS)
    other_sent = make_sent(PROPOSAL_ROWS, set_id="sent-again")

    def submission(input_set=source, proposed=("a", "b"), sent=None):
        return input_set, {
            "server_sent_set": sent or sent_for(input_set),
            "external_proposed_ids": proposed,
        }

    def promotion_id(input_set, fields):
        return compute_promotion_id(
            cascade, rule, input_set, expected_audit_nonce_commitment=commit(rule), **fields
        )

    first = submission()
    stored = promotion_id(*first)
    assert sample_for(rule, first[0], **first[1]).promotion_id == stored
    fields = evidence(rule, first[0], expected_promotion_id=stored, **first[1])
    result = execute_promotion(cascade, rule, first[0], **fields)
    assert result.record.promotion_id == stored
    assert replay(rule, serialize_candidate_set(source), fields) == result

    for input_set, changed in (
        submission(proposed=("a", "c")),
        submission(proposed=("b", "a")),
        submission(proposed=("a",)),
        submission(make_set(PROPOSAL_ROWS, set_id="altered")),
        submission(make_set(PROPOSAL_ROWS, sent=other_sent), sent=other_sent),
    ):
        assert promotion_id(input_set, changed) != stored
        with pytest.raises(CascadePromotionError, match="another submission was already made"):
            sample_for(rule, input_set, expected_promotion_id=stored, **changed)
        honest = evidence(rule, input_set, **changed) | {"expected_promotion_id": stored}
        with pytest.raises(CascadePromotionError, match="another submission was already made"):
            execute_promotion(cascade, rule, input_set, **honest)
        with pytest.raises(CascadePromotionError, match="another submission was already made"):
            replay(rule, serialize_candidate_set(input_set), honest)


# Audit arm


def audit_rows():
    return [
        *(row(f"ok{index:02d}", float(index)) for index in range(20)),
        *(row(f"bad-{outcome}", outcome=outcome) for outcome in REJECTED),
        *(row(f"none-{outcome}-{n}", outcome=outcome) for outcome in UNINFORMATIVE for n in "ab"),
    ]


def test_audit_arm_is_marked_and_separate():
    result = promote(make_rule(audit_fraction=0.2), audit_rows())
    # Seventeen passed-over evaluated rows and four rejections: ceil(21 * 0.2) == 5.
    assert len(result.audit_candidate_ids) == result.record.audit_promoted_count == 5
    assert not set(result.audit_candidate_ids) & set(result.primary_candidate_ids)
    marked = {item.candidate_id for item in result.promoted_set.rows if item.is_audit_arm}
    assert marked == set(result.audit_candidate_ids)
    assert result.spent_cents == (3 + 5) * 10


def test_audit_arm_can_be_disabled_or_raised_to_a_minimum():
    disabled = make_rule(audit_fraction=0.0, audit_min_candidates=5)
    assert promote(disabled, audit_rows()).audit_candidate_ids == ()
    minimum = make_rule(audit_fraction=0.01, audit_min_candidates=4)
    assert len(promote(minimum, audit_rows()).audit_candidate_ids) == 4


def test_full_audit_takes_every_informative_candidate_and_no_other():
    result = promote(make_rule(audit_fraction=1.0), audit_rows())
    promoted = set(result.primary_candidate_ids) | set(result.audit_candidate_ids)
    assert promoted == {
        item.candidate_id for item in audit_rows() if item.outcome not in UNINFORMATIVE
    }


@pytest.mark.parametrize(
    ("fraction", "pool", "expected"),
    [(0.07, 100, 7), (0.07, 101, 8), (0.29, 100, 29), (0.1, 30, 3)],
)
def test_audit_size_uses_exact_decimal_arithmetic(fraction, pool, expected):
    rule = make_rule("threshold", constraints=[bound("score", "ge", 1.0)], audit_fraction=fraction)
    rows = [row(f"c{index:03d}", 0.0) for index in range(pool)]
    result = promote(rule, rows, low=level(max_candidates=pool, max_cents=pool * 10))
    assert len(result.audit_candidate_ids) == result.record.requested_audit_count == expected


def test_audit_shortfall_from_a_small_pool_is_recorded():
    record = promote(
        make_rule(audit_fraction=0.02, audit_min_candidates=5), [row(name, 1.0) for name in "abcd"]
    ).record
    assert (record.requested_audit_count, record.audit_promoted_count) == (5, 1)


def test_admitted_cascade_always_has_room_for_its_audit():
    rule = make_rule(audit_fraction=0.02)
    high = level("high", 1, "refine", max_candidates=4, max_cents=40)
    admit(make_cascade(rule, high=high))
    record = promote(rule, audit_rows(), high=high).record
    assert (record.requested_audit_count, record.audit_promoted_count) == (1, 1)


def test_audit_marker_describes_only_the_latest_promotion():
    rows = [row("a", 2.0, is_audit_arm=True), row("b", 1.0)]
    result = promote(make_rule(quota=1, audit_fraction=1.0), rows)
    assert {item.candidate_id: item.is_audit_arm for item in result.promoted_set.rows} == {
        "a": False,
        "b": True,
    }


def test_audit_draw_is_determined_by_the_seed():
    def picks(seed, rows):
        return promote(make_rule(audit_fraction=0.2, seed=seed), rows).audit_candidate_ids

    assert picks(3, audit_rows()) == picks(3, audit_rows()[::-1])
    assert len({picks(seed, audit_rows()) for seed in range(8)}) > 1


@pytest.mark.parametrize(
    ("caps", "expected"),
    [
        ({"max_candidates": 3}, 0),
        ({"max_candidates": 5}, 2),
        ({"max_cents": 30}, 0),
        ({"max_cents": 49}, 1),
        ({"max_cents": 50}, 2),
        ({"max_cents": 0, "unit_cost_cents": 0}, 21),
    ],
)
def test_audit_arm_only_uses_what_the_caps_leave(caps, expected):
    """A shortfall under tight caps, some of them inadmissible, stays visible in the record."""
    high = level("high", 1, "refine", **caps)
    result = promote(make_rule(audit_fraction=1.0), audit_rows(), high=high)
    assert len(result.primary_candidate_ids) == 3
    assert len(result.audit_candidate_ids) == result.record.audit_promoted_count == expected
    assert result.record.requested_audit_count == 21
    assert result.spent_cents <= high.max_cents


# Execution boundaries


@pytest.mark.parametrize("caps", [{"max_candidates": 2}, {"max_cents": 29}])
def test_unadmitted_quota_cannot_exceed_a_level_cap(caps):
    rows = [row(name, 1.0) for name in "abc"]
    with pytest.raises(LevelCapExceededError):
        promote(make_rule(), rows, high=level("high", 1, "refine", **caps))


def test_only_a_locked_rule_can_run():
    source = make_set([row("a", 1.0)])
    with pytest.raises(CascadePromotionError, match="locked rules"):
        # Both rules join the same levels of the same cascade, so the commitment still matches.
        execute_promotion(
            make_cascade(make_rule(quota=3)),
            make_rule(quota=4),
            source,
            **evidence(make_rule(quota=3), source),
        )


def test_equal_rules_have_equal_digests_despite_negative_zero():
    rule = make_rule("threshold", constraints=[bound("score", "ge", 0.0)])
    same = make_rule("threshold", constraints=[bound("score", "ge", -0.0)])
    # Assignment skips validation, so this rule really does hold a negative zero.
    assigned = rule.model_copy(deep=True)
    assigned.constraints[0].threshold = -0.0
    assert rule == same == assigned
    assert rule_digest(rule) == rule_digest(same) == rule_digest(assigned)


def test_input_set_and_promoting_stage_must_match_the_source_stage():
    with pytest.raises(CascadePromotionError, match="input set stage is 'refine'"):
        promote(make_rule(), make_set([row("a", 1.0)], stage_key="refine"))
    for stage_key in ("refine", "nowhere"):
        with pytest.raises(CascadePromotionError, match=f"promoting_stage_key is '{stage_key}'"):
            promote(make_rule(), [row("a", 1.0)], promoting_stage_key=stage_key)


def test_source_level_candidate_cap_is_enforced():
    rows = [row(name, 1.0) for name in "abc"]
    promote(make_rule(), rows, low=level(max_candidates=3))
    with pytest.raises(LevelCapExceededError, match="3 candidates, over the 2 candidate cap"):
        promote(make_rule(), rows, low=level(max_candidates=2))


def test_source_level_spending_cap_is_enforced_to_the_cent():
    rows = [row(name, 1.0) for name in "abc"]
    promote(make_rule(), rows, low=level(max_cents=30))
    with pytest.raises(LevelCapExceededError, match="cost 30 cents, over the 29 cent cap"):
        promote(make_rule(), rows, low=level(max_cents=29))


def test_only_unevaluated_rows_are_free_at_the_source_level():
    skipped = [row(f"skipped{index}", outcome="not_evaluated") for index in range(5)]
    promote(make_rule(), [row("a", 1.0), *skipped], low=level(max_cents=10))
    promote(make_rule(), skipped, low=level(max_cents=0))
    for outcome in (*REJECTED, "infrastructure_failed"):
        rows = [row("a", 1.0), row("failed", outcome=outcome), *skipped]
        promote(make_rule(), rows, low=level(max_cents=20))
        with pytest.raises(LevelCapExceededError, match="cost 20 cents, over the 19 cent cap"):
            promote(make_rule(), rows, low=level(max_cents=19))


@pytest.mark.parametrize("name", ["promoting_stage_key", "promoting_attempt_id", "output_set_id"])
@pytest.mark.parametrize("value", ["", "  ", "x" * 201, 5, b"screen"])
def test_invalid_identifiers_raise_the_documented_error(name, value):
    with pytest.raises(CascadePromotionError, match=f"{name} must"):
        promote(make_rule(), [row("a", 1.0)], **{name: value})


def test_input_set_must_be_intact_and_from_the_source_level():
    with pytest.raises(CascadePromotionError, match="input set is for level 'high'"):
        promote(make_rule(), make_set([], level_id="high"))

    tampered = make_set([row("a", 1.0), row("b", 2.0)])
    tampered.rows[0].estimates["score"].value = 9.0
    with pytest.raises(CandidateSetVerificationError):
        promote(make_rule(), tampered)

    foreign = row("a", 1.0)
    foreign.estimates["score"].level_id = "high"
    with pytest.raises(FidelityMixingError, match="fidelity_mixed"):
        promote(make_rule(), [foreign])


def test_unit_mismatch_is_refused():
    wrong = row("a", 1.0)
    wrong.estimates["score"].unit = "meV"
    with pytest.raises(CascadePromotionError, match="'meV', but the level declares 'eV'"):
        promote(make_rule(), [wrong])


def test_missing_rows_block_or_are_counted():
    rows = [row("a", 1.0), row("b", 2.0)]
    sent = make_sent([*rows, row("lost")])
    source = make_set(rows, sent=sent)
    with pytest.raises(CascadePromotionError, match="missing 1 candidates, including 'lost'"):
        promote(make_rule(on_missing="block"), source, server_sent_set=sent)
    result = promote(make_rule(on_missing="exclude"), source, server_sent_set=sent)
    assert result.record.missing_input_count == 1
    assert result.requeued_candidate_ids == ("lost",)
    assert result.record.server_sent_set_digest == sent.content_digest
    assert result.primary_candidate_ids == ("b", "a")
    # A missing row is reported apart from every outcome, not turned into one.
    assert sum(result.record.counts_by_outcome.values()) == 2


@pytest.mark.parametrize("on_missing", ["block", "exclude"])
def test_unexpected_rows_are_always_refused(on_missing):
    sent = make_sent([row("a")])
    source = make_set([row("a", 1.0), row("b", 2.0)], sent=sent)
    with pytest.raises(CandidateIdentityError, match="never sent: 'b'"):
        promote(make_rule(on_missing=on_missing), source, server_sent_set=sent)


@pytest.mark.parametrize("on_missing", ["block", "exclude"])
def test_input_coverage_cannot_go_unchecked(on_missing):
    rule, source = make_rule(on_missing=on_missing), make_set([row("a", 1.0)])
    cascade, fields = make_cascade(rule), evidence(rule, source)
    del fields["server_sent_set"]
    with pytest.raises(TypeError, match="server_sent_set"):
        execute_promotion(cascade, rule, source, **fields)
    with pytest.raises(TypeError, match="server_sent_set"):
        select_recomputation_sample(
            cascade,
            rule,
            source,
            audit_nonce=NONCE,
            expected_audit_nonce_commitment=commit(rule),
        )
    del fields["recomputed_set"]
    with pytest.raises(TypeError, match="raw_server_sent_set_bytes"):
        replay_promotion_from_bytes(cascade, rule, serialize_candidate_set(source), **fields)


def test_dropped_rows_cannot_evade_the_unevaluated_limit():
    sent = make_sent([row(f"c{index:03d}") for index in range(100)])
    rule = make_rule(on_missing="exclude", max_unevaluated_fraction=0.05)
    kept = make_set([row(f"c{index:03d}", 1.0) for index in range(10)], sent=sent)
    with pytest.raises(UnevaluatedFractionExceededError, match="90 of 100") as caught:
        promote(rule, kept, server_sent_set=sent)
    assert len(caught.value.requeued_candidate_ids) == 90


@pytest.mark.parametrize(
    "change",
    [
        {"content_digest": sha("swapped")},
        {"group_keys": {"family": "y"}},
        {"parent_id": "other"},
        {"is_audit_arm": False},
    ],
)
def test_promotion_refuses_changed_candidates(change):
    original = row("a", 1.0, family="x", parent_id="p", is_audit_arm=True)
    sent = make_sent([original, row("b")])
    changed = make_set([original.model_copy(update=change), row("b", 2.0)], sent=sent)
    fields = evidence(make_rule(), make_set([original, row("b", 2.0)]))
    with pytest.raises(CandidateIdentityError, match=f"different {next(iter(change))}"):
        sample_for(make_rule(), changed, server_sent_set=sent)
    with pytest.raises(CandidateIdentityError, match=f"different {next(iter(change))}"):
        execute_promotion(make_cascade(), make_rule(), changed, **fields)
    with pytest.raises(CandidateIdentityError, match=f"different {next(iter(change))}"):
        replay(make_rule(), serialize_candidate_set(changed), fields)


@pytest.mark.parametrize("parent", [None, sha("bogus")])
def test_promotion_refuses_a_set_from_another_parent(parent):
    source = make_set([row("a", 1.0)], parent_set_digest=parent)
    with pytest.raises(CandidateIdentityError, match="parent_set_digest"):
        promote(make_rule(), source)


def test_sent_set_must_be_intact():
    sent = make_sent([row("a"), row("b")])
    source = make_set([row("a", 1.0)], sent=sent)
    del sent.rows[1]
    with pytest.raises(CandidateSetVerificationError, match="content_digest mismatch"):
        promote(make_rule(on_missing="exclude"), source, server_sent_set=sent)


@pytest.mark.parametrize(
    "change",
    [
        *({"outcome": outcome} for outcome in ALL_CANDIDATE_OUTCOMES if outcome != "not_evaluated"),
        {"estimates": row("b", 1.0).estimates},
    ],
)
def test_sent_set_must_not_contain_results(change):
    rows = [row("a", 1.0), row("b", 2.0)]
    blank = make_sent(rows).rows
    sent = build_candidate_set(
        set_id="sent",
        level_id="low",
        stage_key="screen",
        rows=[blank[0], blank[1].model_copy(update=change)],
    )
    source = make_set(rows, sent=sent)
    honest = evidence(make_rule(), make_set(rows)) | {"server_sent_set": sent}
    with pytest.raises(CascadePromotionError, match="already has results for candidate 'b'"):
        sample_for(make_rule(), source, server_sent_set=sent)
    with pytest.raises(CascadePromotionError, match="already has results for candidate 'b'"):
        execute_promotion(make_cascade(), make_rule(), source, **honest)


def test_missing_estimates_block_or_drop_the_candidate():
    rows = [row("a", 1.0), row("b")]
    with pytest.raises(CascadePromotionError, match="'b' has no estimate"):
        promote(make_rule(on_missing="block"), rows)
    rule = make_rule(on_missing="exclude", audit_fraction=1.0)
    result = promote(rule, rows)
    assert result.primary_candidate_ids == ("a",)
    # The candidate is evaluated again, so it is not also sent on as an audit candidate.
    assert result.audit_candidate_ids == ()
    assert result.requeued_candidate_ids == ("b",)
    record = result.record
    assert (record.incomplete_estimates_count, record.unevaluated_count) == (1, 1)
    assert record.counts_by_outcome["evaluated"] == 2
    check_record(record, rule)


def test_evaluated_rows_without_estimates_count_as_unevaluated():
    rows = [
        *(row(f"c{index:03d}", 1.0) for index in range(50)),
        *(row(f"x{index:03d}") for index in range(50)),
    ]
    rule = make_rule(on_missing="exclude", max_unevaluated_fraction=0.49)
    with pytest.raises(UnevaluatedFractionExceededError, match="50 of 100"):
        promote(rule, rows)
    rule = make_rule(on_missing="exclude", max_unevaluated_fraction=0.5)
    source = make_set(rows)
    sample = sample_for(rule, source)
    assert len(sample.incomplete_estimates) == 3
    assert all(name.startswith("x") for name in sample.incomplete_estimates)

    # A second run that does report the estimate shows that the first run withheld it.
    def reveal(item):
        if item.candidate_id in sample.incomplete_estimates:
            item.estimates = row("x", 9.0).estimates

    with pytest.raises(CandidateSetDisputedError, match="'score' in only one") as caught:
        promote(rule, source, recomputed_set=subset(source, sample.candidate_ids, reveal))
    assert caught.value.disputed_candidate_ids == sample.incomplete_estimates


def test_infrastructure_failures_are_isolated():
    # A stale estimate on a failed row must not make it look like the best candidate.
    rows = [
        row("a", 1.0),
        row("infra", 99.0, outcome="infrastructure_failed"),
        row("bad", outcome="infeasible"),
    ]
    result = promote(make_rule(audit_fraction=1.0), rows)
    assert result.primary_candidate_ids == ("a",)
    assert result.audit_candidate_ids == ("bad",)
    assert result.record.infrastructure_failed_count == 1
    assert result.record.scientific_rejections_count == 1


def test_promoted_set_carries_identity_but_no_estimates():
    source = make_set([row("a", 1.0, family="x", parent_id="seed"), row("b", 0.5)])
    result = promote(make_rule(), source, output_set_id="refine-input")
    promoted = result.promoted_set
    assert (promoted.set_id, promoted.level_id, promoted.stage_key) == (
        "refine-input",
        "high",
        "refine",
    )
    assert promoted.parent_set_digest == source.content_digest
    assert promoted.content_digest == result.record.output_set_digest
    assert all(item.outcome == "not_evaluated" and not item.estimates for item in promoted.rows)
    first = promoted.rows[0]
    assert (first.group_keys, first.parent_id) == ({"family": "x"}, "seed")
    assert first.content_digest == source.rows[0].content_digest
    verify_candidate_set(promoted, expected_input_candidate_ids=["a", "b"])


# Replay


def test_record_digest_covers_the_record():
    record = promote(make_rule(), [row("a", 1.0)]).record
    payload = record.model_dump(mode="json")
    declared = payload.pop("record_digest")
    assert compute_digest(payload) == declared
    payload["primary_promoted_count"] += 1
    assert compute_digest(payload) != declared


def test_retry_keeps_the_promotion_identity():
    rule, source = make_rule(), make_set([row("a", 1.0)])

    def run(attempt):
        return promote(rule, source, promoting_attempt_id=attempt)

    first, retry = run("attempt-1"), run("attempt-2")
    assert first.record.promotion_id == retry.record.promotion_id
    assert first.promoted_set == retry.promoted_set
    assert first.record.record_digest != retry.record.record_digest


def test_replay_refuses_tampered_or_non_canonical_bytes():
    rule, source = make_rule(), make_set([row("a", 1.0)])
    raw, fields = serialize_candidate_set(source), evidence(make_rule(), source)
    assert replay(rule, raw, fields) == promote(rule, source)
    with pytest.raises(CandidateSetVerificationError, match="content_digest mismatch"):
        replay(rule, raw.replace(b'"value":1.0', b'"value":2.0'), fields)
    with pytest.raises(CandidateSetVerificationError, match="canonical form"):
        replay(rule, raw + b" ", fields)


def test_expected_digest_pins_the_input_set():
    rule, intended, other = make_rule(), make_set([row("a", 1.0)]), make_set([row("a", 2.0)])
    pin = {"expected_input_set_digest": intended.content_digest}
    pinned = promote(rule, intended, **pin)
    assert pinned == promote(rule, intended)
    with pytest.raises(CandidateSetVerificationError, match="unexpected candidate set"):
        promote(rule, other, **pin)

    fields = evidence(rule, intended, **pin)
    assert replay(rule, serialize_candidate_set(intended), fields) == pinned
    with pytest.raises(CandidateSetVerificationError, match="unexpected candidate set"):
        replay(rule, serialize_candidate_set(other), fields)


def test_record_verifies_on_its_own():
    rule = make_rule(audit_fraction=0.2)
    record = promote(rule, audit_rows()).record
    assert record.schema_version == "1"
    assert record.cascade_digest == cascade_digest(make_cascade(rule))
    restored = PromotionRecord.model_validate_json(record.model_dump_json())
    check_record(restored, rule, expected_record_digest=record.record_digest)
    with pytest.raises(PromotionRecordVerificationError, match="unexpected promotion record"):
        check_record(record, rule, expected_record_digest=sha("other"))
    with pytest.raises(PromotionRecordVerificationError, match="record_digest mismatch"):
        check_record(record.model_copy(update={"primary_promoted_count": 9}), rule)


RECORD_RULE = make_rule(audit_fraction=0.2)


def redigested_record(change):
    """Change a valid record and recompute its digest, as a forger could."""
    record = promote(RECORD_RULE, audit_rows()).record.model_copy(update=change)
    payload = record.model_dump(mode="json", exclude={"record_digest"})
    return record.model_copy(update={"record_digest": compute_digest(payload)})


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"promotion_id": "promotion-other"}, "promotion_id does not match"),
        ({"cascade_digest": "0" * 64}, "does not match the commitment"),
        ({"from_level": "other"}, "does not match the commitment"),
        ({"external_proposal_digest": "0" * 64}, "promotion_id does not match"),
        ({"counts_by_outcome": {"evaluated": 20}}, "must list every outcome"),
        ({"scientific_rejections_count": 5}, "outcome totals disagree"),
        ({"infrastructure_failed_count": 0}, "outcome totals disagree"),
        ({"unevaluated_count": 3}, "outcome totals disagree"),
        ({"missing_input_count": 1}, "outcome totals disagree"),
        ({"audit_nonce": sha("other")}, "does not match the commitment"),
        ({"audit_nonce": "0" * 64}, "too repetitive"),
        ({"audit_nonce_commitment": "0" * 64}, "not the one stored at admission"),
        ({"server_sent_set_digest": "0" * 64}, "promotion_id does not match"),
        ({"incomplete_estimates_count": 1}, "outcome totals disagree"),
        ({"incomplete_estimates_count": 21, "unevaluated_count": 25}, "incomplete candidates than"),
        ({"recomputation_set_digest": None}, "evidence does not match"),
        ({"recomputation_attempt_id": None}, "evidence does not match"),
        (
            {"recomputation_set_digest": None, "recomputation_attempt_id": None},
            "evidence does not match",
        ),
        # One promoted or rejected row and one of each unevaluated kind are always sampled.
        (
            {
                "recomputation_sampled_count": 0,
                "recomputation_set_digest": None,
                "recomputation_attempt_id": None,
            },
            "0 candidates recomputed, but the counts require at least 3",
        ),
        ({"recomputation_sampled_count": 2}, "require at least 3"),
        ({"recomputation_attempt_id": "attempt-1"}, "recomputed its own results"),
        ({"recomputation_sampled_count": 29}, "more candidates recomputed"),
        ({"requested_audit_count": 0}, "more audit candidates"),
        ({"to_level": "low"}, "does not match the commitment"),
        # The input has 20 evaluated rows and 4 rejections; 3 + 5 were promoted for 80 cents.
        ({"primary_promoted_count": 21, "audit_promoted_count": 0}, "than evaluated"),
        ({"primary_promoted_count": 20}, "than were eligible"),
        ({"primary_promoted_count": 0, "audit_promoted_count": 0}, "80 cents is impossible for 0"),
        ({"estimated_next_level_cost_cents": 81}, "81 cents is impossible for 8"),
    ],
)
def test_redigested_but_inconsistent_records_are_refused(change, message):
    with pytest.raises(PromotionRecordVerificationError, match=message):
        check_record(redigested_record(change), RECORD_RULE)


def test_record_levels_must_differ():
    same = {"from_level": "low", "to_level": "low"}
    bound_digests = {
        name: getattr(redigested_record({}), name)
        for name in (
            "cascade_digest",
            "server_sent_set_digest",
            "input_set_digest",
            "rule_digest",
            "external_proposal_digest",
        )
    }
    commitment = commit_audit_nonce(NONCE, cascade_digest=bound_digests["cascade_digest"], **same)
    identity = compute_digest(bound_digests | {"audit_nonce_commitment": commitment})
    record = redigested_record(
        same | {"audit_nonce_commitment": commitment, "promotion_id": f"promotion-{identity}"}
    )
    with pytest.raises(PromotionRecordVerificationError, match="must differ"):
        verify_promotion_record(record, expected_audit_nonce_commitment=commitment)


def test_a_consistently_forged_nonce_is_refused():
    """A promotion under a nonce chosen afterwards is valid in itself, but was never admitted."""
    forged = promote(RECORD_RULE, audit_rows(), nonce=sha("chosen later")).record
    verify_promotion_record(
        forged, expected_audit_nonce_commitment=commit(RECORD_RULE, nonce=sha("chosen later"))
    )
    with pytest.raises(PromotionRecordVerificationError, match="not the one stored at admission"):
        check_record(forged, RECORD_RULE)
    with pytest.raises(TypeError, match="expected_audit_nonce_commitment"):
        verify_promotion_record(forged)


@pytest.mark.parametrize(
    ("primary", "audit", "cents"), [(20, 4, 240), (20, 0, 200), (0, 0, 0), (3, 5, 0)]
)
def test_records_at_the_limits_of_consistency_verify(primary, audit, cents):
    change = {
        "primary_promoted_count": primary,
        "audit_promoted_count": audit,
        "estimated_next_level_cost_cents": cents,
    }
    check_record(redigested_record(change), RECORD_RULE)


def test_record_outcome_names_are_closed():
    payload = promote(make_rule(), [row("a", 1.0)]).record.model_dump(mode="json")
    payload["counts_by_outcome"]["mystery"] = 0
    with pytest.raises(ValidationError):
        PromotionRecord.model_validate(payload)


# Audit nonce


def commit_parts(nonce=NONCE, **extra):
    fields = {"cascade_digest": sha("cascade"), "from_level": "low", "to_level": "high"}
    return commit_audit_nonce(nonce, **(fields | extra))


def test_commitment_covers_its_purpose_cascade_and_levels():
    parts = {"cascade_digest": sha("cascade"), "from_level": "low", "to_level": "high"}
    commitment = commit_parts()
    assert commitment == compute_digest(
        {"purpose": "tessera:cascade-audit-nonce:v1", "nonce": NONCE, **parts}
    )
    verify_audit_nonce(NONCE, commitment, **parts)
    for change in (
        {"cascade_digest": sha("other")},
        {"from_level": "lower"},
        {"to_level": "top"},
        {"from_level": "high", "to_level": "low"},
    ):
        assert commit_parts(**change) != commitment
        with pytest.raises(AuditNonceError, match="does not match the commitment"):
            verify_audit_nonce(NONCE, commitment, **(parts | change))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"cascade_digest": "cascade-1"}, "cascade_digest must"),
        ({"from_level": " "}, "from_level must"),
        ({"to_level": None}, "to_level must"),
    ],
)
def test_commitment_context_must_be_well_formed(change, message):
    with pytest.raises(CascadePromotionError, match=message):
        commit_parts(**change)


def test_a_commitment_cannot_serve_another_rule_or_cascade():
    levels = [level(), level("high", 1, "refine"), level("top", 2, "confirm")]
    first, second = make_rule(), make_rule(from_level="high", to_level="top")
    cascade = CascadeSpec(cascade_id="c", levels=levels, rules=[first, second])
    commitments = committed(cascade, {"high": NONCE, "top": sha("second")})
    source = make_set([], level_id="high", stage_key="refine")

    def run(plan, commitment, nonce):
        return select_recomputation_sample(
            plan,
            second,
            source,
            server_sent_set=sent_for(source),
            audit_nonce=nonce,
            expected_audit_nonce_commitment=commitment,
        )

    run(cascade, commitments["top"], sha("second"))
    with pytest.raises(AuditNonceError, match="this cascade and level pair"):
        run(cascade, commitments["high"], NONCE)
    renamed = cascade.model_copy(update={"cascade_id": "d"})
    with pytest.raises(AuditNonceError, match="this cascade and level pair"):
        run(renamed, commitments["top"], sha("second"))


@pytest.mark.parametrize(
    "nonce",
    [
        "",
        NONCE[:62],
        NONCE + "a",
        NONCE * 3,
        NONCE.upper(),
        NONCE + "\n",
        "g" * 64,
        "0" * 64,
        "0123456" * 9 + "0",
        NONCE.encode(),
        7,
        None,
    ],
)
def test_malformed_and_weak_nonces_are_refused(nonce):
    with pytest.raises(AuditNonceError, match="audit_nonce"):
        commit_parts(nonce)


def test_a_wrong_nonce_is_refused_everywhere():
    rule, source = make_rule(), make_set([row("a", 1.0)])
    fields, wrong = evidence(rule, source), {"audit_nonce": sha("wrong")}
    with pytest.raises(AuditNonceError, match="does not match the commitment"):
        sample_for(rule, source, **wrong)
    with pytest.raises(AuditNonceError, match="does not match the commitment"):
        promote(rule, source, **wrong)
    with pytest.raises(AuditNonceError, match="does not match the commitment"):
        replay(rule, serialize_candidate_set(source), fields | wrong)


def test_grinding_cannot_predict_or_steer_the_audit_sample():
    """Varying a nuisance field lets a stage choose its own forecast, but not the real draw."""
    rule = make_rule("threshold", constraints=[bound("score", "ge", 1.0)], audit_fraction=0.1)
    guess, target = sha("the stage's guess"), "c07"
    correct_forecasts, supposedly_safe, caught = 0, 0, 0
    for attempt in range(200):
        rows = [row(f"c{index:02d}", 0.0) for index in range(20)]
        rows[0].estimates["score"].uncertainty = float(attempt)
        source = make_set(rows)
        forecast = promote(rule, source, nonce=guess).audit_candidate_ids
        actual = promote(rule, source).audit_candidate_ids
        correct_forecasts += forecast == actual
        # The stage would submit a variant whose forecast leaves its bad candidate out.
        if target not in forecast:
            supposedly_safe += 1
            caught += target in actual
    # Two of twenty rows are drawn: one forecast in 190 is right, and one variant in ten is caught.
    # Each bound is within three standard deviations of its expected value: 1, 180 and 18.
    assert correct_forecasts <= 4
    assert 168 <= supposedly_safe <= 192
    assert 6 <= caught <= 30


def test_different_nonces_give_different_audit_samples():
    rule, source = make_rule(audit_fraction=0.2), make_set(audit_rows())
    draws = {promote(rule, source, nonce=sha(str(n))).audit_candidate_ids for n in range(8)}
    assert len(draws) > 4


def test_changed_content_digests_do_not_reveal_the_sample():
    rule = make_rule(audit_fraction=0.2)
    changed = [item.model_copy(update={"content_digest": sha("new")}) for item in audit_rows()]
    for rows in (audit_rows(), changed):
        first, second = (promote(rule, rows, nonce=sha(name)) for name in ("one", "two"))
        assert first.audit_candidate_ids != second.audit_candidate_ids


def test_seeded_ties_depend_on_the_nonce():
    rows = [row(f"c{index}", 1.0) for index in range(12)]
    rule = make_rule(quota=4, tie_break="seeded_random")
    picks = {promote(rule, rows, nonce=sha(str(n))).primary_candidate_ids for n in range(8)}
    assert len(picks) > 1


def test_record_reveals_the_nonce_and_its_commitment():
    first = promote(make_rule(), [row("a", 1.0)])
    second = promote(make_rule(), [row("a", 1.0)], nonce=sha("other"))
    assert first.record.audit_nonce == NONCE
    assert first.record.audit_nonce_commitment == commit(make_rule())
    assert first.record.promotion_id != second.record.promotion_id


def test_admission_needs_one_distinct_nonce_and_its_commitment_per_rule():
    levels = [level(), level("high", 1, "refine"), level("top", 2, "confirm")]
    rules = [make_rule(), make_rule(from_level="high", to_level="top")]
    cascade = CascadeSpec(cascade_id="c", levels=levels, rules=rules)
    nonces = {"high": sha("1"), "top": sha("2")}
    commitments = committed(cascade, nonces)

    def check(**extra):
        fields = {"audit_nonces": nonces, "audit_nonce_commitments": commitments}
        admit(cascade, campaign_budget_cents=3000, **(fields | extra))

    check()
    for name, entries in (("audit_nonces", nonces), ("audit_nonce_commitments", commitments)):
        for wrong in ({}, {"high": entries["high"]}, entries | {"low": entries["high"]}):
            with pytest.raises(CascadeAdmissionError, match=f"{name} must have exactly one entry"):
                check(**{name: wrong})
    # The first promotion reveals its nonce, so a shared one would be known at the second. The
    # commitments differ even then, because each covers its own rule.
    shared = {"high": sha("1"), "top": sha("1")}
    assert len(set(committed(cascade, shared).values())) == 2
    with pytest.raises(CascadeAdmissionError, match="its own audit nonce"):
        check(audit_nonces=shared, audit_nonce_commitments=committed(cascade, shared))
    swapped = {"high": commitments["top"], "top": commitments["high"]}
    for wrong in (swapped, commitments | {"top": "secret"}, commitments | {"top": None}):
        with pytest.raises(CascadeAdmissionError, match="does not match the commitment"):
            check(audit_nonce_commitments=wrong)
    with pytest.raises(CascadeAdmissionError, match="rule to 'top': audit_nonce must be") as caught:
        check(audit_nonces=nonces | {"top": "short-secret"})
    assert "short-secret" not in str(caught.value)


# Unevaluated candidates


@pytest.mark.parametrize("outcome", UNINFORMATIVE)
def test_unevaluated_fraction_is_enforced_exactly(outcome):
    rows = [row(f"c{index:02d}", 1.0) for index in range(19)]
    lost = [row("x", outcome=outcome), row("y", outcome=outcome)]
    rule = make_rule(max_unevaluated_fraction=0.05)
    accepted = promote(rule, [*rows, lost[0]])
    assert accepted.requeued_candidate_ids == ("x",)
    assert accepted.record.unevaluated_count == 1
    with pytest.raises(UnevaluatedFractionExceededError) as caught:
        promote(rule, [*rows, *lost])
    assert str(caught.value) == (
        "unevaluated_fraction_exceeded: 2 of 21 inputs have no usable evaluation, over the limit "
        "of 0.05"
    )
    assert caught.value.code == "unevaluated_fraction_exceeded"
    assert caught.value.requeued_candidate_ids == ("x", "y")


def test_unevaluated_limit_defaults_to_five_percent():
    fields = make_rule().model_dump(exclude={"max_unevaluated_fraction"})
    assert PromotionRule(**fields).max_unevaluated_fraction == 0.05


def test_requeue_list_holds_exactly_the_unevaluated_inputs():
    rows = audit_rows()
    sent = make_sent([*rows, row("lost")])
    source = make_set(rows, sent=sent)
    rule = make_rule(on_missing="exclude", max_unevaluated_fraction=0.2)
    result = promote(rule, source, server_sent_set=sent)
    assert set(result.requeued_candidate_ids) == {
        "lost",
        *(item.candidate_id for item in rows if item.outcome in UNINFORMATIVE),
    }
    assert (result.record.unevaluated_count, result.record.missing_input_count) == (5, 1)
    check_record(result.record, rule)
    # Five of 29 inputs is just over 17%.
    with pytest.raises(UnevaluatedFractionExceededError, match="5 of 29"):
        tight = make_rule(on_missing="exclude", max_unevaluated_fraction=0.17)
        promote(tight, source, server_sent_set=sent)


# Recomputation


def test_sample_draws_the_documented_share_of_every_stratum():
    rows = [
        *(row(f"ok{index:04d}", float(index)) for index in range(300)),
        *(row(f"bad{index:04d}", outcome=REJECTED[index % 4]) for index in range(201)),
        *(row(f"infra{index:04d}", outcome="infrastructure_failed") for index in range(41)),
        *(row(f"skip{index:04d}", outcome="not_evaluated") for index in range(20)),
    ]
    big = {"max_candidates": 1000, "max_cents": 10_000}
    rule, low, high = make_rule(quota=150), level(**big), level("high", 1, "refine", **big)
    source = make_set(rows)
    sample = sample_for(rule, source, low=low, high=high)
    assert sample.tie_band == ("ok0149", "ok0150")
    assert len(sample.promoted) == 2
    assert all(name >= "ok0150" for name in sample.promoted)
    assert len(sample.scientifically_rejected) == 3
    assert all(name.startswith("bad") for name in sample.scientifically_rejected)
    assert len(sample.infrastructure_failed) == 3
    assert all(name.startswith("infra") for name in sample.infrastructure_failed)
    assert len(sample.not_evaluated) == 1
    assert sample.not_evaluated[0].startswith("skip")

    shuffled = source.model_copy(update={"rows": random.Random(1).sample(rows, len(rows))})
    assert sample_for(rule, shuffled, low=low, high=high) == sample
    assert sample_for(rule, source, low=low, high=high, nonce=sha("other")) != sample


def test_small_strata_contribute_one_row_and_empty_strata_none():
    sample = sample_for(make_rule(), make_set(audit_rows()))
    sizes = [len(ids) for ids in (sample.promoted, sample.scientifically_rejected)]
    assert sizes == [1, 1]
    assert len(sample.infrastructure_failed) == len(sample.not_evaluated) == 1
    only = sample_for(make_rule(), make_set([row("a", 1.0)]))
    assert only.candidate_ids == only.promoted == ("a",)
    assert sample_for(make_rule(), make_set([])).candidate_ids == ()


def test_omitting_rows_is_no_safer_than_labelling_them():
    """The same candidates are recomputed at the same rate, however a stage hides them."""
    good = [row(f"ok{index:02d}", 1.0) for index in range(20)]
    hidden = [row(f"x{index:02d}", outcome="not_evaluated") for index in range(41)]
    sent = make_sent([*good, *hidden])
    rule = make_rule(on_missing="exclude")
    for shown in (0, 20, 41):
        source = make_set([*good, *hidden[:shown]], sent=sent)
        sample = sample_for(rule, source, server_sent_set=sent)
        assert len(sample.not_evaluated) == 3
        assert set(sample.not_evaluated) <= {item.candidate_id for item in hidden}
        result = promote(rule, source, server_sent_set=sent)
        assert result.record.missing_input_count == 41 - shown
        assert result.record.unevaluated_count == 41
        check_record(result.record, rule)

    # A sampled candidate that can be evaluated after all exposes the omission.
    source = make_set(good, sent=sent)
    sample = sample_for(rule, source, server_sent_set=sent)
    found = [row(key, 1.0) for key in sample.candidate_ids]
    with pytest.raises(CandidateSetDisputedError, match="'not_evaluated' to 'evaluated'") as caught:
        promote(rule, source, server_sent_set=sent, recomputed_set=rerun(source, found))
    assert caught.value.disputed_candidate_ids == sample.not_evaluated


def test_recomputation_can_reach_the_audit_arm():
    rule = make_rule("threshold", constraints=[bound("score", "ge", 9.0)], audit_fraction=1.0)
    assert sample_for(rule, make_set([row("a", 1.0)])).promoted == ("a",)


@pytest.mark.parametrize(
    ("band", "expected"),
    [({}, "cd"), ({"score": 0.1}, "bcd"), ({"score": 0.2}, "bcde"), ({"score": 9.0}, "abcdef")],
)
def test_tie_band_covers_both_sides_of_a_rank_cut(band, expected):
    scores = {"a": 1.0, "b": 0.5, "c": 0.4, "d": 0.3, "e": 0.1, "f": 0.0}
    rows = [row(name, score) for name, score in scores.items()]
    rule = make_rule(quota=3, recomputation_tie_band=band)
    # In binary, 0.5 - 0.4 is slightly less than 0.1 and 0.3 - 0.1 slightly less than 0.2.
    assert "".join(sample_for(rule, make_set(rows)).tie_band) == expected


def test_tie_band_covers_every_exact_tie_at_the_cut():
    rows = [row("top", 9.0), *(row(name, 1.0) for name in "abcd"), row("low", 0.0)]
    assert sample_for(make_rule(quota=2), make_set(rows)).tie_band == ("a", "b", "c", "d")


def test_tie_band_covers_both_sides_of_a_constraint():
    rule = make_rule(
        "threshold",
        constraints=[bound("score", "ge", 1.0)],
        recomputation_tie_band={"score": 0.25},
    )
    rows = [
        row(name, score) for name, score in zip("abcde", (0.7, 0.75, 1.0, 1.25, 1.3), strict=True)
    ]
    assert sample_for(rule, make_set(rows)).tie_band == ("b", "c", "d")
    proposal = make_rule("external_proposal", constraints=[bound("score", "ge", 1.0)])
    assert sample_for(proposal, make_set(rows), external_proposed_ids=["e"]).tie_band == ("c",)


def test_tie_band_needs_every_objective_to_be_close():
    rows = [row("a", 9.0, 0.0), row("b", 5.0, 5.0), row("c", 5.0, 9.0), row("d", 4.9, 5.1)]
    rule = make_rule("pareto_rank", quota=1, recomputation_tie_band={"score": 0.5, "cost": 0.5})
    # The cut lies between a and b. Row c matches b on score alone.
    assert sample_for(rule, make_set(rows)).tie_band == ("a", "b", "d")


def test_diverse_tie_band_covers_the_cut_inside_every_group():
    rows = [
        row("a1", 0.9, family="a"),
        row("a2", 0.8, family="a"),
        row("a3", 0.1, family="a"),
        row("b1", 0.5, family="b"),
        row("b2", 0.499, family="b"),
        row("b3", 0.492, family="b"),
        row("b4", 0.3, family="b"),
        row("only", 0.4, family="c"),
    ]
    rule = make_rule("diverse_top_k", quota=4, recomputation_tie_band={"score": 0.01})
    source = make_set(rows)
    assert promote(rule, source).primary_candidate_ids == ("a1", "b1", "only", "a2")
    # The final cut lies between a2 and b2. In group b it lies between b1 and b2, and b3 is close to
    # both. In group a it lies between a2 and a3. Group c has nothing left out.
    assert sample_for(rule, source).tie_band == ("a2", "a3", "b1", "b2", "b3")


def test_pareto_tie_band_covers_near_ties_anywhere_along_the_cut():
    rows = [
        row("y1", 10.0, 10.0),
        row("y2", 1.0, 1.0),
        row("z1", 5.0, 5.0),
        row("z2", 4.99, 5.01),
        row("far", 3.0, 9.0),
    ]
    rule = make_rule("pareto_rank", recomputation_tie_band={"score": 0.01, "cost": 0.01})
    source = make_set(rows)
    result = promote(rule, source)
    assert set(result.primary_candidate_ids) == {"y1", "y2", "z1"}
    assert sample_for(rule, source).tie_band == ("z1", "z2")

    # Two near-ties, of which only one can include the rows on either side of the final cut.
    twin = make_set([*rows, row("y3", 9.99, 10.01)])
    band = sample_for(rule, twin).tie_band
    assert band == ("y1", "y3", "z1", "z2")
    narrow = make_rule("pareto_rank", recomputation_tie_band={"score": 0.01, "cost": 0.009})
    assert not {"y1", "y3"} <= set(sample_for(narrow, twin).tie_band)


def test_pareto_tie_band_covers_dominance_that_flips_on_one_objective():
    rows = [
        row("c0", 2.0, 1.0),
        row("c1", 8.0, 4.0),
        row("c8", 8.004, 9.0),
        row("a2", 7.9, 8.0),
        row("far", 1.0, 9.5),
    ]
    rule = make_rule("pareto_rank", recomputation_tie_band={"score": 0.01, "cost": 0.01})
    assert promote(rule, rows).primary_candidate_ids == ("c0", "c8", "c1")
    # With a score of 7.996, c8 is dominated by c1, although their costs are far apart.
    moved = [row("c8", 7.996, 9.0) if item.candidate_id == "c8" else item for item in rows]
    assert set(promote(rule, moved).primary_candidate_ids) == {"c0", "c1", "a2"}
    # Rows c1 and a2 lie on either side of the cut, so they are always near it.
    assert sample_for(rule, make_set(rows)).tie_band == ("a2", "c1", "c8")
    # The other way round, c8 is left out and would win with a slightly better score.
    assert "c8" in sample_for(rule, make_set(moved)).tie_band
    # A band on cost alone does not cover a change in score.
    narrow = make_rule("pareto_rank", recomputation_tie_band={"cost": 0.01})
    assert sample_for(narrow, make_set(rows)).tie_band == ("a2", "c1")


@pytest.mark.parametrize("dimensions", [1, 2, 3, 4])
def test_pareto_tie_band_covers_every_change_found_by_brute_force(dimensions):
    """Move one row at a time within the band; if that changes its selection, it must be sampled."""
    names = [f"q{index}" for index in range(dimensions)]
    low = level(
        estimates=[
            QuantitySpec(quantity=name, unit="1", higher_is_better=index % 2 == 0)
            for index, name in enumerate(names)
        ]
    )

    def selected(points, quota):
        """Rank points whose whole-number coordinates count twentieths."""
        oriented = {
            key: tuple((-v if axis % 2 == 0 else v) / 20 for axis, v in enumerate(point))
            for key, point in points.items()
        }
        order = fidelity_cascade._pareto_order(set(oriented.values()))
        return set(sorted(oriented, key=lambda key: (order[oriented[key]], key))[:quota])

    changed_count = 0
    for seed in range(12):
        rng = random.Random(seed)
        span = rng.choice((8, 20, 60))
        quota = rng.randint(2, 8)
        bands = [rng.randint(0, 3) for _ in names]
        points = {f"c{n:02d}": tuple(rng.randint(0, span) for _ in names) for n in range(12)}
        rows = [
            CandidateRow(
                candidate_id=key,
                content_digest=sha(key),
                outcome="evaluated",
                estimates={
                    name: CandidateEstimate(quantity=name, unit="1", level_id="low", value=v / 20)
                    for name, v in zip(names, point, strict=True)
                },
            )
            for key, point in points.items()
        ]
        rule = make_rule(
            "pareto_rank",
            quota=quota,
            objective_quantities=names,
            recomputation_tie_band={name: b / 20 for name, b in zip(names, bands, strict=True)},
        )
        original = selected(points, quota)
        assert set(promote(rule, rows, low=low).primary_candidate_ids) == original
        moves = list(product(*(range(-band, band + 1) for band in bands)))
        moves = rng.sample(moves, min(len(moves), 60))
        moves += [tuple(bands), tuple(-band for band in bands)]
        changed = set()
        for key, point in points.items():
            for move in moves:
                shifted = tuple(a + b for a, b in zip(point, move, strict=True))
                if (key in selected(points | {key: shifted}, quota)) != (key in original):
                    changed.add(key)
                    break
        assert changed <= set(sample_for(rule, make_set(rows), low=low).tie_band)
        changed_count += len(changed)
    assert changed_count > 5


def test_pareto_tie_band_stays_narrow_inside_a_split_front():
    # No row dominates another, so only crowding decides, and the spacing is wider than the band.
    rng = random.Random(3)
    steps = [0]
    for _ in range(59):
        steps.append(steps[-1] + rng.randint(5, 50))
    rows = [row(f"c{n:02d}", step / 10, step / 10) for n, step in enumerate(steps)]
    rule = make_rule("pareto_rank", quota=30, recomputation_tie_band={"score": 0.1, "cost": 0.1})
    band = sample_for(rule, make_set(rows)).tie_band
    primary = promote(rule, rows).primary_candidate_ids
    assert {primary[-1]} < set(band)
    assert len(band) <= 12


def test_pareto_tie_band_stays_fast_with_wide_bands():
    # Comparing every pair across the cut would take 9 million steps here.
    size = 3_000
    points = {
        f"{side}{n:04d}": (Fraction(n, size) + 2 * side, Fraction(size - n, size) + 2 * side)
        for side in (0, 1)
        for n in range(size)
    }
    ranks = {key: (int(key[0]), 0.0) for key in points}
    started = time.process_time()
    contested = fidelity_cascade._pareto_contested(points, ranks, size, [Fraction(1)] * 2)
    elapsed = time.process_time() - started
    # The first front falls behind itself. The second cannot catch up with it.
    assert contested == {key for key in points if key[0] == "0"}
    assert elapsed < 5


def test_no_rank_cut_when_everything_eligible_is_selected():
    rule = make_rule(recomputation_tie_band={"score": 100.0})
    assert sample_for(rule, make_set([row("a", 1.0), row("b", 2.0)])).tie_band == ()


def test_tie_band_may_only_name_quantities_the_rule_uses():
    rule = make_rule(recomputation_tie_band={"cost": 1.0})
    with pytest.raises(CascadeAdmissionError, match="recomputation_tie_band names"):
        admit(make_cascade(rule))
    with pytest.raises(CascadePromotionError, match="recomputation_tie_band names"):
        promote(rule, [row("a", 1.0)])


def test_promotion_requires_a_separate_recomputation():
    rule, source = make_rule(), make_set([row("a", 1.0)])
    neither = {"recomputed_set": None, "recomputation_attempt_id": None}
    with pytest.raises(CascadePromotionError, match="recomputation_required: 1 sampled"):
        promote(rule, source, **neither)
    for name in neither:
        with pytest.raises(CascadePromotionError, match="must be given together"):
            promote(rule, source, **{name: None})
    with pytest.raises(CascadePromotionError, match="separate attempt"):
        promote(rule, source, recomputation_attempt_id="attempt-1")
    # Nothing to recompute, so nothing is required.
    empty = promote(rule, [], **neither).record
    assert empty.recomputation_sampled_count == 0
    assert empty.recomputation_set_digest is None
    check_record(empty, rule)
    with pytest.raises(CascadePromotionError, match="nothing to recompute"):
        promote(rule, [], recomputed_set=make_set([]), recomputation_attempt_id="recompute-1")


def test_record_binds_the_recomputation():
    rule, source = make_rule(), make_set(audit_rows())
    fields = evidence(rule, source)
    record = promote(rule, source).record
    sample = sample_for(rule, source)
    assert sample.promotion_id == record.promotion_id
    assert record.recomputation_sample_digest == recomputation_sample_digest(sample)
    assert record.recomputation_sampled_count == len(sample.candidate_ids)
    assert record.recomputation_set_digest == fields["recomputed_set"].content_digest
    assert record.recomputation_attempt_id == "recompute-1"


@pytest.mark.parametrize(
    ("tolerance", "repeated", "agrees"),
    [
        (0.0, 0.3, True),
        (0.0, 0.30000000000000004, False),
        (0.1, 0.4, True),
        (0.1, 0.2, True),
        (0.1, 0.41, False),
    ],
)
def test_values_must_repeat_within_the_declared_tolerance(tolerance, repeated, agrees):
    low = level(estimates=[QuantitySpec(quantity="score", unit="eV", replay_tolerance=tolerance)])
    rule, source = make_rule(), make_set([row("a", 0.3)])
    recomputed = rerun(source, [row("a", repeated)])
    if agrees:
        result = promote(rule, source, low=low, recomputed_set=recomputed)
        # The original is promoted as it was; the two runs are never averaged.
        assert result.record.input_set_digest == source.content_digest
        return
    with pytest.raises(CandidateSetDisputedError, match="candidate_set_disputed: 1 of 1") as caught:
        promote(rule, source, low=low, recomputed_set=recomputed)
    assert caught.value.code == "candidate_set_disputed"
    assert caught.value.disputed_candidate_ids == ("a",)


@pytest.mark.parametrize("original", ALL_CANDIDATE_OUTCOMES)
@pytest.mark.parametrize("repeated", ALL_CANDIDATE_OUTCOMES)
def test_changed_outcomes_are_disputed(original, repeated):
    rule = make_rule(audit_fraction=1.0)

    def made(outcome):
        return make_set([row("a", 1.0 if outcome == "evaluated" else None, outcome=outcome)])

    if original == repeated or {original, repeated} == set(UNINFORMATIVE):
        promote(rule, made(original), recomputed_set=made(repeated))
    else:
        with pytest.raises(CandidateSetDisputedError, match=f"from '{original}' to '{repeated}'"):
            promote(rule, made(original), recomputed_set=made(repeated))


def test_missing_and_partial_recomputations_are_disputed():
    rule, source = make_rule(), make_set([row("a", 1.0, 2.0)])
    with pytest.raises(CandidateSetDisputedError, match="'a' has no recomputed row"):
        promote(rule, source, recomputed_set=rerun(source, []))
    with pytest.raises(CandidateSetDisputedError, match="'cost' in only one"):
        promote(rule, source, recomputed_set=rerun(source, [row("a", 1.0)]))
    wrong = row("a", 1.0, 2.0)
    wrong.estimates["cost"].unit = "h"
    with pytest.raises(CandidateSetDisputedError, match="changed the unit of 'cost'"):
        promote(rule, source, recomputed_set=rerun(source, [wrong]))


def test_recomputed_set_must_be_intact_and_match_the_sample():
    rule, source = make_rule(quota=1), make_set([row(name, float(ord(name))) for name in "abcdef"])
    sample = sample_for(rule, source)
    assert sample.candidate_ids == ("e", "f")
    honest = subset(source, sample.candidate_ids)
    verify_recomputation(level(), sent_for(source), source, sample, honest)

    def swap(item):
        item.content_digest = sha("other")

    cases = [
        (subset(source, "aef"), CascadePromotionError, "outside the sample, including 'a'"),
        (subset(source, "ef", swap), CandidateIdentityError, "different content_digest"),
        (rerun(source, [row("rogue", 1.0)]), CandidateIdentityError, "never sent: 'rogue'"),
        # The second attempt answers the sent set, not the first attempt's results.
        (
            make_set(honest.rows, parent_set_digest=source.content_digest),
            CandidateIdentityError,
            "parent_set_digest",
        ),
        (make_set([], stage_key="refine"), CascadePromotionError, "in stage 'refine'"),
        (make_set([], level_id="high"), CascadePromotionError, "is for level 'high'"),
        (
            honest.model_copy(update={"content_digest": sha("other")}),
            CandidateSetVerificationError,
            "content_digest mismatch",
        ),
    ]
    for recomputed, error, message in cases:
        with pytest.raises(error, match=message):
            promote(rule, source, recomputed_set=recomputed)
    other = make_set([row("e", 1.0)])
    for sent, inputs in ((sent_for(source), other), (sent_for(other), source)):
        with pytest.raises(CascadePromotionError, match="different input or sent set"):
            verify_recomputation(level(), sent, inputs, sample, honest)


# Stage output


def test_stage_output_digest_is_bound_to_the_input_set():
    rule, source = make_rule(), make_set([row("a", 1.0)])
    artifact = hashlib.sha256(serialize_candidate_set(source)).hexdigest()
    for digest in (source.content_digest, artifact):
        record = promote(rule, source, promoting_stage_output_digest=digest).record
        assert record.promoting_stage_output_digest == digest
        assert record.stage_output_is_candidate_set is True
    with pytest.raises(CascadePromotionError, match="does not match the input set"):
        promote(rule, source, promoting_stage_output_digest=sha("other"))

    bundle = {
        "promoting_stage_output_digest": sha("bundle"),
        "stage_output_is_candidate_set": False,
    }
    record = promote(rule, source, **bundle).record
    assert record.promoting_stage_output_digest == sha("bundle")
    assert record.stage_output_is_candidate_set is False
    assert record.promotion_id == promote(rule, source).record.promotion_id


@pytest.mark.parametrize("digest", ["", "A" * 64, "a" * 63, "a" * 64 + "\n", None, b"a" * 64])
def test_malformed_stage_output_digests_are_refused(digest):
    with pytest.raises(CascadePromotionError, match="lowercase SHA-256"):
        promote(
            make_rule(),
            [row("a", 1.0)],
            promoting_stage_output_digest=digest,
            stage_output_is_candidate_set=False,
        )


def test_stage_output_digest_is_required():
    rule, source = make_rule(), make_set([row("a", 1.0)])
    fields = evidence(rule, source)
    del fields["promoting_stage_output_digest"]
    with pytest.raises(TypeError, match="promoting_stage_output_digest"):
        execute_promotion(make_cascade(rule), rule, source, **fields)


# Golden vectors


def golden_promotion():
    """Exercise every seeded choice and several awkward decimals."""
    rule = make_rule(
        "diverse_top_k",
        quota=4,
        tie_break="seeded_random",
        constraints=[bound("cost", "le", 1e-07)],
        audit_fraction=0.07,
        audit_min_candidates=2,
        seed=-7,
        max_unevaluated_fraction=0.25,
        recomputation_tie_band={"score": 0.1},
    )
    rows = [
        *(row(f"c{n:02d}", n % 5 * 0.1, n * 1e-09, family="xyz"[n % 3]) for n in range(20)),
        row("big", 1e22, 0.0, parent_id="caf\u00e9"),
        *(row(f"bad-{outcome}", outcome=outcome) for outcome in REJECTED),
        *(row(f"none-{outcome}", outcome=outcome) for outcome in UNINFORMATIVE),
    ]
    return rule, make_set(rows)


def golden_pareto_promotion():
    """Pin the crowding order, which is computed in floating point."""
    rule = make_rule(
        "pareto_rank",
        quota=7,
        audit_fraction=0.1,
        recomputation_tie_band={"cost": 0.01},
    )
    rows = [
        # Multiplying by five keeps the crowding order apart from the id order.
        row(f"c{n:02d}", math.sqrt(n * 5 % 9 + 1) / 3, n * 5 % 9 * 0.1 + n // 9 * 0.03)
        for n in range(24)
    ]
    return rule, make_set(rows)


GOLDEN = {
    "diverse": {
        "commitment": "5045c196abb84cef627c65477e8169c6e0254e9cfbb5d0095505fe5bd8e84153",
        "sent_set": "361774361dbfaf39258c72b8576571e6ffa9993a14a1282fdec0042b52e27bff",
        "candidate_set": "ae810d876deec3208c064328121b2adf420d5106e3f8092cab96fadc683ae594",
        "artifact": "ad096751e33f1e648cea55e1c30d5f7ffcd63e460fc38a005ab3fc1eb59b673b",
        "rule": "43650a5385e443b89adde239c09fd8ff39baaa65bcabdf447c32db5bead22044",
        "cascade": "9da26e46794ba0f08116fa5528e77050e3b9f1e97f295761804cc1b5a4c571f0",
        "sample": "16c625e3bbf1217f9d608520af78d7d6dcac0e3c0e16733016a9b8960cb9ea68",
        "recomputed_set": "a976ea304200e6a5e807aba38a446532f7c7322720987c24866252797dcf0b11",
        "promoted_set": "75f442e8613ee6f4ec775aba1bccb187ba9b98ff8942768c77d17fa97bdda48d",
        "record": "f8d753fec4d780379dde690ec54a4d4fbe4f3c7a0b115b41a1f493d1c0653a09",
        "primary": "big c04 c14 c09",
        "audit": "c15 c19",
        "recomputed": (
            "bad-out_of_domain c03 c04 c08 c09 c13 c14 c18 c19 "
            "none-infrastructure_failed none-not_evaluated"
        ),
    },
    "pareto": {
        "commitment": "1925a81cdc4a8089cb7bdf962357ed4a9d94a4d8a562b77621af187f24f67f5f",
        "sent_set": "b3590bfcc05f24928aaa9bd31ef47ba7251f5985cd00844eaaed455c76c45d11",
        "candidate_set": "4a76d409e9097766547f5469f862790e08c9cd13a6abf16177488c122a75fd7d",
        "artifact": "1a359754777032ddcb0d80a6b64c29ff4ed544a0dd104a265a33cbe6c5b84946",
        "rule": "ca0b606b416cd028576a80f2bcf6993714f6909abcf271df63082147d80232f2",
        "cascade": "1257bf120b7b38730577ae0499b77e8b561d8a9f146f674e076776ce23efbc64",
        "sample": "7151a1d4e9ca0e5aab1c610f5110b50cb50a2921e31f637563a0cc259bc6303c",
        "recomputed_set": "5c9559e6c37dce9825ffcb5fe18cb060d70633fc6b220fdea5fe8dba5b1d6cf3",
        "promoted_set": "db88b711442807ecd7aa5029129965b39dcff6da15e987a04c551fa2d80bb9f1",
        "record": "bef3fcbe78f79c3701cfaab95394b8d4f25f3c750aa82624a9fd9d5b9d94512d",
        "primary": "c00 c07 c02 c04 c06 c08 c01",
        "audit": "c13 c15",
        "recomputed": "c01 c03 c04 c05 c06 c08 c13",
    },
}


@pytest.mark.parametrize("name", ["diverse", "pareto"])
def test_golden_vectors_pin_every_digest_and_draw(name):
    """A change here breaks the replay of stored promotions, whatever the Python version."""
    rule, source = {"diverse": golden_promotion, "pareto": golden_pareto_promotion}[name]()
    fields = evidence(rule, source)
    result = replay(rule, serialize_candidate_set(source), fields)
    assert {
        "commitment": commit(rule),
        "sent_set": sent_for(source).content_digest,
        "candidate_set": source.content_digest,
        "artifact": hashlib.sha256(serialize_candidate_set(source)).hexdigest(),
        "rule": rule_digest(rule),
        "cascade": cascade_digest(make_cascade(rule)),
        "sample": result.record.recomputation_sample_digest,
        "recomputed_set": result.record.recomputation_set_digest,
        "promoted_set": result.promoted_set.content_digest,
        "record": result.record.record_digest,
        "primary": " ".join(result.primary_candidate_ids),
        "audit": " ".join(result.audit_candidate_ids),
        "recomputed": " ".join(item.candidate_id for item in fields["recomputed_set"].rows),
    } == GOLDEN[name]


# Randomized properties


@pytest.mark.parametrize("seed", range(50))
def test_random_promotions_hold_every_invariant(seed):
    rng = random.Random(seed)
    # Cycling through methods guarantees that each one gets ten scenarios.
    method = METHODS[seed % len(METHODS)]
    rows = []
    for index in range(rng.randint(0, 60)):
        outcome = rng.choice(("evaluated",) * 6 + ALL_CANDIDATE_OUTCOMES)
        # Coarse values create ties. Some failed rows keep a tempting stale estimate.
        has_values = outcome == "evaluated" or rng.random() < 0.3
        rows.append(
            row(
                f"c{index:03d}",
                float(rng.randint(-3, 5)) if has_values else None,
                float(rng.randint(0, 5)) if has_values else None,
                outcome=outcome,
                family=rng.choice(("a", "b", "c", None)),
            )
        )
    quota = rng.randint(1, 12)
    unit_cost = rng.randint(0, 9)
    audit_fraction = rng.choice((0.0, 0.05, 0.5, 1.0))
    audit_minimum = rng.randint(0, 3)
    reserved = quota + (max(1, audit_minimum) if audit_fraction else 0)
    high = level(
        "high",
        1,
        "refine",
        unit_cost_cents=unit_cost,
        max_candidates=reserved + rng.randint(0, 6),
        max_cents=reserved * unit_cost + rng.randint(0, 40),
    )
    constraints = [bound("score", "ge", float(rng.randint(-3, 2)))]
    rule = make_rule(
        method,
        quota=quota,
        constraints=constraints if method == "threshold" or rng.random() < 0.5 else [],
        tie_break=rng.choice(TIE_BREAKS),
        audit_fraction=audit_fraction,
        audit_min_candidates=audit_minimum,
        seed=rng.randint(-1000, 1000),
    )
    cascade = make_cascade(rule, high=high)
    admit(cascade)

    outcomes = {item.candidate_id: item.outcome for item in rows}
    eligible = [
        item.candidate_id
        for item in rows
        if item.outcome == "evaluated"
        and all(item.estimates["score"].value >= bar.threshold for bar in rule.constraints)
    ]
    proposed = None
    if method == "external_proposal":
        proposed = rng.sample(eligible, min(quota, len(eligible)))
    source = make_set(rows)
    context = evidence(rule, source, high=high, external_proposed_ids=proposed)
    result = execute_promotion(cascade, rule, source, **context)

    # Replay from shuffled rows and from stored bytes is byte-for-byte identical.
    rng.shuffle(rows)
    shuffled = source.model_copy(update={"rows": rows})
    replays = (
        execute_promotion(cascade, rule, shuffled, **context),
        replay(rule, serialize_candidate_set(source), context, high=high),
    )
    for repeated in replays:
        assert repeated.record.output_set_digest == result.record.output_set_digest
        assert repeated.record.record_digest == result.record.record_digest
        assert canonical_json_bytes(repeated.model_dump(mode="json")) == canonical_json_bytes(
            result.model_dump(mode="json")
        )

    # Selection fills the quota whenever enough candidates qualify, and only from those.
    primary, audit = result.primary_candidate_ids, result.audit_candidate_ids
    assert set(primary) <= set(eligible)
    assert len(primary) == min(quota, len(eligible))
    assert not set(primary) & set(audit)

    # An enabled audit arm is empty only when nothing was passed over, or nothing informative.
    informative = {key for key, outcome in outcomes.items() if outcome not in UNINFORMATIVE}
    assert bool(audit) == bool(audit_fraction and informative - set(primary))
    assert len(audit) <= result.record.requested_audit_count
    check_record(result.record, rule, high=high)

    # Caps hold and all money is accounted for.
    promoted = result.promoted_set.rows
    assert len(promoted) == len(primary) + len(audit) <= high.max_candidates
    assert result.spent_cents == len(promoted) * unit_cost <= high.max_cents
    assert result.spent_cents + result.unspent_cents == high.max_cents

    # Every input is counted once, under its own outcome.
    record = result.record
    counts = Counter(outcomes.values())
    assert record.counts_by_outcome == {name: counts[name] for name in ALL_CANDIDATE_OUTCOMES}
    assert record.scientific_rejections_count == sum(counts[name] for name in REJECTED)
    assert record.infrastructure_failed_count == counts["infrastructure_failed"]
    assert record.missing_input_count == 0
    assert set(result.requeued_candidate_ids) == outcomes.keys() - informative
    assert record.unevaluated_count == len(result.requeued_candidate_ids)

    # Uninformative rows are never promoted, and nothing carries estimates forward.
    assert {outcomes[item.candidate_id] for item in promoted}.isdisjoint(UNINFORMATIVE)
    assert {item.candidate_id for item in promoted if item.is_audit_arm} == set(audit)
    assert all(item.outcome == "not_evaluated" and not item.estimates for item in promoted)
    assert result.promoted_set.parent_set_digest == source.content_digest
    verify_candidate_set(result.promoted_set)
