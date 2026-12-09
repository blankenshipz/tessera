"""Replay, tamper detection, subtasks and the Anthropic adapter's construction gate (ADR 0203).
FakeProvider only; no test constructs a real transport or sends a model request."""

from __future__ import annotations

import json
import types
from datetime import UTC, datetime, timedelta

import pytest
from agent_loop_support import ALL_TOOLS, Harness, limits, read, submit

from tessera_agent import agent_loop_anthropic as anthropic_adapter
from tessera_agent.agent_loop import ProviderError, ReplayMismatch, fold, replay
from tessera_agent.agent_run_log import RunLogCorrupt

# -- replay ----------------------------------------------------------------------------------


def _happy(h, run_id="run-1"):
    note = {"name": "write_note", "arguments": {"scope": "run", "text": "read c-1"}}
    script = [
        {"tool_calls": [read()], "cost_cents": 3},
        {"tool_calls": [note, submit()], "cost_cents": 4},
        {"text": "done", "cost_cents": 1},
    ]
    return h.loop(script).start(run_id, "Launch.", allowlist=ALL_TOOLS, limits=limits())


def test_replay_reproduces_every_digest(tmp_path):
    h = Harness(tmp_path)
    assert _happy(h).state == "completed"
    before = len(h.control.requests)
    report = replay(h.store, "run-1", h.registry)
    assert report.rows == len(h.events("run-1"))
    assert set(report.output_digests) >= {
        e["output_sha256"] for e in h.events("run-1") if e["output_sha256"]
    }
    assert len(h.control.requests) == before  # replay executes nothing


def test_replay_of_guarded_waiting_and_resumed_runs(tmp_path):
    h = Harness(tmp_path)
    ask = {"name": "ask_owner", "arguments": {"question": "Go on?"}}
    loop = h.loop([{"tool_calls": [ask]}, {"tool_calls": [read()]}, {"text": "ok"}])
    out = loop.start("run-q", "Ask.", allowlist=ALL_TOOLS, limits=limits())
    loop.answer("run-q", out.question["question_id"], "yes")
    assert loop.run("run-q").state == "completed"
    replay(h.store, "run-q", h.registry)
    script = [{"tool_calls": [read("same")]} for _ in range(5)]
    h.loop(script).start("run-k", "Stuck.", allowlist=ALL_TOOLS, limits=limits())
    replay(h.store, "run-k", h.registry)
    step = [{"tool_calls": [read(f"c-{i}")]} for i in range(5)]
    h.loop(step).start("run-s", "Steps.", allowlist=ALL_TOOLS, limits=limits(max_steps=2))
    replay(h.store, "run-s", h.registry)


def test_replay_detects_a_divergent_model_output(tmp_path):
    h = Harness(tmp_path)
    _happy(h)
    # A recorded tool output that no longer matches what the log says the model saw: change
    # the stored body under a row (triggers dropped, as an attacker would) -> verify fails.
    db = h.store.db
    db.execute("DROP TRIGGER agent_run_bodies_no_update")
    row = next(e for e in h.events("run-1") if e["phase"] == "read")
    body = json.loads(
        db.execute(
            "SELECT body FROM agent_run_bodies WHERE sha256=?", (row["body_sha256"],)
        ).fetchone()["body"]
    )
    body["result"]["output"] = {"campaign": "forged"}
    db.execute(
        "UPDATE agent_run_bodies SET body=? WHERE sha256=?",
        (json.dumps(body), row["body_sha256"]),
    )
    db.commit()
    with pytest.raises(RunLogCorrupt) as caught:
        replay(h.store, "run-1", h.registry)
    assert caught.value.reason == "body_digest"


def test_a_tampered_row_is_detected(tmp_path):
    h = Harness(tmp_path)
    _happy(h)
    db = h.store.db
    db.execute("DROP TRIGGER agent_run_events_no_update")
    db.execute(
        "UPDATE agent_run_events SET cost_cents=0 WHERE run_id='run-1' AND kind='model_call'"
    )
    db.commit()
    with pytest.raises(RunLogCorrupt) as caught:
        replay(h.store, "run-1", h.registry)
    assert caught.value.reason == "row_digest"


def test_a_removed_row_breaks_the_chain(tmp_path):
    h = Harness(tmp_path)
    _happy(h)
    db = h.store.db
    db.execute("DROP TRIGGER agent_run_events_no_delete")
    db.execute("DELETE FROM agent_run_events WHERE run_id='run-1' AND phase='preview'")
    db.commit()
    with pytest.raises(RunLogCorrupt) as caught:
        h.log.verify("run-1")
    assert caught.value.reason == "sequence_gap"


