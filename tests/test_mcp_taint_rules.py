"""Taint T1 to T5 and every cell of the involvement matrix (MCP connector hub §4.3, §4.4)."""

from __future__ import annotations

import itertools
import random

import pytest

from tessera_control import mcp_taint_rules as taint
from tessera_control.tool_registry_models import PERMISSIONS

U = "ext_untrusted"
SLACK, SNOW = "ext_private:slack-1", "ext_private:snow-1"
WRITES = ("write_idempotent", "write_external", "destructive_or_financial")
EFFECTS = ("read_only", *WRITES)
LEVELS = ("hands_on", "escalation", "autonomous")
UNREADABLE = (None, "ext_untrusted", 7, {"ext_untrusted": 1}, object())
MALFORMED = ("", "EXT_UNTRUSTED", "ext_private:", "ext_private:a b", "ext_private:x\n", None, 3, [])

# -- labels ----------------------------------------------------------------------------------


def test_readable_labels_are_kept_and_the_rest_become_malformed_taint():
    assert taint.normalize_labels([U, SLACK]) == {U, SLACK}
    assert taint.normalize_labels([]) == frozenset()
    for value in UNREADABLE:
        assert taint.normalize_labels(value) == {"ext_malformed"}
    for value in MALFORMED:
        assert taint.normalize_labels([U, value]) == {U, "ext_malformed"}


def test_inheritance_is_a_union_and_never_clears():
    assert taint.inherit_labels() == frozenset()
    assert taint.inherit_labels([U], [SLACK], []) == {U, SLACK}
    assert taint.inherit_labels([U], None) == {U, "ext_malformed"}
    rng = random.Random(44)
    pool = [U, SLACK, SNOW, "junk", None]
    held = frozenset()
    for _ in range(200):
        grown = taint.inherit_labels(held, rng.sample(pool, rng.randrange(len(pool))))
        assert grown >= held
        held = grown


@pytest.mark.parametrize(
    ("kind", "data_class", "expected"),
    [
        ("service_account", "public", {U}),
        ("service_account", "private_derived", {U}),
        ("service_account", "private", {U, SLACK}),
        ("user_delegated", "public", {U, SLACK}),
        ("user_delegated", "private_derived", {U, SLACK}),
        ("user_delegated", "private", {U, SLACK}),
        (None, "public", {U, SLACK}),
        ("service_account", None, {U, SLACK}),
        ("service_account", "sealed", {U, SLACK}),
    ],
)
def test_labels_of_a_result(kind, data_class, expected):
    assert taint.result_labels("slack-1", kind, data_class) == expected


def test_private_result_of_an_unusable_connection_id_is_malformed_taint():
    assert taint.result_labels("a b", "user_delegated", "private") == {U, "ext_malformed"}


def test_taint_sources_are_listed_in_a_stable_order():
    assert taint.taint_sources({SNOW, U, SLACK}) == (SLACK, SNOW, U)


# -- T1 and T2 -------------------------------------------------------------------------------

# labels, (rules for a read, rules for any write) of a call to connection slack-1
T1_T2 = [
    ([], ((), ())),
    ([U], ((), ("T1",))),
    ([SNOW], ((), ())),  # private without untrusted content: the matrix alone decides
    ([U, SLACK], ((), ("T1",))),
    ([U, SNOW], (("T2",), ("T1", "T2"))),
    ([U, SLACK, SNOW], (("T2",), ("T1", "T2"))),
    (["junk"], (("T2",), ("T1", "T2"))),
    (None, (("T2",), ("T1", "T2"))),
]


@pytest.mark.parametrize(("labels", "expected"), T1_T2)
def test_t1_and_t2(labels, expected):
    read, write = expected
    assert taint.taint_approval_rules(labels, "read_only", "slack-1") == read
    for effect in (*WRITES, None, "unknown"):
        assert taint.taint_approval_rules(labels, effect, "slack-1") == write


@pytest.mark.parametrize("connection", [None, "", "a b", 5])
def test_t2_applies_when_the_called_connection_is_unknown(connection):
    assert "T2" in taint.taint_approval_rules([U, SLACK], "read_only", connection)


