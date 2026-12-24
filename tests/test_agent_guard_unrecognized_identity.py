"""The shared agent-credential guard needs a positive agent identity: a reply that is empty,
partial or of an unknown role or kind is refused, not only one that is visibly an owner's.
Synthetic only."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from tessera_control.agent_credential_guard import (
    AGENT_TOKEN_UNVERIFIED,
    EXIT_CREDENTIAL_REFUSED,
    OWNER_CREDENTIAL_REFUSED,
    AgentCredentialRefused,
    check_agent_credential,
    refuse_owner_credential,
)
from tessera_control.api import create_app
from tessera_control.store import initialize_state

AGENT = {"role": "agent", "kind": "agent", "credential_id": "credential_1"}
# What the reasoning runtime's older test doubles answer to every path, ``GET /me`` included.
GRANT = {
    "revision": 1,
    "epoch": 1,
    "status": "active",
    "effective_status": "active",
    "remaining_budget_cents": 50,
    "bounds": {"subject_credential_id": "agent1", "destination": "lab"},
}


class Control:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def call(self, method, path):
        self.calls.append((method, path))
        return self.reply


@pytest.mark.parametrize(
    "reply",
    [
        {},
        None,
        [],
        "agent",
        {"credential_id": "credential_1"},
        {"kind": "agent", "credential_id": "credential_1"},
        {"role": "agent", "credential_id": "credential_1"},
        {**AGENT, "role": "service"},
        {**AGENT, "role": None},
        {**AGENT, "role": ["agent"]},
        {**AGENT, "kind": "something-new"},
        {**AGENT, "kind": "worker"},
        {**AGENT, "kind": None},
        {**AGENT, "kind": ["agent"]},  # unhashable: refused, not a TypeError
        {**AGENT, "credential_id": ""},
        {**AGENT, "credential_id": None},
        {**AGENT, "credential_id": 7},
    ],
)
def test_a_reply_that_does_not_identify_an_agent_is_unverified(reply, capsys):
    control = Control(reply)
    with pytest.raises(AgentCredentialRefused) as refused:
        check_agent_credential(control)
    assert refused.value.code == AGENT_TOKEN_UNVERIFIED
    assert control.calls == [("GET", "/me")]  # an answered /me never falls back to the status route
    assert refuse_owner_credential(Control(reply), "prog") == EXIT_CREDENTIAL_REFUSED
    assert capsys.readouterr().err == f"prog: configuration error ({AGENT_TOKEN_UNVERIFIED})\n"


@pytest.mark.parametrize(
    "reply",
    [
        {"role": "human", "kind": "local_owner", "credential_id": "credential_1"},
        {"role": "human", "kind": "human_session"},
        {"role": "human"},
        {"role": "human", "kind": ["x"]},
        {"kind": "local_owner"},
        {"role": "agent", "kind": "local_owner", "credential_id": ""},
    ],
)
def test_an_owner_or_person_reply_keeps_its_own_code(reply):
    with pytest.raises(AgentCredentialRefused) as refused:
        check_agent_credential(Control(reply))
    assert refused.value.code == OWNER_CREDENTIAL_REFUSED


@pytest.mark.parametrize("reply", [AGENT, {"role": "agent", "kind": "agent"}])
def test_an_agent_reply_is_accepted(reply):
    assert check_agent_credential(Control(reply)) == reply
    assert refuse_owner_credential(Control(reply), "prog") is None


@pytest.mark.parametrize("reply", [GRANT, {**GRANT, "project_id": "project1"}])
def test_a_grant_document_without_any_identity_is_accepted_as_a_legacy_double(reply):
    assert check_agent_credential(Control(reply)) == reply
    assert refuse_owner_credential(Control(reply), "prog") is None


@pytest.mark.parametrize(
    "reply",
    [
        *[{k: v for k, v in GRANT.items() if k != missing} for missing in GRANT],
        {**GRANT, "bounds": None},
        {**GRANT, "bounds": {}},
        {**GRANT, "bounds": ["subject_credential_id"]},
        {**GRANT, "bounds": {"subject_credential_id": ""}},
        {**GRANT, "bounds": {"subject_credential_id": 7}},
        # any identity field at all: judged on role and kind, never on the grant shape
        {**GRANT, "role": "agent"},
        {**GRANT, "kind": "agent"},
        {**GRANT, "role": None},
        {**GRANT, "kind": None},
        {**GRANT, "role": None, "kind": None},
        {**GRANT, "role": "service", "kind": "agent"},
        {**GRANT, "role": "agent", "kind": "something-new"},
        {**GRANT, "role": "agent", "kind": "worker"},
        {**GRANT, "credential_id": "credential_1"},
        {**GRANT, "principal_id": "principal_1"},
    ],
)
def test_a_partial_grant_or_one_with_an_identity_field_is_unverified(reply):
    with pytest.raises(AgentCredentialRefused) as refused:
        check_agent_credential(Control(reply))
    assert refused.value.code == AGENT_TOKEN_UNVERIFIED


@pytest.mark.parametrize(
    "identity",
    [
        {"role": "human"},
        {"kind": "local_owner"},
        {"kind": "human_session"},
        {"role": "human", "kind": "local_owner"},
        {"role": "human", "kind": "agent"},
        {"role": "agent", "kind": "local_owner"},
    ],
)
def test_a_grant_shape_never_hides_an_owner_or_a_person(identity):
    with pytest.raises(AgentCredentialRefused) as refused:
        check_agent_credential(Control({**GRANT, **identity}))
    assert refused.value.code == OWNER_CREDENTIAL_REFUSED


def test_the_control_planes_real_replies(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    owner = {"Authorization": (state / "owner.header").read_text().strip().split(": ", 1)[1]}
    client = TestClient(create_app(state))

    def post(path, body):
        headers = {**owner, "Idempotency-Key": secrets.token_hex(8)}
        response = client.post(path, headers=headers, json=body)
        assert response.status_code == 201, response.text
        return response.json()

    class Http:
        def __init__(self, headers):
            self.headers = headers

        def call(self, method, path):
            response = client.request(method, path, headers=self.headers)
            response.raise_for_status()
            return response.json()

    project = post("/projects", {"name": "P"})["id"]

    def issue(kind, audience):
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        issued = post(
            "/credentials",
            {
                "token": token,
                "kind": kind,
                "audience": audience,
                "project_id": project,
                "expires_at": expires,
            },
        )
        return issued["credential_id"], Http({"Authorization": f"Bearer {token}"})

    # The legacy rule's premise: every real reply says who it is and none looks like a grant.
    credential_id, agent = issue("agent", "control")
    for real in (Http(owner), agent):
        me = real.call("GET", "/me")
        assert me["role"] and me["kind"] and me.keys().isdisjoint(GRANT)
    assert check_agent_credential(agent)["credential_id"] == credential_id
    with pytest.raises(AgentCredentialRefused) as refused:
        check_agent_credential(Http(owner))
    assert refused.value.code == OWNER_CREDENTIAL_REFUSED
    with pytest.raises(AgentCredentialRefused) as refused:  # /me never answers a worker credential
        check_agent_credential(issue("worker", "worker")[1])
    assert refused.value.code == AGENT_TOKEN_UNVERIFIED
