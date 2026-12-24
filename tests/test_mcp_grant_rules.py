"""Every cell of both §3.2 tables, approvals, and lowest-wins monotonicity (MCP connector hub)."""

from __future__ import annotations

import dataclasses
import itertools
import random
import re
from datetime import UTC, datetime, timedelta

import pytest

from tessera_control import mcp_grant_rules as rules
from tessera_control.delegation_terms import MAX_DELEGATION_DAYS
from tessera_control.mcp_effects import ALWAYS_HUMAN_ADDITIONS, EffectClass, InvolvementLevel
from tessera_control.tool_registry_models import CODE

NOW = datetime(2030, 1, 15, 12, tzinfo=UTC)
DAY = timedelta(days=1)
READ, IDEM, EXTERNAL, DESTRUCTIVE = EFFECTS = (
    "read_only",
    "write_idempotent",
    "write_external",
    "destructive_or_financial",
)
LEVELS = ("hands_on", "escalation", "autonomous")
TOOL = "mcp_slack_read_history"
U = "ext_untrusted"
OWN, OTHER = "ext_private:conn-1", "ext_private:conn-2"


def put(facts, **changes):
    """``facts`` with nested fields replaced; ``run__guards__killed=True`` names the path."""
    for path, value in changes.items():
        head, _, rest = path.partition("__")
        if rest:
            value = put(getattr(facts, head), **{rest: value})
        facts = dataclasses.replace(facts, **{head: value})
    return facts


def service(**changes):
    """A run woken by user U, calling a read tool on a service connection: allowed."""
    base = rules.CallFacts(
        now=NOW,
        tool_name=TOOL,
        run=rules.RunFacts(
            org_id="org-1",
            project_id="project-1",
            agent_principal_id="agent-1",
            agent_scopes=frozenset({"mcp_tools"}),
            presented_destination="model-host",
            enrolled_destination="model-host",
            destination_data_classes=frozenset({"public", "private_derived", "private"}),
            pinned_tools=frozenset({TOOL, "mcp_slack_other"}),
            wake_source="human",
            on_behalf_of_principal_id="user-u",
            project_involvement="autonomous",
            campaign_involvement="no_campaign",
            agent_involvement="autonomous",
            taint_labels=frozenset(),
            guards=rules.Guards(killed=False, stopped=False, paused=False, over_budget=False),
        ),
        grant=rules.Grant(
            grant_id="grant-1",
            org_id="org-1",
            project_id="project-1",
            agent_principal_id="agent-1",
            connection_id="conn-1",
            connector_id="slack",
            tool_names=frozenset({TOOL}),
            tool_class=None,
            max_effect_class=DESTRUCTIVE,
            allow_unattended=False,
            max_calls_per_day=10,
            delegating_user_id=None,
            granted_by="owner-1",
            granted_at=NOW - DAY,
            expires_at=NOW + DAY,
            status="active",
        ),
        connection=rules.Connection(
            connection_id="conn-1",
            connector_id="slack",
            org_id="org-1",
            principal_kind="service_account",
            owner_principal_id=None,
            state="active",
            secret_health="ok",
            structural_effect_limit=None,
        ),
        connector=rules.Connector(
            connector_id="slack",
            org_id="org-1",
            kind="catalog",
            state="active",
            max_effect_class=DESTRUCTIVE,
        ),
        tool=rules.ToolPolicy(
            connector_id="slack",
            exposed_name=TOOL,
            tool_class=None,
            effect_class=READ,
            generic=False,
            catalog_floor=READ,
            max_effect_class=DESTRUCTIVE,
            approval_rule="default",
            data_class_out="private_derived",
            enabled=True,
            quarantined=False,
        ),
        calls_today=0,
        delegator_has_access=None,
    )
    return put(base, **changes)


DELEGATED = {
    "connection__principal_kind": "user_delegated",
    "connection__owner_principal_id": "user-u",
    "grant__delegating_user_id": "user-u",
    "grant__granted_by": "user-u",
    "delegator_has_access": True,
}


def delegated(**changes):
    """The same run using U's own connection under U's grant: allowed."""
    return service(**{**DELEGATED, **changes})


def summary(decision):
    return (decision.outcome, decision.refusal_code, decision.required_approver)


ALLOW = ("allow", None, None)
OWNER = ("require_approval", "approval_required", "owner")
DELEGATOR = ("require_approval", "approval_required", "delegator")


def refuse(code):
    return ("refuse", code, None)


def decide(facts):
    return summary(rules.evaluate_call(facts))


def test_both_base_cases_are_allowed():
    assert decide(service()) == ALLOW
    assert decide(delegated()) == ALLOW


# -- §3.2, first table: every check is required ----------------------------------------------

