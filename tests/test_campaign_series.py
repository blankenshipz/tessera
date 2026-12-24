"""Adaptive series envelope, calibration fallback, stopping and accounting contracts."""

import ast
import inspect
import itertools
import math
import random
from dataclasses import FrozenInstanceError, replace

import pytest

from tessera_control import campaign_series, digest_values
from tessera_control.campaign_series import (
    AcquisitionConfig,
    AcquisitionProposal,
    AttemptAccounting,
    CampaignSeriesSpec,
    CampaignSeriesValidationError,
    CandidateProposal,
    ExternalOracleLink,
    FallbackReason,
    HistoryFlagCode,
    ObjectiveDirection,
    ParameterBound,
    ParameterKind,
    SearchSpaceSpec,
    SeriesLimits,
    SeriesRound,
    StoppingPolicy,
    StopReason,
    evaluate_series_stopping,
    proposal_wave_request,
    require_valid_proposal,
    required_fallback_reason,
    validate_acquisition_proposal,
)
from tessera_control.campaign_wave import MAX_WAVE_VARIANTS, expand_wave
from tessera_control.digest_values import DigestValueError, contract_digest, decimal_string
from tessera_control.external_oracles import OracleSettlementArtifact

ADAPTIVE_CODE = "a" * 64
FALLBACK_CODE = "b" * 64
OBJECTIVES = "c" * 64
VISIBLE = "d" * 64
HIDDEN = "e" * 64
GOOD_PARAMETERS = {"rate": 0.5, "depth": 4, "solver": "fast"}


def make_spec(*, limits=None, stopping=None, acquisition=None, **changes):
    """Build a permissive series; each test tightens only the rule it exercises."""
    values = {
        "series_id": "series-1",
        "objective_name": "score",
        "objective_direction": ObjectiveDirection.MAXIMIZE,
        "search_space": SearchSpaceSpec(
            parameters=(
                ParameterBound("rate", ParameterKind.CONTINUOUS, 0.0, 1.0),
                ParameterBound("depth", ParameterKind.INTEGER, 1, 8),
                ParameterBound(
                    "solver", ParameterKind.CATEGORICAL, allowed_values=("fast", "exact", 1)
                ),
                ParameterBound("note", ParameterKind.INTEGER, 0, 3, required=False),
            ),
            candidate_source="declared-grid",
            allowed_oracle_levels=("screen", "simulate"),
        ),
        "acquisition": AcquisitionConfig(
            **{
                "method_id": "adaptive",
                "code_digest": ADAPTIVE_CODE,
                "objective_set_digest": OBJECTIVES,
                "exploration_setting": 0.1,
                "uncertainty_calibrated": True,
                "min_calibration_coverage": 0.8,
                "fallback_method_id": "space-filling",
                "fallback_code_digest": FALLBACK_CODE,
                **(acquisition or {}),
            }
        ),
        "limits": SeriesLimits(
            **{
                "max_rounds": 10,
                "max_candidates_per_round": 3,
                "max_spend_cents_per_round": 400,
                "max_total_spend_cents": 1000,
                "max_wall_clock_seconds": 1000,
                **(limits or {}),
            }
        ),
        "stopping": StoppingPolicy(
            **{"patience_rounds": 10, "min_improvement_delta": 0.1, **(stopping or {})}
        ),
    }
    return CampaignSeriesSpec(**{**values, **changes})


def make_candidate(candidate_id="candidate-1", *, cost=100, level="screen", **parameters):
    return CandidateProposal(candidate_id, {**GOOD_PARAMETERS, **parameters}, level, cost)


def make_proposal(**changes):
    values = {
        "proposal_id": "proposal-1",
        "series_id": "series-1",
        "round_index": 0,
        "acquisition_method_id": "adaptive",
        "acquisition_code_digest": ADAPTIVE_CODE,
        "input_visible_digests": (),
        "candidates": (make_candidate(),),
        "proposed_at_epoch_s": 1_700_000_000,
    }
    return AcquisitionProposal(**{**values, **changes})


def make_fallback_proposal(**changes):
    return make_proposal(
        **{
            "acquisition_method_id": "space-filling",
            "acquisition_code_digest": FALLBACK_CODE,
            **changes,
        }
    )


def make_round(index=0, **changes):
    values = {
        "round_index": index,
        "proposal_digest": f"{index + 1:064x}",
        "experiments_locked": 1,
        "campaigns_run": 1,
        "candidates_considered": 1,
        "spend_cents": 0,
        "wall_clock_seconds": 0,
        "best_metric_value": None,
        "calibration_coverage": 0.9,
        "used_fallback_acquisition": False,
        "settled_at_epoch_s": 1_700_000_000 + index,
        "best_metric_level": None if changes.get("best_metric_value") is None else "screen",
    }
    return SeriesRound(**{**values, **changes})


def rounds_with_metrics(*metrics):
    return tuple(make_round(i, best_metric_value=metric) for i, metric in enumerate(metrics))


def stop_reasons(spec, rounds=(), elapsed=0):
    decision = evaluate_series_stopping(spec, rounds, elapsed_wall_clock_seconds=elapsed)
    assert decision.should_stop is bool(decision.reasons)
    return decision.reasons


FIRST_ROUND = {
    "settled_rounds": (),
    "elapsed_wall_clock_seconds": 0,
    "outstanding_request_digests": (),
    "oracle_level_min_cost_cents": None,
}
"""The facts production callers must always supply."""


def validate(spec, proposal, **context):
    return validate_acquisition_proposal(spec, proposal, **{**FIRST_ROUND, **context})


def require(spec, proposal, **context):
    return require_valid_proposal(spec, proposal, **{**FIRST_ROUND, **context})


def history_flags(spec, rounds):
    decision = evaluate_series_stopping(spec, rounds, elapsed_wall_clock_seconds=0)
    return [(flag.code, flag.round_index) for flag in decision.history_flags]


def refusal_codes(proposal, spec=None, **context):
    result = validate(spec or make_spec(), proposal, **context)
    assert not result.valid
    assert result.proposal_digest is None
    return result.reason_codes


# --- Canonical digests ---------------------------------------------------------------


def test_series_digest_is_deterministic_and_ignores_declaration_order():
    spec = make_spec()
    space = spec.search_space
    shuffled = replace(
        spec,
        search_space=replace(
            space,
            parameters=tuple(reversed(space.parameters)),
            allowed_oracle_levels=tuple(reversed(space.allowed_oracle_levels)),
        ),
    )
    assert spec.canonical_digest() == make_spec().canonical_digest() == spec.plan_digest
    assert shuffled.canonical_digest() == spec.canonical_digest()
    assert len(spec.plan_digest) == 64


def test_series_digest_normalizes_equivalent_values():
    def with_bound(minimum, maximum):
        bound = ParameterBound("rate", "continuous", minimum, maximum)
        return make_spec(search_space=SearchSpaceSpec((bound,), "grid", ("screen",)))

    assert with_bound(0, 1).plan_digest == with_bound(0.0, 1.0).plan_digest
    omitted = make_spec(acquisition={"fallback_code_digest": None})
    explicit = make_spec(acquisition={"fallback_code_digest": ADAPTIVE_CODE})
    assert omitted.plan_digest == explicit.plan_digest


