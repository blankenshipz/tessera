"""The open-reservation list says when it is cut (ADR 0090). Synthetic state only."""

from __future__ import annotations

import sqlite3

import pytest
from test_model_spend_api import World, resolve


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def seed_open(world, count):
    """``count`` open copies of a reservation made through the API, each a second newer."""
    world.limits(per_call=5, daily=10_000)
    call = world.reserve(run="template").json()["call_id"]
    with sqlite3.connect(world.env.state / "tessera.sqlite3") as db:
        db.executemany(
            """INSERT INTO model_spend_calls (id, org_id, project_id, run_id, seq, provider_id,
            model, status, utc_day, reserved_micro, actor_principal_id, created_at)
            SELECT ?, org_id, project_id, 'seeded', ?, provider_id, model, 'reserved', utc_day,
            reserved_micro, actor_principal_id, ? FROM model_spend_calls WHERE id=?""",
            [
                (f"seeded_{n:03}", n, f"2020-01-01T00:{n // 60:02}:{n % 60:02}Z", call)
                for n in range(1, count + 1)
            ],
        )
    assert world.release(call).status_code == 200  # leaves exactly the seeded ones open


def listing(world, headers=None):
    body = world.read(headers=headers).json()
    return (
        [r["call_id"] for r in body["open_reservations"]],
        body["open_reservation_count"],
        body["open_reservations_truncated"],
    )


def test_only_open_reservations_are_counted(world):
    assert listing(world) == ([], 0, False)
    world.limits()
    calls = [world.reserve(seq=n).json()["call_id"] for n in (1, 2, 3)]
    world.settle(calls[0], 1)
    world.release(calls[1])
    assert listing(world) == ([calls[2]], 1, False)
    # An agent with the read scope sees the same.
    assert listing(world, world.agent(["model_spend:read"])) == ([calls[2]], 1, False)


@pytest.mark.parametrize("count,truncated", [(99, False), (100, False), (101, True), (130, True)])
def test_the_list_holds_the_oldest_100_and_says_when_it_is_cut(world, count, truncated):
    seed_open(world, count)
    expected = [f"seeded_{n:03}" for n in range(1, min(count, 100) + 1)]
    assert listing(world) == (expected, count, truncated)


def test_resolving_a_listed_reservation_brings_the_next_one_into_the_list(world):
    seed_open(world, 101)
    assert "seeded_101" not in listing(world)[0]
    assert resolve(world, "seeded_001").status_code == 200
    calls, count, truncated = listing(world)
    assert calls[-1] == "seeded_101" and (count, truncated) == (100, False)


def test_another_projects_reservations_are_not_counted(world):
    world.limits()
    world.reserve()
    elsewhere = world.env.plain.create_project(
        world.env.owner, "p2", "digest-p2", {"name": "elsewhere"}
    )[1]["id"]
    body = world.read(project=elsewhere).json()
    assert body["open_reservation_count"] == 0 and body["open_reservations_truncated"] is False
