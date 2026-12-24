"""Candidate-set digests, integrity checks and outcome accounting on synthetic rows."""

import decimal
import hashlib
import json
import math
import random

import pytest
from pydantic import ValidationError

from tessera_control.candidate_sets import (
    ALL_CANDIDATE_OUTCOMES,
    SCIENTIFIC_REJECTION_OUTCOMES,
    CandidateEstimate,
    CandidateIdentityError,
    CandidateRow,
    CandidateSet,
    CandidateSetVerificationError,
    FidelityMixingError,
    build_candidate_set,
    compute_digest,
    decimal_string,
    deserialize_candidate_set,
    serialize_candidate_set,
    summarize_outcomes,
    validate_no_fidelity_mixing,
    verify_candidate_identity,
    verify_candidate_set,
)
from tessera_control.store import canonical_digest
from tessera_control.tool_registry_models import canonical_json_bytes

OUTCOMES = (
    "evaluated",
    "infeasible",
    "out_of_domain",
    "diverged",
    "not_converged",
    "infrastructure_failed",
    "not_evaluated",
)


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def estimate(value=1.0, *, quantity="score", level_id="low", **extra):
    return CandidateEstimate(quantity=quantity, unit="eV", level_id=level_id, value=value, **extra)


def row(candidate_id, outcome="evaluated", value=1.0, **extra):
    if outcome == "evaluated":
        extra.setdefault("estimates", {"score": estimate(value)})
    return CandidateRow(
        candidate_id=candidate_id, content_digest=sha(candidate_id), outcome=outcome, **extra
    )


def build(rows, **extra):
    return build_candidate_set(
        **{"set_id": "set-1", "level_id": "low", "stage_key": "screen", "rows": rows, **extra}
    )


def random_rows(rng, count):
    return [
        row(
            f"c-{index:03d}",
            rng.choice(OUTCOMES),
            rng.uniform(-1e6, 1e6),
            group_keys={"family": rng.choice("abc")},
            is_audit_arm=rng.random() < 0.2,
        )
        for index in range(count)
    ]


# Digests and serialization


def test_digests_use_the_repository_canonical_form():
    payload = {"b": [1, True, None], "a": "\u00e9", "c": {"d": (0.5, "x")}}
    text = '{"a":"\\u00e9","b":[1,true,null],"c":{"d":["0.5","x"]}}'
    assert compute_digest(payload) == sha(text)
    assert compute_digest(payload) == canonical_digest(payload | {"c": {"d": ["0.5", "x"]}})


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_digests_refuse_non_finite_numbers(value):
    with pytest.raises(ValueError, match="must be finite"):
        compute_digest({"nested": [{"value": value}]})


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (0.0, "0"),
        (-0.0, "0"),
        (0.02, "0.02"),
        (2.5, "2.5"),
        (-10.0, "-10"),
        (1e-07, "0.0000001"),
        (1e22, "1" + "0" * 22),
        (0.1 + 0.2, "0.30000000000000004"),
    ],
)
def test_decimal_strings_have_one_spelling(value, text):
    assert decimal_string(value) == text
    assert float(text) == value


def test_decimal_strings_round_trip_whatever_the_decimal_context():
    rng = random.Random(0)
    values = [
        5e-324,
        1.7976931348623157e308,
        *(rng.uniform(-1, 1) * 10.0**n for n in range(-99, 99)),
    ]
    plain = [decimal_string(value) for value in values]
    assert [float(text) for text in plain] == values
    with decimal.localcontext() as context:
        context.prec, context.capitals = 2, 0
        assert [decimal_string(value) for value in values] == plain