FIRST_TABLE = [
    # Connector active; tool not quarantined; tool in the pinned toolset
    ({"connector__state": "draft"}, "connector_not_active"),
    ({"connector__state": "admitted"}, "connector_not_active"),
    ({"connector__state": "revoked"}, "connector_not_active"),
    ({"connector__state": "quarantined"}, "connector_quarantined"),
    ({"connector__state": "degraded", "tool__effect_class": IDEM}, "connector_degraded"),
    ({"tool__quarantined": True}, "connector_quarantined"),
    ({"tool__enabled": False}, "tool_not_allowed"),
    ({"run__pinned_tools": frozenset({"mcp_slack_other"})}, "tool_not_allowed"),
    ({"run__pinned_tools": frozenset()}, "tool_not_allowed"),
    ({"tool_name": "mcp_slack_other"}, "tool_not_allowed"),
    # Connection active, secret healthy
    ({"connection__state": "pending"}, "connection_not_active"),
    ({"connection__state": "reauth_required"}, "connection_not_active"),
    ({"connection__state": "revoked"}, "connection_not_active"),
    ({"connection__secret_health": "expired"}, "connection_secret_unhealthy"),
    ({"connection__secret_health": "revoked"}, "connection_secret_unhealthy"),
    ({"connection__secret_health": "version_mismatch"}, "connection_secret_unhealthy"),
    ({"connection__secret_health": "unknown"}, "connection_secret_unhealthy"),
    # An active, unexpired grant for the exact tuple
    ({"grant": None}, "no_grant"),
    ({"grant__status": "revoked"}, "grant_revoked"),
    ({"grant__expires_at": NOW}, "grant_expired"),
    ({"grant__granted_at": NOW + timedelta(hours=1)}, "grant_invalid"),
    ({"grant__agent_principal_id": "agent-2"}, "grant_mismatch"),
    ({"grant__project_id": "project-2"}, "grant_mismatch"),
    ({"grant__org_id": "org-2"}, "grant_mismatch"),
    ({"grant__connection_id": "conn-2"}, "grant_mismatch"),
    ({"grant__connector_id": "github"}, "grant_mismatch"),
    ({"connection__connector_id": "github"}, "grant_mismatch"),
    ({"connection__org_id": "org-2"}, "grant_mismatch"),
    ({"connector__connector_id": "github"}, "grant_mismatch"),
    ({"connector__org_id": "org-2"}, "grant_mismatch"),
    ({"tool__connector_id": "github"}, "grant_mismatch"),
    ({"run__project_id": "project-2"}, "grant_mismatch"),
    ({"run__agent_principal_id": "agent-2"}, "grant_mismatch"),
    ({"run__org_id": "org-2"}, "grant_mismatch"),
    ({"grant__tool_names": frozenset({"mcp_slack_other"})}, "grant_mismatch"),
    ({"grant__tool_names": None, "grant__tool_class": "history"}, "grant_mismatch"),
    # Scope and destination
    ({"run__agent_scopes": frozenset({"campaign:read"})}, "mcp_scope_required"),
    ({"run__presented_destination": "elsewhere"}, "agent_destination_mismatch"),
    ({"run__presented_destination": None}, "agent_destination_mismatch"),
    (
        {"run__presented_destination": None, "run__enrolled_destination": None},
        "agent_destination_mismatch",
    ),
    # Ceilings
    ({"tool__effect_class": IDEM, "grant__max_effect_class": READ}, "effect_above_ceiling"),
    ({"tool__effect_class": IDEM, "connector__max_effect_class": READ}, "effect_above_ceiling"),
    ({"tool__effect_class": IDEM, "tool__max_effect_class": READ}, "effect_above_ceiling"),
    # Taint: T5 at the agent's own destination
    ({"run__destination_data_classes": frozenset({"public"})}, "data_class_refused"),
    ({"run__destination_data_classes": None}, "data_class_refused"),
    # Kill, stop, pause, budget and quota
    ({"run__guards__killed": True}, "killed"),
    ({"run__guards__stopped": True}, "run_stopped"),
    ({"run__guards__paused": True}, "run_paused"),
    ({"run__guards__over_budget": True}, "budget_exceeded"),
    ({"calls_today": 10}, "grant_quota_exceeded"),
]


@pytest.mark.parametrize("base", [service, delegated])
@pytest.mark.parametrize(("changes", "code"), FIRST_TABLE)
def test_every_required_check_refuses(base, changes, code):
    assert decide(base(**changes)) == refuse(code)


@pytest.mark.parametrize("base", [service, delegated])
def test_checks_that_pass(base):
    assert decide(base(connector__state="degraded")) == ALLOW
    assert decide(base(connection__secret_health="warning")) == ALLOW
    assert decide(base(calls_today=9)) == ALLOW
    by_class = {"grant__tool_names": None, "grant__tool_class": "history"}
    assert decide(base(**by_class, tool__tool_class="history")) == ALLOW


def test_every_failed_check_is_reported():
    decision = rules.evaluate_call(service(run__guards__killed=True, grant__status="revoked"))
    assert decision.refusal_code == "killed"
    assert [reason.split(":")[0] for reason in decision.reasons] == ["killed", "grant_revoked"]


def test_catalog_floor_overrides_a_lower_recorded_class():
    facts = service(tool__effect_class=READ, tool__catalog_floor=EXTERNAL)
    assert decide(facts) == OWNER


def on_connection(facts, connection_id, limit):
    return put(
        facts,
        connection__connection_id=connection_id,
        grant__connection_id=connection_id,
        connection__structural_effect_limit=limit,
    )


def test_no_limit_leaves_a_generic_tool_destructive():
    sql = service(tool__generic=True, tool__effect_class=READ)
    limited, full = on_connection(sql, "conn-1", READ), on_connection(sql, "conn-2", None)
    assert limited.tool == full.tool  # one policy, two connections
    assert decide(limited) == ALLOW
    assert decide(full) == OWNER
    # As destructive_or_financial, it is above any lower ceiling and never relaxed.
    assert decide(put(full, grant__max_effect_class=EXTERNAL)) == refuse("effect_above_ceiling")
    assert decide(put(limited, grant__max_effect_class=READ)) == ALLOW
    assert decide(put(full, tool__approval_rule="owner_relaxed")) == OWNER


@pytest.mark.parametrize(("limit", "untainted"), [(IDEM, ALLOW), (EXTERNAL, OWNER)])
def test_a_generic_tool_is_never_below_its_own_connections_limit(limit, untainted):
    """The policy is lowered to read_only for A; B's credential can still write."""
    sql = service(tool__generic=True, tool__effect_class=READ)
    a, b = on_connection(sql, "conn-1", READ), on_connection(sql, "conn-2", limit)
    assert a.tool == b.tool
    assert decide(a) == ALLOW
    assert decide(b) == untainted
    # B is a write of exactly its limit's class, not a read and not the worst case.
    for ceiling in EFFECTS:
        reachable = EFFECTS.index(limit) <= EFFECTS.index(ceiling)
        expected = untainted if reachable else refuse("effect_above_ceiling")
        assert decide(put(b, grant__max_effect_class=ceiling)) == expected
    assert decide(put(b, connector__state="degraded")) == refuse("connector_degraded")
    # T1: after untrusted content A still reads, and B's write needs a person, relaxed or not.
    tainted = {"run__taint_labels": frozenset({U})}
    assert decide(put(a, **tainted)) == ALLOW
    for rule in ("default", "owner_relaxed"):
        assert decide(put(b, **tainted, tool__approval_rule=rule)) == OWNER


