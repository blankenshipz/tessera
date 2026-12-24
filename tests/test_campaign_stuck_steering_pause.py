"""The stuck scan and steering pauses (ADR 0295 addendum): a paused campaign is not "no progress",
its other findings stay, and a submitted campaign gets its own advice."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from test_campaign_steering_controls import Steer
from test_campaign_stuck import World, _hold_event, ts

from tessera_control import campaign_stuck as stuck
from tessera_control.store import _connect

IDLE = stuck.DEFAULT_UNCHANGED_SECONDS + 400


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _pause(world, paused=1):
    world.sql(
        """INSERT INTO campaign_steering (campaign_id, org_id, project_id, paused, paused_by_role,
        paused_reason, paused_at, pause_count, updated_at) VALUES (?,?,?,?,'agent','look',?,1,?)
        ON CONFLICT(campaign_id) DO UPDATE SET paused=excluded.paused""",
        world.campaign, world.org, world.project, paused, ts(IDLE), ts(IDLE),
    )  # fmt: skip


def _detect(s: Steer, seconds_ahead: int) -> list[dict]:
    connection = _connect(s.env.state / "tessera.sqlite3")
    try:
        org_id, project_id = s.env.owner["org_id"], s.env.project["id"]
        return stuck.detect(
            connection,
            org_id,
            project_id,
            stuck.get_settings(connection, org_id, project_id),
            datetime.now(UTC) + timedelta(seconds=seconds_ahead),
        )
    finally:
        connection.close()


@pytest.mark.parametrize("by", ["agent", "human"])
def test_a_paused_campaign_is_not_reported_and_a_resumed_one_is(tmp_path, by):
    s = Steer(tmp_path)
    actor = s.agent if by == "agent" else s.env.human()
    (idle,) = _detect(s, IDLE)
    assert idle["code"] == "no_progress"
    s.call("pause_campaign", actor=actor)
    assert s.world.status(s.cid) == "running"
    assert _detect(s, IDLE) == [] and _detect(s, 50 * IDLE) == []
    s.call("resume_campaign", actor=actor)
    assert _detect(s, 60) == []  # the resume itself is a change
    (again,) = _detect(s, IDLE)
    assert (again["id"], again["code"]) == (idle["id"], "no_progress")
    assert again["suggested_action"] == "check_provider_capacity_or_cancel"


def test_pausing_resolves_an_open_no_progress_finding(world):
    world.set_status("running", age=IDLE)
    (found,) = world.scan()["opened"]
    _pause(world)
    assert world.scan()["resolved"] == [found["id"]]
    _pause(world, paused=0)
    (again,) = world.scan()["opened"]
    assert again["id"] == found["id"] and again["occurrences"] == 2


def test_a_paused_campaign_with_an_unknown_attempt_is_still_reported(world):
    world.set_status("running", age=IDLE)
    ident = world.attempt("unknown", age=IDLE)
    _pause(world)
    (found,) = world.scan()["opened"]
    assert found["code"] == "attempt_outcome_unknown"
    assert found["evidence"]["attempt_id"] == ident


def test_a_paused_campaign_with_a_stale_lease_is_still_reported(world):
    world.set_status("running", age=IDLE)
    world.grant_and_lease(lease_expired_ago=IDLE)
    world.attempt("running", age=IDLE, grant_id="grant_1")
    _pause(world)
    (found,) = world.scan()["opened"]
    assert found["code"] == "stale_execution_lease"


def test_a_paused_campaign_keeps_its_operator_hold_finding(world):
    """The ``no_progress`` variants with their own subject are not the generic finding."""
    world.set_status("running", age=IDLE)
    _hold_event(world, "campaign.stage_waiting_operator_config_stale", 31 * 60)
    _pause(world)
    (found,) = world.scan()["opened"]
    assert found["code"] == "no_progress"
    assert found["evidence"]["operator_hold"] == "operator_config_stale"
    assert found["suggested_action"] == stuck.HOLD_ACTIONS["operator_config_stale"]


def test_a_pause_does_not_hide_a_cancel_that_stopped_moving(world):
    world.set_status("cancel_requested", age=IDLE)
    _pause(world)
    (found,) = world.scan()["opened"]
    assert found["code"] == "no_progress"
    assert found["evidence"]["status"] == "cancel_requested"


def test_a_submitted_campaign_is_told_to_approve_or_cancel(world):
    world.set_status("submitted", age=IDLE)
    (found,) = world.scan()["opened"]
    assert found["code"] == "no_progress"
    assert found["suggested_action"] == "approve_or_cancel_the_submitted_campaign"
    assert found["evidence"] == {
        "status": "submitted",
        "unchanged_seconds": IDLE,
        "threshold_seconds": stuck.DEFAULT_UNCHANGED_SECONDS,
    }
    (event,) = world.events(stuck.DETECTED)
    assert event["suggested_action"] == found["suggested_action"]


def test_the_advice_does_not_outlive_the_approval(world):
    """The same finding id reopens once the campaign runs: its row carries the running advice."""
    world.set_status("submitted", age=IDLE)
    (first,) = world.scan()["opened"]
    world.set_status("running", age=1)
    assert world.scan()["resolved"] == [first["id"]]
    world.set_status("running", age=IDLE)
    (again,) = world.scan()["opened"]
    assert again["id"] == first["id"]
    assert again["suggested_action"] == "check_provider_capacity_or_cancel"
    assert world.events(stuck.DETECTED)[-1]["suggested_action"] == again["suggested_action"]


def test_an_open_finding_takes_the_new_advice_without_a_new_event(world):
    world.set_status("submitted", age=IDLE)
    (first,) = world.scan()["opened"]
    # As an earlier release recorded it.
    world.sql(
        "UPDATE campaign_stuck_findings SET suggested_action='check_provider_capacity_or_cancel'"
    )
    assert world.scan()["opened"] == []
    (row,) = world.findings("open")
    assert row["suggested_action"] == stuck.SUBMITTED_ACTION
    assert (row["receipt_sha256"], row["evidence"]) == (first["receipt_sha256"], first["evidence"])
    assert len(world.events(stuck.DETECTED)) == 1
