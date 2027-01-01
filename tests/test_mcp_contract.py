"""The frozen route and refusal-code contract (MCP connector hub §4.3, §5.3)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tessera_control import (
    mcp_effects,
    mcp_grant_rules,
    mcp_idempotency,
    mcp_taint_rules,
    project_modules_api,
)
from tessera_control.mcp_idempotency import (
    MCP_ESCALATION_CODES,
    REFUSAL_CODES,
    REFUSAL_REGISTRY,
    ROUTES,
    route_problems,
)
from tessera_control.tool_registry import ESCALATION_CODES

MOBILE_CONTRACT = Path(__file__).parents[1] / "mobile/test/api/contract.test.ts"

# §5.3, one line per route.
TABLE = """
GET /mcp-connectors owner
GET /mcp-connectors/{connector} owner
POST /mcp-connectors owner_human
POST /mcp-connectors/{connector}/admit owner_human
POST /mcp-connectors/{connector}/revoke owner_human
POST /mcp-connectors/{connector}/test owner_human
GET /mcp-connectors/{connector}/snapshots owner_human
POST /mcp-connectors/{connector}/snapshots/{snapshot}/review owner_human
PUT /mcp-connectors/{connector}/tool-policy owner_human
GET /mcp-connections owner_or_connection_person
POST /mcp-connections owner_human
POST /mcp-connections/{connection}/confirm owner_human
POST /mcp-connections/{connection}/revoke owner_or_connection_person
POST /mcp-connectors/{connector}/oauth/start human_flow_owner
POST /mcp-oauth-flows/{flow}/confirm human_flow_owner
GET /mcp-oauth/callback unauthenticated_state_bound
GET /projects/{id}/mcp-grants owner_or_personal_delegator
POST /projects/{id}/mcp-grants owner_or_personal_delegator
POST /projects/{id}/mcp-grants/{grant}/revoke owner_or_personal_delegator
GET /projects/{id}/agent-tool-approvals owner_or_required_delegator
POST /projects/{id}/agent-tool-approvals/{approval}/decide owner_or_required_delegator
GET /projects/{id}/mcp-calls owner
"""


def test_every_route_is_present_exactly():
    assert mcp_idempotency.CONTRACT_VERSION == "mcp-hub-contract/1"
    found = [f"{route.method} {route.path} {route.access}" for route in ROUTES]
    assert found == TABLE.strip().splitlines()


@pytest.mark.parametrize("route", ROUTES, ids=lambda route: f"{route.method} {route.path}")
def test_routes_follow_the_segment_rules(route):
    assert route_problems(route.method, route.path) == ()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", "/mcp-connectors"),
        (None, "/mcp-connectors"),
        ("GET", None),
        ("GET", "mcp-connectors"),
        ("GET", "/mcp-connectors/"),
        ("GET", "/mcp_connectors"),
        ("GET", "/Mcp-connectors"),
        ("GET", "/mcp-connectors2"),
        ("GET", "/-mcp"),
        ("GET", "/mcp-credential-list"),
        ("GET", "/mcp-enrollments"),
        ("GET", "/mcp/{credential}"),
        ("GET", "/mcp/{Id}"),
        ("GET", "/mcp\n"),
        ("POST", "/admin/mcp-connectors"),
        ("POST", "/modules/{id}/admit"),
        ("PUT", "/trading/mcp"),
    ],
)
def test_bad_routes_are_reported(method, path):
    assert route_problems(method, path)


def test_mobile_forbidden_segments_are_the_ones_mobile_tests():
    text = MOBILE_CONTRACT.read_text(encoding="utf-8")
    # The whole statement is matched, so a changed subject, exemption or boundary is drift too.
    found = re.findall(
        r"^ +for \(const \[, , line\] of (COMMANDS|READS)\) (.*)expect\(line\)\.not\.toMatch"
        r"\(/\\/\(([^)]*)\)\(\\/\|\$\)/\);$",
        text,
        re.MULTILINE,
    )
    assert [(name, guard, tuple(words.split("|"))) for name, guard, words in found] == [
        (
            "COMMANDS",
            "if (!PROJECT_MODULE_COMMANDS.includes(line)) ",
            mcp_idempotency.MOBILE_FORBIDDEN_COMMAND_SEGMENTS,
        ),
        ("READS", "", mcp_idempotency.MOBILE_FORBIDDEN_READ_SEGMENTS),
    ]


def test_mobile_exempts_only_the_project_module_commands():
    text = MOBILE_CONTRACT.read_text(encoding="utf-8")
    (listed,) = re.findall(r"^const PROJECT_MODULE_COMMANDS = \[(.*)\];$", text, re.MULTILINE)
    exempt = mcp_idempotency.MOBILE_PROJECT_MODULE_COMMANDS
    # Mobile's table writes sample values for the parameters and leaves POST out.
    lines = [
        route.replace("{project_id}", "p1")
        .replace("{module_id}", "tessera.trading")
        .removeprefix("POST ")
        for route in exempt
    ]
    assert listed == ", ".join(f"'{line}'" for line in lines)
    served = {
        f"{method} {route.path}"
        for route in project_modules_api.router.routes
        for method in route.methods - {"GET", "HEAD"}
    }
    assert served == set(exempt)


# Upper-case text constants of the kernel modules that are not codes.
NOT_CODES = {
    "EXT_UNTRUSTED",
    "EXT_PRIVATE_PREFIX",
    "MALFORMED_LABEL",
    "MCP_SCOPE",
    "NO_CAMPAIGN",
    "OWNER_RESOLUTION_CHANGE",
    "CONTRACT_VERSION",
}


def test_every_code_constant_is_registered():
    constants = {
        name: value
        for module in (mcp_effects, mcp_grant_rules, mcp_taint_rules, mcp_idempotency)
        for name, value in vars(module).items()
        if re.fullmatch(r"[A-Z][A-Z_]*", name) and type(value) is str
    }
    assert constants.keys() >= NOT_CODES
    codes = {value for name, value in constants.items() if name not in NOT_CODES}
    assert codes == set(REFUSAL_CODES)
    assert mcp_grant_rules.REFUSAL_CODES <= set(REFUSAL_CODES)


def test_every_code_a_transition_gives_is_registered():
    steps = mcp_idempotency.LEGAL_TRANSITIONS.values()
    given = {code for step in steps for code in (step.code, step.model_code)} - {None}
    assert given <= set(REFUSAL_CODES)


def test_codes_are_unique_snake_case_with_a_meaning():
    assert len(REFUSAL_REGISTRY) == len(REFUSAL_CODES)
    for entry in REFUSAL_REGISTRY:
        assert re.fullmatch(r"[a-z]+(_[a-z]+)*", entry.code)
        assert 10 < len(entry.meaning) <= 100
        assert entry.meaning.endswith(".")
    assert len({entry.meaning for entry in REFUSAL_REGISTRY}) == len(REFUSAL_REGISTRY)


def test_codes_named_by_the_specification():
    assert set(REFUSAL_CODES) >= {
        "approval_required",
        "delegator_mismatch",
        "connector_quarantined",
        "connector_degraded",
        "tainted_run",
        "approver_not_delegator",
        "memory_write_tainted",
        "outcome_unknown_needs_owner",
        "tool_call_uncertain",
        "name_conflicts_sealed_policy",
        "custody_unavailable",
        "self_approval",
        "already_committed",
    }


def test_escalation_codes():
    specified = {"approval_required", "delegator_mismatch", "connector_quarantined", "tainted_run"}
    parked = {"outcome_unknown_needs_owner"}
    # ``outside_delegation`` is a control refusal, not one of the connector hub's codes.
    assert "outside_delegation" not in REFUSAL_CODES
    platform = ESCALATION_CODES - {"outside_delegation"}
    assert specified | parked | platform == MCP_ESCALATION_CODES


def test_always_human_additions_cover_the_owner_resolution():
    assert [name for name, _ in mcp_effects.ALWAYS_HUMAN_ADDITIONS] == [
        "connector_change",
        "connection_credential_change",
        "connector_grant_change",
        "schema_drift_review",
        "tool_policy_loosening",
        "outcome_unknown_resolution",
    ]
    assert mcp_idempotency.OWNER_RESOLUTION_CHANGE in dict(mcp_effects.ALWAYS_HUMAN_ADDITIONS)
