"""Only the agent that reserved a model call may settle or release it (ADR 0090).

Synthetic state only: no model call, no network, no key."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

import pytest
from reasoning_grant_world import DESTINATION
from test_agent_authority import post
from test_model_spend_api import RECORD, World, resolve
from test_reasoning_authority_grant import SPEND_ACTIONS, Bare

UNKNOWN = "modelspend_" + "0" * 32


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def other_agent(world, name="agent-b"):
    """A second enrolled agent: same project, destination and scope as ``world.agent()``."""
    return world.credential(
        name,
        kind="agent",
        project_id=world.project,
        external_agent={"actions": RECORD, "destination": "planner.local"},
    )


def call_row(world, call_id):
    return dict(world.rows("SELECT * FROM model_spend_calls WHERE id=?", call_id)[0])


def test_the_reserving_agent_settles_and_releases_its_own_calls(world):
    world.limits()
    settled = world.reserve(seq=1).json()["call_id"]
    released = world.reserve(seq=2).json()["call_id"]
    assert world.settle(settled, 0.5).status_code == 200
    assert world.release(released).status_code == 200
    assert call_row(world, settled)["resolution"] == "agent_settled"
    assert call_row(world, released)["resolution"] == "agent_released"


def test_another_agent_cannot_close_the_call_and_it_still_counts(world):
    world.limits(per_call=3, daily=3)
    call = world.reserve(seq=1, cents=3).json()["call_id"]
    before, other = call_row(world, call), other_agent(world)
    settle, release = world.settle(call, 0, headers=other), world.release(call, headers=other)
    assert settle.status_code == release.status_code == 404
    # The answer is the unknown call's, so the call's existence is not confirmed.
    assert settle.json() == world.settle(UNKNOWN, 0, headers=other).json()
    assert release.json() == world.release(UNKNOWN, headers=other).json()
    assert call_row(world, call) == before and before["status"] == "reserved"
    assert world.events("model_spend.settled") == world.events("model_spend.released") == []
    # The day stays full for both agents.
    for headers in (other, None):
        refused = world.reserve(seq=2, cents=0.5, headers=headers).json()
        assert refused["allowed"] is False and refused["cap"] == "daily"
    assert world.settle(call, 1).status_code == 200  # the owner still closes it


def test_a_closed_call_is_not_found_for_another_agent_either(world):
    world.limits()
    settled = world.reserve(seq=1).json()["call_id"]
    released = world.reserve(seq=2).json()["call_id"]
    world.settle(settled, 1)
    world.release(released)
    other = other_agent(world)
    assert world.settle(settled, 1, headers=other).status_code == 404  # the exact settlement
    assert world.release(released, headers=other).status_code == 404


def test_an_agent_of_another_project_gets_the_same_not_found(world):
    world.limits()
    call = world.reserve().json()["call_id"]
    elsewhere = world.env.plain.create_project(
        world.env.owner, "p2", "digest-p2", {"name": "elsewhere"}
    )[1]["id"]
    stranger = world.credential(
        "stranger",
        kind="agent",
        project_id=elsewhere,
        external_agent={"actions": RECORD, "destination": "planner.local"},
    )
    got = world.release(call, headers=stranger)
    assert got.status_code == 404
    assert got.json() == world.release(UNKNOWN, headers=stranger).json()


def test_a_failed_release_leaves_the_grant_budget_held(tmp_path):
    bare = Bare(tmp_path)
    bare.limits()
    grant = bare.issue(budget_cents=3).json()["id"]
    call = bare.reserve(grant, worst=2).json()["call_id"]
    token = "synthetic-second-agent-" + secrets.token_hex(16)
    post(
        bare.client,
        bare.owner,
        "/credentials",
        {
            "token": token,
            "kind": "agent",
            "audience": "control",
            "project_id": bare.project,
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            "external_agent": {"destination": DESTINATION, "actions": SPEND_ACTIONS},
        },
    )
    second = {"Authorization": "Bearer " + token, "X-Agent-Destination": DESTINATION}
    for path, body in (
        ("release", {"reason": "not_sent"}),
        ("settlement", {"actual_cents": 0, "receipt_sha256": "c" * 64}),
    ):
        answer = bare.client.post(
            f"/model-spend/reservations/{call}/{path}", json=body, headers={**second, **bare.key()}
        )
        assert answer.status_code == 404
    assert bare.read(grant)["remaining_budget_cents"] == 1


@pytest.mark.parametrize("outcome", ["not_sent", "spent"])
def test_a_person_resolves_the_open_call_of_a_replaced_credential(world, outcome):
    """Re-enrolment makes a new principal, so the successor cannot close the old call."""
    world.limits(per_call=3, daily=3)
    old = world.agent()
    call = world.reserve(seq=1, cents=3, headers=old).json()["call_id"]
    owner = call_row(world, call)["actor_principal_id"]
    (credential,) = world.rows("SELECT id FROM credentials WHERE principal_id=?", owner)
    world.env.plain.revoke_credential(world.env.owner, credential["id"], "revoke-old", "d")
    assert world.release(call, headers=old).status_code == 401
    new = other_agent(world, "successor")
    assert world.release(call, headers=new).status_code == 404
    assert world.reserve(seq=1, cents=3, headers=new).status_code == 409
    (listed,) = world.read().json()["open_reservations"]
    assert listed["call_id"] == call
    over = {"actual_cents": 1} if outcome == "spent" else {}
    assert resolve(world, call, outcome, **over).status_code == 200
    assert world.read().json()["open_reservations"] == []
    if outcome == "not_sent":  # the successor may now retry the call as its own
        retry = world.reserve(seq=1, cents=3, headers=new).json()
        assert retry["allowed"] is True and retry["call_id"] != call
        assert call_row(world, retry["call_id"])["actor_principal_id"] != owner
        assert world.release(retry["call_id"], headers=new).status_code == 200
