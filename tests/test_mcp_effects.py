"""Effect classes, involvement names and lifecycle rules (MCP connector hub §2.6, §4.1)."""

from __future__ import annotations

import itertools

import pytest

from tessera_control import mcp_effects as fx
from tessera_control.mcp_effects import EffectClass, InvolvementLevel, Outcome

READ, IDEM, EXTERNAL, DESTRUCTIVE = (
    "read_only",
    "write_idempotent",
    "write_external",
    "destructive_or_financial",
)
GARBAGE = (None, "", "READ_ONLY", "read_only ", "admin", 0, 3, True, [], {}, object())


@pytest.mark.parametrize(
    ("kind", "names"),
    [
        (EffectClass, (READ, IDEM, EXTERNAL, DESTRUCTIVE)),
        (InvolvementLevel, ("hands_on", "escalation", "autonomous")),
        (Outcome, ("refuse", "require_approval", "allow")),
    ],
)
def test_total_order_is_the_written_order(kind, names):
    members = [kind(name) for name in names]
    assert list(kind) == members
    for (i, low), (j, high) in itertools.product(enumerate(members), repeat=2):
        assert (low < high, low <= high, low > high, low >= high) == (i < j, i <= j, i > j, i >= j)
    assert min(reversed(members)) is members[0]
    assert max(members) is members[-1]


def test_ordering_against_anything_else_raises_instead_of_comparing_text():
    with pytest.raises(TypeError):
        _ = EffectClass.WRITE_EXTERNAL < "read_only"
    with pytest.raises(TypeError):
        _ = "read_only" < EffectClass.WRITE_EXTERNAL
    with pytest.raises(TypeError):
        _ = EffectClass.READ_ONLY < InvolvementLevel.AUTONOMOUS


@pytest.mark.parametrize(
    ("parse", "known"),
    [
        (fx.parse_effect_class, (READ, IDEM, EXTERNAL, DESTRUCTIVE)),
        (fx.parse_involvement, ("hands_on", "escalation", "autonomous")),
        (fx.parse_principal_kind, ("service_account", "user_delegated")),
        (fx.parse_connector_kind, ("catalog", "custom")),
        (
            fx.parse_connector_state,
            ("draft", "admitted", "active", "degraded", "quarantined", "revoked"),
        ),
        (fx.parse_connection_state, ("pending", "active", "reauth_required", "revoked")),
        (fx.parse_cost_class, ("free", "metered_provider")),
        (fx.parse_data_class_out, ("public", "private_derived", "private")),
    ],
)
def test_parsers_know_only_the_written_names(parse, known):
    assert [parse(name) for name in known] == list(known)
    assert [parse(value) for value in GARBAGE] == [None] * len(GARBAGE)


@pytest.mark.parametrize("level", [0, 1, 2, 3, "0", "1", "Level 1", "level_2"])
def test_numeric_involvement_levels_are_not_mapped(level):
    assert fx.parse_involvement(level) is None


@pytest.mark.parametrize("data_class", ["sealed", "mixed"])
def test_no_mcp_tool_may_declare_sealed_or_mixed_output(data_class):
    assert fx.parse_data_class_out(data_class) is None


def test_lowest_and_effective_levels():
    assert fx.lowest_effect_class([EXTERNAL, IDEM, DESTRUCTIVE]) is EffectClass.WRITE_IDEMPOTENT
    assert (
        fx.effective_involvement(["autonomous", "hands_on", "escalation"])
        is InvolvementLevel.HANDS_ON
    )
    for unknown in GARBAGE:
        assert fx.lowest_effect_class([READ, unknown]) is None
        assert fx.effective_involvement(["hands_on", unknown]) is None
    assert fx.lowest_effect_class([]) is None
    assert fx.effective_involvement([]) is None


@pytest.mark.parametrize(
    ("possible", "expected"),
    [
        ([READ], READ),
        ([READ, IDEM], IDEM),
        ([EXTERNAL, READ, IDEM], EXTERNAL),
        ([READ, DESTRUCTIVE], DESTRUCTIVE),  # a generic "execute SQL" tool
        ([], DESTRUCTIVE),
        ([READ, "unheard_of"], DESTRUCTIVE),
        ([None], DESTRUCTIVE),
    ],
)
def test_worst_case_wins(possible, expected):
    assert fx.classify_worst_case(possible) == expected


# state -> (code for a read, code for any write)
STATE_RULES = {
    "draft": ("connector_not_active", "connector_not_active"),
    "admitted": ("connector_not_active", "connector_not_active"),
    "active": (None, None),
    "degraded": (None, "connector_degraded"),
    "quarantined": ("connector_quarantined", "connector_quarantined"),
    "revoked": ("connector_not_active", "connector_not_active"),
}


