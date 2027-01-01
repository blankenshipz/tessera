"""A run whose context fills up: the reminder, outputs read again from the log, the shorter
requests, and the one continuation of a run that no longer fits a model call."""

from __future__ import annotations

import hashlib
import json

import pytest
from agent_host_support import AGENT, HostControl, HostRig, wait
from agent_loop_support import ALL_TOOLS, PROJECT, Harness, limits, read
from test_agent_loop_reasoning import (
    PRICES,
    assert_valid,
    calls,
    conversation,
    credentials,  # noqa: F401 - a fixture
    provider,
    text,
)

from tessera_agent.agent_loop import (
    CONTEXT_EXHAUSTED,
    CONTEXT_REMINDER_TEXT,
    CONTINUATION_KEY,
    EXHAUSTIONS,
    FakeProvider,
    ProviderError,
    fold,
    replay,
)
from tessera_agent.agent_loop_anthropic import (
    STAGE_BRIEF,
    STAGE_DIGESTS,
    STAGE_SUMMARY,
    brief_and_recent,
    digest_old_results,
    estimate_tokens,
    fit_in_stages,
    fit_messages,
    to_anthropic_messages,
)
from tessera_agent.agent_run_log import CONTEXT_REMINDER_NOTE, RunOutputNotFound, output_id
from tessera_agent.startup_brief import StartupBriefInputs

EPHEMERAL = {"type": "ephemeral"}


def wordy(h, size=9000, filler="z"):
    """Every read answers with ``size`` characters."""
    original = h.control._tool

    def tool(name, phase, body, key):
        status, headers, answer = original(name, phase, body, key)
        if phase == "read":
            answer = {**answer, "output": {"id": body["arguments"], "t": filler * size}}
        return status, headers, answer

    h.control._tool = tool


def reads(count):
    return [
        calls((f"t{i}", "tessera_get_campaign", {"campaign_id": f"c-{i}"})) for i in range(count)
    ]


def notes_of(log, run_id, kind):
    bodies = [log.body(e["body_sha256"]) for e in log.events(run_id) if e["kind"] == "note"]
    return [b for b in bodies if b and b.get("type") == kind]


# -- the reminder ----------------------------------------------------------------------------


def test_the_reminder_comes_once_before_compaction_and_replays(tmp_path, credentials):  # noqa: F811
    bounds = {"max_input_tokens_per_call": 20_000}
    model, transport = provider(credentials, [*reads(14), text("done")], limits=bounds)
    h = Harness(tmp_path)
    wordy(h, 3000)
    out = h.loop(None, provider=model).start(
        "run-r", "THE GOAL", allowlist=ALL_TOOLS, limits=limits(max_steps=20, budget_cents=1000)
    )
    assert (out.state, out.steps) == ("completed", 15)
    assert len(notes_of(h.log, "run-r", CONTEXT_REMINDER_NOTE)) == 1

    def first(needle):
        found = [i for i, r in enumerate(transport.sent) if needle in json.dumps(r["messages"])]
        return found[0]

    reminded, compacted = first(CONTEXT_REMINDER_TEXT), first("earlier_turns")
    assert 0 < reminded <= compacted  # compaction still runs, and never before the reminder
    for request in transport.sent:
        assert_valid(request["messages"])
        assert transport.tokens(request) < bounds["max_input_tokens_per_call"]
    # A loop's reminder is never passed off as something the owner said.
    assert "owner_answers" not in json.dumps(transport.sent[-1]["messages"])
    replay(h.store, "run-r", h.registry)