# -- T3 to T5 --------------------------------------------------------------------------------


@pytest.mark.parametrize("labels", [[U], [SLACK], ["junk"], None])
def test_t3_and_t4_on_a_tainted_run(labels):
    assert taint.is_tainted(labels)
    assert not taint.honours_delegation_pin(labels)
    assert taint.delegated_tool_refusal("decide_delegated", labels) == "tainted_run"
    for permission in ("read", "propose", "owner"):
        assert taint.delegated_tool_refusal(permission, labels) is None
    assert taint.memory_write_refusal(labels) == "memory_write_tainted"
    assert taint.note_labels(labels) == taint.normalize_labels(labels) != frozenset()


def test_t3_and_t4_on_an_untainted_run():
    assert not taint.is_tainted([])
    assert taint.honours_delegation_pin([])
    for permission in PERMISSIONS:
        assert taint.delegated_tool_refusal(permission, []) is None
    assert taint.memory_write_refusal([]) is None
    assert taint.note_labels([]) == frozenset()


@pytest.mark.parametrize("permission", [None, "", "admin", 1, []])
def test_t3_unknown_permission_is_refused(permission):
    assert taint.delegated_tool_refusal(permission, []) == "invalid_record"


@pytest.mark.parametrize(
    ("data_class", "admitted", "code"),
    [
        ("private", ["public", "private"], None),
        ("private", ["public", "private_derived"], "data_class_refused"),
        ("private_derived", ["private_derived"], None),
        ("private_derived", ["public"], "data_class_refused"),
        ("public", ["public"], None),
        ("public", [], "data_class_refused"),
        # A policy admits exactly the classes it names; a "higher" one implies nothing.
        ("public", ["private"], "data_class_refused"),
        ("private_derived", ["public", "private"], "data_class_refused"),
        ("private", None, "data_class_refused"),
        ("private", "private", "data_class_refused"),
        ("private", ["private", "junk"], "data_class_refused"),
        ("private", ["private", None], "data_class_refused"),
        ("sealed", ["sealed"], "data_class_refused"),
        (None, ["private"], "data_class_refused"),
    ],
)
def test_t5(data_class, admitted, code):
    assert taint.data_class_refusal(data_class, admitted) == code


# -- §4.3 involvement matrix -----------------------------------------------------------------

ALLOW, OWNER = ("allow", None), ("require_approval", "owner")
DELEGATOR, REFUSE = ("require_approval", "delegator"), ("refuse", None)

