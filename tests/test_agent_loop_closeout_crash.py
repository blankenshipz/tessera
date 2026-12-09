"""A crash at each point of a subtask close-out (ADR 0203): the next resume finishes the trip
already logged (no second guard row in the parent or the child), the totals are exact and
replay verifies the run. Also: a top-level run's commit intent without a result is recorded
unresolved when a guard trips on resume, and ``agent-run show`` lists unresolved commits."""

from __future__ import annotations

import json

import pytest
from agent_loop_support import ALL_TOOLS, Harness, limits, read, submit
from test_agent_loop_closeout import (
    GOAL,
    _assert_settled,
    _crash_before_commit,
    _crash_on_read,
    _spawn,
    _start_and_crash,
)

from tessera_agent import agent_loop as al
from tessera_agent.agent_loop import fold, replay
from tessera_control.cli import main

CHILD = [
    {"tool_calls": [read("c-1")], "cost_cents": 2},
    {"tool_calls": [read("c-2")], "cost_cents": 3},
    {"text": "never reached"},
]
SCRIPT = [{"tool_calls": [_spawn(["tessera_get_campaign"])]}, {"text": "never reached"}]


def _crash_at(monkeypatch, where, parent_id):
    """Die at one point of the close-out, after the parent's guard row is logged."""
    if where == "before_child_guard":
        monkeypatch.setattr(
            al.AgentLoop, "_end_for_parent", lambda *a, **k: _die("before the child's guard")
        )
        return
    if where == "before_parent_result":
        monkeypatch.setattr(
            al.AgentLoop, "_settle_child", lambda *a, **k: _die("before the spawn result")
        )
        return
    original = al.AgentLoop._append

    def append(self, st, kind, **fields):
        if kind == "state" and fields.get("state") in al.TERMINAL_STATES:
            if where == "before_child_state" and st.run_id != parent_id:
                _die("before the child's terminal row")
            if where == "before_parent_state" and st.run_id == parent_id:
                _die("before the parent's terminal row")
        return original(self, st, kind, **fields)

    monkeypatch.setattr(al.AgentLoop, "_append", append)


def _die(why):
    raise SystemExit(f"crash {why}")


def _kinds(h, run_id):
    return [e["kind"] for e in h.events(run_id)]


@pytest.mark.parametrize(
    "where",
    ["before_child_guard", "before_child_state", "before_parent_result", "before_parent_state"],
)
def test_a_crash_at_each_point_of_close_out_resumes_once_and_replays(tmp_path, monkeypatch, where):
    h = Harness(tmp_path)
    _crash_on_read(h, "c-2")
    child_id = _start_and_crash(
        h, "run-cc", SCRIPT, CHILD, run_limits=limits(max_duration_seconds=600)
    )
    h.clock.now += 601
    _crash_at(monkeypatch, where, "run-cc")
    with pytest.raises(SystemExit):
        h.loop(SCRIPT, subtasks={GOAL: CHILD}).run("run-cc")
    monkeypatch.undo()
    # The crash left the trip open: a guard row with no terminal row after it.
    parent_mid = fold(h.log, "run-cc")
    assert parent_mid.open_guard is not None and parent_mid.state == "running"
    child_mid = _kinds(h, child_id)
    assert child_mid.count("guard") == (0 if where == "before_child_guard" else 1)
    before = len(h.control.requests)

    h.clock.now += 50  # more downtime; the resume still finishes the recorded trip
    out = h.loop(SCRIPT, subtasks={GOAL: CHILD}).run("run-cc")
    assert (out.state, out.code) == ("failed", "wall_clock")
    assert len(h.control.requests) == before  # no call started on resume
    assert _kinds(h, "run-cc").count("guard") == 1
    assert _kinds(h, child_id).count("guard") == 1
    assert _kinds(h, "run-cc")[-3:] == ["guard", "tool_call", "state"]
    parent, child = _assert_settled(h, "run-cc", child_id)
    assert (child.steps, child.spent_cents) == (2, 2 + 3)
    assert parent.spent_cents == 1 + 5 and parent.steps_used == 1 + 2
    assert parent.open_guard is None and child.open_guard is None
    again = h.loop(SCRIPT, subtasks={GOAL: CHILD}).run("run-cc")
    assert again == out
    replay(h.store, "run-cc", h.registry)