def test_a_generic_tool_on_a_personal_connection_needs_the_limit_too():
    sql = delegated(tool__generic=True)
    assert decide(sql) == refuse("user_delegated_unavailable")
    assert decide(put(sql, connection__structural_effect_limit=READ)) == ALLOW
    assert decide(put(sql, connection__structural_effect_limit=IDEM)) == DELEGATOR


def test_a_structural_limit_lowers_nothing_by_itself():
    limited = {"connection__structural_effect_limit": READ, "tool__generic": True}
    assert decide(service(**limited, tool__effect_class=DESTRUCTIVE)) == OWNER
    assert decide(service(**limited, tool__catalog_floor=EXTERNAL)) == OWNER
    for limit in (None, *EFFECTS):  # a tool that is not generic ignores it
        assert decide(service(connection__structural_effect_limit=limit)) == ALLOW
        write = service(connection__structural_effect_limit=limit, tool__effect_class=EXTERNAL)
        assert decide(write) == OWNER


@pytest.mark.parametrize(
    ("path", "value"),
    [
        *(("tool__generic", value) for value in (None, 0, 1, "", "true", "yes", [True])),
        *(
            ("connection__structural_effect_limit", value)
            for value in (True, False, 0, 1, "", "none", "yes", "READ_ONLY", [READ])
        ),
    ],
)
def test_an_unread_generic_or_limit_fact_is_refused(path, value):
    for generic in (True, False):
        facts = service(tool__generic=generic, connection__structural_effect_limit=READ)
        assert decide(put(facts, **{path: value})) == refuse("invalid_record")


def test_a_limit_that_was_not_read_is_not_no_limit():
    """``None`` means "checked, no limit", so leaving the field out must not produce it."""
    fields = {field.name: field for field in dataclasses.fields(rules.Connection)}
    limit = fields["structural_effect_limit"]
    assert limit.default is dataclasses.MISSING
    assert limit.default_factory is dataclasses.MISSING


# -- §3.2, second table: situation x principal kind ------------------------------------------

UNATTENDED = {"grant__allow_unattended": True, "grant__max_effect_class": READ}
SCHEDULED = {"run__wake_source": "schedule", "run__on_behalf_of_principal_id": None}
CAMPAIGN = {
    "run__wake_source": "campaign",
    "run__on_behalf_of_principal_id": None,
    "run__campaign_involvement": "autonomous",
}
FOR_C = {"run__on_behalf_of_principal_id": "user-c"}
CUSTOM = {"connector__kind": "custom", "tool__catalog_floor": None}
SUBTASK = {
    "run__subtask_depth": 1,
    "run__parent": rules.ParentAuthority(
        pinned_tools=frozenset({TOOL}),
        max_effect_class=EXTERNAL,
        involvement="autonomous",
        taint_labels=frozenset(),
    ),
}
WRITE = {"tool__effect_class": EXTERNAL}
IDEMPOTENT = {"tool__effect_class": IDEM}
DESTROY = {"tool__effect_class": DESTRUCTIVE}

# situation, facts, service account, user-delegated
SECOND_TABLE = [
    ("woken by U, read", {}, ALLOW, ALLOW),
    ("woken by U, idempotent write", IDEMPOTENT, ALLOW, DELEGATOR),
    ("woken by U, write", WRITE, OWNER, DELEGATOR),
    ("scheduled, not granted", SCHEDULED, ALLOW, refuse("unattended_not_granted")),
    ("scheduled, granted, read", {**SCHEDULED, **UNATTENDED}, ALLOW, ALLOW),
    (
        "scheduled, granted, write",
        {**SCHEDULED, **UNATTENDED, **WRITE},
        refuse("effect_above_ceiling"),
        refuse("unattended_not_granted"),
    ),
    ("scheduled, write", {**SCHEDULED, **WRITE}, OWNER, refuse("unattended_not_granted")),
    ("campaign, not granted", CAMPAIGN, ALLOW, refuse("unattended_not_granted")),
    ("campaign, granted, read", {**CAMPAIGN, **UNATTENDED}, ALLOW, ALLOW),
    ("for C, B's delegation", FOR_C, ALLOW, refuse("delegator_mismatch")),
    ("for C, write", {**FOR_C, **WRITE}, OWNER, refuse("delegator_mismatch")),
    ("for C, unattended", {**FOR_C, **UNATTENDED}, ALLOW, refuse("delegator_mismatch")),
    ("subtask, read", SUBTASK, ALLOW, refuse("subtask_user_delegated")),
    ("subtask, write", {**SUBTASK, **WRITE}, OWNER, refuse("subtask_user_delegated")),
    (
        "subtask, scheduled, granted",
        {**SUBTASK, **SCHEDULED, **UNATTENDED},
        ALLOW,
        refuse("subtask_user_delegated"),
    ),
    ("destructive", DESTROY, OWNER, refuse("user_delegated_unavailable")),
    (
        "destructive, relaxed",
        {**DESTROY, "tool__approval_rule": "owner_relaxed"},
        OWNER,
        refuse("user_delegated_unavailable"),
    ),
    ("custom, read", CUSTOM, ALLOW, refuse("user_delegated_unavailable")),
    ("custom, idempotent", {**CUSTOM, **IDEMPOTENT}, OWNER, refuse("user_delegated_unavailable")),
    ("custom, write", {**CUSTOM, **WRITE}, OWNER, refuse("user_delegated_unavailable")),
]


@pytest.mark.parametrize(
    ("facts", "for_service", "for_user"),
    [row[1:] for row in SECOND_TABLE],
    ids=[row[0] for row in SECOND_TABLE],
)
def test_every_situation_and_principal_kind(facts, for_service, for_user):
    assert decide(service(**facts)) == for_service
    assert decide(delegated(**facts)) == for_user


@pytest.mark.parametrize("change", [code for code, _ in ALWAYS_HUMAN_ADDITIONS])
def test_registration_grant_and_credential_changes_are_never_by_an_agent(change):
    assert rules.authority_change_refusal(change, "human") is None
    for actor in ("agent", "worker", None, "", 1):
        assert rules.authority_change_refusal(change, actor) == "human_required"