@pytest.mark.parametrize(
    "changes",
    [
        {"series_id": "series-2"},
        {"objective_name": "loss"},
        {"objective_direction": "minimize"},
        {"acquisition": {"method_id": "other"}},
        {"acquisition": {"code_digest": HIDDEN}},
        {"acquisition": {"objective_set_digest": HIDDEN}},
        {"acquisition": {"exploration_setting": 0.2}},
        {"acquisition": {"uncertainty_calibrated": False}},
        {"acquisition": {"min_calibration_coverage": 0.81}},
        {"acquisition": {"fallback_method_id": "random"}},
        {"acquisition": {"fallback_code_digest": HIDDEN}},
        {"limits": {"max_rounds": 11}},
        {"limits": {"max_candidates_per_round": 4}},
        {"limits": {"max_spend_cents_per_round": 401}},
        {"limits": {"max_total_spend_cents": 1001}},
        {"limits": {"max_wall_clock_seconds": 1001}},
        {"stopping": {"patience_rounds": 11}},
        {"stopping": {"min_improvement_delta": 0.11}},
        {"stopping": {"target_metric_value": 0.9}},
        {"stopping": {"stop_on_calibration_failure": False}},
    ],
    ids=str,
)
def test_series_digest_changes_with_every_envelope_field(changes):
    assert make_spec(**changes).plan_digest != make_spec().plan_digest


@pytest.mark.parametrize(
    ("index", "changes"),
    [
        (0, {"name": "pace"}),
        (0, {"minimum": 0.1}),
        (0, {"maximum": 0.9}),
        (0, {"required": False}),
        (1, {"kind": ParameterKind.CONTINUOUS}),
        (2, {"allowed_values": ("fast", "exact", True)}),
    ],
)
def test_series_digest_changes_with_every_parameter_field(index, changes):
    spec = make_spec()
    parameters = list(spec.search_space.parameters)
    parameters[index] = replace(parameters[index], **changes)
    changed = replace(spec, search_space=replace(spec.search_space, parameters=tuple(parameters)))
    assert changed.plan_digest != spec.plan_digest


@pytest.mark.parametrize(
    "changes", [{"candidate_source": "other"}, {"allowed_oracle_levels": ("screen",)}]
)
def test_series_digest_changes_with_search_space_source_and_levels(changes):
    spec = make_spec()
    changed = replace(spec, search_space=replace(spec.search_space, **changes))
    assert changed.plan_digest != spec.plan_digest


@pytest.mark.parametrize(
    "changes",
    [
        {"proposal_id": "proposal-2"},
        {"series_id": "series-2"},
        {"round_index": 1},
        {"acquisition_method_id": "other"},
        {"acquisition_code_digest": HIDDEN},
        {"input_visible_digests": (VISIBLE,)},
        {"candidates": (make_candidate(rate=0.6),)},
        {"candidates": (make_candidate(cost=101),)},
        {"candidates": (make_candidate(level="simulate"),)},
        {"proposed_at_epoch_s": 1},
    ],
    ids=str,
)
def test_proposal_digest_changes_with_every_field(changes):
    assert make_proposal().proposal_digest() == make_proposal().proposal_digest()
    assert make_proposal(**changes).proposal_digest() != make_proposal().proposal_digest()


@pytest.mark.parametrize(
    ("value", "code"),
    [(math.nan, "non_finite_parameter"), (object(), "invalid_parameter_type")],
)
def test_proposal_without_canonical_form_cannot_be_digested(value, code):
    with pytest.raises(CampaignSeriesValidationError) as error:
        make_proposal(candidates=(make_candidate(rate=value),)).proposal_digest()
    assert error.value.code == code


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
@pytest.mark.parametrize("wrap", [lambda v: [v], lambda v: {"a": ({"b": v},)}])
def test_nested_non_finite_values_cannot_be_digested(value, wrap):
    with pytest.raises(CampaignSeriesValidationError) as error:
        make_proposal(candidates=(make_candidate(rate=wrap(value)),)).proposal_digest()
    assert error.value.code == "non_finite_parameter"


@pytest.mark.parametrize(
    "key", [1, 1.5, True, None, 10**5000], ids=["int", "float", "bool", "none", "huge"]
)
def test_non_string_parameter_keys_are_rejected_at_every_depth(key):
    top_level = CandidateProposal("candidate-1", {**GOOD_PARAMETERS, key: 1}, "screen", 1)
    nested = make_candidate(rate=[{key: 1}])
    for candidate in (top_level, nested):
        with pytest.raises(CampaignSeriesValidationError) as error:
            make_proposal(candidates=(candidate,)).proposal_digest()
        assert error.value.code == "non_string_parameter_name"
    assert refusal_codes(make_proposal(candidates=(top_level,))) == ("non_string_parameter_name",)


@pytest.mark.parametrize("wrap", [lambda v: v, lambda v: [v], lambda v: {"a": {"b": v}}])
def test_negative_zero_has_the_same_proposal_digest_as_zero(wrap):
    negative, positive = (
        make_proposal(candidates=(make_candidate(rate=wrap(zero)),)) for zero in (-0.0, 0.0)
    )
    assert negative.proposal_digest() == positive.proposal_digest()


def test_negative_zero_has_the_same_series_digest_as_zero():
    def digest(zero):
        bound = ParameterBound("rate", ParameterKind.CONTINUOUS, zero, 1.0)
        return make_spec(
            search_space=SearchSpaceSpec((bound,), "grid", ("screen",)),
            acquisition={"exploration_setting": zero},
            stopping={"min_improvement_delta": zero, "target_metric_value": zero},
        ).plan_digest

    assert digest(-0.0) == digest(0.0)


def test_values_json_cannot_write_raise_a_typed_error():
    huge = make_proposal(candidates=(make_candidate(depth=10**5000),))
    nested = []
    for _ in range(100_000):
        nested = [nested]
    deep = make_proposal(candidates=(make_candidate(rate=nested),))
    for proposal in (huge, deep):
        with pytest.raises(CampaignSeriesValidationError) as error:
            proposal.proposal_digest()
        assert error.value.code == "invalid_parameter_type"
    with pytest.raises(CampaignSeriesValidationError) as error:
        _ = make_spec(limits={"max_rounds": 10**5000}).plan_digest
    assert error.value.code == "invalid_canonical_value"


# --- Contract construction -----------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "arguments", "code"),
    [
        ("unknown", {"minimum": 0, "maximum": 1}, "invalid_parameter_kind"),
        ("continuous", {"minimum": 1.0, "maximum": 0.0}, "invalid_parameter_bound"),
        ("continuous", {"minimum": 0.0}, "invalid_number"),
        ("continuous", {"minimum": 0.0, "maximum": math.inf}, "invalid_number"),
        ("continuous", {"minimum": math.nan, "maximum": 1.0}, "invalid_number"),
        ("continuous", {"minimum": False, "maximum": 1.0}, "invalid_number"),
        ("integer", {"minimum": 0.0, "maximum": 1}, "invalid_parameter_bound"),
        ("integer", {"minimum": False, "maximum": True}, "invalid_parameter_bound"),
        (
            "integer",
            {"minimum": 0, "maximum": 1, "allowed_values": (1,)},
            "invalid_parameter_bound",
        ),
        ("categorical", {}, "invalid_parameter_bound"),
        ("categorical", {"allowed_values": ("a", "a")}, "invalid_parameter_bound"),
        ("categorical", {"allowed_values": (1.5,)}, "invalid_parameter_bound"),
        ("categorical", {"allowed_values": ("a",), "minimum": 0}, "invalid_parameter_bound"),
    ],
)
def test_malformed_parameter_bounds_are_rejected(kind, arguments, code):
    with pytest.raises(CampaignSeriesValidationError) as error:
        ParameterBound("rate", kind, **arguments)
    assert error.value.code == code


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"limits": {"max_rounds": 0}}, "invalid_integer"),
        ({"limits": {"max_rounds": True}}, "invalid_integer"),
        ({"limits": {"max_spend_cents_per_round": 1001}}, "invalid_limits"),
        ({"stopping": {"patience_rounds": 0}}, "invalid_integer"),
        ({"stopping": {"min_improvement_delta": -0.1}}, "invalid_number"),
        ({"stopping": {"target_metric_value": math.nan}}, "invalid_number"),
        ({"acquisition": {"min_calibration_coverage": 0.0}}, "invalid_coverage"),
        ({"acquisition": {"min_calibration_coverage": 1.01}}, "invalid_coverage"),
        ({"acquisition": {"fallback_method_id": "adaptive"}}, "invalid_fallback_method"),
        ({"acquisition": {"code_digest": "A" * 64}}, "invalid_digest"),
        ({"objective_direction": "sideways"}, "invalid_objective_direction"),
        ({"series_id": " padded "}, "invalid_text"),
    ],
    ids=str,
)
def test_malformed_series_envelope_is_rejected(changes, code):
    with pytest.raises(CampaignSeriesValidationError) as error:
        make_spec(**changes)
    assert error.value.code == code


