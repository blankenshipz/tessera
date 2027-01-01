"""The owner's status view returns what the host reports about the last run and parked runs, and
an absent or malformed report never breaks it."""

from __future__ import annotations

import pytest
from agent_host_support import AGENT, CAMPAIGN, HostRig, wait
from campaign_fixture import Env
from fastapi.testclient import TestClient

from tessera_control.api import create_app

NAMES = ("last_run_outcome", "harness_code", "waiting_campaigns", "parked_runs")


def _auth(name):
    return {"Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30}


@pytest.fixture
def shown(tmp_path):
    """Reports a status as the host does; returns the owner's view, from both owner routes."""
    env = Env(tmp_path)
    env.agent(["loop:pause"], "host")
    env.human("person")
    client = TestClient(create_app(env.state), raise_server_exceptions=False)
    base, sent = f"/projects/{env.project['id']}/agents", []

    def view(**status):
        sent.append(status)
        body = {"status": {"state": "idle", "inbox_cursor": 0, "open_runs": [], **status}}
        headers = {
            **_auth("host"),
            "X-Agent-Destination": "planner.local",
            "Idempotency-Key": f"r{len(sent)}",
        }
        answer = client.post(f"{base}/{AGENT}/reports", headers=headers, json=body)
        assert answer.status_code == 201, answer.text
        one = client.get(f"{base}/{AGENT}", headers=_auth("person"))
        many = client.get(base, headers=_auth("person"))
        assert (one.status_code, many.status_code) == (200, 200), one.text
        found = {name: one.json()[name] for name in NAMES}
        assert {name: many.json()["agents"][0][name] for name in NAMES} == found
        return found

    return view


OUTCOME = {"run_id": "r-1", "state": "failed", "code": "stuck", "harness_code": "harness_stuck"}
WAIT = {
    "run_id": "r-2", "campaign_id": "camp-1", "until": ["blocked", "succeeded"],
    "deadline_at": 1_800_000_900.0,
}  # fmt: skip


def test_the_owner_sees_the_last_run_and_the_parked_runs(shown):
    assert shown(last_run_outcome=OUTCOME, waiting_campaigns=[WAIT]) == {
        "last_run_outcome": OUTCOME,
        "harness_code": "harness_stuck",
        "waiting_campaigns": [WAIT],
        "parked_runs": None,
    }
    ended = {"run_id": "r-3", "state": "completed", "code": None, "harness_code": None}
    found = shown(last_run_outcome=ended, waiting_campaigns=[])
    assert found == {**EMPTY, "last_run_outcome": ended}


def test_what_the_real_host_reports_is_shown_unchanged(tmp_path, shown):
    (tmp_path / "rig").mkdir()
    rig = HostRig(tmp_path / "rig")
    rig.say()
    same = {"tool_calls": [{"name": "tessera_status", "arguments": {}}]}
    # The first call and its fourth unchanged repeat: the loop warns before it ends a stuck run.
    rig.plays(*[same] * 5)
    rig.tick()
    assert rig.status()["last_run_outcome"]["code"] == "no_progress"
    rig.campaign(status="running")
    rig.say()
    rig.plays(wait())
    rig.tick()
    status = rig.status()
    found = shown(**status)
    assert found["last_run_outcome"] == status["last_run_outcome"]
    assert found["harness_code"] == "harness_stuck"
    assert found["waiting_campaigns"] == status["waiting_campaigns"]
    assert found["waiting_campaigns"][0]["campaign_id"] == CAMPAIGN


EMPTY = {"last_run_outcome": None, "harness_code": None, "waiting_campaigns": []}
EMPTY["parked_runs"] = None  # not reported, which is not the same as none


@pytest.mark.parametrize(
    "status",
    [
        {},  # an older host
        {"last_run_outcome": None, "waiting_campaigns": None},
        {"last_run_outcome": "failed", "waiting_campaigns": "camp-1"},
        {"last_run_outcome": [OUTCOME], "waiting_campaigns": {"run_id": "r"}},
        {"last_run_outcome": {"run_id": 7, "state": "failed"}, "waiting_campaigns": [1, None, []]},
        {"last_run_outcome": {}, "waiting_campaigns": [{}, {"run_id": "r"}, {"campaign_id": "c"}]},
        {"waiting_campaigns": 5, "harness_code": {"not": "read"}},
        {"parked_runs": "r-1"},
        {"parked_runs": {"run_id": "r-1", "state": "waiting_outcome"}},
    ],
)
def test_absent_or_malformed_values_are_shown_as_none(shown, status):
    assert shown(**status) == EMPTY


def test_values_are_bounded_and_unknown_fields_dropped(shown):
    outcome = {**OUTCOME, "code": 5, "harness_code": "h" * 5000, "secret": "x"}
    waits = [
        {**WAIT, "until": ["s" * 500, 7, *["blocked"] * 90], "deadline_at": "soon", "more": 1},
        {**WAIT, "until": "blocked", "deadline_at": True},
        *[WAIT] * 200,
    ]
    found = shown(last_run_outcome=outcome, waiting_campaigns=waits)
    assert set(found["last_run_outcome"]) == set(OUTCOME)
    assert found["last_run_outcome"]["code"] is None and len(found["harness_code"]) == 128
    first, second, *rest = found["waiting_campaigns"]
    assert set(first) == set(WAIT) and first["deadline_at"] is second["deadline_at"] is None
    assert len(first["until"]) == 16 and first["until"][0] == "s" * 40 and second["until"] == []
    assert len(rest) == 48 and rest[0] == WAIT


def test_the_parked_runs_of_the_real_host_reach_the_owner(tmp_path, shown):
    (tmp_path / "rig").mkdir()
    rig = HostRig(tmp_path / "rig")
    rig.campaign(status="running")
    rig.say()
    rig.plays(wait())
    rig.tick()
    found = shown(**rig.status())["parked_runs"]
    assert found == rig.status()["parked_runs"]
    assert found == [{"run_id": rig.runs()[-1], "state": "waiting_campaign", "parked_since": None}]


def test_a_parked_run_that_cannot_be_read_is_shown_as_unknown_and_never_dropped(shown):
    unknown = {"run_id": None, "state": None, "parked_since": None}
    reported = [
        {"run_id": "r-1", "state": "waiting_outcome", "parked_since": 1_800_000_000, "more": 1},
        {"run_id": "r-2", "state": "brand_new_state", "parked_since": True},
        {"run_id": "r 3", "state": "waiting_outcome"},
        {"run_id": "r-4", "state": ["waiting_outcome"]},
        7,
    ]
    assert shown(parked_runs=[])["parked_runs"] == []
    assert shown(parked_runs=reported)["parked_runs"] == [
        {"run_id": "r-1", "state": "waiting_outcome", "parked_since": "2027-01-15T08:00:00Z"},
        {"run_id": "r-2", "state": "brand_new_state", "parked_since": None},
        unknown, unknown, unknown,
    ]  # fmt: skip
    many = shown(parked_runs=[reported[0]] * 300)["parked_runs"]
    assert len(many) == 201 and many[-1] == unknown and unknown not in many[:-1]
