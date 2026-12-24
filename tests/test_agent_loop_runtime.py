"""The agent loop runtime (ADR 0203): routing, guards, refusals, resume, owner questions,
subtasks and the append-only run log. FakeProvider only; the control plane is an in-memory
stub (the owner-access gate is not exercised here, so no test reaches the real API)."""

from __future__ import annotations

import sqlite3

import pytest
from agent_loop_support import (
    ALL_TOOLS,
    PROJECT,
    Harness,
    limits,
    read,
    submit,
)

from tessera_agent.agent_loop import (
    FakeProvider,
    ScriptExhausted,
    ToolRouter,
    replay,
    route_of,
)


def _kinds(events):
    return [(e["kind"], e["phase"] or e["state"] or e["code"]) for e in events]


def _final(h, run_id):
    return h.events(run_id)[-1]


# -- happy path and routing ------------------------------------------------------------------


def test_read_then_preview_commit_then_answer_completes(tmp_path):
    h = Harness(tmp_path)
    script = [
        {"tool_calls": [read()], "cost_cents": 3},
        {"tool_calls": [submit()], "cost_cents": 4},
        {"text": "Submitted cmp-1 for approval.", "cost_cents": 2},
    ]
    out = h.loop(script).start("run-1", "Launch the probe.", allowlist=ALL_TOOLS, limits=limits())
    assert out.state == "completed" and out.final_text == "Submitted cmp-1 for approval."
    # Preview then commit, never the ordinary submit route.
    tool_paths = [p for p in h.control.paths() if "/agent-tools/" in p[1] or "campaigns" in p[1]]
    assert tool_paths == [
        ("POST", f"/projects/{PROJECT}/agent-tools/tessera_get_campaign/read"),
        ("POST", f"/projects/{PROJECT}/agent-tools/tessera_submit_campaign/preview"),
        ("POST", f"/projects/{PROJECT}/agent-tools/tessera_submit_campaign/commit"),
    ]
    events = h.events("run-1")
    calls = [e for e in events if e["kind"] == "model_call"]
    assert [e["cost_cents"] for e in calls] == [3, 4, 2]
    assert all(e["model_call_receipt_id"].startswith("fake:") for e in calls)
    assert all(len(e["input_sha256"]) == 64 and len(e["output_sha256"]) == 64 for e in calls)
    read_row = next(e for e in events if e["phase"] == "read")
    assert read_row["as_of_cursor_out"] == "c101" and read_row["output_sha256"]
    preview = next(e for e in events if e["phase"] == "preview")
    commit = next(e for e in events if e["phase"] == "commit")
    assert commit["preview_digest"] == preview["preview_digest"]
    assert commit["idempotency_key"].startswith("agent-commit:")
    assert commit["as_of_cursor_in"] == preview["as_of_cursor_out"]
    assert commit["cost_cents"] == 2
    assert out.spent_cents == 3 + 4 + 2 + 2
    assert _final(h, "run-1")["state"] == "completed"
    # The commit carried the preview digest and the derived idempotency key.
    method, path, body, key = h.control.requests[-1]
    assert body["preview_digest"] == preview["preview_digest"] and key == commit["idempotency_key"]
    # Every model-spend reservation was settled.
    assert {r["status"] for r in h.spend.reservations.values()} == {"settled"}
    assert len(h.spend.reservations) == 3


def test_header_cursor_and_cursor_unsupported_warning_are_logged_not_fatal(tmp_path):
    h = Harness(tmp_path, cursor_in_header=True, warn="cursor_unsupported")
    out = h.loop([{"tool_calls": [read()]}, {"text": "ok"}]).start(
        "run-h", "Read.", allowlist=ALL_TOOLS, limits=limits()
    )
    assert out.state == "completed"
    events = h.events("run-h")
    assert next(e for e in events if e["phase"] == "read")["as_of_cursor_out"] == "c101"
    assert [e["code"] for e in events if e["kind"] == "note" and e["code"] and e["call_id"]] == [
        "cursor_unsupported"
    ]