@pytest.mark.parametrize("change", [None, "", "rename", 4, []])
def test_unknown_authority_change_is_refused(change):
    assert rules.authority_change_refusal(change, "human") == "invalid_record"


@pytest.mark.parametrize("facts", [service, delegated])
def test_no_grant_is_no_call_in_every_situation(facts):
    for situation in ({}, SCHEDULED, CAMPAIGN, FOR_C, SUBTASK, DESTROY, CUSTOM):
        assert decide(facts(**{**situation, "grant": None})) == refuse("no_grant")


# -- subtasks only narrow --------------------------------------------------------------------


def test_subtask_is_bounded_by_its_parent():
    def child(**changes):
        return service(**{**SUBTASK, **changes})

    tools = child(run__parent__pinned_tools=frozenset({"mcp_slack_other"}))
    assert decide(tools) == refuse("subtask_not_narrower")
    above = child(**WRITE, run__parent__max_effect_class=IDEM)
    assert decide(above) == refuse("effect_above_ceiling")
    assert decide(child(run__parent__involvement="hands_on")) == OWNER
    assert decide(child(**IDEMPOTENT)) == ALLOW
    assert decide(child(**IDEMPOTENT, run__parent__taint_labels=frozenset({U}))) == OWNER


@pytest.mark.parametrize(
    "changes",
    [
        {"run__subtask_depth": 2},
        {"run__subtask_depth": 1, "run__parent": None},
        {"run__subtask_depth": True},
        {"run__subtask_depth": 0},
        {"run__parent__max_effect_class": "junk"},
        {"run__parent__involvement": None},
        {"run__parent__pinned_tools": None},
        {"run__parent__taint_labels": None},
    ],
)
def test_malformed_subtask_is_refused(changes):
    assert decide(service(**{**SUBTASK, **changes})) == refuse("invalid_record")


# -- cross-user and cross-project ------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        # B's connection under U's grant, and the reverse
        ({"connection__owner_principal_id": "user-b"}, "grant_mismatch"),
        ({"grant__delegating_user_id": "user-b", "grant__granted_by": "user-b"}, "grant_mismatch"),
        ({"grant__delegating_user_id": None}, "grant_mismatch"),
        # An owner cannot grant another person's connection
        ({"grant__granted_by": "owner-1"}, "grant_invalid"),
        ({"grant__granted_by": "agent-1"}, "grant_invalid"),
        # The delegator must hold project access at call time
        ({"delegator_has_access": False}, "delegator_access_lost"),
        ({"delegator_has_access": None}, "delegator_access_lost"),
        # 30 days maximum
        ({"grant__expires_at": NOW + 29 * DAY + timedelta(seconds=1)}, "grant_invalid"),
    ],
)
def test_cross_user_refusals(changes, code):
    assert decide(delegated(**changes)) == refuse(code)


# Internally consistent foreign records: each differs from the run, not from each other.
B_OWNS = {
    "connection__owner_principal_id": "user-b",
    "grant__delegating_user_id": "user-b",
    "grant__granted_by": "user-b",
}
FOREIGN_ORG = {
    "grant__org_id": "org-2",
    "connection__org_id": "org-2",
    "connector__org_id": "org-2",
}


def test_another_persons_consistent_grant_and_connection_is_refused():
    assert decide(delegated(**B_OWNS)) == refuse("delegator_mismatch")
    # The same records serve B's own run, and U's grant does not reach B's connection there.
    for_b = {"run__on_behalf_of_principal_id": "user-b"}
    assert decide(delegated(**B_OWNS, **for_b)) == ALLOW
    assert decide(delegated(**for_b, connection__owner_principal_id="user-b")) == refuse(
        "grant_mismatch"
    )


@pytest.mark.parametrize("base", [service, delegated])
@pytest.mark.parametrize("wake", [{}, SCHEDULED, CAMPAIGN])
@pytest.mark.parametrize(
    "foreign",
    [
        FOREIGN_ORG,
        {**FOREIGN_ORG, "grant__project_id": "project-2"},
        {"connection__org_id": "org-2", "connector__org_id": "org-2"},
        {"run__org_id": "org-2", "run__project_id": "project-2"},
        {"grant__project_id": "project-2"},
        {"grant__project_id": "project-2", "grant__agent_principal_id": "agent-2"},
    ],
)
def test_consistent_records_of_another_organisation_or_project_are_refused(base, wake, foreign):
    assert decide(base(**{**wake, **UNATTENDED, **foreign})) == refuse("grant_mismatch")


def test_grant_duration_limit_is_the_delegation_limit():
    assert rules.MAX_USER_GRANT_DAYS == MAX_DELEGATION_DAYS
    assert decide(delegated(grant__expires_at=NOW + 29 * DAY)) == ALLOW
    assert decide(service(grant__expires_at=NOW + 300 * DAY)) == ALLOW


def test_facts_have_no_place_for_model_supplied_targets():
    names = {field.name for field in dataclasses.fields(rules.CallFacts)}
    assert names == {
        "now",
        "tool_name",
        "run",
        "grant",
        "connection",
        "connector",
        "tool",
        "calls_today",
        "delegator_has_access",
    }


# -- §4.3 through the whole evaluation -------------------------------------------------------

# effect -> hands_on, escalation, autonomous
SERVICE_MATRIX = {
    READ: (OWNER, ALLOW, ALLOW),
    IDEM: (OWNER, OWNER, ALLOW),
    EXTERNAL: (OWNER, OWNER, OWNER),
    DESTRUCTIVE: (OWNER, OWNER, OWNER),
}
UNAVAILABLE = refuse("user_delegated_unavailable")
DELEGATED_MATRIX = {
    READ: (DELEGATOR, ALLOW, ALLOW),
    IDEM: (DELEGATOR, DELEGATOR, DELEGATOR),
    EXTERNAL: (DELEGATOR, DELEGATOR, DELEGATOR),
    DESTRUCTIVE: (UNAVAILABLE, UNAVAILABLE, UNAVAILABLE),
}


