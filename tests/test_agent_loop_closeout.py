"""Subtask close-out when a parent run ends for good while a subtask is still reserved (ADR 0203).
FakeProvider only; crashes are injected in the stub control plane, as in the replay tests."""

from __future__ import annotations

import pytest
from agent_loop_support import ALL_TOOLS, Harness, limits, read, submit

from tessera_agent.agent_loop import ACTIVE_STATES, FakeProvider, fold, replay

GOAL = "Look around."


def _spawn(tools, budget=10, steps=4, goal=GOAL):
    return {
        "name": "spawn_subtask",
        "arguments": {
            "goal": goal,
            "tool_allowlist": tools,
            "budget_cents": budget,
            "max_steps": steps,
        },
    }


def _crash_on_read(h, campaign):
    """The process dies while the child's read of ``campaign`` is in flight."""
    original = h.control._tool

    def tool(name, phase, body, key):
        if phase == "read" and body["arguments"].get("campaign_id") == campaign:
            raise SystemExit("crash during read")
        return original(name, phase, body, key)

    h.control._tool = tool


def _crash_before_commit(h):
    """The process dies after the commit intent is logged, before the server sees the commit."""
    original = h.control._tool

    def tool(name, phase, body, key):
        if phase == "commit":
            h.control._tool = original
            raise SystemExit("crash before commit")
        return original(name, phase, body, key)

    h.control._tool = tool


def _start_and_crash(h, run_id, script, child, *, run_limits=None):
    with pytest.raises(SystemExit):
        h.loop(script, subtasks={GOAL: child}).start(
            run_id, "Plan.", allowlist=ALL_TOOLS, limits=run_limits or limits()
        )
    (child_run,) = h.log.runs(parent_run_id=run_id)
    assert fold(h.log, child_run["id"]).state == "running"
    return child_run["id"]


def _spawn_result(h, run_id):
    rows = [e for e in h.events(run_id) if e["tool_name"] == "spawn_subtask"]
    results = [e for e in rows if e["kind"] in {"tool_call", "refusal"}]
    assert len(results) == 1 and results[0]["kind"] == "tool_call"
    return results[0], h.log.body(results[0]["body_sha256"])["result"]["output"]


def _assert_settled(h, run_id, child_id):
    """The child ended parent_ended, made no call after its parent ended, and the parent's
    totals are the real steps and cents (no reservation left)."""
    child = fold(h.log, child_id)
    assert (child.state, child.code) == ("stopped", "parent_ended")
    events = h.events(child_id)
    assert [e["kind"] for e in events[-2:]] == ["guard", "state"]
    parent = fold(h.log, run_id)
    assert parent.reserved_children == {} and parent.reserved_child_steps == {}
    assert parent.steps_used == parent.steps + child.steps
    row, output = _spawn_result(h, run_id)
    assert row["cost_cents"] == child.spent_cents
    assert (output["state"], output["code"]) == ("stopped", "parent_ended")
    assert (output["spent_cents"], output["steps"]) == (child.spent_cents, child.steps)
    family = [run_id, *(r["id"] for r in h.log.runs(parent_run_id=run_id))]
    assert not [rid for rid in family if fold(h.log, rid).state in ACTIVE_STATES]
    return parent, child


