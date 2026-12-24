"""ADR 0122: another project's delegation is not found, and its history takes no foreign row."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from test_delegated_decisions import GateHarness, World, _terms
from test_delegation_rules import _rule

from tessera_control.api import create_app
from tessera_control.delegated_decisions import DelegationRefused
from tessera_control.store import NotFound, Store, canonical_digest

MISSING = "deleg_" + "0" * 32
NOT_FOUND = "Approval delegation was not found."


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


@pytest.fixture
def gate(tmp_path):
    return GateHarness(tmp_path)


def _other_project(w):
    body = {"name": "project B"}
    return w.env.plain.create_project(w.env.owner, "project-b", canonical_digest(body), body)[1]


def _foreign_delegation(w, **over):
    """A delegation a person signed in project B; ``w``'s agents and campaigns are project A's."""
    mine, w.env.project = w.env.project, _other_project(w)
    try:
        return w.create(**over)
    finally:
        w.env.project = mine


def _foreign_gate_delegation(gate):
    mine = gate.world.project
    gate.world.project = gate.world.post("/projects", {"name": "project B"})
    try:
        return gate.delegation(_rule(gate.world, gate.lock))
    finally:
        gate.world.project = mine


def _gate_person(gate):
    """An org-wide human session in the gate world."""
    body = {
        "kind": "human_session",
        "audience": "control",
        "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
    }
    token = "synthetic-gate-person-token-" + "x" * 30
    store = Store(gate.world.state)
    store.issue_credential(gate.world.owner, "cred-person", canonical_digest(body), body, token)
    return store.authenticate(token)


def _gate_count(gate, table):
    with gate.world.db() as connection:
        return connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _nothing_recorded(w):
    assert w.env.query("SELECT COUNT(*) FROM delegated_decisions")[0][0] == 0
    assert w.env.events("campaign.delegation_escalated") == []


@pytest.mark.parametrize("state", ["active", "revoked"])
def test_approve_with_another_projects_delegation_is_the_404_of_a_missing_id(w, state):
    foreign, campaign = _foreign_delegation(w), w.campaign()
    if state == "revoked":  # the other delegation's state must not show either
        w.revoke(foreign)
    seen = []
    for ident in (foreign["id"], MISSING):
        with pytest.raises(NotFound) as refused:
            w.approve(campaign, {"id": ident})
        seen.append(str(refused.value))
    assert seen == [NOT_FOUND, NOT_FOUND]
    _nothing_recorded(w)
    history = w.store.get_approval_delegation(w.env.human(), foreign["id"])
    assert history["decisions"] == []
    assert w.env.query("SELECT status FROM campaigns WHERE id=?", campaign["id"])[0][0] == (
        "submitted"
    )


def test_a_stale_revision_does_not_reveal_that_the_foreign_delegation_exists(w):
    foreign, campaign = _foreign_delegation(w), w.campaign()
    for ident in (foreign["id"], MISSING):
        with pytest.raises(NotFound):
            w.approve(campaign, {"id": ident}, expected_revision=campaign["revision"] + 1)


def test_a_gate_decision_with_another_projects_delegation_is_the_same_404(gate):
    foreign = _foreign_gate_delegation(gate)
    for ident in (foreign, MISSING):
        with pytest.raises(NotFound) as refused:
            gate.decide(ident)
        assert str(refused.value) == NOT_FOUND
    assert _gate_count(gate, "delegated_decisions") == 0
    assert _gate_count(gate, "campaign_gate_decisions") == 0


def test_both_routes_answer_the_same_404_body(w):
    foreign, campaign = _foreign_delegation(w), w.campaign()
    w.agent()
    client = TestClient(create_app(w.env.state))
    headers = {
        "Authorization": "Bearer synthetic-decider-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }
    bodies = {
        "delegated-approval": {"expected_spec_digest": campaign["spec_digest"]},
        "delegated-gate-decision": {"rule": "primary"},
    }
    for route, extra in bodies.items():
        answers = [
            client.post(
                f"/campaigns/{campaign['id']}/{route}",
                json={
                    "delegation_id": ident,
                    "expected_revision": campaign["revision"],
                    **extra,
                },
                headers={**headers, "Idempotency-Key": uuid.uuid4().hex},
            )
            for ident in (foreign["id"], MISSING)
        ]
        assert [a.status_code for a in answers] == [404, 404], answers[0].text
        assert answers[0].json() == answers[1].json()
        assert answers[0].json()["detail"] == NOT_FOUND
    _nothing_recorded(w)


def test_an_org_wide_approver_still_gets_wrong_project_and_no_row_is_written(w):
    foreign, campaign = _foreign_delegation(w), w.campaign()
    with pytest.raises(DelegationRefused) as refused:
        w.approve(campaign, foreign, actor=w.env.human())
    assert refused.value.reasons == ["wrong_project"]
    assert refused.value.escalation_recorded is False
    assert "has been asked" not in str(refused.value)
    _nothing_recorded(w)


def test_an_org_wide_gate_decider_still_gets_wrong_project_and_no_row_is_written(gate):
    foreign = _foreign_gate_delegation(gate)
    gate.agent = _gate_person(gate)
    with pytest.raises(DelegationRefused) as refused:
        gate.decide(foreign)
    assert "wrong_project" in refused.value.reasons
    assert refused.value.escalation_recorded is False
    assert _gate_count(gate, "delegated_decisions") == 0


@pytest.mark.parametrize("who", ["agent", "person"])
def test_a_same_project_refusal_is_still_recorded_for_the_owner(w, who):
    delegation, campaign = w.create(terms=_terms(per_run=5)), w.campaign(cap=10)
    actor = w.agent() if who == "agent" else w.env.human()
    with pytest.raises(DelegationRefused) as refused:
        w.approve(campaign, delegation, actor=actor)
    assert refused.value.escalation_recorded is True
    (row,) = w.decisions(delegation["id"])
    assert (row["outcome"], row["project_id"]) == ("escalated", delegation["project_id"])