@pytest.mark.parametrize("effect", EFFECTS)
@pytest.mark.parametrize("source", ["project", "campaign", "agent"])
def test_involvement_matrix_applies_whichever_input_sets_the_level(effect, source):
    for index, level in enumerate(LEVELS):
        changes = {"tool__effect_class": effect, f"run__{source}_involvement": level}
        assert decide(service(**changes)) == SERVICE_MATRIX[effect][index]
        assert decide(delegated(**changes)) == DELEGATED_MATRIX[effect][index]


FOR_U = {}
ABOVE = refuse("effect_above_ceiling")
MISMATCH = refuse("delegator_mismatch")
NOT_GRANTED = refuse("unattended_not_granted")
NO_SUBTASK = refuse("subtask_user_delegated")
GRANTED_READ = (DELEGATOR, DELEGATOR, ALLOW)  # §4.3 names unattended only under autonomous

# Wake category x allow_unattended x effect of a call on U's connection
# -> hands_on, escalation, autonomous. A grant with allow_unattended has a read_only ceiling.
WAKE_MATRIX = [
    (FOR_U, False, READ, (DELEGATOR, ALLOW, ALLOW)),
    (FOR_U, False, IDEM, (DELEGATOR, DELEGATOR, DELEGATOR)),
    (FOR_U, False, EXTERNAL, (DELEGATOR, DELEGATOR, DELEGATOR)),
    (FOR_U, False, DESTRUCTIVE, (UNAVAILABLE, UNAVAILABLE, UNAVAILABLE)),
    (FOR_U, True, READ, (DELEGATOR, ALLOW, ALLOW)),
    (FOR_U, True, IDEM, (ABOVE, ABOVE, ABOVE)),
    (FOR_U, True, EXTERNAL, (ABOVE, ABOVE, ABOVE)),
    (FOR_U, True, DESTRUCTIVE, (UNAVAILABLE, UNAVAILABLE, UNAVAILABLE)),
    (FOR_C, False, READ, (MISMATCH, MISMATCH, MISMATCH)),
    (FOR_C, False, IDEM, (MISMATCH, MISMATCH, MISMATCH)),
    (FOR_C, False, EXTERNAL, (MISMATCH, MISMATCH, MISMATCH)),
    (FOR_C, False, DESTRUCTIVE, (UNAVAILABLE, UNAVAILABLE, UNAVAILABLE)),
    # allow_unattended is for runs with no person, never for a run on behalf of someone else
    (FOR_C, True, READ, (MISMATCH, MISMATCH, MISMATCH)),
    (FOR_C, True, IDEM, (MISMATCH, MISMATCH, MISMATCH)),
    (FOR_C, True, EXTERNAL, (MISMATCH, MISMATCH, MISMATCH)),
    (FOR_C, True, DESTRUCTIVE, (UNAVAILABLE, UNAVAILABLE, UNAVAILABLE)),
    (SCHEDULED, False, READ, (NOT_GRANTED, NOT_GRANTED, NOT_GRANTED)),
    (SCHEDULED, False, IDEM, (NOT_GRANTED, NOT_GRANTED, NOT_GRANTED)),
    (SCHEDULED, False, EXTERNAL, (NOT_GRANTED, NOT_GRANTED, NOT_GRANTED)),
    (SCHEDULED, False, DESTRUCTIVE, (UNAVAILABLE, UNAVAILABLE, UNAVAILABLE)),
    (SCHEDULED, True, READ, GRANTED_READ),
    (SCHEDULED, True, IDEM, (NOT_GRANTED, NOT_GRANTED, NOT_GRANTED)),
    (SCHEDULED, True, EXTERNAL, (NOT_GRANTED, NOT_GRANTED, NOT_GRANTED)),
    (SCHEDULED, True, DESTRUCTIVE, (UNAVAILABLE, UNAVAILABLE, UNAVAILABLE)),
    (CAMPAIGN, False, READ, (NOT_GRANTED, NOT_GRANTED, NOT_GRANTED)),
    (CAMPAIGN, False, IDEM, (NOT_GRANTED, NOT_GRANTED, NOT_GRANTED)),
    (CAMPAIGN, False, EXTERNAL, (NOT_GRANTED, NOT_GRANTED, NOT_GRANTED)),
    (CAMPAIGN, False, DESTRUCTIVE, (UNAVAILABLE, UNAVAILABLE, UNAVAILABLE)),
    (CAMPAIGN, True, READ, GRANTED_READ),
    (CAMPAIGN, True, IDEM, (NOT_GRANTED, NOT_GRANTED, NOT_GRANTED)),
    (CAMPAIGN, True, EXTERNAL, (NOT_GRANTED, NOT_GRANTED, NOT_GRANTED)),
    (CAMPAIGN, True, DESTRUCTIVE, (UNAVAILABLE, UNAVAILABLE, UNAVAILABLE)),
]


@pytest.mark.parametrize(("wake", "unattended", "effect", "expected"), WAKE_MATRIX)
def test_every_wake_category_of_a_personal_connection(wake, unattended, effect, expected):
    changes = {**wake, **(UNATTENDED if unattended else {}), "tool__effect_class": effect}
    found = tuple(decide(delegated(**changes, run__agent_involvement=level)) for level in LEVELS)
    assert found == expected


@pytest.mark.parametrize("effect", EFFECTS)
@pytest.mark.parametrize("wake", [FOR_U, FOR_C, SCHEDULED, CAMPAIGN])
def test_wake_category_does_not_change_a_service_connection(wake, effect):
    for index, level in enumerate(LEVELS):
        facts = service(**wake, tool__effect_class=effect, run__agent_involvement=level)
        assert decide(facts) == SERVICE_MATRIX[effect][index]


# situation, effect -> service account by level, user-delegated at every level
SITUATION_MATRIX = [
    (SUBTASK, READ, (OWNER, ALLOW, ALLOW), NO_SUBTASK),
    (SUBTASK, IDEM, (OWNER, OWNER, ALLOW), NO_SUBTASK),
    (SUBTASK, EXTERNAL, (OWNER, OWNER, OWNER), NO_SUBTASK),
    (SUBTASK, DESTRUCTIVE, (ABOVE, ABOVE, ABOVE), NO_SUBTASK),  # above the parent's ceiling
    (CUSTOM, READ, (OWNER, ALLOW, ALLOW), UNAVAILABLE),
    (CUSTOM, IDEM, (OWNER, OWNER, OWNER), UNAVAILABLE),
    (CUSTOM, EXTERNAL, (OWNER, OWNER, OWNER), UNAVAILABLE),
    (CUSTOM, DESTRUCTIVE, (OWNER, OWNER, OWNER), UNAVAILABLE),
]


