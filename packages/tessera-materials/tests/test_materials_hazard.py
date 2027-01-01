"""The hazard gate, with an invented policy. The names and rules here mean nothing chemically."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from tessera_materials import (
    HazardScreenPolicy,
    HazardScreenRefused,
    HazardSubject,
    evaluate_hazard_screen,
    require_passing_hazard_screen,
)

NOW = datetime(2026, 6, 1, tzinfo=UTC)


def policy(**changes) -> HazardScreenPolicy:
    value = {
        "policy_id": "synthetic-policy",
        "policy_version": "1",
        "source": "Invented for tests.",
        "issued_at": "2026-01-01T00:00:00Z",
        "expires_at": "2027-01-01T00:00:00Z",
        "screen_valid_days": 30,
        "rules": [
            {
                "rule_id": "restricted-id",
                "match": "identifiers",
                "identifiers": ["SYNTHETIC-RESTRICTED"],
                "effect": "restricted",
                "reason": "Synthetic restricted entry.",
            },
            {
                "rule_id": "review-pair",
                "match": "elements",
                "elements": ["He", "Ne"],
                "effect": "review",
                "reason": "Synthetic combination that needs review.",
            },
        ],
    }
    return HazardScreenPolicy.model_validate(value | changes)


def subject(elements=("C", "O", "Zn"), identifiers=("synthetic-target",), name="cand-1"):
    return HazardSubject(candidate_id=name, elements=list(elements), identifiers=list(identifiers))


POLICY, SUBJECT = policy(), subject()
PASSING = evaluate_hazard_screen(SUBJECT, POLICY, now=NOW)


def gate(screen, *, at=NOW, who=SUBJECT, under=POLICY, digest=POLICY.digest):
    return require_passing_hazard_screen(
        screen, subject=who, policy=under, policy_digest=digest, now=at
    )


def refused(screen, **options) -> str:
    with pytest.raises(HazardScreenRefused) as caught:
        gate(screen, **options)
    assert str(caught.value).startswith(caught.value.code)
    return caught.value.code


def edited(**changes):
    return PASSING.model_dump(mode="json") | changes


def test_a_current_passing_screen_opens_the_gate_in_every_form():
    assert PASSING.outcome == "passed" and PASSING.findings == []
    for form in (PASSING, edited(), PASSING.model_dump_json(), PASSING.model_dump_json().encode()):
        assert gate(form) == PASSING


@pytest.mark.parametrize("screen", [None, "", "  ", b""])
def test_missing(screen):
    assert refused(screen) == "materials_hazard_screen_missing"


@pytest.mark.parametrize(
    "screen", ["not json", b"\xff\xfe", "[]", "null", 7, [], True, "[" * 99999]
)
def test_unreadable(screen):
    assert refused(screen) == "materials_hazard_screen_unreadable"


@pytest.mark.parametrize("key", ["schema_version", "policy_version", "policy_digest"])
def test_unversioned(key):
    assert refused(edited(**{key: None})) == "materials_hazard_screen_unversioned"
    without = {name: value for name, value in edited().items() if name != key}
    assert refused(without) == "materials_hazard_screen_unversioned"


@pytest.mark.parametrize(
    "changes",
    [
        {"outcome": "ok"},
        {"outcome": True},
        {"findings": None},
        {"expires_at": "never"},
        {"expires_at": "2026-02-30T00:00:00Z"},
        {"override": True},
        {"schema_version": "2"},
        {"outcome": "failed"},
        {"expires_at": "2026-05-01T00:00:00Z"},
    ],
)
def test_malformed(changes):
    assert refused(edited(**changes)) == "materials_hazard_screen_malformed"
    assert refused({"schema_version": "1", "policy_version": "1", "policy_digest": "x"}) == (
        "materials_hazard_screen_malformed"
    )


def test_expired():
    last = NOW + timedelta(days=30)
    gate(PASSING, at=last - timedelta(seconds=1))
    assert refused(PASSING, at=last) == "materials_hazard_screen_expired"
    # A screen never outlives its policy.
    late = datetime(2026, 12, 25, tzinfo=UTC)
    assert evaluate_hazard_screen(SUBJECT, POLICY, now=late).expires_at == "2027-01-01T00:00:00Z"
    with pytest.raises(HazardScreenRefused) as caught:
        evaluate_hazard_screen(SUBJECT, POLICY, now=datetime(2027, 1, 1, tzinfo=UTC))
    assert caught.value.code == "materials_hazard_screen_expired"


def test_dated_in_the_future():
    assert refused(PASSING, at=NOW - timedelta(days=1)) == "materials_hazard_screen_not_yet_valid"
    with pytest.raises(HazardScreenRefused) as caught:
        evaluate_hazard_screen(SUBJECT, POLICY, now=datetime(2025, 1, 1, tzinfo=UTC))
    assert caught.value.code == "materials_hazard_screen_not_yet_valid"
    with pytest.raises(ValueError):
        evaluate_hazard_screen(SUBJECT, POLICY, now=datetime(2026, 6, 1))


def test_a_restricted_substance_is_blocked():
    who = subject(identifiers=("other", "Synthetic-Restricted "))
    screen = evaluate_hazard_screen(who, POLICY, now=NOW)
    assert screen.outcome == "restricted"
    assert refused(screen, who=who) == "materials_hazard_restricted_substance"


def test_a_failed_or_inconclusive_screen_is_blocked():
    who = subject(elements=("He", "Ne", "C"))
    assert refused(evaluate_hazard_screen(who, POLICY, now=NOW), who=who) == (
        "materials_hazard_screen_failed"
    )
    # Rules about identifiers cannot be applied when the subject lists none.
    unnamed = subject(identifiers=())
    screen = evaluate_hazard_screen(unnamed, POLICY, now=NOW)
    assert screen.outcome == "inconclusive"
    assert refused(screen, who=unnamed) == "materials_hazard_screen_failed"


def test_a_screen_cannot_be_reused_for_another_subject_or_policy():
    assert refused(PASSING, who=subject(name="cand-2")) == (
        "materials_hazard_screen_subject_mismatch"
    )
    assert refused(PASSING, who=subject(identifiers=("synthetic-restricted",))) == (
        "materials_hazard_screen_subject_mismatch"
    )
    newer = policy(policy_version="2")
    for options in (
        {"under": newer, "digest": newer.digest},
        {"under": newer},
        {"digest": newer.digest},
    ):
        assert refused(PASSING, **options) == "materials_hazard_screen_policy_mismatch"


def test_an_edited_outcome_is_not_reproduced():
    who = subject(identifiers=("synthetic-restricted",))
    blocked = evaluate_hazard_screen(who, POLICY, now=NOW)
    forged = blocked.model_dump(mode="json") | {"outcome": "passed", "findings": []}
    assert refused(forged, who=who) == "materials_hazard_screen_not_reproduced"
    copied = blocked.model_copy(update={"outcome": "passed"})
    assert refused(copied, who=who) == "materials_hazard_screen_malformed"
    longer = edited(expires_at="2026-12-01T00:00:00Z")
    assert refused(longer) == "materials_hazard_screen_not_reproduced"


def test_policy_digest_is_the_sha256_of_the_file_to_deliver():
    content = POLICY.canonical_bytes()
    assert hashlib.sha256(content).hexdigest() == POLICY.digest
    assert HazardScreenPolicy.model_validate(json.loads(content)) == POLICY


@pytest.mark.parametrize(
    "changes",
    [
        {"rules": []},
        {"policy_version": ""},
        {"expires_at": "2025-01-01T00:00:00Z"},
        {"screen_valid_days": 0},
        {"rules": [policy().rules[0].model_dump()] * 2},
        {"rules": [policy().rules[0].model_dump() | {"identifiers": []}]},
        {"rules": [policy().rules[1].model_dump() | {"elements": ["Xx"]}]},
    ],
)
def test_an_unusable_policy_is_refused(changes):
    with pytest.raises(ValidationError):
        policy(**changes)


def test_a_subject_needs_its_elements():
    with pytest.raises(ValidationError):
        subject(elements=())


def test_subject_digest_is_pinned():
    """Stored screens name their subject by this digest, so its bytes may never drift: sorted,
    de-duplicated values as compact, key-sorted, ASCII-escaped JSON."""
    subject = HazardSubject(
        candidate_id="candidate-1", elements=["O", "Li", "O"], identifiers=["β-phase", "a", "A"]
    )
    assert subject.digest == "27bb00aa0d050106a06c067a3e5ff06aee5e2bf50616d9cd4cc543648e64c742"