def test_replay_mismatch_when_the_registry_changes_routing(tmp_path):
    h = Harness(tmp_path)
    _happy(h)
    from agent_loop_support import registry

    # A registry whose pinned catalog differs: the replayed run fails at start instead of
    # producing the recorded rows.
    other = registry()
    other._entries["tessera_status"] = other._entries["tessera_status"].model_copy(
        update={"side_effects": None, "cost_class": "metered_compute"}
    )
    with pytest.raises(ReplayMismatch):
        replay(h.store, "run-1", other)


# -- subtasks --------------------------------------------------------------------------------


def _spawn(tools, budget, steps=3, goal="Check split availability."):
    return {
        "name": "spawn_subtask",
        "arguments": {
            "goal": goal,
            "tool_allowlist": tools,
            "budget_cents": budget,
            "max_steps": steps,
        },
    }


def test_subtask_cannot_widen_tools_or_exceed_the_remainder(tmp_path):
    h = Harness(tmp_path)
    narrow = ["tessera_get_campaign"]
    script = [
        {"tool_calls": [_spawn(["tessera_get_campaign", "tessera_wipe"], 5)]},
        {"tool_calls": [_spawn(["spawn_subtask"], 5)]},
        {"tool_calls": [_spawn(narrow, 999)]},
        {"tool_calls": [_spawn(narrow, 5, steps=99)]},
        {"text": "refused four times"},
    ]
    out = h.loop(script).start("run-p", "Plan.", allowlist=ALL_TOOLS, limits=limits(max_steps=10))
    assert out.state == "completed"
    codes = [e["refusal_code"] for e in h.events("run-p") if e["kind"] == "refusal"]
    assert codes == ["tool_not_allowed", "tool_not_allowed", "budget_exceeded", "budget_exceeded"]
    assert h.log.runs(parent_run_id="run-p") == []


def test_an_exhausted_subtask_never_exceeds_the_parent(tmp_path):
    h = Harness(tmp_path)
    goal = "Check split availability."
    child = [{"tool_calls": [read(f"c-{i}")], "cost_cents": 3} for i in range(6)]
    script = [
        {"tool_calls": [_spawn(["tessera_get_campaign"], 7, steps=5, goal=goal)], "cost_cents": 2},
        {"text": "child came back", "cost_cents": 1},
    ]
    loop = h.loop(script, subtasks={goal: child})
    out = loop.start("run-p", "Plan.", allowlist=ALL_TOOLS, limits=limits(budget_cents=12))
    assert out.state == "completed"
    (child_run,) = h.log.runs(parent_run_id="run-p")
    child_state = fold(h.log, child_run["id"])
    assert child_state.state == "budget_exhausted" and child_state.spent_cents <= 7
    assert child_state.spec["tool_names"] == ["tessera_get_campaign"]
    assert child_state.spec["depth"] == 1 and child_state.spec["ancestors"] == ["run-p"]
    assert out.spent_cents <= 12
    spawn_row = next(
        e
        for e in h.events("run-p")
        if e["tool_name"] == "spawn_subtask" and e["kind"] == "tool_call"
    )
    assert spawn_row["cost_cents"] == child_state.spent_cents
    reserved = next(
        e
        for e in h.events("run-p")
        if e["kind"] == "note" and e["call_id"] and e["seq"] < spawn_row["seq"]
    )
    assert h.log.body(reserved["body_sha256"])["reserved_cents"] == 7
    replay(h.store, "run-p", h.registry)


def test_a_stop_on_the_parent_stops_the_child(tmp_path):
    h = Harness(tmp_path)
    goal = "Look around."
    child = [{"tool_calls": [read(f"c-{i}")]} for i in range(4)]
    script = [{"tool_calls": [_spawn(["tessera_get_campaign"], 5, goal=goal)]}, {"text": "x"}]
    loop = h.loop(script, subtasks={goal: child})
    original = loop.provider.for_child

    def child_provider(child_id, child_goal):
        provider = original(child_id, child_goal)
        step = provider.step

        def stop_then_step(messages, tools):
            loop.stop("run-p")
            return step(messages, tools)

        provider.step = stop_then_step
        return provider

    loop.provider.for_child = child_provider
    out = loop.start("run-p", "Plan.", allowlist=ALL_TOOLS, limits=limits())
    (child_run,) = h.log.runs(parent_run_id="run-p")
    assert fold(h.log, child_run["id"]).state == "stopped"
    assert out.state == "stopped"


# -- the Anthropic adapter -------------------------------------------------------------------