def test_router_refuses_the_ordinary_route_for_preview_commit_and_cursor_reads(tmp_path):
    h = Harness(tmp_path)

    class Never:
        def __getattr__(self, name):
            raise AssertionError("the executor must not be reached")

    router = ToolRouter(Never(), Never())
    submit_spec = h.registry.spec("tessera_submit_campaign")
    read_spec = h.registry.spec("tessera_get_campaign")
    assert route_of(submit_spec) == "preview_commit" and route_of(read_spec) == "read"
    refused = router.direct(submit_spec, {}, idempotency_key="k", run_id="r")
    assert refused.refusal.code == "preview_required"
    assert router.direct(read_spec, {}, idempotency_key=None, run_id="r").refusal.code == (
        "invalid_request"
    )
    assert router.commit(
        submit_spec, {}, preview_digest=None, idempotency_key="k", run_id="r"
    ).refusal.code == ("preview_required")
    assert route_of(h.registry.spec("tessera_status")) == "direct"


def test_direct_mutating_tool_gets_an_idempotency_key(tmp_path):
    h = Harness(tmp_path)
    call = {"name": "tessera_record_observation", "arguments": {"text": "seen"}}
    out = h.loop([{"tool_calls": [call]}, {"text": "ok"}]).start(
        "run-d", "Record.", allowlist=ALL_TOOLS, limits=limits()
    )
    assert out.state == "completed"
    method, path, body, key = next(r for r in h.control.requests if "observations" in r[1])
    assert method == "POST" and body == {"text": "seen"} and key.startswith("agent-run:")


# -- refusals are results --------------------------------------------------------------------


def test_refusals_return_to_the_model_and_the_loop_continues(tmp_path):
    h = Harness(tmp_path, refuse_preview="budget_exceeded")
    script = [
        {"tool_calls": [submit(), {"name": "tessera_wipe", "arguments": {}}]},
        {"text": "The launch was refused; stopping."},
    ]
    loop = h.loop(script)
    out = loop.start("run-r", "Try.", allowlist=ALL_TOOLS, limits=limits())
    assert out.state == "completed"
    events = h.events("run-r")
    refusals = [(e["tool_name"], e["refusal_code"]) for e in events if e["kind"] == "refusal"]
    assert refusals == [
        ("tessera_submit_campaign", "budget_exceeded"),
        ("tessera_wipe", "tool_not_allowed"),
    ]
    assert not any("commit" in p for _, p in h.control.paths())
    # The model saw both refusals as tool results.
    from tessera_agent.agent_loop import fold

    tool_messages = [m for m in fold(h.log, "run-r").messages if m["role"] == "tool"]
    assert [m["content"]["refusal"]["code"] for m in tool_messages] == [
        "budget_exceeded",
        "tool_not_allowed",
    ]


def test_an_owner_tool_cannot_be_in_a_run_allowlist(tmp_path):
    h = Harness(tmp_path)
    from tessera_control.tool_registry import ToolForbidden

    with pytest.raises(ToolForbidden):
        h.loop([]).start("run-o", "x", allowlist=["tessera_wipe"], limits=limits())


def test_commit_refused_preview_expired_re_previews_once(tmp_path):
    h = Harness(tmp_path)
    h.control.refuse_commit = ["preview_expired"]
    out = h.loop([{"tool_calls": [submit()]}, {"text": "done"}]).start(
        "run-x", "Go.", allowlist=ALL_TOOLS, limits=limits()
    )
    assert out.state == "completed"
    phases = [p.rsplit("/", 1)[1] for _, p in h.control.paths() if "/agent-tools/" in p]
    assert phases == ["preview", "commit", "preview", "commit"]
    previews = [e["preview_digest"] for e in h.events("run-x") if e["phase"] == "preview"]
    assert len(previews) == 2 and h.control.effects == 1


