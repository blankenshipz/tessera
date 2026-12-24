"""ADR 0269, driven through the real campaign runner and Salad stage driver.

After control records ``campaign.hung_live_check_end_requested`` behind its own gate, the next
runner tick moves the fenced ``running`` attempt to ``unknown`` (today's silent-executor exit),
in every campaign state where a hang can sit: running, steering-paused, stopping and
cancel-requested. The action itself releases no money: the hold stays, unsettled, until the
existing reconcile settles it; then a new hold is possible again.

Fakes only (the Salad campaign world, its guardian reader and executor doubles; no network).
The gate's fence read and clock are pinned exactly as in ``test_end_hung_live_check``."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset, salad_stage  # noqa: F401

from tessera_control import agent_campaign_ops as ops
from tessera_control.store import canonical_digest

FIRST = "2026-12-05T01:00:00.000000Z"
OPEN = datetime(2026, 12, 5, 1, 0, tzinfo=UTC) + timedelta(seconds=7200 + 1800)


def _hung(tmp_path, monkeypatch) -> SaladWorld:
    """A Salad attempt executing on a sent route, its grant fenced and the gate open."""
    stage = lambda env: salad_stage(env, retry={"max_attempts": 1, "infra_retries": 1})  # noqa: E731
    world = SaladWorld(tmp_path, stages=lambda env: [stage(env)])
    world.to_route_started()
    row = world.salad()
    world.env.store.mark_salad_executing(world.worker, row["attempt_id"], world.key("executing"))
    world.claim("create")
    world.claim("start")
    assert world.salad()["phase"] == "executing"
    monkeypatch.setattr(
        ops,
        "fence_state",
        lambda _c, _g: {
            "fenced": True,
            "first_issued_at": FIRST,
            "grant_status": "cancel_requested",
        },
    )
    monkeypatch.setattr(ops, "_now", lambda: OPEN)
    # The runner stays inside the route window: only the recorded end may make it unknown.
    start = datetime.fromisoformat(world.salad()["updated_at"])
    start = start if start.tzinfo else start.replace(tzinfo=UTC)
    world.runner.now = lambda: start + timedelta(seconds=60)
    world.env.execute(
        "UPDATE execution_leases SET renewed_at=?, expires_at=? WHERE id=?",
        start.isoformat(),
        (start + timedelta(minutes=30)).isoformat(),
        world.salad()["lease_id"],
    )
    return world


def _end(world: SaladWorld):
    body = {"attempt": 1, "reason": "live check outlived its window"}
    return world.env.store.end_hung_live_check(
        world.human, world.campaign_id, "g1", world.key("end"), canonical_digest(body), body
    )


def _first(world: SaladWorld):
    return world.row(
        "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND attempt=1",
        world.campaign_id,
    )


def _pause(world: SaladWorld) -> None:
    revision = world.row("SELECT revision FROM campaigns WHERE id=?", world.campaign_id)
    body = {"expected_revision": revision["revision"], "reason": "operator pause"}
    status, _ = world.env.store.pause_campaign(
        world.human, world.campaign_id, world.key("pause"), canonical_digest(body), body
    )
    assert status == 200


def _stopping(world: SaladWorld) -> None:
    world.env.execute("UPDATE campaigns SET status='stopping' WHERE id=?", world.campaign_id)


STATES = {
    "running": lambda world: None,
    "paused": _pause,
    "stopping": _stopping,
    "cancel_requested": lambda world: world.cancel(),
}


@pytest.mark.parametrize("state", list(STATES))
def test_the_recorded_end_makes_the_hung_attempt_unknown_and_keeps_its_hold(
    tmp_path, monkeypatch, state
):
    world = _hung(tmp_path, monkeypatch)
    STATES[state](world)
    world.tick(3)
    # Without the recorded end, the runner keeps waiting inside the route window.
    assert _first(world)["status"] == "running"
    held = _first(world)["hold_cents"]
    status, body = _end(world)
    assert status == 200 and body["end_requested"] is True
    # The action itself changes nothing but the event: same status, same hold, unsettled.
    first = _first(world)
    assert (first["status"], first["hold_cents"], first["settled_cents"]) == (
        "running",
        held,
        None,
    )
    world.tick(3)
    first = _first(world)
    assert first["status"] == "unknown", world.dump()
    assert (first["hold_cents"], first["settled_cents"]) == (held, None)
    grant = world.row("SELECT * FROM execution_grants WHERE id=?", first["grant_id"])
    assert grant["status"] != "reconciled"


def test_after_the_end_the_attempt_waits_unknown_at_its_hold(tmp_path, monkeypatch):
    world = _hung(tmp_path, monkeypatch)
    assert _end(world)[0] == 200
    world.tick_until(lambda: _first(world)["status"] == "unknown")
    held = _first(world)["hold_cents"]
    assert _first(world)["settled_cents"] is None
    # The ``unknown`` attempt keeps its slot and hold: the sanctioned settle is a person's
    # reconcile. The retryable reconcile refuses without a guardian final (it is not this
    # action's to invent one); see LANE-RESULT run 9.
    assert _first(world)["hold_cents"] == held


def test_the_answer_names_the_next_sanctioned_step(tmp_path, monkeypatch):
    world = _hung(tmp_path, monkeypatch)
    grant_id = _first(world)["grant_id"]
    status, body = _end(world)
    assert status == 200
    step = body["next_step"]
    assert f"ordinary reconcile for grant {grant_id}" in step
    assert f"POST /execution-grants/{grant_id}/reconcile" in step
    assert "termination confirmed" in step and "hold stays held" in step
    assert "No new attempt is reserved automatically" in step
    # The repeated request gives the same plain-words step.
    status, again = world.env.store.end_hung_live_check(
        world.human,
        world.campaign_id,
        "g1",
        world.key("end-again"),
        canonical_digest({"attempt": 1, "reason": "again"}),
        {"attempt": 1, "reason": "again"},
    )
    assert status == 200 and again["already_requested"] is True
    assert again["next_step"] == step


def _reconcile(world: SaladWorld, grant_id: str, key: str):
    from tessera_control.execution import ExecutionStore

    grant = world.row("SELECT * FROM execution_grants WHERE id=?", grant_id)
    body = {
        "expected_revision": grant["revision"],
        "settlement_cents": 11,
        "provider_terminated": True,
    }
    return ExecutionStore(world.env.state).reconcile_execution_grant(
        world.human, grant_id, world.key(key), canonical_digest(body), body
    )


def _observations(world: SaladWorld, grant_id: str) -> int:
    return world.row("SELECT count(*) AS n FROM execution_observations WHERE grant_id=?", grant_id)[
        "n"
    ]


def test_the_ordinary_reconcile_settles_only_after_the_executor_confirms_the_exit(
    tmp_path, monkeypatch
):
    """Run 10: the existing ordinary grant reconcile is the settle path after the end. It
    refuses until the executor's own exit observation (exited, termination confirmed) exists;
    the end action supplies neither that nor any money change. After it, the hold is settled
    by the reconcile alone, the stage fails as observed_unknown and the campaign stops: no
    attempt 2 is reserved (a new hold needs a person's new decision)."""
    from tessera_control.store import Conflict

    world = _hung(tmp_path, monkeypatch)
    grant_id = _first(world)["grant_id"]
    held = _first(world)["hold_cents"]
    observed = _observations(world, grant_id)
    assert _end(world)[0] == 200
    world.tick_until(lambda: _first(world)["status"] == "unknown")
    first = _first(world)
    # The action changed no held cents and confirmed no stop.
    assert (first["hold_cents"], first["settled_cents"]) == (held, None)
    assert _observations(world, grant_id) == observed
    assert world.salad(attempt=1)["guardian_final_json"] is None
    # The ordinary reconcile refuses without the executor's confirmed exit.
    with pytest.raises(Conflict, match="requires confirmed termination"):
        _reconcile(world, grant_id, "reconcile-early")
    world.tick(3)
    assert (_first(world)["status"], _first(world)["settled_cents"]) == ("unknown", None)
    # The executor's own observation, then a person's ordinary reconcile.
    world.observe_exit()
    assert _first(world)["settled_cents"] is None
    status, _ = _reconcile(world, grant_id, "reconcile")
    assert status == 200
    world.tick_until(lambda: _first(world)["settled_cents"] is not None)
    first = _first(world)
    assert (first["status"], first["failure_class"]) == ("failed_permanent", "observed_unknown")
    assert (first["hold_cents"], first["settled_cents"]) == (held, 11)
    world.tick(3)
    assert world.status() == "failed"
    stop = world.row("SELECT stop_reason FROM campaigns WHERE id=?", world.campaign_id)
    assert stop["stop_reason"] == "stage_failed:g1:observed_unknown"
    second = world.row(
        "SELECT count(*) AS n FROM campaign_stage_attempts WHERE campaign_id=? AND attempt=2",
        world.campaign_id,
    )
    assert second["n"] == 0