# (effect, principal kind, variant) -> hands_on, escalation, autonomous
MATRIX = {
    ("read_only", "service_account", "catalog"): (OWNER, ALLOW, ALLOW),
    ("read_only", "service_account", "custom"): (OWNER, ALLOW, ALLOW),
    ("read_only", "service_account", "tainted"): (OWNER, ALLOW, ALLOW),
    ("read_only", "user_delegated", "on_behalf"): (DELEGATOR, ALLOW, ALLOW),
    ("read_only", "user_delegated", "unattended"): (DELEGATOR, DELEGATOR, ALLOW),
    ("read_only", "user_delegated", "neither"): (REFUSE, REFUSE, REFUSE),
    ("read_only", "user_delegated", "on_behalf_tainted"): (DELEGATOR, ALLOW, ALLOW),
    ("read_only", "user_delegated", "on_behalf_custom"): (REFUSE, REFUSE, REFUSE),
    ("write_idempotent", "service_account", "catalog"): (OWNER, OWNER, ALLOW),
    ("write_idempotent", "service_account", "tainted"): (OWNER, OWNER, OWNER),
    ("write_idempotent", "service_account", "custom"): (OWNER, OWNER, OWNER),
    ("write_idempotent", "user_delegated", "on_behalf"): (DELEGATOR, DELEGATOR, DELEGATOR),
    ("write_idempotent", "user_delegated", "unattended"): (REFUSE, REFUSE, REFUSE),
    ("write_idempotent", "user_delegated", "on_behalf_custom"): (REFUSE, REFUSE, REFUSE),
    ("write_external", "service_account", "catalog"): (OWNER, OWNER, OWNER),
    ("write_external", "service_account", "tainted"): (OWNER, OWNER, OWNER),
    ("write_external", "service_account", "custom"): (OWNER, OWNER, OWNER),
    ("write_external", "service_account", "relaxed"): (OWNER, OWNER, ALLOW),
    ("write_external", "service_account", "relaxed_tainted"): (OWNER, OWNER, OWNER),
    ("write_external", "service_account", "relaxed_custom"): (OWNER, OWNER, OWNER),
    ("write_external", "user_delegated", "on_behalf"): (DELEGATOR, DELEGATOR, DELEGATOR),
    ("write_external", "user_delegated", "relaxed_on_behalf"): (DELEGATOR, DELEGATOR, DELEGATOR),
    ("write_external", "user_delegated", "unattended"): (REFUSE, REFUSE, REFUSE),
    ("write_external", "user_delegated", "on_behalf_custom"): (REFUSE, REFUSE, REFUSE),
    ("destructive_or_financial", "service_account", "catalog"): (OWNER, OWNER, OWNER),
    ("destructive_or_financial", "service_account", "tainted"): (OWNER, OWNER, OWNER),
    ("destructive_or_financial", "service_account", "custom"): (OWNER, OWNER, OWNER),
    ("destructive_or_financial", "service_account", "relaxed"): (OWNER, OWNER, OWNER),
    ("destructive_or_financial", "service_account", "relaxed_custom"): (OWNER, OWNER, OWNER),
    ("destructive_or_financial", "user_delegated", "on_behalf"): (REFUSE, REFUSE, REFUSE),
    ("destructive_or_financial", "user_delegated", "unattended"): (REFUSE, REFUSE, REFUSE),
}


def ruling(effect, kind, level, variant="catalog", **overrides):
    facts = {
        "connector_kind": "custom" if "custom" in variant else "catalog",
        "labels": [U] if "tainted" in variant else [],
        "owner_relaxed": "relaxed" in variant,
        "on_behalf_of_delegator": "on_behalf" in variant,
        "unattended_granted": variant == "unattended",
    }
    found = taint.involvement_ruling(effect, kind, level, **{**facts, **overrides})
    return (found.outcome, found.approver)


def test_matrix_covers_every_effect_and_principal_kind():
    kinds = ("service_account", "user_delegated")
    assert {key[:2] for key in MATRIX} == set(itertools.product(EFFECTS, kinds))


@pytest.mark.parametrize("key", list(MATRIX), ids="-".join)
def test_every_matrix_cell(key):
    effect, kind, variant = key
    assert tuple(ruling(effect, kind, level, variant) for level in LEVELS) == MATRIX[key]


@pytest.mark.parametrize("labels", [[SLACK], ["junk"], None])
def test_any_label_voids_automatic_writes(labels):
    for effect in ("write_idempotent", "write_external"):
        found = ruling(effect, "service_account", "autonomous", "relaxed", labels=labels)
        assert found == OWNER


@pytest.mark.parametrize("unknown", [None, "", "junk", 2, []])
def test_unknown_matrix_input_is_refused(unknown):
    good = ("read_only", "service_account", "autonomous")
    for position in range(3):
        args = [unknown if index == position else value for index, value in enumerate(good)]
        assert ruling(*args) == REFUSE
    assert ruling(*good, connector_kind=unknown) == REFUSE


@pytest.mark.parametrize("truthy", ["yes", 1, None])
def test_flags_count_only_when_exactly_true(truthy):
    relaxed = ruling("write_external", "service_account", "autonomous", owner_relaxed=truthy)
    assert relaxed == OWNER
    read = ("read_only", "user_delegated", "autonomous")
    assert ruling(*read, on_behalf_of_delegator=truthy, unattended_granted=truthy) == REFUSE


def test_strictest_ruling_wins_and_none_is_refused():
    allowed, approval, refused = taint.ALLOWED, taint.OWNER_APPROVAL, taint.REFUSED
    assert taint.strictest([allowed, approval]) is approval
    assert taint.strictest([approval, refused, allowed]) is refused
    assert taint.strictest([]) is refused