# -- guards ----------------------------------------------------------------------------------


def _guard(h, run_id):
    return next(e for e in h.events(run_id) if e["kind"] == "guard")


def test_step_limit(tmp_path):
    h = Harness(tmp_path)
    script = [{"tool_calls": [read(f"c-{i}")]} for i in range(5)]
    out = h.loop(script).start("run-s", "Loop.", allowlist=ALL_TOOLS, limits=limits(max_steps=2))
    assert (out.state, out.code, out.steps) == ("step_limit", "step_limit", 2)
    assert _guard(h, "run-s")["code"] == "step_limit"


def test_cost_budget_exhausts_and_every_reservation_is_settled(tmp_path):
    h = Harness(tmp_path)
    script = [{"tool_calls": [read(f"c-{i}")], "cost_cents": 4} for i in range(5)]
    out = h.loop(script).start(
        "run-b", "Spend.", allowlist=ALL_TOOLS, limits=limits(budget_cents=10)
    )
    assert out.state == "budget_exhausted" and out.spent_cents == 8 and out.steps == 2
    assert {r["status"] for r in h.spend.reservations.values()} == {"settled"}
    assert len(h.spend.reservations) == 2  # the third call was never reserved or sent


def test_wall_clock_fails_the_run(tmp_path):
    h = Harness(tmp_path)
    h.clock.step = 40.0
    script = [{"tool_calls": [read(f"c-{i}")]} for i in range(8)]
    out = h.loop(script).start(
        "run-w", "Slow.", allowlist=ALL_TOOLS, limits=limits(max_duration_seconds=300)
    )
    assert (out.state, out.code) == ("failed", "wall_clock")


def test_repeated_identical_calls_make_no_progress(tmp_path):
    h = Harness(tmp_path)
    script = [{"tool_calls": [read("same")]} for _ in range(6)]
    out = h.loop(script).start("run-k", "Repeat.", allowlist=ALL_TOOLS, limits=limits())
    # Unchanged repeats warn the model on the second and end the run after the fourth.
    assert (out.state, out.code) == ("failed", "no_progress")
    assert out.steps == 6


def test_steps_without_new_output_are_stuck(tmp_path):
    h = Harness(tmp_path)
    # Different inputs, identical outputs (the status read never changes).
    script = [{"tool_calls": [{"name": "tessera_status", "arguments": {"n": i}}]} for i in range(8)]
    out = h.loop(script).start(
        "run-n", "Poll.", allowlist=ALL_TOOLS, limits=limits(stuck_no_progress=2, stuck_repeat=9)
    )
    assert (out.state, out.code) == ("failed", "stuck")
    assert _guard(h, "run-n")["as_of_cursor_in"] == "no_new_output"


def test_per_run_stop_is_observed_and_recorded(tmp_path):
    h = Harness(tmp_path)
    script = [{"tool_calls": [read(f"c-{i}")]} for i in range(4)]
    loop = h.loop(script)

    class StopAfterFirst(FakeProvider):
        def step(self, messages, tools):
            answer = super().step(messages, tools)
            if self.calls == 1:
                loop.stop("run-p")
            return answer

    loop.provider = StopAfterFirst(script)
    out = loop.start("run-p", "Go.", allowlist=ALL_TOOLS, limits=limits())
    assert out.state == "stopped"
    guard = _guard(h, "run-p")
    assert guard["code"] == "run_stopped" and guard["as_of_cursor_in"] == "local:1"
    # Requested (the request row) and observed (the guard row) are separate facts.
    request = h.log.requests("run-p")[0]
    assert request["kind"] == "stop" and request["requested_at"] <= guard["observed_at"]
    # The stop was seen before the first tool call ran.
    assert not any(e["kind"] == "tool_call" for e in h.events("run-p"))