def test_search_space_needs_unique_parameters_and_levels():
    bound = ParameterBound("rate", ParameterKind.CONTINUOUS, 0, 1)
    for parameters, levels in (
        ((), ("screen",)),
        ((bound, bound), ("screen",)),
        ((bound,), ()),
        ((bound,), ("screen", "screen")),
    ):
        with pytest.raises(CampaignSeriesValidationError) as error:
            SearchSpaceSpec(parameters, "grid", levels)
        assert error.value.code == "invalid_search_space"


def test_locked_values_cannot_be_changed_after_construction():
    parameters = dict(GOOD_PARAMETERS)
    candidate = CandidateProposal("candidate-1", parameters, "screen", 1)
    parameters["rate"] = 99.0
    assert candidate.parameters["rate"] == 0.5
    with pytest.raises(TypeError):
        candidate.parameters["rate"] = 99.0
    with pytest.raises(FrozenInstanceError):
        make_spec().series_id = "other"


# --- Proposal validation -------------------------------------------------------------


def test_valid_proposal_is_accepted_with_its_digest_and_cost():
    proposal = make_proposal(
        input_visible_digests=(VISIBLE,),
        candidates=(
            make_candidate("one", cost=150),
            make_candidate("two", cost=250, level="simulate", solver=1, note=0),
        ),
    )
    result = require(make_spec(), proposal, visible_result_digests=(VISIBLE, HIDDEN))
    assert result.valid and result.issues == ()
    assert result.proposal_digest == proposal.proposal_digest()
    assert result.estimated_cost_cents == 400
    assert not result.uses_fallback_acquisition


@pytest.mark.parametrize(
    "parameters",
    [
        {"rate": 0.0, "depth": 1},
        {"rate": 1.0, "depth": 8},
        {"rate": 0},
        {"rate": 1},
        {"solver": "exact"},
        {"note": 3},
    ],
    ids=str,
)
def test_inclusive_boundaries_and_optional_parameters_are_accepted(parameters):
    proposal = make_proposal(candidates=(make_candidate(**parameters),))
    assert validate(make_spec(), proposal).valid


@pytest.mark.parametrize(
    ("name", "value", "code"),
    [
        ("undeclared", 1, "unknown_parameter"),
        ("rate", math.nextafter(1.0, 2.0), "parameter_out_of_range"),
        ("rate", -5e-324, "parameter_out_of_range"),
        ("rate", 10**400, "parameter_out_of_range"),
        ("rate", math.nan, "non_finite_parameter"),
        ("rate", math.inf, "non_finite_parameter"),
        ("rate", -math.inf, "non_finite_parameter"),
        ("rate", True, "invalid_parameter_type"),
        ("rate", "0.5", "invalid_parameter_type"),
        ("rate", None, "invalid_parameter_type"),
        ("depth", 0, "parameter_out_of_range"),
        ("depth", 9, "parameter_out_of_range"),
        ("depth", True, "invalid_parameter_type"),
        ("depth", 4.0, "invalid_parameter_type"),
        ("depth", math.nan, "invalid_parameter_type"),
        ("solver", "slow", "invalid_categorical_value"),
        ("solver", True, "invalid_categorical_value"),
        ("solver", 1.0, "invalid_categorical_value"),
        ("solver", ["fast"], "invalid_categorical_value"),
        ("note", 4, "parameter_out_of_range"),
    ],
)
def test_out_of_space_values_are_rejected_and_located(name, value, code):
    proposal = make_proposal(candidates=(make_candidate(**{name: value}),))
    result = validate(make_spec(), proposal)
    assert [(i.code, i.candidate_id, i.parameter) for i in result.issues] == [
        (code, "candidate-1", name)
    ]
    assert result.proposal_digest is None


@pytest.mark.parametrize("name", sorted(GOOD_PARAMETERS))
def test_missing_required_parameter_is_rejected(name):
    parameters = {key: value for key, value in GOOD_PARAMETERS.items() if key != name}
    candidate = CandidateProposal("candidate-1", parameters, "screen", 1)
    result = validate(make_spec(), make_proposal(candidates=(candidate,)))
    assert [(i.code, i.parameter) for i in result.issues] == [("missing_required_parameter", name)]


def test_random_candidates_are_admitted_exactly_when_inside_the_space():
    rng = random.Random(20240601)
    spec = make_spec()
    outcomes = set()
    for _ in range(500):
        rate, depth = rng.uniform(-0.5, 1.5), rng.randint(-2, 11)
        solver = rng.choice(["fast", "exact", 1, "slow", True])
        inside = (
            0 <= rate <= 1
            and 1 <= depth <= 8
            and (solver in ("fast", "exact") or type(solver) is int)
        )
        candidate = make_candidate(rate=rate, depth=depth, solver=solver)
        result = validate(spec, make_proposal(candidates=(candidate,)))
        assert result.valid is inside, (rate, depth, solver)
        outcomes.add(inside)
    assert outcomes == {True, False}


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"candidates": ()}, "no_candidates"),
        (
            {"candidates": tuple(make_candidate(f"c{i}", cost=1) for i in range(4))},
            "too_many_candidates",
        ),
        ({"candidates": (make_candidate(), make_candidate())}, "duplicate_candidate_id"),
        ({"candidates": (make_candidate(level="physical"),)}, "oracle_level_not_allowed"),
        ({"candidates": (make_candidate(cost=401),)}, "round_budget_exceeded"),
        ({"series_id": "series-2"}, "series_mismatch"),
        ({"round_index": 1, "input_visible_digests": (VISIBLE,)}, "round_index_mismatch"),
        ({"acquisition_method_id": "rogue"}, "acquisition_method_mismatch"),
        ({"acquisition_method_id": "space-filling"}, "acquisition_method_mismatch"),
        ({"acquisition_code_digest": HIDDEN}, "acquisition_code_digest_mismatch"),
        ({"acquisition_code_digest": FALLBACK_CODE}, "acquisition_code_digest_mismatch"),
        ({"input_visible_digests": (HIDDEN,)}, "input_not_visible"),
        ({"input_visible_digests": (VISIBLE, HIDDEN)}, "input_not_visible"),
        ({"input_visible_digests": (VISIBLE, VISIBLE)}, "duplicate_input_digest"),
    ],
)
def test_proposal_outside_the_envelope_is_refused_for_one_reason(changes, code):
    codes = refusal_codes(make_proposal(**changes), visible_result_digests=(VISIBLE,))
    assert codes == (code,)


def test_inputs_are_invisible_unless_the_caller_vouches_for_them():
    proposal = make_proposal(input_visible_digests=(VISIBLE,))
    assert refusal_codes(proposal) == ("input_not_visible",)