def test_digest_covers_the_documented_payload():
    """Spell the payload out, so an accidental format change cannot go unnoticed."""
    built = build([row("b", "diverged", is_audit_arm=True), row("a", value=2.5)])
    payload = {
        "schema_version": "1",
        "set_id": "set-1",
        "level_id": "low",
        "stage_key": "screen",
        "parent_set_digest": None,
        "rows": [
            {
                "candidate_id": "a",
                "content_digest": sha("a"),
                "group_keys": {},
                "parent_id": None,
                "outcome": "evaluated",
                "estimates": {
                    "score": {
                        "quantity": "score",
                        "unit": "eV",
                        "level_id": "low",
                        "value": "2.5",
                        "uncertainty": None,
                        "confidence_interval": None,
                    }
                },
            },
            {
                "candidate_id": "b",
                "content_digest": sha("b"),
                "group_keys": {},
                "parent_id": None,
                "outcome": "diverged",
                "estimates": {},
                "is_audit_arm": True,
            },
        ],
    }
    assert built.content_digest == sha(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    # The artifact keeps the value as a JSON number and adds the digest.
    payload["rows"][0]["estimates"]["score"]["value"] = 2.5
    payload["content_digest"] = built.content_digest
    assert json.loads(serialize_candidate_set(built)) == payload


@pytest.mark.parametrize("seed", range(20))
def test_row_order_never_changes_digest_or_bytes(seed):
    rng = random.Random(seed)
    rows = random_rows(rng, rng.randint(0, 25))
    reference = build(rows)
    rng.shuffle(rows)
    rebuilt = build(rows)
    assert rebuilt.content_digest == reference.content_digest
    assert serialize_candidate_set(rebuilt) == serialize_candidate_set(reference)

    # A set whose stored rows are out of order is still the same set.
    reordered = reference.model_copy(update={"rows": rows})
    verify_candidate_set(reordered)
    assert serialize_candidate_set(reordered) == serialize_candidate_set(reference)


@pytest.mark.parametrize("seed", range(20))
def test_serialization_round_trip_is_lossless(seed):
    rng = random.Random(seed)
    original = build(random_rows(rng, rng.randint(0, 25)), parent_set_digest=sha("parent"))
    raw = serialize_candidate_set(original)
    assert raw == canonical_json_bytes(json.loads(raw), ascii_only=True)
    assert deserialize_candidate_set(raw) == original
    assert deserialize_candidate_set(raw.decode()) == original
    assert serialize_candidate_set(deserialize_candidate_set(raw)) == raw


def test_digest_is_computed_after_argument_normalization():
    padded = build([row("a")], set_id="  set-1 ")
    assert padded == build([row("a")])
    verify_candidate_set(padded)


@pytest.mark.parametrize(
    "change",
    [
        {"set_id": "set-2"},
        {"level_id": "other"},
        {"stage_key": "other"},
        {"parent_set_digest": sha("parent")},
    ],
)
def test_digest_covers_set_metadata(change):
    assert build([row("a")], **change).content_digest != build([row("a")]).content_digest


def test_negative_zero_has_the_same_digest_as_zero():
    def built(zero):
        return build([row("a", estimates={"score": estimate(zero, **bounds(zero))})])

    def bounds(zero):
        return {"uncertainty": zero, "confidence_interval": (zero, zero)}

    assert built(-0.0).content_digest == built(0.0).content_digest
    assert b"-0.0" not in serialize_candidate_set(built(-0.0))
    assert estimate(-1.5).value == -1.5


# Tampering


def _set_value(payload):
    payload["rows"][0]["estimates"]["score"]["value"] = 99.0


def _set_unit(payload):
    payload["rows"][0]["estimates"]["score"]["unit"] = "meV"


def _set_outcome(payload):
    payload["rows"][1]["outcome"] = "infeasible"


def _set_audit(payload):
    payload["rows"][0]["is_audit_arm"] = True


def _set_group(payload):
    payload["rows"][0]["group_keys"]["family"] = "z"


def _drop_row(payload):
    payload["rows"].pop()


def _set_digest(payload):
    payload["content_digest"] = "f" * 64


@pytest.mark.parametrize(
    "tamper",
    [_set_value, _set_unit, _set_outcome, _set_audit, _set_group, _drop_row, _set_digest],
)
def test_tampered_artifact_is_refused(tamper):
    original = build([row("a"), row("b", "infrastructure_failed")])
    payload = json.loads(serialize_candidate_set(original))
    tamper(payload)
    raw = canonical_json_bytes(payload)
    with pytest.raises(CandidateSetVerificationError, match="content_digest mismatch"):
        deserialize_candidate_set(raw)
    unverified = deserialize_candidate_set(raw, verify=False)
    with pytest.raises(CandidateSetVerificationError, match="content_digest mismatch"):
        verify_candidate_set(unverified)


def test_in_memory_mutation_is_detected():
    built = build([row("a")])
    built.rows[0].estimates["score"].value = 2.0
    with pytest.raises(CandidateSetVerificationError, match="content_digest mismatch"):
        verify_candidate_set(built)


def test_expected_digest_pins_one_specific_set():
    built = build([row("a")])
    verify_candidate_set(built, expected_digest=built.content_digest)
    # A substituted set is internally consistent, so only the pinned digest exposes it.
    with pytest.raises(CandidateSetVerificationError, match="unexpected candidate set"):
        verify_candidate_set(build([row("b")]), expected_digest=built.content_digest)


def _repeat_key(raw):
    return raw.replace(b'"set_id":', b'"set_id":"other","set_id":')


def _repeat_nested_key(raw):
    return raw.replace(b'"value":', b'"value":7.0,"value":')


def _add_whitespace(raw):
    return raw.replace(b'"set_id":', b'"set_id": ')


def _add_newline(raw):
    return raw + b"\n"


def _shorten_float(raw):
    return raw.replace(b'"value":1.0', b'"value":1')


def _spell_out_default(raw):
    return raw.replace(b'"candidate_id":"a"', b'"candidate_id":"a","is_audit_arm":false')


def _reverse_rows(raw):
    payload = json.loads(raw)
    payload["rows"].reverse()
    return canonical_json_bytes(payload)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_repeat_key, "repeated JSON keys: 'set_id'"),
        (_repeat_nested_key, "repeated JSON keys: 'value'"),
        (_add_whitespace, "not in canonical form"),
        (_add_newline, "not in canonical form"),
        (_shorten_float, "not in canonical form"),
        (_spell_out_default, "not in canonical form"),
        (_reverse_rows, "not in canonical form"),
    ],
)
def test_non_canonical_artifacts_are_refused(change, message):
    original = build([row("a"), row("b")])
    raw = serialize_candidate_set(original)
    changed = change(raw)
    assert changed != raw
    # Every variant parses to the same set, so the content digest alone cannot tell them apart.
    assert (
        deserialize_candidate_set(changed, verify=False).content_digest == original.content_digest
    )
    for form in (changed, changed.decode()):
        with pytest.raises(CandidateSetVerificationError, match=message):
            deserialize_candidate_set(form)