def test_control_plane_stop_is_observed(tmp_path):
    h = Harness(tmp_path)
    h.control.signals["stop"] = {"cursor": 77, "recorded_at": "t", "principal_id": "u"}
    out = h.loop([{"text": "never"}], control_signals=True).start(
        "run-cs", "Go.", allowlist=ALL_TOOLS, limits=limits()
    )
    assert out.state == "stopped" and _guard(h, "run-cs")["as_of_cursor_in"] == "control:77"


def test_unreadable_signals_park_the_run(tmp_path):
    h = Harness(tmp_path)

    def broken(*a):
        raise OSError("down")

    loop = h.loop([{"text": "never"}], control_signals=True)
    loop.sleep = lambda seconds: None
    loop.signals.sources[1].transport.request = broken
    out = loop.start("run-u", "Go.", allowlist=ALL_TOOLS, limits=limits())
    # Unreadable signals park the run; it stops with this code only at its time limit.
    assert (out.state, out.code) == ("waiting_signals", "signals_unavailable")


def test_global_kill_marker_kills_and_the_observation_is_logged(tmp_path):
    h = Harness(tmp_path)
    script = [{"tool_calls": [read()]}, {"tool_calls": [submit()]}, {"text": "x"}]
    loop = h.loop(script)

    class KillDuringStep(FakeProvider):
        def step(self, messages, tools):
            answer = super().step(messages, tools)
            if self.calls == 2:
                h.marker.write_text("{}")
            return answer

    loop.provider = KillDuringStep(script)
    out = loop.start("run-g", "Go.", allowlist=ALL_TOOLS, limits=limits())
    assert out.state == "killed"
    guard = _guard(h, "run-g")
    assert guard["code"] == "killed" and guard["as_of_cursor_in"] == "marker"
    # Seen before the preview/commit of the second step.
    assert not any("/preview" in p for _, p in h.control.paths())


def test_script_exhaustion_fails_loudly(tmp_path):
    h = Harness(tmp_path)
    with pytest.raises(ScriptExhausted):
        h.loop([{"tool_calls": [read()]}]).start(
            "run-e", "Go.", allowlist=ALL_TOOLS, limits=limits()
        )
    assert _final(h, "run-e")["state"] == "failed"
    assert _final(h, "run-e")["code"] == "provider_script_exhausted"


# -- resume ----------------------------------------------------------------------------------


class Crash(Exception):
    pass


def test_crash_after_commit_resumes_without_re_executing(tmp_path):
    h = Harness(tmp_path)
    script = [{"tool_calls": [submit()]}, {"tool_calls": [read()]}, {"text": "done"}]

    class CrashOnSecond(FakeProvider):
        def step(self, messages, tools):
            if self.calls == 1:
                raise Crash()
            return super().step(messages, tools)

    with pytest.raises(Crash):
        h.loop(script, provider=CrashOnSecond(script)).start(
            "run-c", "Go.", allowlist=ALL_TOOLS, limits=limits()
        )
    assert h.control.effects == 1
    out = h.loop(script).run("run-c")  # a new process: state comes from the log
    assert out.state == "completed"
    commits = [p for _, p in h.control.paths() if p.endswith("/commit")]
    assert len(commits) == 1 and h.control.effects == 1


def test_crash_between_commit_and_log_resends_with_the_same_key(tmp_path):
    h = Harness(tmp_path)
    h.control.crash_after_commit = True
    script = [{"tool_calls": [submit()]}, {"text": "done"}]
    with pytest.raises(SystemExit):
        h.loop(script).start("run-c2", "Go.", allowlist=ALL_TOOLS, limits=limits())
    assert not any(e["phase"] == "commit" for e in h.events("run-c2"))
    out = h.loop(script).run("run-c2")
    assert out.state == "completed"
    commit_requests = [r for r in h.control.requests if r[1].endswith("/commit")]
    assert len(commit_requests) == 2 and commit_requests[0][3] == commit_requests[1][3]
    assert h.control.effects == 1  # the server replayed the first result
    assert len([e for e in h.events("run-c2") if e["phase"] == "commit"]) == 1
    assert len([e for e in h.events("run-c2") if e["phase"] == "preview"]) == 1