def test_candidate_count_limit_is_inclusive():
    candidates = tuple(make_candidate(f"c{i}", cost=1) for i in range(3))
    assert validate(make_spec(), make_proposal(candidates=candidates)).valid


def test_round_budget_applies_to_the_sum_of_candidates():
    pair = (make_candidate("one", cost=200), make_candidate("two", cost=201))
    assert refusal_codes(make_proposal(candidates=pair)) == ("round_budget_exceeded",)


def test_remaining_total_budget_is_inclusive_and_counts_settled_spend():
    settled = (make_round(0, spend_cents=300), make_round(1, spend_cents=400))
    context = {"settled_rounds": settled, "visible_result_digests": (VISIBLE,)}
    later = {"round_index": 2, "input_visible_digests": (VISIBLE,)}
    fits = make_proposal(**later, candidates=(make_candidate(cost=300),))
    assert validate(make_spec(), fits, **context).valid
    exceeds = make_proposal(**later, candidates=(make_candidate(cost=301),))
    assert refusal_codes(exceeds, **context) == ("total_budget_exceeded",)


def test_replayed_round_index_is_refused():
    context = {"settled_rounds": (make_round(0),), "visible_result_digests": (VISIBLE,)}
    assert refusal_codes(make_proposal(round_index=0), **context) == ("round_index_mismatch",)
    following = make_proposal(round_index=1, input_visible_digests=(VISIBLE,))
    assert validate(make_spec(), following, **context).valid


def test_round_index_beyond_the_cap_is_refused():
    proposal = make_proposal(round_index=10, input_visible_digests=(VISIBLE,))
    codes = refusal_codes(proposal, visible_result_digests=(VISIBLE,))
    assert codes == ("round_index_out_of_range", "round_index_mismatch")


def test_stopped_series_refuses_an_otherwise_valid_proposal():
    context = {"elapsed_wall_clock_seconds": 1000}
    assert refusal_codes(make_proposal(), **context) == ("series_stopped",)
    assert validate(make_spec(), make_proposal(), elapsed_wall_clock_seconds=999).valid


@pytest.mark.parametrize("check", [validate_acquisition_proposal, require_valid_proposal])
@pytest.mark.parametrize("fact", list(FIRST_ROUND))
def test_facts_that_enforce_a_cap_must_be_supplied(check, fact):
    known = {name: value for name, value in FIRST_ROUND.items() if name != fact}
    with pytest.raises(TypeError, match=fact):
        check(make_spec(), make_proposal(), **known)


def test_later_adaptive_round_must_declare_its_inputs():
    context = {"settled_rounds": (make_round(0),), "visible_result_digests": (VISIBLE,)}
    assert refusal_codes(make_proposal(round_index=1), **context) == ("adaptive_inputs_required",)
    declared = make_proposal(round_index=1, input_visible_digests=(VISIBLE,))
    assert validate(make_spec(), declared, **context).valid


def test_first_and_fallback_rounds_may_have_no_inputs():
    assert validate(make_spec(), make_proposal()).valid
    settled = (make_round(0, calibration_coverage=None),)
    fallback = make_fallback_proposal(round_index=1)
    assert validate(make_spec(), fallback, settled_rounds=settled).valid


@pytest.mark.parametrize(
    ("level", "cost", "valid"),
    [("screen", 9, False), ("screen", 10, True), ("simulate", 99, False), ("simulate", 100, True)],
)
def test_control_plane_cost_floor_prevents_under_reporting(level, cost, valid):
    floors = {"screen": 10, "simulate": 100}
    proposal = make_proposal(candidates=(make_candidate(level=level, cost=cost),))
    result = validate(make_spec(), proposal, oracle_level_min_cost_cents=floors)
    assert result.valid is valid
    assert [(i.code, i.candidate_id) for i in result.issues] == (
        [] if valid else [("estimated_cost_below_floor", "candidate-1")]
    )
    assert validate(make_spec(), proposal).valid
    if not valid:
        with pytest.raises(CampaignSeriesValidationError, match="estimated_cost_below_floor"):
            require(make_spec(), proposal, oracle_level_min_cost_cents=floors)


@pytest.mark.parametrize(
    ("floors", "code"),
    [
        ({"screen": 10}, "cost_floor_missing"),
        ({}, "cost_floor_missing"),
        ({"screen": -1, "simulate": 1}, "invalid_integer"),
        ({"screen": 1.5, "simulate": 1}, "invalid_integer"),
        ({"screen": 1, "simulate": 1, 3: 1}, "invalid_text"),
        ([("screen", 1)], "invalid_type"),
    ],
    ids=str,
)
def test_malformed_or_incomplete_cost_floors_are_rejected(floors, code):
    with pytest.raises(CampaignSeriesValidationError) as error:
        validate(make_spec(), make_proposal(), oracle_level_min_cost_cents=floors)
    assert error.value.code == code


def test_result_names_the_plan_and_cost_floors_it_used():
    spec, proposal = make_spec(), make_proposal()
    unpriced = validate(spec, proposal)
    assert (unpriced.plan_digest, unpriced.cost_floor_digest) == (spec.plan_digest, None)
    refused = validate(spec, make_proposal(candidates=()))
    assert refused.plan_digest == spec.plan_digest
    digests = {
        validate(
            spec, proposal, oracle_level_min_cost_cents={"screen": cents, "simulate": 1}
        ).cost_floor_digest
        for cents in (1, 2)
    }
    assert len(digests) == 2 and None not in digests
    other = make_spec(limits={"max_rounds": 11})
    assert validate(other, proposal).plan_digest == other.plan_digest != spec.plan_digest
    decision = evaluate_series_stopping(spec, (), elapsed_wall_clock_seconds=0)
    assert decision.plan_digest == spec.plan_digest


def test_every_problem_is_reported_together():
    proposal = make_proposal(
        series_id="series-2",
        candidates=(
            make_candidate("one", rate=2.0, depth=True, rogue=1),
            make_candidate("two", cost=900, solver="slow"),
        ),
    )
    with pytest.raises(CampaignSeriesValidationError) as error:
        require(make_spec(), proposal)
    assert error.value.code == "series_mismatch"
    assert set(error.value.reason_codes) == {
        "series_mismatch",
        "unknown_parameter",
        "invalid_parameter_type",
        "parameter_out_of_range",
        "invalid_categorical_value",
        "round_budget_exceeded",
    }
    assert {issue.candidate_id for issue in error.value.issues} == {None, "one", "two"}


# --- Calibration fallback ------------------------------------------------------------


@pytest.mark.parametrize(
    ("initially_calibrated", "coverages", "reason"),
    [
        (True, (), None),
        (False, (), FallbackReason.CALIBRATION_NOT_ESTABLISHED),
        (True, (None,), FallbackReason.CALIBRATION_NOT_MEASURED),
        (True, (math.nextafter(0.8, 0),), FallbackReason.CALIBRATION_BELOW_MINIMUM),
        (True, (0.0,), FallbackReason.CALIBRATION_BELOW_MINIMUM),
        (True, (0.8,), None),
        (False, (0.8,), None),
        (True, (0.95, None), FallbackReason.CALIBRATION_NOT_MEASURED),
        (True, (0.95, 0.5), FallbackReason.CALIBRATION_BELOW_MINIMUM),
        (True, (0.5, 0.95), None),
    ],
)
def test_calibration_evidence_selects_the_only_admissible_method(
    initially_calibrated, coverages, reason
):
    spec = make_spec(
        acquisition={"uncertainty_calibrated": initially_calibrated},
        stopping={"stop_on_calibration_failure": False},
    )
    settled = tuple(make_round(i, calibration_coverage=c) for i, c in enumerate(coverages))
    assert required_fallback_reason(spec, settled) is reason

    index = len(settled)
    adaptive = validate(
        spec,
        make_proposal(round_index=index, input_visible_digests=(VISIBLE,)),
        settled_rounds=settled,
        visible_result_digests=(VISIBLE,),
    )
    fallback = validate(
        spec,
        make_fallback_proposal(round_index=index, input_visible_digests=(VISIBLE,)),
        settled_rounds=settled,
        visible_result_digests=(VISIBLE,),
    )
    assert adaptive.valid is (reason is None)
    assert fallback.valid is (reason is not None)
    assert adaptive.fallback_reason is fallback.fallback_reason is reason
    refused = fallback if reason is None else adaptive
    expected = "acquisition_method_mismatch" if reason is None else "fallback_acquisition_required"
    assert refused.reason_codes == (expected, "acquisition_code_digest_mismatch")


