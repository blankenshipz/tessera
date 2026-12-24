"""Seat rules S3 and S4 at enrolment; local state only."""

import json
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient

from tessera_control.api import create_app
from tessera_control.external_agents import (
    ExternalAgentStore,
    SeatRuleViolation,
    enforce_seat_rules,
)
from tessera_control.store import Forbidden, _connect, canonical_digest

PROPOSE, DECIDE, HOST = "campaign:submit", "campaign:decide_delegated", "loop:pause"


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def enrol(env, actions, destination="planner.local", key=None):
    key = key or uuid.uuid4().hex
    body = {
        "kind": "agent",
        "audience": "control",
        "project_id": env.project["id"],
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        "external_agent": {"actions": actions, "destination": destination},
    }
    return ExternalAgentStore(env.state).issue_credential(
        env.owner, key, canonical_digest(body), body, "synthetic-" + key + "x" * 43
    )[1]


def counts(env):
    return tuple(
        env.query(f"SELECT count(*) FROM {table}")[0][0]
        for table in ("principals", "credentials", "external_agent_scopes")
    )


@pytest.fixture
def shared():
    """The columns the rule reads, without the store's UNIQUE on credentials.principal_id.

    The real schema allows one credential per principal, so only this table can hold the
    several credentials that the rule defensively adds up.
    """
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript(
        """CREATE TABLE credentials (
            id TEXT PRIMARY KEY, principal_id TEXT NOT NULL, kind TEXT NOT NULL,
            audience TEXT NOT NULL, project_id TEXT, parent_id TEXT, expires_at TEXT,
            revoked_at TEXT, created_at TEXT NOT NULL, created_by_principal_id TEXT);
        CREATE TABLE external_agent_scopes (
            credential_id TEXT PRIMARY KEY, actions_json TEXT NOT NULL,
            destination TEXT NOT NULL);"""
    )
    yield connection
    connection.close()


def add_credential(connection, principal_id, actions, *, revoked=None, hours=1):
    """Write one more credential for a principal, then apply the rule to it."""
    credential_id = "credential_" + uuid.uuid4().hex
    now = datetime.now(UTC)
    connection.execute(
        """INSERT INTO credentials (id, principal_id, kind, audience, project_id,
        parent_id, expires_at, revoked_at, created_at, created_by_principal_id)
        VALUES (?, ?, 'agent', 'control', 'project', NULL, ?, ?, ?, 'owner')""",
        (
            credential_id,
            principal_id,
            (now + timedelta(hours=hours)).isoformat(),
            revoked,
            now.isoformat(),
        ),
    )
    connection.execute(
        "INSERT INTO external_agent_scopes VALUES (?, ?, ?)",
        (credential_id, json.dumps(actions), "planner.local"),
    )
    enforce_seat_rules(connection, credential_id)


@pytest.mark.parametrize("destination", ["a2a:references", "A2A:peer", " a2a:peer"])
def test_s3_a_peer_seat_cannot_hold_loop_pause_and_leaves_nothing(env, destination):
    before = counts(env)
    with pytest.raises(SeatRuleViolation, match="S3"):
        enrol(env, ["context:read", HOST], destination)
    assert counts(env) == before


def test_s3_allows_the_peer_without_it_and_any_other_destination(env):
    enrol(env, ["context:read", "provenance:append"], "a2a:references")
    # Known limit: with no seat mark, a peer enrolled for this destination looks like a host.
    enrol(env, [HOST], "planner.local")


@pytest.mark.parametrize(
    "actions",
    [
        [PROPOSE, DECIDE, HOST],
        ["campaign:submit_cleared", DECIDE, HOST],
        ["modules:propose", "modules:decide_delegated", HOST],
        ["experiments:propose", DECIDE, HOST, "campaign:read"],
    ],
)
def test_s4_one_credential_cannot_hold_all_three_roles(env, actions):
    before = counts(env)
    with pytest.raises(SeatRuleViolation, match="S4"):
        enrol(env, actions)
    assert counts(env) == before


@pytest.mark.parametrize(
    "actions",
    [
        [PROPOSE, "campaign:read", HOST],  # a hosted agent
        [DECIDE, HOST],  # the documented delegated approver
        [PROPOSE, DECIDE],
        ["campaign:read", "review:read", HOST],
    ],
)
def test_s4_allows_existing_role_pairs(env, actions):
    assert enrol(env, actions)["credential_id"]


def test_s4_adds_up_the_credentials_of_one_principal(shared):
    add_credential(shared, "one", [PROPOSE])
    add_credential(shared, "one", [HOST])
    # The same scope on a different principal is the arrangement the rule asks for.
    add_credential(shared, "other", [DECIDE])
    with pytest.raises(SeatRuleViolation, match="S4"):
        add_credential(shared, "one", [DECIDE])


@pytest.mark.parametrize("gone", [{"revoked": "2026-01-01T00:00:00Z"}, {"hours": -1}])
def test_s4_ignores_credentials_that_can_no_longer_act(shared, gone):
    add_credential(shared, "one", [PROPOSE])
    add_credential(shared, "one", [HOST], **gone)
    add_credential(shared, "one", [DECIDE])


def test_a_refusal_is_a_forbidden_and_the_key_stays_usable(env):
    assert issubclass(SeatRuleViolation, Forbidden)
    with pytest.raises(Forbidden):
        enrol(env, [PROPOSE, DECIDE, HOST], key="same-key")
    assert enrol(env, [PROPOSE], key="same-key")["credential_id"]


def test_a_credential_without_external_scopes_is_not_affected(env):
    credential_id = env.query("SELECT id FROM credentials LIMIT 1")[0][0]
    with _connect(env.state / "tessera.sqlite3") as connection:
        assert enforce_seat_rules(connection, credential_id) is None


@pytest.mark.parametrize(
    ("actions", "destination", "status"),
    [
        ([PROPOSE, DECIDE, HOST], "planner.local", 403),
        ([HOST], "a2a:references", 403),
        ([PROPOSE, HOST], "planner.local", 201),
        ([DECIDE, HOST], "planner.local", 201),
        (None, None, 201),
    ],
)
def test_the_credentials_route_enforces_the_seat_rules(env, actions, destination, status):
    name, value = (env.state / "owner.header").read_text().strip().split(": ", 1)
    body = {
        "token": "synthetic-seat-route-" + "x" * 43,
        "kind": "agent",
        "audience": "control",
        "project_id": env.project["id"],
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }
    if actions is not None:
        body["external_agent"] = {"actions": actions, "destination": destination}
    before = counts(env)
    client = TestClient(create_app(env.state), raise_server_exceptions=False)
    answer = client.post("/credentials", headers={name: value, "Idempotency-Key": "c"}, json=body)
    assert answer.status_code == status, answer.text
    assert (counts(env) == before) is (status == 403)