@pytest.fixture
def no_real_transport(monkeypatch):
    def refuse(*a, **kw):
        raise AssertionError("a real transport must never be constructed")

    monkeypatch.setattr(anthropic_adapter.AnthropicMessagesReasoning, "__init__", refuse)
    from tessera_agent import anthropic_messages

    monkeypatch.setattr(anthropic_messages.AllowlistedTransport, "__init__", refuse)


PROFILE = {"model": {"providerID": "anthropic", "id": "claude-sonnet-5-5"}}


def _marker(tmp_path, **overrides):
    document = {
        "kind": "tessera.reasoning_admission",
        "version": 1,
        "admission_id": "adm-1",
        "record_digest": "a" * 64,
        "project_id": "p1",
        "expires_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        **overrides,
    }
    path = tmp_path / "reasoning.admitted"
    path.write_text(json.dumps(document) if document else "")
    path.chmod(0o600)
    return path


def _build(tmp_path, marker, profile=PROFILE, transport=None):
    return anthropic_adapter.AnthropicLoopProvider.build(
        profile,
        admission_marker=marker,
        project_id="p1",
        credentials_dir=tmp_path,
        transport=transport,
    )


@pytest.mark.usefixtures("no_real_transport")
def test_anthropic_adapter_refuses_without_the_admission_marker(tmp_path):
    with pytest.raises(anthropic_adapter.ProviderNotAdmitted) as caught:
        _build(tmp_path, tmp_path / "missing")
    assert caught.value.code == "not_admitted"
    bare = tmp_path / "bare"
    bare.write_text("")
    bare.chmod(0o600)
    with pytest.raises(anthropic_adapter.ProviderNotAdmitted) as caught:
        _build(tmp_path, bare)
    assert caught.value.code == "admission_unrecorded"


@pytest.mark.usefixtures("no_real_transport")
@pytest.mark.parametrize(
    ("overrides", "profile", "code"),
    [
        ({"expires_at": "2020-01-01T00:00:00+00:00"}, PROFILE, "admission_expired"),
        ({"project_id": "other"}, PROFILE, "admission_scope_mismatch"),
        ({"version": 9}, PROFILE, "admission_marker_malformed"),
        ({}, {"model": {"id": "claude-mystery-1"}}, "unclassified_model_tier"),
        ({}, {"model": {"id": "claude-fable-5-2"}}, "tier_requires_job_approval"),
        ({}, PROFILE, "transport_required"),
    ],
)
def test_anthropic_adapter_construction_gate(tmp_path, overrides, profile, code):
    with pytest.raises(anthropic_adapter.ProviderNotAdmitted) as caught:
        _build(tmp_path, _marker(tmp_path, **overrides), profile)
    assert caught.value.code == code


def test_anthropic_adapter_is_not_enabled_live():
    reasoning = types.SimpleNamespace(model_id="claude-sonnet-5-5")
    provider = anthropic_adapter.AnthropicLoopProvider(reasoning, marker={}, live=False)
    with pytest.raises(ProviderError) as caught:
        provider.step([{"role": "user", "content": "x"}], [])
    assert caught.value.code == "provider_not_enabled" and not caught.value.sent


def test_anthropic_translation_round_trip():
    messages = [
        {"role": "user", "content": {"goal": "g"}},
        {
            "role": "assistant",
            "text": "reading",
            "tool_calls": [{"id": "t1", "name": "a", "arguments": {"x": 1}}],
        },
        {"role": "tool", "call_id": "t1", "name": "a", "content": {"refusal": {"code": "c"}}},
    ]
    turns = anthropic_adapter.to_anthropic_messages(messages)
    assert [t["role"] for t in turns] == ["user", "assistant", "user"]
    assert turns[2]["content"][0]["is_error"] is True
    text, calls = anthropic_adapter.from_anthropic_content(turns[1]["content"])
    assert text == "reading" and calls == ({"id": "t1", "name": "a", "arguments": {"x": 1}},)


def test_subtask_steps_come_out_of_the_parent_step_budget(tmp_path):
    """Review finding 2: parent and children together never exceed the parent's max_steps."""
    h = Harness(tmp_path)
    goal = "Read around."
    child = [{"tool_calls": [read(f"c-{i}")]} for i in range(5)]
    script = [
        {"tool_calls": [_spawn(["tessera_get_campaign"], 5, steps=3, goal=goal)]},
        {"tool_calls": [read("p-1")]},
        {"tool_calls": [read("p-2")]},
        {"text": "never reached"},
    ]
    out = h.loop(script, subtasks={goal: child}).start(
        "run-st", "Plan.", allowlist=ALL_TOOLS, limits=limits(max_steps=4)
    )
    (child_run,) = h.log.runs(parent_run_id="run-st")
    child_state = fold(h.log, child_run["id"])
    assert child_state.state == "step_limit" and child_state.steps == 3
    assert out.state == "step_limit"
    model_calls = [
        e
        for run_id in ("run-st", child_run["id"])
        for e in h.events(run_id)
        if e["kind"] == "model_call"
    ]
    assert len(model_calls) == 4  # 1 parent + 3 child, the parent's cap
    assert fold(h.log, "run-st").steps_used == 4
    replay(h.store, "run-st", h.registry)


