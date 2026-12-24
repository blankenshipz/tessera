"""An agent's reported health, and owner questions whose run is over."""

from __future__ import annotations

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient

from tessera_control.api import create_app

AGENT = "chem-researcher"
EMPTY = {
    "state": None, "code": None, "run_id": None, "consecutive_failures": None,
    "parked_since": None, "condition": None,
}  # fmt: skip


class World:
    def __init__(self, tmp_path):
        self.env = Env(tmp_path)
        for name in ("host", "other"):
            self.env.agent(["loop:pause"], name)
        self.env.human("person")
        self.client = TestClient(create_app(self.env.state), raise_server_exceptions=False)
        self.base, self.sent = f"/projects/{self.env.project['id']}", 0

    def call(self, method, path, body=None, who="person"):
        self.sent += 1
        headers = {
            "Authorization": f"Bearer synthetic-{who}-token-" + "x" * 30,
            "Idempotency-Key": f"k{self.sent}",
        }
        if who != "person":
            headers["X-Agent-Destination"] = "planner.local"
        return self.client.request(method, self.base + path, headers=headers, json=body)

    def report(self, status=None, *, who="host", agent=AGENT, **extra):
        body = {"status": {"state": "idle", "open_runs": []} if status is None else status}
        return self.call("POST", f"/agents/{agent}/reports", {**body, **extra}, who)

    def health(self):
        one = self.call("GET", f"/agents/{AGENT}").json()
        assert self.call("GET", "/agents").json()["agents"][0]["health"] == one["health"]
        return one["health"]

    def ask(self, run_id, who="host"):
        body = {"question_id": "q1", "question": "Which seed?"}
        asked = self.call("POST", f"/agent-runs/{run_id}/questions", body, who)
        assert asked.status_code == 201, asked.text

    def open(self):
        return {q["run_id"] for q in self.call("GET", "/agent-questions").json()["questions"]}


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_a_report_carries_structured_health(world):
    sent = {
        "state": "parked", "code": "parked_provider", "run_id": "r-1",
        "consecutive_failures": 4, "parked_since": 1_800_000_000,
    }  # fmt: skip
    assert world.report(**sent).status_code == 201
    assert world.health() == {
        **sent, "parked_since": "2027-01-15T08:00:00Z", "condition": "parked",
    }  # fmt: skip
    assert world.report(code="toolset_refused").status_code == 201
    assert world.health() == {
        **EMPTY, "state": "idle", "code": "toolset_refused", "condition": "toolset_refused",
    }  # fmt: skip


def test_health_in_the_status_is_read_and_an_unreadable_value_is_left_out(world):
    status = {"state": "tick_failed", "code": ["x"], "consecutive_failures": "3"}
    assert world.report(status).status_code == 201
    assert world.health() == {**EMPTY, "state": "tick_failed", "condition": "tick_failed"}


def test_older_reports_and_unknown_codes_are_accepted(world):
    assert world.report().status_code == 201
    assert world.health() == {**EMPTY, "state": "idle"}
    stored = world.env.events("agent.reported")[-1]["payload"]
    assert "health" not in stored
    assert world.report(code="something_new").status_code == 201
    assert world.health() == {**EMPTY, "state": "idle", "code": "something_new"}


@pytest.mark.parametrize(
    "bad",
    [
        {"code": 7}, {"state": ""}, {"run_id": "a b"}, {"consecutive_failures": -1},
        {"consecutive_failures": True}, {"consecutive_failures": "2"}, {"parked_since": "today"},
        {"parked_since": True}, {"parked_since": "2026-12-01T00:00:00"}, {"parked_since": 1e30},
    ],
)  # fmt: skip
def test_a_malformed_health_field_is_refused(world, bad):
    assert world.report(**bad).status_code == 422
    assert world.env.events("agent.reported") == []


def test_a_question_closes_when_its_run_is_reported_ended(world):
    for run_id in ("r-1", "r-2"):
        world.report({"state": "running", "open_runs": ["r-1", "r-2"]})
        world.ask(run_id)
    world.report({"state": "waiting_owner", "open_runs": ["r-1", "r-2"]})
    assert world.open() == {"r-1", "r-2"}
    world.report({"state": "waiting_owner", "open_runs": ["r-2"]})  # no longer open
    assert world.open() == {"r-2"}
    ended = {"run_id": "r-2", "state": "failed", "code": "stuck", "harness_code": None}
    world.report({"state": "idle", "last_run_outcome": ended})
    assert world.open() == set()


def test_a_run_never_reported_or_of_a_silent_host_stays_open(world):
    world.ask("r-0")  # asked before the host reported anything
    assert world.open() == {"r-0"}
    world.report()  # says nothing of r-0
    world.report({"state": "running", "open_runs": ["r-1"]})
    world.ask("r-1")
    assert world.open() == {"r-0", "r-1"}


def test_a_stop_by_a_person_closes_the_question_and_another_agent_cannot(world):
    world.report({"state": "running", "open_runs": ["r-1"]})
    world.ask("r-1")
    ended = {"run_id": "r-1", "state": "completed", "code": None, "harness_code": None}
    world.report({"state": "running", "open_runs": ["r-1"]}, who="other", agent="physics")
    world.report({"open_runs": [], "last_run_outcome": ended}, who="other", agent="physics")
    stop = {"reason": "enough"}
    assert world.call("POST", "/agent-runs/r-1/stop", stop, "other").status_code == 201
    assert world.open() == {"r-1"}
    assert world.call("POST", "/agent-runs/r-1/stop", stop).status_code == 201
    assert world.open() == set()