def test_fallback_label_with_adaptive_code_is_refused():
    spec = make_spec(acquisition={"uncertainty_calibrated": False})
    disguised = make_fallback_proposal(acquisition_code_digest=ADAPTIVE_CODE)
    assert refusal_codes(disguised, spec) == ("acquisition_code_digest_mismatch",)


def test_fallback_may_share_the_adaptive_code_when_locked_that_way():
    spec = make_spec(acquisition={"uncertainty_calibrated": False, "fallback_code_digest": None})
    shared = make_fallback_proposal(acquisition_code_digest=ADAPTIVE_CODE)
    assert validate(spec, shared).valid


# --- Stopping rules ------------------------------------------------------------------


def test_new_series_does_not_stop_and_reports_the_full_envelope():
    decision = evaluate_series_stopping(make_spec(), (), elapsed_wall_clock_seconds=0)
    assert not decision.should_stop
    assert decision.best_metric_value is None
    assert decision.attempt_accounting == AttemptAccounting()
    assert (
        decision.remaining_rounds,
        decision.remaining_budget_cents,
        decision.remaining_wall_clock_seconds,
    ) == (10, 1000, 1000)


@pytest.mark.parametrize(("count", "stops"), [(1, False), (2, True), (3, True)])
def test_max_rounds_boundary(count, stops):
    rounds = tuple(make_round(i) for i in range(count))
    expected = (StopReason.MAX_ROUNDS_REACHED,) if stops else ()
    assert stop_reasons(make_spec(limits={"max_rounds": 2}), rounds) == expected


@pytest.mark.parametrize(
    ("spend", "stops", "remaining"), [(999, False, 1), (1000, True, 0), (1200, True, 0)]
)
def test_total_budget_boundary_retains_overspend(spend, stops, remaining):
    rounds = (make_round(0, spend_cents=500), make_round(1, spend_cents=spend - 500))
    decision = evaluate_series_stopping(make_spec(), rounds, elapsed_wall_clock_seconds=0)
    assert decision.reasons == ((StopReason.TOTAL_BUDGET_EXHAUSTED,) if stops else ())
    assert decision.total_spend_cents == spend
    assert decision.remaining_budget_cents == remaining


@pytest.mark.parametrize(
    ("elapsed", "recorded", "stops"),
    [(999, 0, False), (1000, 0, True), (0, 499, False), (0, 500, True), (600, 400, False)],
)
def test_wall_clock_uses_the_larger_of_elapsed_and_recorded_time(elapsed, recorded, stops):
    rounds = tuple(make_round(i, wall_clock_seconds=recorded) for i in range(2))
    decision = evaluate_series_stopping(make_spec(), rounds, elapsed_wall_clock_seconds=elapsed)
    assert decision.reasons == ((StopReason.WALL_CLOCK_CAP_REACHED,) if stops else ())
    assert decision.remaining_wall_clock_seconds == 1000 - max(elapsed, 2 * recorded)


@pytest.mark.parametrize(
    ("direction", "metrics", "best", "stops"),
    [
        ("maximize", (0.4, 0.49), 0.49, False),
        ("maximize", (0.5,), 0.5, True),
        ("maximize", (0.6, 0.1), 0.6, True),
        ("maximize", (None,), None, False),
        ("minimize", (0.6, 0.51), 0.51, False),
        ("minimize", (0.5,), 0.5, True),
        ("minimize", (0.4, 0.9), 0.4, True),
        ("minimize", (None,), None, False),
    ],
)
def test_target_is_direction_aware_and_uses_the_best_round(direction, metrics, best, stops):
    spec = make_spec(objective_direction=direction, stopping={"target_metric_value": 0.5})
    decision = evaluate_series_stopping(
        spec, rounds_with_metrics(*metrics), elapsed_wall_clock_seconds=0
    )
    assert decision.best_metric_value == best
    assert decision.reasons == ((StopReason.TARGET_REACHED,) if stops else ())


@pytest.mark.parametrize(
    ("coverage", "used_fallback", "enabled", "stops"),
    [
        (0.79, False, True, True),
        (0.8, False, True, False),
        (None, False, True, False),
        (0.79, True, True, False),
        (0.79, False, False, False),
    ],
)
def test_calibration_failure_needs_a_measured_shortfall_in_an_adaptive_round(
    coverage, used_fallback, enabled, stops
):
    spec = make_spec(stopping={"stop_on_calibration_failure": enabled})
    rounds = (
        make_round(0, calibration_coverage=coverage, used_fallback_acquisition=used_fallback),
        make_round(1),
    )
    # A later passing round must not erase an earlier failure.
    assert stop_reasons(spec, rounds) == ((StopReason.CALIBRATION_FAILURE,) if stops else ())


@pytest.mark.parametrize(
    ("direction", "delta", "metrics", "stops"),
    [
        # Two rounds without sufficient improvement are needed; the first sets the reference.
        ("maximize", 0.1, (0.5, 0.5), False),
        ("maximize", 0.1, (0.5, 0.5, 0.5), True),
        # A gain of exactly the minimum counts, including 0.2 -> 0.3 despite binary rounding.
        ("maximize", 0.1, (0.2, 0.2, 0.3), False),
        ("maximize", 0.1, (0.2, 0.2, 0.2999), True),
        ("minimize", 0.1, (0.3, 0.3, 0.2), False),
        ("minimize", 0.1, (0.3, 0.3, 0.2001), True),
        # Movement in the wrong direction is never improvement.
        ("maximize", 0.1, (0.5, 0.1, 0.0), True),
        ("minimize", 0.1, (0.5, 0.9, 1.0), True),
        # Small gains accumulate against the last accepted reference.
        ("maximize", 0.1, (0.5, 0.55, 0.6), False),
        # A sufficient improvement resets the count.
        ("maximize", 0.1, (0.5, 0.5, 0.7, 0.7), False),
        ("maximize", 0.1, (0.5, 0.5, 0.7, 0.7, 0.7), True),
        # Zero delta still requires a strict improvement.
        ("maximize", 0.0, (0.5, 0.5, 0.5), True),
        ("maximize", 0.0, (0.5, 0.5, math.nextafter(0.5, 1)), False),
        # Rounds without a measurement are not improvements.
        ("maximize", 0.1, (None,), False),
        ("maximize", 0.1, (None, None), True),
        ("maximize", 0.1, (None, 0.5, None), False),
        ("maximize", 0.1, (0.5, None, None), True),
    ],
)
def test_diminishing_returns_boundaries(direction, delta, metrics, stops):
    spec = make_spec(
        objective_direction=direction,
        stopping={"patience_rounds": 2, "min_improvement_delta": delta},
    )
    expected = (StopReason.DIMINISHING_RETURNS_PATIENCE,) if stops else ()
    assert stop_reasons(spec, rounds_with_metrics(*metrics)) == expected