@pytest.mark.parametrize(("situation", "effect", "for_service", "for_user"), SITUATION_MATRIX)
def test_subtasks_and_custom_connectors_by_level(situation, effect, for_service, for_user):
    for index, level in enumerate(LEVELS):
        changes = {**situation, "tool__effect_class": effect, "run__agent_involvement": level}
        assert decide(service(**changes)) == for_service[index]
        assert decide(delegated(**changes)) == for_user


def test_owner_relaxation():
    relaxed = {**WRITE, "tool__approval_rule": "owner_relaxed"}
    assert decide(service(**relaxed)) == ALLOW
    assert decide(service(**relaxed, run__agent_involvement="escalation")) == OWNER
    assert decide(service(**relaxed, run__taint_labels=frozenset({U}))) == OWNER
    assert decide(service(**relaxed, **CUSTOM)) == OWNER
    assert decide(delegated(**relaxed)) == DELEGATOR


def test_effective_ceiling_is_the_minimum_of_every_input():
    decision = rules.evaluate_call(
        service(
            run__project_involvement="autonomous",
            run__campaign_involvement="escalation",
            grant__max_effect_class=EXTERNAL,
            connector__max_effect_class=IDEM,
        )
    )
    assert decision.effective_ceiling == rules.EffectiveCeiling(
        InvolvementLevel.ESCALATION, EffectClass.WRITE_IDEMPOTENT
    )


# -- taint through the whole evaluation ------------------------------------------------------


@pytest.mark.parametrize(
    ("labels", "effect", "for_service", "for_user"),
    [
        ({U}, READ, ALLOW, ALLOW),
        ({U}, IDEM, OWNER, DELEGATOR),  # T1
        ({U}, EXTERNAL, OWNER, DELEGATOR),
        ({U}, DESTRUCTIVE, OWNER, UNAVAILABLE),
        ({U, OWN}, READ, ALLOW, ALLOW),
        ({U, OTHER}, READ, OWNER, DELEGATOR),  # T2: a read can carry data out
        ({U, OWN, OTHER}, READ, OWNER, DELEGATOR),
        ({OTHER}, READ, ALLOW, ALLOW),
        ({OTHER}, IDEM, OWNER, DELEGATOR),
        ({"garbage"}, READ, OWNER, DELEGATOR),
    ],
)
def test_taint(labels, effect, for_service, for_user):
    changes = {"tool__effect_class": effect, "run__taint_labels": frozenset(labels)}
    assert decide(service(**changes)) == for_service
    assert decide(delegated(**changes)) == for_user


def test_approval_lists_the_taint_sources_and_names_the_delegator():
    decision = rules.evaluate_call(delegated(**WRITE, run__taint_labels=frozenset({U, OTHER})))
    assert decision.taint_sources == (OTHER, U)
    assert decision.required_approver_id == "user-u"
    assert [reason[:2] for reason in decision.reasons[1:]] == ["T1", "T2"]
    assert rules.evaluate_call(service(**WRITE)).required_approver_id is None


def test_personal_reads_are_private_at_the_destination_whatever_the_tool_declares():
    changes = {
        "tool__data_class_out": "public",
        "run__destination_data_classes": frozenset({"public"}),
    }
    assert decide(service(**changes)) == ALLOW
    assert decide(delegated(**changes)) == refuse("data_class_refused")


# -- fail closed -----------------------------------------------------------------------------

GARBAGE = (None, object(), "not valid", -1, (), {}, [None])


def field_paths(record, prefix=""):
    for field in dataclasses.fields(record):
        value, path = getattr(record, field.name), prefix + field.name
        yield path
        if dataclasses.is_dataclass(value):
            yield from field_paths(value, path + "__")


def read_path(record, path):
    for name in path.split("__"):
        record = getattr(record, name)
    return record


@pytest.mark.parametrize("base", [service, delegated])
@pytest.mark.parametrize("path", list(field_paths(service())))
def test_missing_or_garbage_in_any_field_is_refused(base, path):
    for value in GARBAGE:
        if value == read_path(base(), path):
            continue  # ``None`` is what this field already says
        if path == "run__taint_labels" and isinstance(value, tuple | list):
            continue  # a readable collection; a bad label inside is taint, tested above
        decision = rules.evaluate_call(base(**{path: value}))
        assert decision.outcome == "refuse", (path, value)
        assert decision.refusal_code in rules.REFUSAL_CODES - {"approval_required"}


@pytest.mark.parametrize("path", list(field_paths(SUBTASK["run__parent"], "run__parent__")))
def test_missing_or_garbage_parent_authority_is_refused(path):
    for value in GARBAGE:
        if path == "run__parent__taint_labels" and isinstance(value, tuple | list):
            continue  # as above: readable, and a bad label inside is taint
        assert decide(service(**{**SUBTASK, path: value}))[0] == "refuse", (path, value)