def test_the_reminder_comes_at_65_percent_of_the_limit_by_the_estimate(credentials):  # noqa: F811
    model, _ = provider(credentials, pricing_cents_per_mtok={**PRICES, "input": 1})
    fixed = model._fixed_tokens([])

    def at(share):
        room = 100_000 * share // 100 - fixed
        opening = [{"role": "user", "content": "x"}]
        pad = room - estimate_tokens(to_anthropic_messages(opening))
        return [{"role": "user", "content": "x" * (pad * 3 // 2)}]

    assert not model.near_input_limit(at(64), [])
    assert model.near_input_limit(at(66), [])
    assert model._allowed_tokens(at(66)) == 75_000


def test_the_reminder_follows_the_counted_size_not_the_estimate(credentials):  # noqa: F811
    """A 40,000-token limit: 16,000 counted tokens with a small result added are far from it,
    though they are estimated at twice as many."""
    bounds = {"max_input_tokens_per_call": 40_000}
    model, transport = provider(credentials, [text("ok")], limits=bounds)

    def counted(messages):
        return transport.tokens({"messages": to_anthropic_messages(messages)})

    size = 1
    while counted(conversation(4, size=size)) < 16_000:
        size += 100
    grown = [*conversation(4, size=size), *conversation(1, size=2000)[1:]]
    model.step(conversation(4, size=size), [])
    assert estimate_tokens(to_anthropic_messages(grown)) > 30_000  # past every share of the limit
    assert not model.near_input_limit(grown, [])
    assert "earlier_turns" not in json.dumps(model._turns(grown, []))  # nor is it shortened


@pytest.mark.parametrize("limit", [20_000, 40_000, 100_000])
def test_a_counted_conversation_is_reminded_near_the_limit_and_before_it_is_shortened(
    credentials,  # noqa: F811
    limit,
):
    bounds = {"max_input_tokens_per_call": limit}
    prices = {**PRICES, "input": 1}  # so that the cost ceiling is not the lower limit
    model, transport = provider(
        credentials, [text("ok")] * 400, limits=bounds, pricing_cents_per_mtok=prices
    )
    reminded = shortened = None
    for turns in range(1, 400, limit // 20_000):
        messages = conversation(turns, size=600)
        share = transport.tokens({"messages": to_anthropic_messages(messages)}) / limit
        if reminded is None and model.near_input_limit(messages, []):
            reminded = share
        if "earlier_turns" in json.dumps(model._turns(messages, [])):
            shortened = share
            break
        model.step(messages, [])
    assert 0.55 <= reminded <= 0.66 and reminded < shortened <= 0.75


def test_a_short_run_is_not_reminded(tmp_path, credentials):  # noqa: F811
    model, _ = provider(credentials, [*reads(2), text("done")])
    h = Harness(tmp_path)
    h.loop(None, provider=model).start("run-q", "g", allowlist=ALL_TOOLS, limits=limits())
    assert notes_of(h.log, "run-q", CONTEXT_REMINDER_NOTE) == []


# -- outputs, read again ---------------------------------------------------------------------


@pytest.mark.parametrize("filler", ["z", "é", "漢", "😀"])
def test_a_replaced_result_is_read_back_whole_in_pages(tmp_path, filler):
    h = Harness(tmp_path)
    wordy(h, 4000, filler)
    h.loop([{"tool_calls": [read()]}, {"text": "ok"}]).start(
        "run-o", "g", allowlist=ALL_TOOLS, limits=limits()
    )
    messages = fold(h.log, "run-o").messages
    (tool,) = [m for m in messages if m["role"] == "tool"]
    (short,) = [m for m in digest_old_results(messages, keep_turns=0) if m["role"] == "tool"]
    marker = short["content"]["output"]
    assert "read_run_output" in marker["note"] and len(json.dumps(short)) < 1_000
    assert tool["content"]["output"]["t"] == filler * 4000  # the logged message is not changed

    for key in (marker["output_id"], marker["sha256"]):
        pages, offset = [], 0
        while offset is not None:
            page = h.log.read_run_output(key, offset, 1_000, project_id=PROJECT)
            assert len(page["content"].encode()) <= 1_000 and page["offset"] == offset
            pages.append(page["content"])
            offset = page["next_offset"]
        whole = "".join(pages)
        assert json.loads(whole) == tool["content"]["output"]
        assert len(whole.encode()) == page["total_bytes"]
        assert hashlib.sha256(whole.encode()).hexdigest() == marker["sha256"] == page["sha256"]
        assert page["output_id"] == marker["output_id"] == output_id(marker["sha256"])
        assert (page["run_id"], page["tool"]) == ("run-o", "tessera_get_campaign")
        assert page["untrusted"] is True


def test_reading_an_output_is_bounded_and_scoped(tmp_path):
    h = Harness(tmp_path)
    wordy(h, 100)
    h.loop([{"tool_calls": [read()]}, {"text": "ok"}]).start(
        "run-o", "g", allowlist=ALL_TOOLS, limits=limits()
    )
    row = next(e for e in h.events("run-o") if e["kind"] == "tool_call")
    key = output_id(row["output_sha256"])
    past = h.log.read_run_output(key, 10_000)
    assert (past["content"], past["next_offset"]) == ("", None)
    for scope in ({"project_id": "other"}, {"run_id": "other"}):
        with pytest.raises(RunOutputNotFound):
            h.log.read_run_output(key, **scope)
    answer = next(e for e in h.events("run-o") if e["kind"] == "model_call")
    with pytest.raises(RunOutputNotFound):  # what the model said is no tool output
        h.log.read_run_output(answer["output_sha256"])
    for bad in (("out-%", 0, 100), ("", 0, 100), (key, -1, 100), (key, 0, 0), (key, 0, 10**9)):
        with pytest.raises(ValueError):
            h.log.read_run_output(*bad)


# -- the stages ------------------------------------------------------------------------------


def test_stage_one_replaces_old_results_and_keeps_every_call_answered():
    messages = conversation(6, size=6000)
    before = json.dumps(messages)
    turns = to_anthropic_messages(digest_old_results(messages))
    assert json.dumps(messages) == before
    assert_valid(turns)
    results = [
        json.loads(block["content"])
        for turn in turns
        for block in turn["content"]
        if block["type"] == "tool_result"
    ]
    assert all("_replaced_by_digest" in r["output"] for r in results[:-2] if "output" in r)
    assert all(r["output"].startswith("result 5") for r in results[-2:])
    assert "refusal" in results[2]  # a refusal is kept
    unread = digest_old_results(messages, readable=False)
    assert "read_run_output" not in json.dumps(unread)


def test_each_stage_is_used_only_when_the_one_before_is_too_large():
    messages = conversation(1, size=30_000, parallel=60)
    whole = estimate_tokens(fit_messages(messages, 0))
    assert fit_in_stages(messages, 10**7)[1] == STAGE_SUMMARY
    assert fit_in_stages(messages, whole)[1] == STAGE_SUMMARY
    turns, stage = fit_in_stages(messages, whole * 3 // 4)
    assert stage == STAGE_DIGESTS and estimate_tokens(turns) <= whole * 3 // 4
    assert_valid(turns)
    assert fit_in_stages(messages, 100)[1] == STAGE_BRIEF


HANDOFF = "Learned: warmup helps.\nNext: raise it to 2k.\nAvoid: seed 7."


def long_run():
    messages = conversation(12, size=3000)
    messages[0]["content"] = {
        "goal": "THE GOAL",
        "startup_brief": "THE BRIEF",
        "memory": {"values": {"k": "OLD MEMORY"}},
        "notes": [{"text": "OLD NOTE"}],
    }
    texts = {2: HANDOFF.replace("2k", "1k"), 4: HANDOFF, 6: "a plain note"}
    for number, message in enumerate(m for m in messages if m["role"] == "assistant"):
        if number in texts:
            message["tool_calls"][0] |= {
                "name": "write_note",
                "arguments": {"text": texts[number], "scope": "program"},
            }
    return messages


def test_stage_two_keeps_the_brief_the_latest_handoff_and_recent_turns():
    messages = long_run()
    turns = brief_and_recent(messages, 6_000)
    assert_valid(turns)
    assert estimate_tokens(turns) <= 6_000
    opening, recovery = (json.loads(b["text"]) for b in turns[0]["content"])
    assert (opening["goal"], opening["startup_brief"]) == ("THE GOAL", "THE BRIEF")
    assert opening["left_out_to_save_room"] == ["memory", "notes"]
    found = recovery["context_recovery"]
    assert found["latest_handoff"] == HANDOFF
    kept = (len(turns) - 1) // 2
    assert found["older_turns_left_out"] == 12 - kept and 1 <= kept < 12
    assert found["owner_answers"][0]["owner_answer"]["answer"] == "Prefer the small arm."
    sent = json.dumps(turns)
    assert "OLD MEMORY" not in sent and "OLD NOTE" not in sent and 'thinking 1"' not in sent
    assert "thinking 11" in sent and "result 11" in sent


@pytest.mark.parametrize("max_tokens", [0, 3_000, 9_000, 30_000])
@pytest.mark.parametrize("turns", [1, 3, 20])
def test_every_stage_gives_a_valid_conversation(max_tokens, turns):
    messages = conversation(turns, parallel=3)
    for first in range(3):
        assert_valid(fit_in_stages(messages, max_tokens, first=first)[0])


def test_a_request_the_count_refuses_is_sent_shorter(tmp_path, credentials):  # noqa: F811
    """The estimate said it fits, the provider's own count says no."""
    model, transport = provider(
        credentials, [*reads(3), text("done")], limits={"max_input_tokens_per_call": 30_000}
    )
    original, refused = transport.post_json, []

    def post_json(url, headers, body, *, timeout=None):
        status, found, answer = original(url, headers, body, timeout=timeout)
        whole = "z" * 2_000 in json.dumps(body) and len(transport.sent) == 3
        if "count_tokens" in url and whole and not refused:
            refused.append(body)
            answer = {"input_tokens": 30_001}
        return status, found, answer

    transport.post_json = post_json
    h = Harness(tmp_path)
    wordy(h, 3000)
    out = h.loop(None, provider=model).start(
        "run-c", "g", allowlist=ALL_TOOLS, limits=limits(budget_cents=1000)
    )
    assert out.state == "completed" and len(refused) == 1
    assert "_replaced_by_digest" in json.dumps(transport.sent[-1])
    assert len(json.dumps(transport.sent[-1])) < len(json.dumps(refused[0]))
    replay(h.store, "run-c", h.registry)


def test_a_request_that_never_fits_is_exhausted_and_unbilled(credentials):  # noqa: F811
    model, transport = provider(credentials, limits={"max_input_tokens_per_call": 2_000})
    with pytest.raises(ProviderError) as caught:
        model.step([{"role": "user", "content": "x" * 30_000}], [])
    assert (caught.value.code, caught.value.sent) == (CONTEXT_EXHAUSTED, False)
    assert not caught.value.retryable and transport.sent == []


def test_another_cap_is_not_taken_for_a_full_context(credentials):  # noqa: F811
    model, transport = provider(credentials)
    model.reasoning.budget_check = lambda tokens, cents: False
    with pytest.raises(ProviderError) as caught:
        model.step([{"role": "user", "content": "x"}], [])
    assert caught.value.code == "model_call_cap_exceeded"
    assert len(transport.counted) == 1  # no shorter request was tried


# -- the end of the run and its one continuation ---------------------------------------------


class InboxControl(HostControl):
    """The host's control plane, with memory records and the owner's requests."""

    def __init__(self):
        super().__init__()
        self.records, self.asked = [], {}

    def request(self, method, path, body, key, headers=None):
        if path.endswith("/memory-records") and method == "POST":
            self.records.append(body)
            return 201, {}, {"memory_id": f"m-{len(self.records)}", "revision": 1}
        if path.endswith("/owner-decision-requests"):
            self.asked[key] = body
            name = f"owner_request_{len(self.asked)}"
            return 201, {}, {"request_id": name, "item_id": f"decision_request:{name}"}
        return super().request(method, path, body, key, headers)


class Full(FakeProvider):
    """Reads once, then its conversation fits no model call."""

    def __init__(self):
        super().__init__([{"tool_calls": [{"name": "tessera_status", "arguments": {}}]}])

    def worst_case_cents(self, messages, tools):
        return 1

    def step(self, messages, tools):
        if any(m["role"] == "assistant" for m in messages):
            raise ProviderError(CONTEXT_EXHAUSTED, sent=False)
        return super().step(messages, tools)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_host_support.HostControl", InboxControl)
    found = HostRig(tmp_path)
    found.exhaust = 0
    queued = found.provider.step

    def step(messages, tools):
        if found.exhaust:
            try:
                return Full().step(messages, tools)
            except ProviderError:
                found.exhaust -= 1
                raise
        return queued(messages, tools)

    found.provider.step = step
    found.control.records.clear()
    return found


def ending(rig, run_id):
    state = rig.log.last_state(run_id)
    return state, rig.log.body(state["body_sha256"])


def test_the_first_exhaustion_hands_off_and_queues_one_continuation(rig):
    rig.exhaust = 1
    rig.say("Study the basis set.")
    rig.tick()
    run_id = rig.runs()[-1]
    state, body = ending(rig, run_id)
    assert (state["state"], state["code"]) == ("failed", CONTEXT_EXHAUSTED)
    assert body["continuation"] == {"count": 1, "queued": True, "owner_alert": None}
    assert "Stop reason: context_exhausted." in body["run_summary"]["body"]
    assert "Written by the loop" in body["handoff"]["body"]
    assert "Next: " in body["handoff"]["body"] and "Avoid: " in body["handoff"]["body"]
    assert [r["kind"] for r in rig.control.records] == ["handoff", "run_summary"]
    (queued,) = rig.store.deliveries(AGENT, "queued")
    assert queued["last_error"] == CONTEXT_EXHAUSTED
    assert rig.store.deliveries(AGENT, "claimed") == []

    before = len(rig.runs())
    rig.plays({"text": "Finished."})
    for _ in range(10):
        rig.tick(600)
    (again,) = rig.runs()[before:]  # exactly one
    assert rig.loop.wake_of(again)[EXHAUSTIONS] == 1
    assert rig.log.last_state(again)["state"] == "completed"
    assert "Study the basis set." in rig.provider.goals[-1]  # the message was not lost
    assert "ended early (context_exhausted)" in rig.provider.goals[-1]
    assert rig.store.deliveries(AGENT, "queued") == [] and rig.control.asked == {}


def test_a_second_exhaustion_in_a_row_asks_the_owner_and_queues_nothing(rig):
    rig.exhaust = 2
    rig.say("Too much work.")
    before = len(rig.runs())
    for _ in range(20):
        rig.tick(600)
    first, second = rig.runs()[before:]  # and no third
    _, body = ending(rig, second)
    assert ending(rig, first)[1]["continuation"]["queued"] is True
    assert (body["continuation"]["count"], body["continuation"]["queued"]) == (2, False)
    assert body["continuation"]["owner_alert"]["item_id"].startswith("decision_request:")
    assert "handoff" in body
    (request,) = rig.control.asked.values()
    assert (request["subject_id"], request["agent"]) == (second, AGENT)
    assert request["reasons"] == [CONTEXT_EXHAUSTED]
    assert "on_timeout" not in request  # it stays with the owner until it is decided
    assert rig.store.deliveries(AGENT, "queued") == []
    assert len(rig.store.deliveries(AGENT, "dead_letter")) == 1
    assert rig.status()["state"] is not None


def test_a_later_exhaustion_is_counted_anew(rig):
    for name in ("One.", "Two."):
        rig.exhaust = 1
        rig.say(name)
        rig.plays({"text": "Done."})
        for _ in range(4):
            rig.tick(600)
    assert rig.control.asked == {}
    assert rig.store.deliveries(AGENT, "dead_letter") == []


def test_an_end_cut_short_by_a_crash_queues_no_second_continuation(rig):
    rig.exhaust = 1
    rig.say("Go.")
    append, crashed = rig.loop.log.append, []

    def crash(run_id, kind, **fields):
        if kind == "state" and fields.get("code") == CONTEXT_EXHAUSTED and not crashed:
            crashed.append(run_id)
            raise SystemExit("crash before the terminal row")
        return append(run_id, kind, **fields)

    rig.loop.log.append = crash
    with pytest.raises(SystemExit):
        rig.tick()
    rig.loop.log.append = append
    rig.exhaust = 1  # the resumed run finds its context as full as before
    rig.tick()
    _, body = ending(rig, crashed[0])
    assert body["continuation"] == {"count": 1, "queued": True, "owner_alert": None}
    before = len(rig.runs())
    rig.plays({"text": "Finished."})
    for _ in range(6):
        rig.tick(600)
    assert len(rig.runs()) == before + 1


def question_of(rig, run_id):
    return fold(rig.log, run_id).question["question_id"]


ASK = {"tool_calls": [{"name": "ask_owner", "arguments": {"question": "Which basis set?"}}]}


def park(rig, waits):
    """A run that parks, so that the host closes its wake; then what it waits for happens."""
    if waits == "waiting_campaign":
        rig.campaign(status="running")
        rig.plays({"text": "Noted."})
        rig.tick()  # the approval's own wake
    rig.say("Study the basis set.")
    rig.plays(wait() if waits == "waiting_campaign" else ASK)
    assert rig.tick() == waits
    run_id = rig.runs()[-1]
    assert rig.store.deliveries(AGENT, "claimed") == []
    if waits == "waiting_campaign":
        rig.moves("stopped", stop_reason="budget")
        # A run that is exhausted first never shows this to its model: the news has its own wake.
        rig.plays({"text": "News read."})
    else:
        rig.loop.answer(run_id, question_of(rig, run_id), "Use def2-TZVP.")
    return run_id


WAITS = pytest.mark.parametrize("waits", ["waiting_campaign", "waiting_owner"])


@WAITS
def test_a_run_that_waited_gets_one_continuation(rig, waits):
    run_id = park(rig, waits)
    rig.exhaust = 1
    rig.tick()
    state, body = ending(rig, run_id)
    assert (state["state"], state["code"]) == ("failed", CONTEXT_EXHAUSTED)
    assert body["continuation"] == {"count": 1, "queued": True, "owner_alert": None}
    (queued,) = rig.store.deliveries(AGENT, "queued")
    assert queued["message_key"] == CONTINUATION_KEY + run_id
    before = len(rig.runs())
    rig.plays({"text": "Finished."})
    for _ in range(10):
        rig.tick(600)
    (again,) = rig.runs()[before:]  # exactly one
    assert rig.loop.wake_of(again)[EXHAUSTIONS] == 1
    assert rig.log.last_state(again)["state"] == "completed"
    goal = rig.provider.goals[-1]
    assert "Study the basis set." in goal and "ended early (context_exhausted)" in goal
    assert ("Use def2-TZVP." in goal) == (waits == "waiting_owner")
    assert rig.store.deliveries(AGENT, "queued") == [] and rig.control.asked == {}
    replay(rig.store, run_id, rig.registry)


@WAITS
def test_a_continuation_that_is_exhausted_too_asks_the_owner(rig, waits):
    run_id = park(rig, waits)
    rig.exhaust = 1
    rig.tick()
    before = len(rig.runs())
    rig.exhaust = 1
    for _ in range(20):
        rig.tick(600)
    (second,) = rig.runs()[before:]
    assert ending(rig, run_id)[1]["continuation"]["queued"] is True
    found = ending(rig, second)[1]["continuation"]
    assert (found["count"], found["queued"]) == (2, False)
    (request,) = rig.control.asked.values()
    assert request["subject_id"] == second and "the run before it" in request["question"]
    assert rig.store.deliveries(AGENT, "queued") == []


def test_a_continuation_that_waited_and_is_exhausted_asks_the_owner(rig):
    run_id = park(rig, "waiting_owner")
    rig.exhaust = 1
    rig.tick()
    rig.plays(ASK)
    assert rig.tick(600) == "waiting_owner"
    second = rig.runs()[-1]
    assert second != run_id
    rig.loop.answer(second, question_of(rig, second), "Yes.")
    before = len(rig.runs())
    rig.exhaust = 1
    for _ in range(10):
        rig.tick(600)
    found = ending(rig, second)[1]["continuation"]
    assert (found["count"], found["queued"]) == (2, False)
    assert len(rig.runs()) == before and len(rig.control.asked) == 1


def test_a_copied_wake_is_never_copied_again(rig):
    """Another failure between two exhausted runs starts the count again, but not the chain."""
    run_id = park(rig, "waiting_owner")
    rig.exhaust = 1
    rig.tick()
    rig.store.db.execute("UPDATE agent_deliveries SET last_error='other' WHERE state='queued'")
    rig.store.db.commit()
    rig.plays(ASK)
    assert rig.tick(600) == "waiting_owner"
    second = rig.runs()[-1]
    assert rig.loop.wake_of(second)["key"] == CONTINUATION_KEY + run_id
    assert EXHAUSTIONS not in rig.loop.wake_of(second)
    rig.loop.answer(second, question_of(rig, second), "Yes.")
    rig.exhaust = 1
    rig.tick()
    found = ending(rig, second)[1]["continuation"]
    assert (found["count"], found["queued"]) == (1, False)
    assert len(rig.control.asked) == 1 and rig.store.deliveries(AGENT, "queued") == []


@WAITS
def test_the_owner_is_asked_when_no_continuation_can_be_queued(rig, waits):
    run_id = park(rig, waits)
    rig.store.db.execute("DELETE FROM agent_deliveries WHERE state='done'")  # as housekeeping does
    rig.store.db.commit()
    rig.exhaust = 1
    rig.tick()
    found = ending(rig, run_id)[1]["continuation"]
    assert (found["count"], found["queued"]) == (1, False)
    assert found["owner_alert"]["item_id"].startswith("decision_request:")
    (request,) = rig.control.asked.values()
    assert "no run could be queued" in request["question"]


@WAITS
def test_a_crash_after_queueing_a_parked_runs_continuation_queues_no_second(rig, waits):
    run_id = park(rig, waits)
    append, crashed = rig.loop.log.append, []

    def crash(run, kind, **fields):
        if kind == "state" and fields.get("code") == CONTEXT_EXHAUSTED and not crashed:
            crashed.append(run)
            raise SystemExit("crash before the terminal row")
        return append(run, kind, **fields)

    rig.loop.log.append = crash
    rig.exhaust = 1
    with pytest.raises(SystemExit):
        rig.tick()
    rig.loop.log.append = append
    assert crashed == [run_id]
    rig.exhaust = 1
    rig.tick()
    rig.exhaust = 0
    assert ending(rig, run_id)[1]["continuation"]["queued"] is True
    before = len(rig.runs())
    rig.plays({"text": "Finished."})
    for _ in range(6):
        rig.tick(600)
    assert len(rig.runs()) == before + 1 and rig.control.asked == {}


def test_a_run_without_a_host_still_ends_cleanly_and_replays(tmp_path):
    h = Harness(tmp_path)
    out = h.loop(None, provider=Full()).start("run-x", "g", allowlist=ALL_TOOLS, limits=limits())
    assert (out.state, out.code) == ("failed", CONTEXT_EXHAUSTED)
    body = h.log.body(h.log.last_state("run-x")["body_sha256"])
    assert body["continuation"] == {"count": 1, "queued": False, "owner_alert": None}
    assert body["handoff"]["kind"] == "handoff"
    replay(h.store, "run-x", h.registry)


# -- prompt caching --------------------------------------------------------------------------


def markers(value):
    if isinstance(value, dict):
        own = [value["cache_control"]] if "cache_control" in value else []
        return own + [m for key, v in value.items() if key != "cache_control" for m in markers(v)]
    return [m for v in value for m in markers(v)] if isinstance(value, list) else []


def bare(value):
    if isinstance(value, dict):
        return {k: bare(v) for k, v in value.items() if k != "cache_control"}
    return [bare(v) for v in value] if isinstance(value, list) else value


def test_the_stable_prefix_is_marked_and_stays_the_same(tmp_path, credentials):  # noqa: F811
    model, transport = provider(credentials, [*reads(3), text("done")])
    h = Harness(tmp_path)
    loop = h.loop(None, provider=model)
    loop.brief_inputs = StartupBriefInputs(project_id=PROJECT)
    out = loop.start("run-p", "THE GOAL", allowlist=ALL_TOOLS, limits=limits(budget_cents=1000))
    assert out.state == "completed"
    prefixes = set()
    for counted, sent in zip(transport.counted, transport.sent, strict=True):
        assert markers(sent) == [EPHEMERAL] * 3  # of the four a request may have
        assert sent["tools"][-1]["cache_control"] == EPHEMERAL
        (system,) = sent["system"]
        assert (system["type"], system["text"]) == ("text", model.system)
        assert system["cache_control"] == EPHEMERAL
        opening = sent["messages"][0]["content"][0]
        assert opening["cache_control"] == EPHEMERAL
        assert "startup_brief" in json.loads(opening["text"])
        assert_valid(sent["messages"])
        assert {k: v for k, v in sent.items() if k != "max_tokens"} == counted
        prefixes.add(json.dumps([sent["tools"], sent["system"], opening]))
    assert len(prefixes) == 1  # what the first call wrote, every later one reads


def test_markers_change_nothing_else_and_a_run_without_a_brief_has_none(credentials):  # noqa: F811
    model, _ = provider(credentials)
    tools = [{"name": "a", "input_schema": {}}, {"name": "b", "input_schema": {}}]
    messages = [{"role": "user", "content": {"goal": "g", "startup_brief": "b"}}]
    turns = to_anthropic_messages(messages)
    given = json.dumps([tools, turns])
    marked = model._marked(messages, turns, tools)
    assert json.dumps([tools, turns]) == given
    assert bare(marked["tools"]) == tools and bare(marked["messages"]) == turns
    plain = [{"role": "user", "content": {"goal": "g"}}]
    unmarked = model._marked(plain, to_anthropic_messages(plain), tools)
    assert markers(unmarked) == [] and unmarked["system"] == model.system


def test_cache_writes_are_priced_into_the_estimate_and_the_ceiling(credentials):  # noqa: F811
    dear = {**PRICES, "cache_write": 5000}
    model, _ = provider(credentials, pricing_cents_per_mtok=dear)
    cheap, _ = provider(credentials)
    messages = [{"role": "user", "content": {"goal": "g", "startup_brief": "b" * 9000}}]
    assert model.worst_case_cents(messages, []) > cheap.worst_case_cents(messages, [])
    assert model._allowed_tokens(messages) < cheap._allowed_tokens(messages)
    reasoning = model.reasoning
    assert reasoning._preflight(1_000, 1_000)[1] > reasoning._preflight(1_000)[1]
    usage = {"input": 0, "output": 8192, "cache_read": 0, "cache_write": 1_000}
    assert reasoning._preflight(1_000, 5_000)[1] == pytest.approx(reasoning._cents(usage))