def test_a_subtask_cannot_reserve_more_steps_than_the_parent_has_left(tmp_path):
    h = Harness(tmp_path)
    script = [
        {"tool_calls": [_spawn(["tessera_get_campaign"], 5, steps=4)]},
        {"text": "refused"},
    ]
    out = h.loop(script).start("run-sr", "Plan.", allowlist=ALL_TOOLS, limits=limits(max_steps=4))
    assert out.state == "completed"
    codes = [e["refusal_code"] for e in h.events("run-sr") if e["kind"] == "refusal"]
    assert codes == ["budget_exceeded"]


def test_the_parent_is_charged_the_subtasks_actual_spend(tmp_path):
    """Review finding 3: a settled call above its worst case is charged in full, visibly."""
    h = Harness(tmp_path)
    goal = "Expensive look."
    child = [{"tool_calls": [read("c-1")], "worst_case_cents": 1, "cost_cents": 9}]
    script = [
        {"tool_calls": [_spawn(["tessera_get_campaign"], 5, steps=3, goal=goal)], "cost_cents": 1},
        {"text": "done", "cost_cents": 1},
    ]
    out = h.loop(script, subtasks={goal: child}).start(
        "run-ov", "Plan.", allowlist=ALL_TOOLS, limits=limits(budget_cents=50)
    )
    (child_run,) = h.log.runs(parent_run_id="run-ov")
    child_state = fold(h.log, child_run["id"])
    assert child_state.state == "budget_exhausted" and child_state.spent_cents == 9
    spawn = next(
        e
        for e in h.events("run-ov")
        if e["tool_name"] == "spawn_subtask" and e["kind"] == "tool_call"
    )
    assert spawn["cost_cents"] == 9
    notes = [e["code"] for e in h.events("run-ov") if e["kind"] == "note" and e["call_id"]]
    assert "subtask_over_budget" in notes
    assert out.spent_cents == 1 + 9 + 1


def test_a_parent_resumes_and_settles_a_subtask_that_crashed_after_a_commit(tmp_path):
    """Re-review: the child crashes after a server-side commit; the parent resumes, resumes the
    child (same commit key, no second effect) and is charged its real steps and cents."""
    h = Harness(tmp_path)
    goal = "Launch the probe."
    child = [{"tool_calls": [submit()], "cost_cents": 1}, {"text": "child done", "cost_cents": 1}]
    script = [
        {"tool_calls": [_spawn(["tessera_submit_campaign"], 10, steps=3, goal=goal)]},
        {"text": "parent done"},
    ]
    h.control.crash_after_commit = True
    with pytest.raises(SystemExit):
        h.loop(script, subtasks={goal: child}).start(
            "run-cr", "Plan.", allowlist=ALL_TOOLS, limits=limits(max_steps=5)
        )
    (child_run,) = h.log.runs(parent_run_id="run-cr")
    assert fold(h.log, child_run["id"]).state == "running" and h.control.effects == 1
    out = h.loop(script, subtasks={goal: child}).run("run-cr")
    assert out.state == "completed" and out.final_text == "parent done"
    assert h.control.effects == 1  # the child's commit was re-sent with its key, not repeated
    child_state = fold(h.log, child_run["id"])
    assert child_state.state == "completed" and child_state.final_text == "child done"
    assert (child_state.steps, child_state.spent_cents) == (2, 1 + 2 + 1)
    parent = fold(h.log, "run-cr")
    assert not any(e["kind"] == "refusal" for e in h.events("run-cr"))
    assert parent.reserved_children == {} and parent.reserved_child_steps == {}
    assert parent.steps_used == parent.steps + child_state.steps == 2 + 2
    assert parent.spent_cents == 1 + child_state.spent_cents + 1
    spawn = next(
        e
        for e in h.events("run-cr")
        if e["tool_name"] == "spawn_subtask" and e["kind"] == "tool_call"
    )
    assert spawn["cost_cents"] == child_state.spent_cents
    replay(h.store, "run-cr", h.registry)