@pytest.mark.parametrize("value", [None, {}, "facts", 1])
def test_no_facts_is_refused(value):
    assert decide(value) == refuse("invalid_record")


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"now": NOW.replace(tzinfo=None)}, "invalid_record"),
        ({"grant__expires_at": (NOW + DAY).replace(tzinfo=None)}, "grant_invalid"),
        ({"grant__expires_at": NOW - 2 * DAY}, "grant_invalid"),
        ({"grant__tool_names": None}, "grant_invalid"),
        ({"grant__tool_class": "history"}, "grant_invalid"),
        ({"grant__tool_names": TOOL}, "grant_invalid"),
        ({"grant__allow_unattended": True}, "grant_invalid"),  # its ceiling is not read_only
        ({"run__pinned_tools": TOOL}, "invalid_record"),
        ({"run__campaign_involvement": None}, "invalid_record"),
        ({"run__agent_involvement": 3}, "invalid_record"),
        ({"run__project_involvement": "no_campaign"}, "invalid_record"),
        ({**CAMPAIGN, "run__campaign_involvement": "no_campaign"}, "invalid_record"),
        ({"run__wake_source": "schedule"}, "invalid_record"),  # still names a person
        ({"run__on_behalf_of_principal_id": None}, "invalid_record"),
        ({"tool__catalog_floor": None}, "invalid_record"),
        ({"connector__kind": "custom"}, "invalid_record"),  # still has a catalog floor
        ({"tool__data_class_out": "sealed"}, "data_class_refused"),
        ({"connection__owner_principal_id": "user-u"}, "invalid_record"),
        ({"delegator_has_access": True}, "invalid_record"),
    ],
)
def test_contradictory_records_are_refused(changes, code):
    assert decide(service(**changes)) == refuse(code)


@pytest.mark.parametrize("guard", ["killed", "stopped", "paused", "over_budget"])
@pytest.mark.parametrize("value", [None, 0, "", "no"])
def test_a_guard_that_was_not_read_does_not_pass(guard, value):
    assert decide(service(**{f"run__guards__{guard}": value}))[0] == "refuse"


# -- approvals -------------------------------------------------------------------------------


def decider(principal="owner-1", kind="human", is_owner=True):
    return rules.Decider(principal, kind, is_owner)


@pytest.mark.parametrize(
    ("facts", "who", "expected"),
    [
        (service, decider(), None),
        (service, decider("user-u", is_owner=False), "owner_only"),
        (service, decider(is_owner="yes"), "owner_only"),
        (service, decider("agent-1", "agent"), "self_approval"),
        (service, decider("agent-1"), "self_approval"),
        (service, decider("agent-2", "agent"), "human_required"),
        (service, decider(kind=None), "human_required"),
        (service, decider(None), "self_approval_undeterminable"),
        (service, None, "self_approval_undeterminable"),
        (delegated, decider("user-u", is_owner=False), None),
        (delegated, decider(), "approver_not_delegator"),
        (delegated, decider("user-c", is_owner=False), "approver_not_delegator"),
        (delegated, decider("agent-1", "agent"), "self_approval"),
        (delegated, decider("user-u", "agent"), "human_required"),
    ],
)
def test_who_may_approve(facts, who, expected):
    decision = rules.evaluate_call(facts(**WRITE))
    assert rules.approval_refusal(decision, who, "agent-1") == expected


def test_only_a_pending_approval_can_be_approved():
    allowed = rules.evaluate_call(service())
    refused = rules.evaluate_call(service(grant=None))
    for decision in (allowed, refused, None):
        assert rules.approval_refusal(decision, decider(), "agent-1") == "invalid_record"
    pending = rules.evaluate_call(service(**WRITE))
    assert rules.approval_refusal(pending, decider(), None) == "self_approval_undeterminable"


# -- refusal codes ---------------------------------------------------------------------------


def test_refusal_codes_are_complete_and_well_formed():
    constants = {
        value
        for name, value in vars(rules).items()
        if name.isupper() and isinstance(value, str) and name not in ("MCP_SCOPE", "NO_CAMPAIGN")
    }
    assert constants == rules.REFUSAL_CODES
    assert all(re.fullmatch(CODE, code) for code in rules.REFUSAL_CODES)


# -- monotonicity: every input only narrows (§3.3) -------------------------------------------


def random_facts(rng):
    """A well-formed case, biased towards passing so that restrictions have something to narrow."""
    personal, custom = rng.random() < 0.4, rng.random() < 0.2
    wake = rng.choice([{}, {}, SCHEDULED, CAMPAIGN])
    unattended = rng.random() < (0.8 if wake else 0.2)
    ceilings = (EXTERNAL, DESTRUCTIVE, DESTRUCTIVE, DESTRUCTIVE)
    changes = {
        **wake,
        "run__project_involvement": rng.choice((*LEVELS, "autonomous", "autonomous")),
        "run__agent_involvement": rng.choice((*LEVELS, "autonomous", "autonomous")),
        "run__taint_labels": frozenset(rng.sample([U, OWN, OTHER], rng.choice((0, 0, 1, 2)))),
        "tool__effect_class": rng.choice((READ, *EFFECTS)),
        "tool__generic": rng.random() < 0.3,
        "connection__structural_effect_limit": rng.choice((READ, READ, *EFFECTS, None)),
        "tool__approval_rule": rng.choice(("default", "owner_relaxed")),
        "tool__data_class_out": rng.choice(("public", "private_derived", "private")),
        "tool__max_effect_class": rng.choice(ceilings),
        "connector__max_effect_class": rng.choice(ceilings),
        "connector__state": rng.choice(("active", "active", "active", "degraded")),
        "grant__allow_unattended": unattended,
        "grant__max_effect_class": READ if unattended else rng.choice(ceilings),
    }
    if custom:
        changes |= CUSTOM
    if rng.random() < 0.2:
        changes |= SUBTASK
    if personal and rng.random() < 0.1 and not wake:
        changes |= FOR_C
    return (delegated if personal else service)(**changes)


def lower(path, order):
    def restrict(facts, rng):
        value = read_path(facts, path)
        if value == "no_campaign":
            return put(facts, **{path: rng.choice(order)})
        return put(facts, **{path: rng.choice(order[: order.index(value) + 1])})

    return restrict


def fixed(**changes):
    return lambda facts, rng: put(facts, **changes)


def add_label(label):
    return lambda facts, rng: put(facts, run__taint_labels=facts.run.taint_labels | {label})


def raise_effect(facts, rng):
    above = EFFECTS[EFFECTS.index(facts.tool.effect_class) :]
    return put(facts, tool__effect_class=rng.choice(above))


def weaken_limit(facts, rng):
    """The credential turns out to allow more: a stronger class, or no limit at all."""
    limit = facts.connection.structural_effect_limit
    above = () if limit is None else EFFECTS[EFFECTS.index(limit) :]
    return put(facts, connection__structural_effect_limit=rng.choice((*above, None)))