@pytest.mark.parametrize("state", list(STATE_RULES))
def test_call_rule_of_every_connector_state(state):
    read, write = STATE_RULES[state]
    assert fx.connector_state_refusal(state, READ) == read
    for effect in (IDEM, EXTERNAL, DESTRUCTIVE):
        assert fx.connector_state_refusal(state, effect) == write


def test_unknown_connector_state_or_effect_is_refused():
    assert set(STATE_RULES) == set(fx.ConnectorState)
    for unknown in GARBAGE:
        assert fx.connector_state_refusal(unknown, READ) == "invalid_record"
        assert fx.connector_state_refusal("active", unknown) == "invalid_record"


def change(current, proposed, **overrides):
    facts = {
        "connector_kind": "catalog",
        "catalog_floor": READ,
        "actor_kind": "human",
        "generic_tool": False,
        "structural_effect_limit": None,
    }
    return fx.effect_class_change_refusal(current, proposed, **{**facts, **overrides})


CUSTOM = {"connector_kind": "custom", "catalog_floor": None}


@pytest.mark.parametrize(
    ("current", "proposed", "overrides", "expected"),
    [
        (READ, DESTRUCTIVE, {}, None),
        (READ, DESTRUCTIVE, {"catalog_floor": DESTRUCTIVE}, None),
        (EXTERNAL, IDEM, {}, None),
        (EXTERNAL, IDEM, {"catalog_floor": IDEM}, None),
        (EXTERNAL, READ, {"catalog_floor": IDEM}, "below_catalog_floor"),
        (READ, IDEM, {"catalog_floor": EXTERNAL}, "below_catalog_floor"),
        (READ, READ, {"catalog_floor": IDEM}, "below_catalog_floor"),
        (READ, EXTERNAL, {"catalog_floor": EXTERNAL}, None),
        (EXTERNAL, READ, {"actor_kind": "agent"}, "human_required"),
        (READ, EXTERNAL, {"actor_kind": "agent"}, "human_required"),
        (EXTERNAL, READ, {"actor_kind": None}, "human_required"),
        (DESTRUCTIVE, READ, CUSTOM, None),
        (DESTRUCTIVE, READ, {**CUSTOM, "actor_kind": "worker"}, "human_required"),
        (DESTRUCTIVE, READ, {"generic_tool": True}, "structural_limit_required"),
        (DESTRUCTIVE, READ, {"generic_tool": None}, "structural_limit_required"),
        (DESTRUCTIVE, READ, {"generic_tool": True, "structural_effect_limit": "yes"},
         "structural_limit_required"),
        (DESTRUCTIVE, READ, {"generic_tool": True, "structural_effect_limit": True},
         "structural_limit_required"),
        (DESTRUCTIVE, READ, {"generic_tool": True, "structural_effect_limit": READ}, None),
        # A limit justifies lowering to its own class, not below it.
        (DESTRUCTIVE, READ, {"generic_tool": True, "structural_effect_limit": EXTERNAL},
         "structural_limit_required"),
        (DESTRUCTIVE, EXTERNAL, {"generic_tool": True, "structural_effect_limit": EXTERNAL}, None),
        (DESTRUCTIVE, EXTERNAL, {"generic_tool": True, "structural_effect_limit": READ}, None),
        (DESTRUCTIVE, EXTERNAL, {"generic_tool": True, "structural_effect_limit": DESTRUCTIVE},
         "structural_limit_required"),
        (READ, EXTERNAL, {"generic_tool": True}, None),
        ("unknown", READ, {}, "invalid_record"),
        (READ, None, {}, "invalid_record"),
        (EXTERNAL, READ, {"catalog_floor": None}, "invalid_record"),
        (EXTERNAL, READ, {"connector_kind": None}, "invalid_record"),
        (EXTERNAL, READ, {"connector_kind": "custom"}, "invalid_record"),
        (EXTERNAL, READ, {**CUSTOM, "catalog_floor": "junk"}, "invalid_record"),
    ],
)  # fmt: skip
def test_effect_class_changes(current, proposed, overrides, expected):
    assert change(current, proposed, **overrides) == expected


def test_always_human_additions_are_the_specified_six():
    assert [code for code, _ in fx.ALWAYS_HUMAN_ADDITIONS] == [
        "connector_change",
        "connection_credential_change",
        "connector_grant_change",
        "schema_drift_review",
        "tool_policy_loosening",
        "outcome_unknown_resolution",
    ]