def test_crash_after_the_server_committed_resends_the_same_key_even_16_minutes_later(tmp_path):
    """Review finding 1: the server committed, the process died before the log append, and
    the run resumes after the preview's 15 minutes. Exactly one server-side commit."""
    h = Harness(tmp_path)
    h.control.crash_after_commit = True
    script = [{"tool_calls": [submit()]}, {"text": "done"}]
    with pytest.raises(SystemExit):
        h.loop(script).start("run-16", "Go.", allowlist=ALL_TOOLS, limits=limits())
    assert h.control.effects == 1
    (intent,) = [e for e in h.events("run-16") if e["phase"] == "commit_intent"]
    assert not any(e["phase"] == "commit" for e in h.events("run-16"))
    h.clock.now += 16 * 60
    h.control.expire_all()
    out = h.loop(script).run("run-16")
    assert out.state == "completed"
    assert h.control.effects == 1
    commits = [r for r in h.control.requests if r[1].endswith("/commit")]
    assert [r[3] for r in commits] == [intent["idempotency_key"]] * 2
    assert [r[2]["preview_digest"] for r in commits] == [intent["preview_digest"]] * 2
    events = h.events("run-16")
    assert len([e for e in events if e["phase"] == "preview"]) == 1
    (commit,) = [e for e in events if e["phase"] == "commit"]
    assert commit["idempotency_key"] == intent["idempotency_key"]
    assert not any(e["code"] == "preview_expired" for e in events)
    replay(h.store, "run-16", h.registry)


def test_an_intent_the_server_never_saw_is_re_previewed_only_on_its_refusal(tmp_path):
    h = Harness(tmp_path)
    script = [{"tool_calls": [submit()]}, {"text": "done"}]

    class Boom(Exception):
        pass

    loop = h.loop(script)

    def crash(*a, **kw):
        raise Boom()

    loop.router.commit = crash  # the commit never leaves the process
    with pytest.raises(Boom):
        loop.start("run-ex", "Go.", allowlist=ALL_TOOLS, limits=limits())
    h.clock.now += 16 * 60
    h.control.expire_all()
    out = h.loop(script).run("run-ex")
    assert out.state == "completed" and h.control.effects == 1
    events = h.events("run-ex")
    intents = [e for e in events if e["phase"] == "commit_intent"]
    previews = [e for e in events if e["phase"] == "preview"]
    commit = next(e for e in events if e["phase"] == "commit")
    assert len(previews) == 2 and len(intents) == 2
    # The first send used the logged key; only the server's preview_expired led to a new one.
    commits = [r for r in h.control.requests if r[1].endswith("/commit")]
    assert [r[3] for r in commits] == [i["idempotency_key"] for i in intents]
    assert commit["preview_digest"] == previews[1]["preview_digest"]
    assert [e["code"] for e in events if e["kind"] == "note" and e["code"] and e["call_id"]] == [
        "preview_expired"
    ]


def test_a_truncated_log_tail_is_detected_before_resume(tmp_path):
    from tessera_agent.agent_run_log import RunLogCorrupt

    h = Harness(tmp_path)
    h.loop([{"tool_calls": [read()]}, {"text": "ok"}]).start(
        "run-tr", "Go.", allowlist=ALL_TOOLS, limits=limits()
    )
    h.log.verify("run-tr")
    db = h.store.db
    db.execute("DROP TRIGGER agent_run_events_no_delete")
    last = h.events("run-tr")[-1]["seq"]
    db.execute("DELETE FROM agent_run_events WHERE run_id='run-tr' AND seq>=?", (last - 1,))
    db.commit()
    with pytest.raises(RunLogCorrupt) as caught:
        h.log.verify("run-tr")
    assert caught.value.reason == "head_mismatch"
    with pytest.raises(RunLogCorrupt):
        h.loop([{"text": "never"}]).run("run-tr")