def become_custom(facts, rng):
    return put(facts, **CUSTOM)


def become_subtask(facts, rng):
    return put(facts, **SUBTASK) if facts.run.parent is None else facts


def lose_the_person(facts, rng):
    """A run woken by the delegator becomes a scheduled one.

    Only this direction is a restriction. The wake source is a category, not a level: a run on
    behalf of C is refused B's connection, while a run with nobody on whose behalf may read it
    under B's separate, explicit ``allow_unattended`` term (§3.2; §3.4 "except unattended
    read-only grants"). Going from C to nobody removes a disqualifying fact and no authority, so
    lowest-wins (§3.3) says nothing about it. ``WAKE_MATRIX`` states both cells by hand. For a
    service connection the person never matters, so every switch is checked.
    """
    run, owner = facts.run, facts.connection.owner_principal_id
    if run.wake_source != "human" or owner not in (None, run.on_behalf_of_principal_id):
        return facts
    return put(facts, **SCHEDULED)


def lose_access(facts, rng):
    personal = facts.connection.principal_kind == "user_delegated"
    return put(facts, delegator_has_access=False) if personal else facts


RESTRICTIONS = {
    "project level": lower("run__project_involvement", LEVELS),
    "campaign level": lower("run__campaign_involvement", LEVELS),
    "agent level": lower("run__agent_involvement", LEVELS),
    "grant ceiling": lower("grant__max_effect_class", EFFECTS),
    "connector ceiling": lower("connector__max_effect_class", EFFECTS),
    "tool ceiling": lower("tool__max_effect_class", EFFECTS),
    "tool effect raised": raise_effect,
    "tool found generic": fixed(tool__generic=True),
    "structural limit weakened": weaken_limit,
    "structural limit lost": fixed(connection__structural_effect_limit=None),
    "relaxation removed": fixed(tool__approval_rule="default"),
    "untrusted label": add_label(U),
    "own private label": add_label(OWN),
    "other private label": add_label(OTHER),
    "malformed label": add_label("garbage"),
    "unattended removed": fixed(grant__allow_unattended=False),
    "custom connector": become_custom,
    "became a subtask": become_subtask,
    "nobody on whose behalf": lose_the_person,
    "connector degraded": fixed(connector__state="degraded"),
    "destination narrowed": fixed(
        run__destination_data_classes=frozenset({"public", "private_derived"})
    ),
}
# Each of these must refuse whatever else holds.
FATAL = {
    "grant removed": fixed(grant=None),
    "grant revoked": fixed(grant__status="revoked"),
    "grant expired": fixed(grant__expires_at=NOW),
    "tool ungranted": fixed(grant__tool_names=frozenset()),
    "tool unpinned": fixed(run__pinned_tools=frozenset()),
    "tool quarantined": fixed(tool__quarantined=True),
    "tool disabled": fixed(tool__enabled=False),
    "connector quarantined": fixed(connector__state="quarantined"),
    "connection revoked": fixed(connection__state="revoked"),
    "secret expired": fixed(connection__secret_health="expired"),
    "scope removed": fixed(run__agent_scopes=frozenset()),
    "destination changed": fixed(run__presented_destination="elsewhere"),
    "quota used": fixed(calls_today=10),
    "killed": fixed(run__guards__killed=True),
    "stopped": fixed(run__guards__stopped=True),
    "paused": fixed(run__guards__paused=True),
    "over budget": fixed(run__guards__over_budget=True),
}


def assert_not_wider(before, after, why):
    assert after.outcome <= before.outcome, why
    low, high = after.effective_ceiling, before.effective_ceiling
    if low is not None and high is not None:
        assert low.involvement <= high.involvement, why
        assert low.effect_class <= high.effect_class, why


@pytest.mark.parametrize("name", [*RESTRICTIONS, "access lost"])
def test_a_restriction_never_widens(name):
    restrict = {**RESTRICTIONS, "access lost": lose_access}[name]
    rng = random.Random(f"mcp-{name}")
    narrowed = 0
    for _ in range(1500):
        facts = random_facts(rng)
        restricted = restrict(facts, rng)
        before, after = rules.evaluate_call(facts), rules.evaluate_call(restricted)
        assert_not_wider(before, after, (name, facts))
        narrowed += after.outcome < before.outcome
    # Removing an unattended term or adding a T2-only label matters rarely, but it must matter.
    assert narrowed > 0, "this restriction was never exercised"


@pytest.mark.parametrize("name", list(FATAL))
def test_a_failed_requirement_always_refuses(name):
    rng = random.Random(f"mcp-fatal-{name}")
    for _ in range(300):
        assert rules.evaluate_call(FATAL[name](random_facts(rng), rng)).outcome == "refuse"


def test_accumulated_restrictions_never_widen():
    rng = random.Random(103)
    seen = set()
    for _ in range(1500):
        facts = random_facts(rng)
        before = rules.evaluate_call(facts)
        seen.add(str(before.outcome))
        for name in rng.sample(list(RESTRICTIONS), 6):
            facts = RESTRICTIONS[name](facts, rng)
            after = rules.evaluate_call(facts)
            assert_not_wider(before, after, (name, facts))
            before = after
    assert seen == {"allow", "require_approval", "refuse"}


def test_every_pair_of_taint_labels_and_levels_is_ordered():
    """Exhaustive over labels x levels x effects for both kinds, not sampled."""
    pool = (U, OWN, OTHER, "garbage")
    sets = [frozenset(c) for n in range(5) for c in itertools.combinations(pool, n)]
    for base, effect, relaxed in itertools.product(
        (service, delegated), EFFECTS, ("default", "owner_relaxed")
    ):
        found = {
            (labels, level): rules.evaluate_call(
                base(
                    tool__effect_class=effect,
                    tool__approval_rule=relaxed,
                    run__taint_labels=labels,
                    run__agent_involvement=level,
                )
            ).outcome
            for labels in sets
            for level in LEVELS
        }
        for (low_set, low), (high_set, high) in itertools.product(found, repeat=2):
            if low_set >= high_set and LEVELS.index(low) <= LEVELS.index(high):
                assert found[low_set, low] <= found[high_set, high]