# Outcomes


def test_outcome_vocabulary_is_closed():
    assert ALL_CANDIDATE_OUTCOMES == OUTCOMES
    for outcome in OUTCOMES:
        assert row("a", outcome).outcome == outcome


@pytest.mark.parametrize("outcome", ["failed", "EVALUATED", "", None])
def test_unknown_outcome_is_refused(outcome):
    with pytest.raises(ValidationError):
        row("a", outcome)


def test_summary_counts_each_outcome_exactly():
    rows = [
        row(f"{outcome}-{index}", outcome)
        for count, outcome in enumerate(OUTCOMES, start=1)
        for index in range(count)
    ]
    summary = summarize_outcomes(build(rows))
    assert summary.counts_by_outcome == dict(zip(OUTCOMES, range(1, 8), strict=True))
    assert summary.total_candidates == 28
    assert summary.evaluated_count == 1
    assert summary.scientific_rejections_count == 2 + 3 + 4 + 5
    assert summary.infrastructure_failed_count == 6
    assert summary.not_evaluated_count == 7


@pytest.mark.parametrize("outcome", ["infrastructure_failed", "not_evaluated"])
def test_operational_outcomes_are_never_scientific_rejections(outcome):
    assert outcome not in SCIENTIFIC_REJECTION_OUTCOMES
    summary = summarize_outcomes(build([row(str(index), outcome) for index in range(5)]))
    assert summary.scientific_rejections_count == 0
    assert summary.counts_by_outcome[outcome] == summary.total_candidates == 5