@pytest.mark.parametrize("patience", [1, 2, 5])
def test_patience_boundary_is_exact(patience):
    spec = make_spec(stopping={"patience_rounds": patience})
    flat = [0.5] * (patience + 1)
    assert stop_reasons(spec, rounds_with_metrics(*flat[:-1])) == ()
    assert stop_reasons(spec, rounds_with_metrics(*flat)) == (
        StopReason.DIMINISHING_RETURNS_PATIENCE,
    )


@pytest.mark.parametrize("active", list(itertools.product([False, True], repeat=len(StopReason))))
def test_every_combination_of_stop_reasons_is_reported(active):
    """Fixed facts and varied thresholds isolate all 64 combinations of six rules."""
    by_rounds, by_budget, by_clock, by_target, by_calibration, by_patience = active
    spec = make_spec(
        limits={
            "max_rounds": 3 if by_rounds else 4,
            "max_spend_cents_per_round": 300,
            "max_total_spend_cents": 300 if by_budget else 301,
            "max_wall_clock_seconds": 30 if by_clock else 31,
        },
        stopping={
            "target_metric_value": 0.5 if by_target else 0.51,
            "patience_rounds": 2 if by_patience else 3,
        },
        acquisition={"min_calibration_coverage": 0.71 if by_calibration else 0.7},
    )
    rounds = tuple(
        make_round(
            i,
            spend_cents=100,
            wall_clock_seconds=10,
            best_metric_value=0.5,
            calibration_coverage=0.7,
        )
        for i in range(3)
    )
    expected = {reason for reason, on in zip(StopReason, active, strict=True) if on}
    reasons = stop_reasons(spec, rounds)
    assert set(reasons) == expected
    assert len(reasons) == len(expected)


@pytest.mark.parametrize("indexes", [(1,), (0, 2), (1, 0), (0, 0)])
def test_settled_rounds_must_be_ordered_and_contiguous(indexes):
    with pytest.raises(CampaignSeriesValidationError) as error:
        stop_reasons(make_spec(), tuple(make_round(i) for i in indexes))
    assert error.value.code == "round_sequence_invalid"


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"best_metric_value": math.nan}, "invalid_number"),
        ({"calibration_coverage": 1.1}, "invalid_coverage"),
        ({"calibration_coverage": math.nan}, "invalid_number"),
        ({"spend_cents": -1}, "invalid_integer"),
        ({"campaigns_run": True}, "invalid_integer"),
        ({"used_fallback_acquisition": 0}, "invalid_boolean"),
        ({"series_plan_digest": "plan"}, "invalid_digest"),
    ],
)
def test_malformed_round_facts_are_rejected(changes, code):
    with pytest.raises(CampaignSeriesValidationError) as error:
        make_round(**changes)
    assert error.value.code == code


# --- Settled history -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"spend_cents": 400}, None),
        ({"spend_cents": 401}, HistoryFlagCode.ROUND_SPEND_EXCEEDED_CAP),
        ({"candidates_considered": 3}, None),
        ({"candidates_considered": 4}, HistoryFlagCode.ROUND_CANDIDATES_EXCEEDED_CAP),
    ],
    ids=str,
)
def test_settled_round_over_a_cap_is_flagged_but_kept(changes, code):
    spec = make_spec()
    rounds = (make_round(0, series_plan_digest=spec.plan_digest, **changes),)
    decision = evaluate_series_stopping(spec, rounds, elapsed_wall_clock_seconds=0)
    assert [flag.code for flag in decision.history_flags] == ([code] if code else [])
    assert not decision.should_stop
    assert decision.total_spend_cents == rounds[0].spend_cents
    assert decision.attempt_accounting == AttemptAccounting.from_rounds(rounds)


@pytest.mark.parametrize(
    ("initially_calibrated", "coverages", "used_fallback", "flagged"),
    [
        (True, (0.9, 0.9), (False, False), []),
        (False, (0.9, 0.9), (True, False), []),
        (False, (0.9, 0.9), (False, False), [0]),
        (True, (0.9, 0.9), (True, False), [0]),
        (True, (None, 0.9), (False, False), [1]),
        (True, (0.5, 0.9), (False, True), []),
        (True, (0.9, 0.9), (False, True), [1]),
    ],
)
def test_settled_round_that_used_the_wrong_method_is_flagged(
    initially_calibrated, coverages, used_fallback, flagged
):
    spec = make_spec(acquisition={"uncertainty_calibrated": initially_calibrated})
    rounds = tuple(
        make_round(
            i,
            calibration_coverage=coverage,
            used_fallback_acquisition=fallback,
            series_plan_digest=spec.plan_digest,
        )
        for i, (coverage, fallback) in enumerate(zip(coverages, used_fallback, strict=True))
    )
    code = HistoryFlagCode.HISTORY_ACQUISITION_METHOD_VIOLATION
    assert history_flags(spec, rounds) == [(code, index) for index in flagged]


def test_history_flags_accompany_a_valid_proposal():
    spec = make_spec()
    settled = (make_round(0, spend_cents=401, series_plan_digest=spec.plan_digest),)
    proposal = make_proposal(round_index=1, input_visible_digests=(VISIBLE,))
    context = {"settled_rounds": settled, "visible_result_digests": (VISIBLE,)}
    result = require(spec, proposal, **context)
    assert [flag.code for flag in result.history_flags] == ["round_spend_exceeded_cap"]


def test_round_settled_under_another_plan_is_rejected_and_an_unbound_one_flagged():
    spec = make_spec()
    foreign = make_round(0, series_plan_digest=make_spec(series_id="series-2").plan_digest)
    for check in (
        lambda: history_flags(spec, (foreign,)),
        lambda: validate(spec, make_proposal(round_index=1), settled_rounds=(foreign,)),
    ):
        with pytest.raises(CampaignSeriesValidationError) as error:
            check()
        assert error.value.code == "round_plan_mismatch"
    assert history_flags(spec, (make_round(0),)) == [(HistoryFlagCode.ROUND_NOT_BOUND_TO_PLAN, 0)]


# --- Attempt accounting --------------------------------------------------------------


def test_attempts_accumulate_across_all_rounds_including_unmeasured_ones():
    rounds = (
        make_round(0, experiments_locked=1, campaigns_run=2, candidates_considered=30),
        make_round(1, experiments_locked=0, campaigns_run=0, candidates_considered=7),
        make_round(
            2,
            experiments_locked=4,
            campaigns_run=5,
            candidates_considered=600,
            best_metric_value=0.9,
        ),
    )
    decision = evaluate_series_stopping(make_spec(), rounds, elapsed_wall_clock_seconds=0)
    assert decision.attempt_accounting == AttemptAccounting(5, 7, 637)


def test_attempt_counts_never_decrease_as_rounds_settle():
    rng = random.Random(7)
    rounds = tuple(
        make_round(
            i,
            experiments_locked=rng.randrange(4),
            campaigns_run=rng.randrange(4),
            candidates_considered=rng.randrange(100),
        )
        for i in range(30)
    )
    previous = AttemptAccounting()
    for count, item in enumerate(rounds, start=1):
        current = AttemptAccounting.from_rounds(rounds[:count])
        assert current == AttemptAccounting(
            previous.experiments_locked + item.experiments_locked,
            previous.campaigns_run + item.campaigns_run,
            previous.candidates_considered + item.candidates_considered,
        )
        previous = current