def test_wall_clock_on_resume_ends_a_running_child_and_charges_its_real_spend(tmp_path):
    h = Harness(tmp_path)
    child = [
        {"tool_calls": [read("c-1")], "cost_cents": 2},
        {"tool_calls": [read("c-2")], "cost_cents": 3},
        {"text": "never reached"},
    ]
    script = [{"tool_calls": [_spawn(["tessera_get_campaign"])]}, {"text": "never reached"}]
    _crash_on_read(h, "c-2")
    child_id = _start_and_crash(
        h, "run-wc", script, child, run_limits=limits(max_duration_seconds=600)
    )
    h.clock.now += 601  # crash downtime counts as active time
    before = len(h.control.requests)
    provider = FakeProvider(script, {GOAL: child})
    out = h.loop(script, provider=provider).run("run-wc")
    assert (out.state, out.code) == ("failed", "wall_clock")
    assert provider.calls == 0 and len(h.control.requests) == before  # nothing new started
    parent, child_state = _assert_settled(h, "run-wc", child_id)
    assert (child_state.steps, child_state.spent_cents) == (2, 2 + 3)
    assert parent.steps_used == 1 + 2  # not 1 + the 4 reserved steps
    assert out.spent_cents == parent.spent_cents == 1 + 5  # not 1 + the 10 reserved cents
    kinds = [e["kind"] for e in h.events("run-wc")][-3:]
    assert kinds == ["guard", "tool_call", "state"]  # settled before the terminal row
    replay(h.store, "run-wc", h.registry)


def test_crash_mid_subtask_then_downtime_leaves_no_run_active(tmp_path):
    h = Harness(tmp_path)
    child = [{"tool_calls": [read("c-1")]}, {"text": "never reached"}]
    script = [
        {"tool_calls": [read("p-1")], "cost_cents": 2},
        {"tool_calls": [_spawn(["tessera_get_campaign"], budget=8, steps=3)], "cost_cents": 1},
        {"text": "never reached"},
    ]
    _crash_on_read(h, "c-1")
    child_id = _start_and_crash(h, "run-dt", script, child, run_limits=limits())
    h.clock.now += 7200  # past the default hour
    out = h.loop(script, subtasks={GOAL: child}).run("run-dt")
    assert (out.state, out.code) == ("failed", "wall_clock")
    parent, child_state = _assert_settled(h, "run-dt", child_id)
    assert (child_state.steps, child_state.spent_cents) == (1, 1)
    assert parent.steps_used == 2 + 1 and parent.spent_cents == 2 + 1 + 1
    # A second resume is a no-op: the parent is terminal and nothing is settled twice.
    again = h.loop(script, subtasks={GOAL: child}).run("run-dt")
    assert again == out
    replay(h.store, "run-dt", h.registry)


def test_a_reserved_child_that_never_started_is_settled_at_zero(tmp_path):
    h = Harness(tmp_path)
    script = [{"tool_calls": [_spawn(["tessera_get_campaign"])]}, {"text": "never reached"}]

    class CrashAtChild(FakeProvider):
        def for_child(self, child_run_id, goal):
            raise SystemExit("crash before the child is created")

    with pytest.raises(SystemExit):
        h.loop(script, provider=CrashAtChild(script)).start(
            "run-nc", "Plan.", allowlist=ALL_TOOLS, limits=limits(max_duration_seconds=60)
        )
    assert fold(h.log, "run-nc").reserved_children
    assert h.log.runs(parent_run_id="run-nc") == []
    h.clock.now += 61
    out = h.loop(script, provider=CrashAtChild(script)).run("run-nc")
    assert (out.state, out.code) == ("failed", "wall_clock")
    parent = fold(h.log, "run-nc")
    assert parent.reserved_children == {} and parent.steps_used == 1
    assert out.spent_cents == 1
    _, output = _spawn_result(h, "run-nc")
    assert (output["state"], output["code"], output["steps"]) == ("stopped", "parent_ended", 0)
    assert h.log.runs(parent_run_id="run-nc") == []
    replay(h.store, "run-nc", h.registry)