@pytest.mark.parametrize("seed", range(20))
def test_summary_conserves_candidates(seed):
    rng = random.Random(seed)
    rows = random_rows(rng, rng.randint(0, 40))
    summary = summarize_outcomes(build(rows))
    assert set(summary.counts_by_outcome) == set(OUTCOMES)
    assert sum(summary.counts_by_outcome.values()) == summary.total_candidates == len(rows)
    assert len(rows) == (
        summary.evaluated_count
        + summary.scientific_rejections_count
        + summary.infrastructure_failed_count
        + summary.not_evaluated_count
    )


# Completeness


def test_completeness_accepts_exact_coverage():
    verify_candidate_set(build([row("a"), row("b")]), expected_input_candidate_ids=["b", "a"])
    verify_candidate_set(build([]), expected_input_candidate_ids=[])


@pytest.mark.parametrize(
    ("expected", "message"),
    [
        (["a", "b", "c"], "1 input candidates have no row: 'c'"),
        (["a"], "1 rows are not input candidates: 'b'"),
        ([], "2 rows are not input candidates"),
        (["a", "b", "b"], "not unique: 'b'"),
    ],
)
def test_completeness_refuses_missing_extra_and_repeated_ids(expected, message):
    with pytest.raises(CandidateSetVerificationError, match=message):
        verify_candidate_set(build([row("a"), row("b")]), expected_input_candidate_ids=expected)


@pytest.mark.parametrize("expected", ["ab", b"ab", bytearray(b"ab"), 5, ["a", 1]])
def test_expected_ids_must_be_a_collection_of_strings(expected):
    with pytest.raises(CandidateSetVerificationError, match="must (be a collection|contain only)"):
        verify_candidate_set(build([row("a"), row("b")]), expected_input_candidate_ids=expected)


def test_long_id_lists_are_shortened_in_errors():
    expected = [f"c{index}" for index in range(8)]
    with pytest.raises(CandidateSetVerificationError, match="and 3 more"):
        verify_candidate_set(build([]), expected_input_candidate_ids=expected)


# Identity


SENT = build(
    [
        row("a", "not_evaluated", group_keys={"family": "x"}, parent_id="p", is_audit_arm=True),
        row("b", "not_evaluated"),
    ],
    set_id="sent",
)


def answer(rows, **extra):
    return build(rows, **{"parent_set_digest": SENT.content_digest, **extra})


def returned(**change):
    """Return the sent rows with results, after changing the first row's fields."""
    first = row("a", group_keys={"family": "x"}, parent_id="p", is_audit_arm=True)
    return answer([first.model_copy(update=change), row("b")])


def test_unchanged_identity_is_accepted():
    verify_candidate_identity(SENT, returned())
    # A missing row changes no identity; promotion treats it as not evaluated.
    verify_candidate_identity(SENT, answer([]))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("content_digest", sha("swapped")),
        ("group_keys", {"family": "y"}),
        ("group_keys", {}),
        ("group_keys", {"family": "x", "extra": "1"}),
        ("parent_id", "q"),
        ("parent_id", None),
        ("is_audit_arm", False),
    ],
)
def test_changed_identity_is_refused(field, value):
    changed = returned(**{field: value})
    verify_candidate_set(changed, expected_input_candidate_ids=["a", "b"])
    with pytest.raises(CandidateIdentityError, match=f"'a' .* different {field}") as caught:
        verify_candidate_identity(SENT, changed)
    assert caught.value.code == "candidate_identity_changed"


def test_an_added_audit_marker_is_refused():
    marked = answer([row("b", is_audit_arm=True)])
    with pytest.raises(CandidateIdentityError, match="'b' .* different is_audit_arm"):
        verify_candidate_identity(SENT, marked)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("level_id", "high"),
        ("stage_key", "refine"),
        ("parent_set_digest", sha("bogus")),
        ("parent_set_digest", None),
    ],
)
def test_returned_set_must_descend_from_the_sent_set(field, value):
    with pytest.raises(CandidateIdentityError, match=f"candidate_identity_changed: .* {field}"):
        verify_candidate_identity(SENT, answer([row("b")], **{field: value}))