@pytest.mark.parametrize("value", [-1, True, 1.0])
def test_attempt_counts_must_be_non_negative_integers(value):
    with pytest.raises(CampaignSeriesValidationError):
        AttemptAccounting(candidates_considered=value)


# --- One canonical form --------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (0.5, "0.5"),
        (1, "1"),
        (1.0, "1"),
        (-0.0, "0"),
        (0.0, "0"),
        (100.0, "100"),
        (1e-07, "0.0000001"),
        (1e22, "1" + "0" * 22),
        (-2.5e-05, "-0.000025"),
        (0.1 + 0.2, "0.30000000000000004"),
    ],
)
def test_decimal_text_has_one_spelling(value, text):
    assert decimal_string(value) == text


def test_decimal_text_reads_back_as_the_same_float():
    rng = random.Random(13)
    for _ in range(2000):
        value = rng.uniform(-1, 1) * 10.0 ** rng.randint(-300, 300)
        assert float(decimal_string(value)) == value


@pytest.mark.parametrize("payload", [{"a": 0.5}, {"a": [{"b": 1.0}]}, {"a": (0.0,)}])
def test_a_raw_float_can_never_be_digested(payload):
    with pytest.raises(DigestValueError):
        contract_digest(payload)


@pytest.mark.parametrize("payload", [{1: "a"}, {"outer": [{2: "a"}]}])
def test_a_digest_payload_cannot_hold_keys_that_json_would_rewrite(payload):
    with pytest.raises(DigestValueError) as caught:
        contract_digest(payload)
    assert caught.value.code == "non_string_key"


def test_golden_digests():
    """Pinned values: a change here changes the identity of every series and proposal."""
    spec = make_spec(stopping={"target_metric_value": 1e-07})
    assert spec.plan_digest == ("6a6c6965b6ef83ed4bf400455fe26ab15a5bb1f85666983fa5f8e5f0fd4e4362")
    proposal = make_proposal(
        input_visible_digests=(HIDDEN, VISIBLE),
        candidates=(make_candidate("two", rate=1e-07), make_candidate("one", rate=1)),
    )
    assert proposal.proposal_digest() == (
        "773888e5892f3898e672dec5aa03462d6aaa61bfc6591cfd31abc04a8e0eb1f4"
    )
    floors = validate(
        make_spec(), make_proposal(), oracle_level_min_cost_cents={"simulate": 2, "screen": 1}
    ).cost_floor_digest
    assert floors == "5450da7974784f895734dc26495b5e5aa45ed2c6d40d279eeb2e4d5ff3785dde"


@pytest.mark.parametrize("wrap", [lambda v: v, lambda v: [v], lambda v: {"a": {"b": v}}])
def test_equal_numbers_share_a_proposal_digest_and_other_types_do_not(wrap):
    def digest(value):
        candidate = make_candidate(rate=wrap(value))
        return make_proposal(candidates=(candidate,)).proposal_digest()

    assert digest(1) == digest(1.0)
    assert len({digest(value) for value in (1, "1", True, None, {"number": "1"}, [1])}) == 6


def test_digests_and_issues_ignore_listing_order():
    candidates = [make_candidate(name, cost=1) for name in ("a", "b", "c")]
    inputs = [VISIBLE, HIDDEN]
    digests = {
        make_proposal(candidates=order, input_visible_digests=visible).proposal_digest()
        for order in itertools.permutations(candidates)
        for visible in itertools.permutations(inputs)
    }
    assert len(digests) == 1

    broken = [make_candidate("a", rate=2.0), make_candidate("b", depth=9), make_candidate("a")]
    issues = {
        validate(make_spec(), make_proposal(candidates=order)).issues
        for order in itertools.permutations(broken)
    }
    assert len(issues) == 1

    def with_values(values):
        bound = ParameterBound("solver", "categorical", allowed_values=values)
        return make_spec(search_space=SearchSpaceSpec((bound,), "grid", ("screen",))).plan_digest

    values = ("fast", 1, True, 0)
    assert len({with_values(order) for order in itertools.permutations(values)}) == 1


def test_contract_modules_have_no_canonical_encoder_of_their_own():
    from tessera_control import compute_profiles, experience_batches, store

    assert digest_values.canonical_digest is store.canonical_digest
    for module in (campaign_series, experience_batches, compute_profiles):
        assert module.contract_digest is digest_values.contract_digest
        imported = {
            name.name
            for node in ast.walk(ast.parse(inspect.getsource(module)))
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for name in node.names
        }
        assert not imported & {"json", "hashlib", "canonical_digest", "canonical_json"}


# --- Rounds that used an external oracle ----------------------------------------------


def make_artifact(name="request-1", **changes):
    values = {
        "request_id": name,
        "project_id": "project-1",
        "request_digest": f"{sum(name.encode()):064x}",
        "protocol_digest": "1" * 64,
        "state": "settled",
        "receipts": ({"item_id": "i1", "receipt_id": "r1", "receipt_digest": "2" * 64},),
        "missing_items": (),
        "synthetic": True,
    }
    return OracleSettlementArtifact(**{**values, **changes})


def make_link(artifact=None, suffix="1", **changes):
    artifact = artifact or make_artifact()
    values = {
        "drafting_campaign_id": f"campaign-a{suffix}",
        "drafting_receipt_digest": "3" * 64,
        "scoring_campaign_id": f"campaign-b{suffix}",
        "scoring_receipt_digest": "4" * 64,
        "scoring_input_digests": (VISIBLE, artifact.artifact_digest()),
        "settled_cost_cents": 100,
    }
    return ExternalOracleLink.from_settlement(artifact, **{**values, **changes})


def external_round(index=0, link=None, **changes):
    values = {"campaigns_run": 2, "spend_cents": 150, "external_oracle": link or make_link()}
    return make_round(index, **{**values, **changes})


def test_round_links_two_campaigns_through_the_settlement_artifact():
    artifact = make_artifact()
    link = external_round().external_oracle
    assert link.settlement_artifact_digest == artifact.artifact_digest()
    assert link.settlement_artifact_digest in link.scoring_input_digests
    assert (link.request_id, link.request_digest) == ("request-1", artifact.request_digest)
    assert (link.settlement_state, link.synthetic) == ("settled", True)
    decision = evaluate_series_stopping(
        make_spec(), (external_round(),), elapsed_wall_clock_seconds=0
    )
    assert decision.total_spend_cents == 150
    assert decision.attempt_accounting.campaigns_run == 2


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"scoring_input_digests": (VISIBLE,)}, "settlement_not_pinned"),
        ({"scoring_input_digests": ()}, "settlement_not_pinned"),
        ({"scoring_campaign_id": "campaign-a1"}, "scoring_campaign_not_separate"),
        ({"scoring_receipt_digest": "3" * 64}, "scoring_campaign_not_separate"),
        ({"settled_cost_cents": -1}, "invalid_integer"),
        ({"drafting_receipt_digest": None}, "invalid_digest"),
    ],
)
def test_a_broken_chain_between_the_campaigns_is_refused(changes, code):
    with pytest.raises(CampaignSeriesValidationError) as error:
        make_link(**changes)
    assert error.value.code == code


@pytest.mark.parametrize(
    "state", ["drafted", "awaiting_owner_release", "released", "partially_settled", "unknown"]
)
def test_an_open_request_cannot_settle_a_round(state):
    with pytest.raises(CampaignSeriesValidationError) as error:
        replace(make_link(), settlement_state=state)
    assert error.value.code == "settlement_not_final"