@pytest.mark.parametrize("signal", ["stop", "kill"])
def test_stop_or_kill_seen_on_resume_before_the_spawn_call_settles_the_child(tmp_path, signal):
    h = Harness(tmp_path)
    child = [{"tool_calls": [read("c-1")], "cost_cents": 2}, {"tool_calls": [read("c-2")]}]
    script = [{"tool_calls": [_spawn(["tessera_get_campaign"])]}, {"text": "never reached"}]
    _crash_on_read(h, "c-2")
    child_id = _start_and_crash(h, "run-sk", script, child)
    loop = h.loop(script, subtasks={GOAL: child})
    if signal == "stop":
        loop.stop("run-sk")
    else:
        h.marker.write_text("{}")
    before = len(h.control.requests)
    out = loop.run("run-sk")
    expected = ("stopped", "run_stopped") if signal == "stop" else ("killed", "killed")
    assert (out.state, out.code) == expected
    assert len(h.control.requests) == before
    parent, child_state = _assert_settled(h, "run-sk", child_id)
    guard = [e for e in h.events(child_id) if e["kind"] == "guard"][-1]
    observed = h.log.body(guard["body_sha256"])["observed"]
    assert observed["parent_run_id"] == "run-sk" and observed["parent_state"] == expected[0]
    assert (child_state.steps, child_state.spent_cents) == (2, 3)
    assert parent.spent_cents == 1 + 3
    replay(h.store, "run-sk", h.registry)


@pytest.mark.parametrize("committed", [True, False])
def test_a_pending_commit_intent_is_recorded_unresolved_and_never_resent(tmp_path, committed):
    """Chosen rule (ADR 0203): close-out never re-sends a commit. The intent's key and digest
    are recorded as unresolved; the server holds at most the one commit sent before the crash."""
    h = Harness(tmp_path)
    child = [{"tool_calls": [submit()], "cost_cents": 1}, {"text": "never reached"}]
    script = [
        {"tool_calls": [_spawn(["tessera_submit_campaign"])]},
        {"text": "never reached"},
    ]
    if committed:
        h.control.crash_after_commit = True
    else:
        _crash_before_commit(h)
    child_id = _start_and_crash(h, "run-ci", script, child, run_limits=limits())
    intent = next(e for e in h.events(child_id) if e["phase"] == "commit_intent")
    assert h.control.effects == (1 if committed else 0)
    commits_before = [p for _, p in h.control.paths() if p.endswith("/commit")]
    h.clock.now += 3601
    out = h.loop(script, subtasks={GOAL: child}).run("run-ci")
    assert (out.state, out.code) == ("failed", "wall_clock")
    assert h.control.effects == (1 if committed else 0)  # exactly the pre-crash effect, or none
    assert [p for _, p in h.control.paths() if p.endswith("/commit")] == commits_before
    _, child_state = _assert_settled(h, "run-ci", child_id)
    guard = [e for e in h.events(child_id) if e["kind"] == "guard"][-1]
    unresolved = h.log.body(guard["body_sha256"])["observed"]["unresolved_commits"]
    assert unresolved == [
        {
            "call_id": intent["call_id"],
            "tool_name": "tessera_submit_campaign",
            "idempotency_key": intent["idempotency_key"],
            "preview_digest": intent["preview_digest"],
        }
    ]
    assert child_state.intents  # the fold still shows the intent without a result
    _, output = _spawn_result(h, "run-ci")
    assert output["unresolved_commits"] == unresolved
    replay(h.store, "run-ci", h.registry)


def test_a_parent_that_resumes_within_its_limits_still_resumes_the_child(tmp_path):
    """No regression: close-out is only for a parent that ends; otherwise the reserved child is
    resumed and completes."""
    h = Harness(tmp_path)
    child = [{"tool_calls": [read("c-1")]}, {"tool_calls": [read("c-2")]}, {"text": "child ok"}]
    script = [{"tool_calls": [_spawn(["tessera_get_campaign"])]}, {"text": "parent ok"}]
    _crash_on_read(h, "c-2")
    child_id = _start_and_crash(h, "run-ok", script, child)
    h.control._tool = type(h.control)._tool.__get__(h.control)
    out = h.loop(script, subtasks={GOAL: child}).run("run-ok")
    assert (out.state, out.final_text) == ("completed", "parent ok")
    assert fold(h.log, child_id).state == "completed"
    replay(h.store, "run-ok", h.registry)
