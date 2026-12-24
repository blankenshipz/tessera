"""A repeated reservation never widens what was checked (ADR 0090, ADR 0142).

``world.reserve`` and ``bare.reserve`` send a new idempotency key every time, so each repeat below
reaches the ledger. Synthetic state only: no model call, no network, no key."""

from __future__ import annotations

import pytest
from test_model_spend_api import World, resolve
from test_model_spend_call_ownership import other_agent
from test_model_spend_integration import ledger
from test_reasoning_authority_grant import Bare

from tessera_agent.model_spend_client import UNAVAILABLE

SETTLED = "model_spend_already_settled"


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def bare(tmp_path):
    return Bare(tmp_path)


def ledger_rows(world):
    return [dict(r) for r in world.rows("SELECT * FROM model_spend_calls ORDER BY attempt")]


def test_an_exact_repeat_returns_the_stored_reservation(world):
    world.limits()
    first = world.reserve(cents=2.5).json()
    rows = ledger_rows(world)
    again = world.reserve(cents=2.5)
    assert again.status_code == 200 and again.json() == first
    assert first["allowed"] is True and "code" not in first
    assert ledger_rows(world) == rows and len(world.events("model_spend.reserved")) == 1


@pytest.mark.parametrize("cents", [2.6, 1, 0, 2.500001, 1000])
def test_a_repeat_with_another_worst_case_is_refused(world, cents):
    world.limits(per_call=5, daily=20)
    world.reserve(cents=2.5)
    rows = ledger_rows(world)
    assert world.reserve(cents=cents).status_code == 409
    assert ledger_rows(world) == rows
    assert world.read().json()["today"]["reserved_cents"] == 2.5


def test_a_repeat_must_name_the_same_grant(bare):
    bare.limits()
    paying, other = (bare.issue(budget_cents=3).json()["id"] for _ in range(2))
    first = bare.reserve(paying, worst=2).json()
    assert first["allowed"] is True
    assert bare.reserve(paying, worst=2).json() == first
    body = {
        "project_id": bare.project,
        "run_id": "direct",
        "seq": 1,
        "provider_id": "anthropic",
        "model": bare.rows("SELECT model FROM model_spend_calls")[0]["model"],
        "worst_case_cents": 2,
    }

    def without_grant(seq):
        return bare.client.post(
            "/model-spend/reservations",
            json={**body, "seq": seq},
            headers={**bare.agent, **bare.key()},
        )

    assert bare.reserve(other, worst=2).status_code == 409
    assert without_grant(1).status_code == 409
    # Nor can a grant be added to a call reserved without one.
    assert without_grant(2).json()["allowed"] is True
    assert bare.reserve(paying, worst=2, seq=2).status_code == 409
    assert len(bare.rows("SELECT * FROM model_spend_grant_links")) == 1
    assert bare.read(paying)["remaining_budget_cents"] == 1
    assert bare.read(other)["remaining_budget_cents"] == 3


def test_another_agent_cannot_use_the_open_or_settled_reservation(world):
    world.limits()
    call = world.reserve(cents=2).json()["call_id"]
    other = other_agent(world)
    assert world.reserve(cents=2, headers=other).status_code == 409
    world.settle(call, 1)
    assert world.reserve(cents=2, headers=other).status_code == 409
    assert len(ledger_rows(world)) == 1


@pytest.mark.parametrize("by", ["agent", "person"])
def test_a_repeat_of_a_settled_call_is_not_allowed(world, by):
    world.limits()
    first = world.reserve(cents=2).json()
    if by == "agent":
        assert world.settle(first["call_id"], 1.5).status_code == 200
    else:
        assert resolve(world, first["call_id"], "spent", actual_cents=1.5).status_code == 200
    again = world.reserve(cents=2)
    body = again.json()
    assert again.status_code == 200 and body["allowed"] is False and body["code"] == SETTLED
    assert body["status"] == "settled" and body["call_id"] == first["call_id"]
    assert body["settled_micro_cents"] == 1_500_000
    assert set(body) == {*first, "code"}  # additive: every earlier field is still there
    assert world.reserve(cents=3).status_code == 409  # a different amount is still a conflict
    assert len(ledger_rows(world)) == 1


def test_the_shipped_client_reads_the_settled_answer_as_not_allowed(world):
    world.limits()
    call = world.reserve(cents=2, run="run-1", seq=1).json()["call_id"]
    world.settle(call, 1)
    got = ledger(world).reserve("run-1", 1, 2)  # the client's own key: the ledger is asked
    assert not got.allowed and got.code == UNAVAILABLE and got.call_id is None


def test_a_released_call_is_retried_as_a_new_fully_checked_attempt(world):
    world.limits(per_call=3, daily=4)
    first = world.reserve(cents=1).json()["call_id"]
    assert world.release(first).status_code == 200
    over = world.reserve(cents=3.5).json()
    assert over["allowed"] is False and over["cap"] == "per_call"
    assert world.reserve(seq=2, cents=2).json()["allowed"] is True
    full = world.reserve(cents=3).json()
    assert full["allowed"] is False and full["cap"] == "daily"
    retry = world.reserve(cents=2).json()  # another amount than the released one, checked afresh
    assert retry["allowed"] is True and retry["call_id"] != first
    assert retry["reserved_micro_cents"] == 2_000_000
    assert world.reserve(cents=1).status_code == 409  # the open attempt is now what is compared