def test_an_owner_closed_request_must_list_its_missing_items_and_is_flagged():
    for changes in ({"missing_item_ids": ("i2",)}, {"settlement_state": "failed"}):
        with pytest.raises(CampaignSeriesValidationError) as error:
            replace(make_link(), **changes)
        assert error.value.code == "settlement_items_mismatch"
    spec = make_spec()
    link = make_link(make_artifact(state="canceled", missing_items=("i2", "i3")))
    rounds = (external_round(link=link, series_plan_digest=spec.plan_digest),)
    (flag,) = evaluate_series_stopping(spec, rounds, elapsed_wall_clock_seconds=0).history_flags
    assert flag.code is HistoryFlagCode.ROUND_SETTLEMENT_INCOMPLETE
    assert "2 item(s)" in flag.message


@pytest.mark.parametrize("changes", [{"campaigns_run": 1}, {"spend_cents": 99}])
def test_external_work_is_included_in_the_rounds_accounting(changes):
    with pytest.raises(CampaignSeriesValidationError) as error:
        external_round(**changes)
    assert error.value.code == "external_round_accounting"


def test_one_settlement_counts_in_one_round_only():
    first = external_round(0)
    second_artifact = make_artifact("request-2")
    second = make_link(second_artifact, "2")
    assert stop_reasons(make_spec(), (first, external_round(1, second))) == ()
    corrected = make_artifact(receipts=make_artifact().receipts * 2)
    for link, code in (
        (make_link(suffix="2"), "external_request_reused"),
        # A correction gives a new artifact, but it is still the same request.
        (make_link(corrected, "2"), "external_request_reused"),
        (make_link(second_artifact, "1"), "round_campaign_reused"),
    ):
        with pytest.raises(CampaignSeriesValidationError) as error:
            stop_reasons(make_spec(), (first, external_round(1, link)))
        assert error.value.code == code


def test_nothing_is_proposed_while_a_request_is_open():
    context = {"outstanding_request_digests": (HIDDEN,)}
    assert refusal_codes(make_proposal(), **context) == ("external_request_outstanding",)
    with pytest.raises(CampaignSeriesValidationError) as error:
        validate(make_spec(), make_proposal(), outstanding_request_digests=("open",))
    assert error.value.code == "invalid_digest"


# --- Settled history that cannot be trusted -------------------------------------------


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"proposal_digest": make_round(0).proposal_digest}, "round_proposal_reused"),
        ({"wave_label": "wave-0"}, "round_wave_reused"),
        ({"settled_at_epoch_s": 1}, "round_sequence_invalid"),
        ({"best_metric_value": 0.5, "best_metric_level": "simulate"}, "fidelity_mixed"),
        ({"best_metric_value": 0.5, "best_metric_level": "rogue"}, "oracle_level_not_allowed"),
    ],
)
def test_contradictory_history_is_refused(changes, code):
    first = make_round(0, wave_label="wave-0", best_metric_value=0.5)
    assert stop_reasons(make_spec(), (first, make_round(1, wave_label="wave-1"))) == ()
    with pytest.raises(CampaignSeriesValidationError) as error:
        stop_reasons(make_spec(), (first, make_round(1, **changes)))
    assert error.value.code == code


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"best_metric_value": 0.5, "best_metric_level": None}, "metric_level_mismatch"),
        ({"best_metric_level": "screen"}, "metric_level_mismatch"),
        ({"wave_label": "not a label"}, "invalid_wave_label"),
        ({"wave_label": "wave\n"}, "invalid_wave_label"),
        ({"external_oracle": "request-1"}, "invalid_type"),
    ],
)
def test_malformed_round_links_are_refused(changes, code):
    with pytest.raises(CampaignSeriesValidationError) as error:
        make_round(**changes)
    assert error.value.code == code


def test_a_stopped_series_stays_stopped_whatever_settles_later():
    rng = random.Random(29)
    spec = make_spec(
        limits={"max_rounds": 6},
        stopping={"patience_rounds": 2, "target_metric_value": 0.95},
    )
    seen = set()
    for _ in range(300):
        rounds = tuple(
            make_round(
                i,
                spend_cents=rng.randrange(400),
                best_metric_value=rng.choice([None, rng.random()]),
                calibration_coverage=rng.choice([None, 0.7, 0.9, 0.9]),
            )
            for i in range(8)
        )
        previous = set()
        for count in range(len(rounds) + 1):
            current = set(stop_reasons(spec, rounds[:count]))
            assert previous <= current
            previous = current
        seen |= previous
    assert seen == set(StopReason) - {StopReason.WALL_CLOCK_CAP_REACHED}


# --- The campaign wave a round runs as -------------------------------------------------


def wave_template(**changes):
    stage = {"key": "run", "argv": ["run", "{rate}", "{depth}", "{solver}", "{seed}"]}
    return {"version": 2, "name": "search {arm}", "stages": [stage], **changes}


def make_wave(proposal=None, spec=None, result=None, **changes):
    spec, proposal = spec or make_spec(), proposal or make_proposal()
    values = {"template": wave_template(), "wave_label": "series-1.round-0", "seeds": (1, 2)}
    return proposal_wave_request(
        spec, proposal, result or validate(spec, proposal), **{**values, **changes}
    )


def test_a_validated_proposal_expands_to_one_arm_per_candidate():
    candidates = (make_candidate("two", rate=1), make_candidate("one", rate=-0.0))
    body = make_wave(make_proposal(candidates=candidates))
    items, problems = expand_wave(body)
    assert problems == []
    assert [(item.arm, item.seed) for item in items] == [
        ("one", 1),
        ("one", 2),
        ("two", 1),
        ("two", 2),
    ]
    assert items[0].spec["stages"][0]["argv"] == ["run", "0.0", "4", "fast", "1"]
    assert items[2].spec["stages"][0]["argv"][1] == "1.0"
    assert items[0].spec["metadata"]["wave_label"] == "series-1.round-0"
    assert body.wave_budget_ceiling == 200
    assert make_wave(make_proposal(candidates=candidates[::-1])) == body
    make_round(0, wave_label=body.wave_label)


@pytest.mark.parametrize(
    ("candidates", "changes", "code"),
    [
        ((make_candidate("not an arm"),), {}, "arm_invalid"),
        ((make_candidate(note=1),), {}, "parameter_unused"),
        ((make_candidate(),), {"wave_label": "bad label"}, "wave_label_invalid"),
        ((make_candidate(),), {"seeds": ()}, "seeds_empty"),
        ((make_candidate(),), {"seeds": range(MAX_WAVE_VARIANTS + 1)}, "wave_too_large"),
        ((make_candidate(),), {"seeds": ("one",)}, "wave_invalid"),
    ],
)
def test_a_proposal_that_cannot_be_a_wave_is_refused(candidates, changes, code):
    with pytest.raises(CampaignSeriesValidationError) as error:
        make_wave(make_proposal(candidates=candidates), **changes)
    assert error.value.code == "wave_invalid"
    assert code in error.value.reason_codes


def test_only_the_validated_proposal_at_one_level_becomes_a_wave():
    spec, proposal = make_spec(), make_proposal()
    result = validate(spec, proposal)
    other_plan = make_spec(limits={"max_rounds": 9})
    for arguments in (
        (make_proposal(proposal_id="other"), spec, result),
        (proposal, other_plan, result),
        (proposal, spec, validate(spec, make_proposal(series_id="other"))),
    ):
        with pytest.raises(CampaignSeriesValidationError) as error:
            make_wave(*arguments)
        assert error.value.code == "proposal_not_validated"
    mixed = make_proposal(candidates=(make_candidate("a"), make_candidate("b", level="simulate")))
    with pytest.raises(CampaignSeriesValidationError) as error:
        make_wave(mixed)
    assert error.value.code == "wave_mixes_oracle_levels"