def test_ask_owner_waits_then_resumes_after_the_answer(tmp_path):
    h = Harness(tmp_path)
    ask = {"name": "ask_owner", "arguments": {"question": "Try the 2-seed variant?"}}
    script = [{"tool_calls": [ask]}, {"text": "Proceeding as the owner asked."}]
    loop = h.loop(script)
    out = loop.start("run-q", "Ask.", allowlist=ALL_TOOLS, limits=limits())
    assert out.state == "waiting_owner" and out.question["question"].startswith("Try")
    assert h.loop(script).run("run-q").state == "waiting_owner"  # no answer yet
    with pytest.raises(ValueError):
        loop.answer("run-q", "q-wrong", "yes")
    loop.answer("run-q", out.question["question_id"], "Yes, two seeds.")
    done = h.loop(script).run("run-q")
    assert done.state == "completed" and done.final_text.startswith("Proceeding")
    from tessera_agent.agent_loop import fold

    answer = [m for m in fold(h.log, "run-q").messages if m["role"] == "user"][-1]
    assert answer["content"]["owner_answer"]["answer"] == "Yes, two seeds."
    assert answer["content"]["untrusted"] is True


def test_ask_owner_through_the_control_plane(tmp_path):
    h = Harness(tmp_path)
    ask = {"name": "ask_owner", "arguments": {"question": "Continue?", "options": ["yes", "no"]}}
    script = [{"tool_calls": [ask]}, {"text": "ok"}]
    out = h.loop(script, control_signals=True).start(
        "run-qc", "Ask.", allowlist=ALL_TOOLS, limits=limits()
    )
    assert out.state == "waiting_owner"
    assert h.control.questions[0]["question_id"] == out.question["question_id"]
    h.control.signals["answers"] = [{"question_id": out.question["question_id"], "answer": "yes"}]
    assert h.loop(script, control_signals=True).run("run-qc").state == "completed"


def test_an_unanswered_question_expires_to_stopped(tmp_path):
    h = Harness(tmp_path)
    ask = {"name": "ask_owner", "arguments": {"question": "Anyone?"}}
    loop = h.loop([{"tool_calls": [ask]}])
    loop.start("run-t", "Ask.", allowlist=ALL_TOOLS, limits=limits(question_ttl_seconds=60))
    h.clock.now += 61
    out = loop.run("run-t")
    assert (out.state, out.code) == ("stopped", "question_expired")


# -- notes and memory ------------------------------------------------------------------------


def test_notes_and_memory_are_append_only_and_untrusted_in_the_next_run(tmp_path):
    h = Harness(tmp_path)
    note = {"name": "write_note", "arguments": {"scope": "program", "text": "Outcome 1 not met."}}
    memory = {"name": "write_memory", "arguments": {"key": "next.step", "value": "two seeds"}}
    script = [{"tool_calls": [note, memory]}, {"text": "noted"}]
    assert h.loop(script).start("run-m", "Note.", allowlist=ALL_TOOLS, limits=limits()).state == (
        "completed"
    )
    phases = [
        (e["tool_name"], e["phase"]) for e in h.events("run-m") if e["tool_name"] and e["call_id"]
    ]
    assert phases == [
        ("write_note", "preview"),
        ("write_note", "commit_intent"),
        ("write_note", "commit"),
        ("write_memory", "local"),
    ]
    assert not any("/agent-tools/write_note" in p for _, p in h.control.paths())
    h.loop([{"text": "seen"}]).start("run-m2", "Again.", allowlist=ALL_TOOLS, limits=limits())
    from tessera_agent.agent_loop import fold

    context = fold(h.log, "run-m2").messages[0]["content"]
    assert context["memory"]["untrusted"] is True
    assert context["memory"]["values"]["next.step"]["value"] == "two seeds"
    assert context["notes"][0]["text"] == "Outcome 1 not met." and context["notes"][0]["untrusted"]


