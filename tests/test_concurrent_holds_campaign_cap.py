"""Two holds reserved at the same moment never exceed the campaign cap together.

Today a campaign's stages run one at a time (the exposure gate refuses a second hold while one
is open). The money bound does not rely on that: each hold is summed against the campaign cap
(held + settled + hold) inside its own write transaction. Here the lease-holding runner reserves
holds for two stages of one campaign from two threads at once, each in its own database
connection and transaction, with the exposure gate switched off in the test only, so both reach
the cap check. The cap has room for one: exactly one is reserved and the other is refused, and
the campaign's held money never passes the cap. A hold beside one that is still open (reserved,
not settled) is refused the same way. (A second runner process cannot write at all: the runner
lease fences every state write to one holder.)
"""

from __future__ import annotations

import threading

from campaign_runner_harness import World, stage_spec

from tessera_control.campaign_runner import CampaignRunner


def _campaign(tmp_path):
    world = World(tmp_path)
    env = world.env
    spec = env.spec(budget_cap_cents=10)
    spec["stages"] = [
        stage_spec(env, "a1", max_exposure_cents=6),
        stage_spec(env, "b2", max_exposure_cents=6),
    ]
    campaign = world.campaign(spec)
    # Running, with nothing reserved yet (the test drives the reservations itself).
    env.execute("UPDATE campaigns SET status='running' WHERE id=?", campaign["id"])
    return world, campaign["id"]


def _gate_off(monkeypatch):
    monkeypatch.setattr(CampaignRunner, "_provider_exposure", lambda *a, **k: False)
    monkeypatch.setattr(CampaignRunner, "_dropped_provider_exposure", lambda *a, **k: False)


def _leased(world):
    runner = CampaignRunner(world.env.state)
    with runner.store.runner_connection() as connection:
        assert runner._lease(connection)
    return runner


def _money(world, cid):
    return world.row(
        "SELECT held_cents, settled_cents, budget_cap_cents FROM campaigns WHERE id=?", cid
    )


def test_two_holds_at_the_same_moment_admit_only_what_the_cap_allows(tmp_path, monkeypatch):
    world, cid = _campaign(tmp_path)
    _gate_off(monkeypatch)
    barrier = threading.Barrier(2)
    results: dict[str, bool] = {}
    errors: list[BaseException] = []

    runner = _leased(world)

    def reserve(key):
        try:
            ctx = runner._load(cid)
            barrier.wait(timeout=30)
            results[key] = runner._reserve_hold(ctx, key, 6)
        except BaseException as error:  # noqa: BLE001 - surfaced below
            errors.append(error)

    threads = [threading.Thread(target=reserve, args=(key,)) for key in ("a1", "b2")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not errors, errors
    assert sorted(results.values()) == [False, True]
    statuses = sorted(
        row["status"]
        for row in world.env.query(
            "SELECT status FROM campaign_stage_attempts WHERE campaign_id=?", cid
        )
    )
    assert statuses == ["refused_budget", "reserved"]
    money = _money(world, cid)
    assert money["held_cents"] == 6
    assert money["held_cents"] + money["settled_cents"] <= money["budget_cap_cents"]


def test_a_hold_beside_an_open_one_is_refused_once_the_cap_is_used(tmp_path, monkeypatch):
    world, cid = _campaign(tmp_path)
    _gate_off(monkeypatch)
    runner = _leased(world)
    assert runner._reserve_hold(runner._load(cid), "a1", 6) is True
    # The first hold is still open (reserved, nothing settled) when the second is asked for.
    open_row = world.row(
        "SELECT status, settled_cents FROM campaign_stage_attempts WHERE stage_key='a1'"
    )
    assert open_row["status"] == "reserved" and open_row["settled_cents"] is None
    assert runner._reserve_hold(runner._load(cid), "b2", 6) is False
    assert runner._reserve_hold(runner._load(cid), "b2", 4) is False  # the stage is now refused
    money = _money(world, cid)
    assert money["held_cents"] == 6 <= money["budget_cap_cents"]