def test_a_crash_after_a_plain_guard_row_finishes_that_trip(tmp_path, monkeypatch):
    """No subtask: the guard row is written, the process dies before the terminal row. The
    resume writes only the terminal row, with the recorded code, even though a different
    guard (a stop) would now trip first."""
    h = Harness(tmp_path)
    script = [{"tool_calls": [read("p-1")]}, {"text": "never reached"}]
    original = al.AgentLoop._append

    def append(self, st, kind, **fields):
        if kind == "state" and fields.get("state") in al.TERMINAL_STATES:
            _die("before the terminal row")
        return original(self, st, kind, **fields)

    monkeypatch.setattr(al.AgentLoop, "_append", append)
    h.clock.step = 0.0
    loop = h.loop(script)
    with pytest.raises(SystemExit):
        loop.start("run-pg", "Plan.", allowlist=ALL_TOOLS, limits=limits(max_steps=1))
    monkeypatch.undo()
    assert fold(h.log, "run-pg").open_guard["code"] == "step_limit"
    loop = h.loop(script)
    loop.stop("run-pg")
    out = loop.run("run-pg")
    assert (out.state, out.code) == ("step_limit", "step_limit")
    assert _kinds(h, "run-pg").count("guard") == 1
    replay(h.store, "run-pg", h.registry)


def _show(state_dir, run_id, capsys):
    capsys.readouterr()
    code = main(["agent-run", "show", "--state-dir", str(state_dir), run_id])
    (line,) = [x for x in capsys.readouterr().out.splitlines() if x]
    return code, json.loads(line)


def test_a_top_level_commit_intent_is_recorded_unresolved_when_a_resume_guard_trips(
    tmp_path, capsys
):
    h = Harness(tmp_path)
    script = [{"tool_calls": [submit()], "cost_cents": 1}, {"text": "never reached"}]
    _crash_before_commit(h)
    with pytest.raises(SystemExit):
        h.loop(script).start("run-tc", "Plan.", allowlist=ALL_TOOLS, limits=limits())
    intent = next(e for e in h.events("run-tc") if e["phase"] == "commit_intent")
    loop = h.loop(script)
    loop.stop("run-tc")
    out = loop.run("run-tc")
    assert (out.state, out.code) == ("stopped", "run_stopped")
    assert h.control.effects == 0  # never re-sent
    expected = {
        "call_id": intent["call_id"],
        "tool_name": "tessera_submit_campaign",
        "idempotency_key": intent["idempotency_key"],
        "preview_digest": intent["preview_digest"],
    }
    guard = next(e for e in h.events("run-tc") if e["kind"] == "guard")
    observed = h.log.body(guard["body_sha256"])["observed"]
    assert observed["unresolved_commits"] == [expected]
    assert guard["as_of_cursor_in"] == observed["ref"]  # the stop request is still observed
    replay(h.store, "run-tc", h.registry)
    code, shown = _show(tmp_path / "state", "run-tc", capsys)
    assert code == 0 and shown["unresolved_commits"] == [{"run_id": "run-tc", **expected}]


def test_show_lists_a_closed_out_childs_unresolved_commit_on_the_parent(tmp_path, capsys):
    h = Harness(tmp_path)
    child = [{"tool_calls": [submit()], "cost_cents": 1}, {"text": "never reached"}]
    script = [{"tool_calls": [_spawn(["tessera_submit_campaign"])]}, {"text": "never reached"}]
    _crash_before_commit(h)
    child_id = _start_and_crash(h, "run-sc", script, child, run_limits=limits())
    intent = next(e for e in h.events(child_id) if e["phase"] == "commit_intent")
    h.clock.now += 3601
    h.loop(script, subtasks={GOAL: child}).run("run-sc")
    _, shown = _show(tmp_path / "state", "run-sc", capsys)
    assert [(c["run_id"], c["idempotency_key"]) for c in shown["unresolved_commits"]] == [
        (child_id, intent["idempotency_key"])
    ]
    _, shown_child = _show(tmp_path / "state", child_id, capsys)
    assert shown_child["unresolved_commits"] == shown["unresolved_commits"]


def test_show_has_no_unresolved_commits_for_a_clean_run(tmp_path, capsys):
    h = Harness(tmp_path)
    script = [{"tool_calls": [submit()]}, {"text": "done"}]
    out = h.loop(script).start("run-ok", "Plan.", allowlist=ALL_TOOLS, limits=limits())
    assert out.state == "completed"
    _, shown = _show(tmp_path / "state", "run-ok", capsys)
    assert shown["unresolved_commits"] == []