# -- append-only log -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "table", ["agent_run_events", "agent_runs", "agent_run_bodies", "agent_notes", "agent_memory"]
)
def test_triggers_refuse_update_and_delete(tmp_path, table):
    h = Harness(tmp_path)
    note = {"name": "write_note", "arguments": {"scope": "run", "text": "n"}}
    memory = {"name": "write_memory", "arguments": {"key": "k", "value": "v"}}
    h.loop([{"tool_calls": [note, memory]}, {"text": "ok"}]).start(
        "run-a", "x", allowlist=ALL_TOOLS, limits=limits()
    )
    column = {"agent_run_bodies": "body", "agent_notes": "scope_id", "agent_memory": "value"}.get(
        table, "parent_run_id"
    )
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        h.store.db.execute(f"UPDATE {table} SET {column}='x'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        h.store.db.execute(f"DELETE FROM {table}")
    h.store.db.rollback()


# -- warnings and escalations (registry follow-ups) ---------------------------------------


def test_toolset_warnings_are_logged_at_start_not_fatal(tmp_path):
    h = Harness(tmp_path)
    out = h.loop([{"text": "ok"}]).start("run-tw", "x", allowlist=ALL_TOOLS, limits=limits())
    assert out.state == "completed"
    warned = [
        (e["tool_name"], e["code"])
        for e in h.events("run-tw")
        if e["kind"] == "note" and e["code"] and not e["call_id"]
    ]
    assert warned == [("tessera_status", "cursor_unsupported")]


def test_self_approval_is_logged_as_an_escalation_and_the_model_sees_it(tmp_path):
    h = Harness(tmp_path)
    h.control.refuse_commit = ["self_approval"]
    out = h.loop([{"tool_calls": [submit()]}, {"text": "asked a person"}]).start(
        "run-sa", "Go.", allowlist=ALL_TOOLS, limits=limits()
    )
    assert out.state == "completed"
    (row,) = [e for e in h.events("run-sa") if e["kind"] == "refusal"]
    assert (row["refusal_code"], row["code"], row["phase"]) == (
        "self_approval",
        "escalation",
        "commit",
    )
    from tessera_agent.agent_loop import fold

    seen = [m for m in fold(h.log, "run-sa").messages if m["role"] == "tool"][0]
    assert seen["content"]["refusal"] == {
        "code": "self_approval",
        "detail": "Refused by stub.",
        "escalation": True,
    }
    replay(h.store, "run-sa", h.registry)


@pytest.mark.parametrize("code", ["preview_used", "preview_expired"])
def test_single_use_and_expired_previews_end_as_refusals_the_model_sees(tmp_path, code):
    h = Harness(tmp_path)
    h.control.refuse_commit = [code, code]
    out = h.loop([{"tool_calls": [submit()]}, {"text": "gave up"}]).start(
        "run-pu", "Go.", allowlist=ALL_TOOLS, limits=limits()
    )
    assert out.state == "completed" and h.control.effects == 0
    codes = [e["refusal_code"] for e in h.events("run-pu") if e["kind"] == "refusal"]
    assert codes == [code]


def test_loop_handlers_accept_the_registry_read_shape_and_refuse(tmp_path):
    from tessera_control.tool_registry import ReadRequest, ToolRefused

    h = Harness(tmp_path)
    for name in ("write_note", "write_memory", "spawn_subtask", "ask_owner", "stop"):
        entry = h.registry.spec(name).entry
        assert entry.permission != "read" and entry.mutates  # never served by .../read
        handler = h.registry.handler(name)
        with pytest.raises(ToolRefused) as caught:
            handler(ReadRequest({"id": "p"}, PROJECT, {}, None))
        assert caught.value.refusal.code == "tool_unavailable"
