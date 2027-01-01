"""An owner's stop that arrives while a run is starting. Each interleaving is forced with an event
or a hook at the point where the other thread would run; nothing here depends on timing."""

from __future__ import annotations

import threading

import pytest
from agent_host_support import HostRig
from test_parallel_agents import DONE, ONE, READING, WITHIN, Control, Host, Model, eventually

from tessera_agent import agent_supervisor
from tessera_agent.agent_supervisor import AgentSupervisor
from tessera_agent.remote_reasoning_store import ReasoningStore


@pytest.fixture(autouse=True)
def every_pass_reports(monkeypatch):
    monkeypatch.setattr(agent_supervisor, "HEARTBEAT_SECONDS", 0.0)


class HeldAtTheReport(Control):
    """Holds a worker in the report it makes after it took a wake and before it starts the run."""

    def __init__(self):
        super().__init__()
        self.reported, self.release = threading.Event(), threading.Event()
        self.run_id = None

    def request(self, method, path, body, key, headers=None):
        found = super().request(method, path, body, key, headers)
        by_worker = threading.current_thread().name.startswith("agent-")
        if by_worker and path.endswith("/reports") and not self.reported.is_set():
            self.run_id = body["status"]["current_run"]
            self.reported.set()
            assert self.release.wait(WITHIN)
        return found


def test_a_stop_heard_between_the_report_and_the_start_ends_the_run_before_any_call(tmp_path):
    model = Model([READING, DONE], [DONE])
    host = Host(tmp_path, {ONE: model})
    host.control = control = HeldAtTheReport()
    with host:
        try:
            assert control.reported.wait(WITHIN) and control.run_id
            assert host.log().run(control.run_id) is None  # it has an identity and no log yet
            cursor = control.stop(ONE)
            book = agent_supervisor.HostBook(ReasoningStore(host.state))
            # The stop is taken in, and never read again.
            eventually(lambda: book.cursor(ONE)["inbox_cursor"] == cursor, "the stop")
        finally:
            control.release.set()
        eventually(lambda: host.ended(ONE), "the stopped run")
        assert host.ended(ONE) == [(control.run_id, "stopped")] and model.calls == 0
        stops = eventually(lambda: control.statuses(ONE)[-1]["directives"]["stops"])
        assert stops[-1]["runs"] == [control.run_id]

        # A stopped run is not retried, and the agent goes on with what comes next.
        control.say(ONE, "next")
        eventually(lambda: len(host.ended(ONE)) == 2, "the next run")
        assert [state for _, state in host.ended(ONE)] == ["stopped", "completed"]
        assert len(model.goals) == 1 and "next" in model.goals[0]


def test_a_stop_reaches_a_run_started_after_the_control_thread_looked(tmp_path):
    """The worker takes a wake after the control thread read the runs, before it acts on them."""
    rig = HostRig(tmp_path)
    agent = rig.profiles[0].agent
    rig.supervisor._role = "control"
    own = rig.hosted[agent].rebuild(ReasoningStore(tmp_path / "state"))
    worker = AgentSupervisor(own.loop.store, [own], clock=lambda: rig.now, out=rig.printed.append)
    rig.plays(READING, DONE)
    rig.book.add_wake(agent, "schedule", None, rig.now)
    claimed = []
    read, inbox = rig.supervisor._read_runs, rig.hosted[agent].channel.inbox

    def with_stop(name, after):
        return {**inbox(name, after), "head": 7, "controls": [{"kind": "stop_requested"}]}

    def then_the_worker(name):
        found = read(name)
        if not claimed:
            claimed.append(worker.book.claim(name, rig.now, lambda _run: False))
        assert claimed[0]["run_id"] not in [run["run_id"] for run in found]
        return found

    rig.hosted[agent].channel.inbox = with_stop
    rig.supervisor._read_runs = then_the_worker
    orders = rig.supervisor._hear(rig.hosted[agent], [])
    [wake] = claimed
    assert orders.stopped == {wake["run_id"]}

    calls = len(rig.provider.goals)
    worker._drive(own, wake["run_id"], resume=False, wake=wake)
    assert worker._state(wake["run_id"]) == ("stopped", "run_stopped")
    assert len(rig.provider.goals) == calls


def test_a_stop_of_the_run_itself_before_it_starts_ends_it_and_is_not_retried(tmp_path):
    rig = HostRig(tmp_path)
    request = rig.control.request

    def stopping(method, path, body, key, headers=None):
        if path.endswith("/reports") and body["status"]["current_run"]:
            rig.control.signals["stop"] = {"cursor": 9, "recorded_at": "t"}
        return request(method, path, body, key, headers)

    rig.control.request = stopping
    rig.say("Look again.")
    rig.plays(READING, DONE)
    calls = len(rig.provider.goals)
    rig.tick()
    run_id = rig.runs()[-1]
    assert rig.supervisor._state(run_id) == ("stopped", "run_stopped")
    rig.control.request, rig.control.signals = request, {}
    for _ in range(3):
        rig.tick(3600)
    assert rig.runs()[-1] == run_id and len(rig.provider.goals) == calls


def test_a_message_waiting_for_its_run_is_not_stopped_with_the_open_one(tmp_path):
    """A wake that no run took yet is not a run: the stop leaves it."""
    rig = HostRig(tmp_path)
    agent = rig.profiles[0].agent
    rig.book.add_wake(agent, "owner_message", {"message_id": "m", "text": "Later."}, rig.now)
    assert rig.supervisor._stop_open(agent, rig.now) == []
    rig.plays(DONE)
    rig.tick()
    assert rig.supervisor._state(rig.runs()[-1])[0] == "completed"