def test_unknown_candidates_are_refused():
    with pytest.raises(CandidateIdentityError, match="1 returned candidates .* never sent: 'z'"):
        verify_candidate_identity(SENT, answer([row("b"), row("z")]))


# Fidelity mixing


def test_estimate_from_another_level_is_refused():
    mixed = build([row("a", estimates={"score": estimate(level_id="high")})])
    with pytest.raises(FidelityMixingError, match="fidelity_mixed"):
        verify_candidate_set(mixed)
    raw = serialize_candidate_set(mixed)
    with pytest.raises(FidelityMixingError, match="fidelity_mixed"):
        deserialize_candidate_set(raw)
    verify_candidate_set(deserialize_candidate_set(raw, verify=False), allow_mixed_levels=True)


def test_mixing_requires_a_named_correction():
    mixed = [estimate(level_id="low"), estimate(level_id="high")]
    for correction in (None, "", "   "):
        with pytest.raises(FidelityMixingError, match="fidelity_mixed") as caught:
            validate_no_fidelity_mixing(mixed, correction_method=correction)
        assert caught.value.code == "fidelity_mixed"
    validate_no_fidelity_mixing(mixed, correction_method="delta-learning")


def test_single_level_estimates_need_no_correction():
    validate_no_fidelity_mixing([])
    validate_no_fidelity_mixing([estimate(1.0), estimate(2.0)])


# Validation


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
@pytest.mark.parametrize("field", ["value", "uncertainty", "low", "high"])
def test_non_finite_estimates_are_refused(field, bad):
    fields = {
        "value": {"value": bad},
        "uncertainty": {"uncertainty": bad},
        "low": {"confidence_interval": (bad, 1.0)},
        "high": {"confidence_interval": (0.0, bad)},
    }[field]
    with pytest.raises(ValidationError):
        estimate(**fields)


@pytest.mark.parametrize(
    "fields",
    [
        {"uncertainty": -1e-9},
        {"confidence_interval": (2.0, 1.0)},
        {"value": "1.0"},
        {"value": True},
        {"quantity": " "},
        {"unexpected": 1},
    ],
)
def test_malformed_estimates_are_refused(fields):
    with pytest.raises(ValidationError):
        estimate(**fields)


def test_boundary_estimates_are_accepted():
    accepted = estimate(uncertainty=0.0, confidence_interval=(1.0, 1.0))
    assert accepted.uncertainty == 0.0
    assert accepted.confidence_interval == (1.0, 1.0)


def test_duplicate_candidate_ids_are_refused():
    with pytest.raises(ValidationError, match="duplicate candidate_id values: 'a'"):
        build([row("a"), row("b"), row("a", "infeasible")])

    # model_copy skips validation, so verification has to check again even if the digest matches.
    doubled = build([row("a")]).model_copy(update={"rows": [row("a"), row("a")]})
    payload = json.loads(serialize_candidate_set(doubled))
    del payload["content_digest"]
    doubled = doubled.model_copy(update={"content_digest": compute_digest(payload)})
    with pytest.raises(CandidateSetVerificationError, match="duplicate candidate_id"):
        verify_candidate_set(doubled)


def test_estimate_key_must_match_its_quantity():
    with pytest.raises(ValidationError, match="does not match quantity"):
        row("a", estimates={"energy": estimate(quantity="score")})


@pytest.mark.parametrize("marker", ["true", 1, 0, None])
def test_audit_marker_must_be_a_boolean(marker):
    with pytest.raises(ValidationError):
        row("a", is_audit_arm=marker)


@pytest.mark.parametrize("name", ["", " ", " family", "family\n"])
def test_group_names_must_be_trimmed(name):
    with pytest.raises(ValidationError, match="surrounding whitespace"):
        row("a", group_keys={name: "x"})


@pytest.mark.parametrize("digest", ["", "A" * 64, "0" * 63, "g" * 64])
def test_malformed_digests_are_refused(digest):
    with pytest.raises(ValidationError):
        CandidateRow(candidate_id="a", content_digest=digest, outcome="evaluated")
    with pytest.raises(ValidationError):
        CandidateSet(set_id="s", level_id="low", stage_key="screen", rows=[], content_digest=digest)
