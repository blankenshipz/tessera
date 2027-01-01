"""The hosted agent's model turn: the per-call cost estimate, the versioned system prompt, tool
descriptions, clipped tool results and summarised old turns. Synthetic: a fake transport stands
in for the provider, no network, no model."""

from __future__ import annotations

import hashlib
import json
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from agent_loop_support import ALL_TOOLS, PROJECT, Harness, limits, read

from tessera_agent import agent_loop
from tessera_agent.agent_loop import (
    CONTEXT_MEMORY_BYTES,
    CONTEXT_NOTES_BYTES,
    SYSTEM_PROMPT_VERSION,
    SYSTEM_PROMPTS,
    FakeProvider,
    RunLimits,
    fold,
    replay,
)
from tessera_agent.agent_loop_anthropic import (
    REFUSED_DETAIL,
    SUMMARY_ANSWERS_BYTES,
    SUMMARY_BYTES,
    TOOL_RESULT_BYTES,
    AnthropicLoopProvider,
    ProviderNotAdmitted,
    check_run_budget_ratio,
    clip_tool_content,
    estimate_tokens,
    fit_messages,
    to_anthropic_messages,
)
from tessera_agent.agent_run_log import digest
from tessera_agent.anthropic_messages import COUNT_URL, AnthropicMessagesReasoning
from tessera_agent.model_tool_schemas import DESCRIPTION_CAP, model_tools
from tessera_control.tool_refusals import refusal_payload
from tessera_control.tool_registry import TOOL_DESCRIPTIONS, tool_description
from tessera_control.tool_registry_platform import (
    LOOP_CALLABLE_TOOLS,
    PROGRAM_DOCUMENT_MANIFEST,
)

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "deploy" / "remote-agent-platform" / "agents" / "chem-researcher.json"
MODEL = "claude-opus-5-5"
# Synthetic prices, cents per million tokens.
PRICES = {"input": 400, "output": 2000, "cache_read": 20, "cache_write": 500}


def profile(**changes):
    found = {
        "model": {"providerID": "anthropic", "id": MODEL},
        "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
        "limits": {
            "max_output_tokens_per_call": 8192,
            "max_input_tokens_per_call": 100_000,
            "max_cost_cents_per_call": 50,
            "daily_token_cap": 2_000_000,
            "daily_cost_cap_cents": 500,
        },
        "pricing_cents_per_mtok": dict(PRICES),
    }
    found["limits"].update(changes.pop("limits", {}))
    return {**found, **changes}


class FakeTransport:
    """Counts tokens at three bytes each and plays scripted answers; records every request."""

    def __init__(self, answers):
        self.answers, self.counted, self.sent = list(answers), [], []

    @staticmethod
    def tokens(body):
        return len(json.dumps(body, separators=(",", ":"))) // 3

    def post_json(self, url, headers, body, *, timeout=None):
        body = json.loads(json.dumps(body))
        tokens = self.tokens(body)
        if url == COUNT_URL:
            self.counted.append(body)
            return 200, {}, {"input_tokens": tokens}
        self.sent.append(body)
        content = self.answers[len(self.sent) - 1]
        used = any(block["type"] == "tool_use" for block in content)
        return (
            200,
            {},
            {
                "id": f"msg_{len(self.sent)}",
                "model": MODEL,
                "content": content,
                "stop_reason": "tool_use" if used else "end_turn",
                "usage": {"input_tokens": tokens, "output_tokens": 200},
            },
        )


def calls(*found):
    return [{"type": "tool_use", "id": i, "name": n, "input": a} for i, n, a in found]


def reads(count):
    return [
        calls((f"t{i}", "tessera_get_campaign", {"campaign_id": f"c-{i}"})) for i in range(count)
    ]


def text(value):
    return [{"type": "text", "text": value}]


@pytest.fixture
def credentials(tmp_path):
    directory = tmp_path / "credentials"
    directory.mkdir(mode=0o700)
    key = directory / "anthropic-api-key"
    key.write_text("sk-ant-" + "synthetic-test-value-0123456789")
    key.chmod(0o600)
    return directory


def provider(credentials, answers=(), **changes):
    transport = FakeTransport(answers)
    reasoning = AnthropicMessagesReasoning(
        profile(**changes), credentials_dir=credentials, transport=transport
    )
    return AnthropicLoopProvider(reasoning, marker={}, live=True), transport


def assert_valid(turns):
    """The Messages API's rules: user first, strict alternation, and each tool_use answered by
    exactly one tool_result at the start of the next turn."""
    assert [t["role"] for t in turns] == [
        "user" if i % 2 == 0 else "assistant" for i in range(len(turns))
    ]
    asked = []
    for turn in turns:
        assert turn["content"]
        kinds = [block["type"] for block in turn["content"]]
        if turn["role"] == "assistant":
            asked = [b["id"] for b in turn["content"] if b["type"] == "tool_use"]
            continue
        results = [b["tool_use_id"] for b in turn["content"] if b["type"] == "tool_result"]
        assert results == asked
        assert kinds == sorted(kinds, key=lambda kind: kind != "tool_result")
        asked = []
    assert not asked


# -- the cost estimate and the run budget ---------------------------------------------------


def test_a_run_with_four_times_the_call_ceiling_makes_at_least_eight_calls(tmp_path, credentials):
    model, transport = provider(credentials, [*reads(8), text("done")])
    h = Harness(tmp_path)
    out = h.loop(None, provider=model).start(
        "run-t1", "Go.", allowlist=ALL_TOOLS, limits=RunLimits(max_steps=24, budget_cents=4 * 50)
    )
    assert (out.state, out.steps, len(transport.sent)) == ("completed", 9, 9)
    replay(h.store, "run-t1", h.registry)


def test_the_flat_ceiling_was_the_one_call_failure(tmp_path, credentials):
    model, transport = provider(credentials, [*reads(8), text("done")])
    model.worst_case_cents = lambda messages, tools: 50  # the estimate before this change
    model.with_system_prompt = lambda system: model
    out = (
        Harness(tmp_path)
        .loop(None, provider=model)
        .start("run-old", "Go.", allowlist=ALL_TOOLS, limits=limits(budget_cents=50))
    )
    assert (out.state, len(transport.sent)) == ("budget_exhausted", 1)


def test_the_estimate_bounds_the_counted_cost_and_grows_to_the_ceiling(credentials):
    model, transport = provider(credentials, [text("ok")])
    messages = [{"role": "user", "content": {"goal": "Go."}}]
    small = model.worst_case_cents(messages, [])
    assert 17 <= small < 20  # 8192 output tokens are 16.4 cents
    assert small == model.worst_case_cents(messages, [])
    assert transport.counted == transport.sent == []  # offline
    step = model.step(messages, [])
    assert step.cost_cents <= small
    counted = len(json.dumps(transport.counted[0], separators=(",", ":"))) // 3
    assert (counted * 400 + 8192 * 2000) / 1e6 <= small
    big = [{"role": "user", "content": "x" * 400_000}]
    assert model.worst_case_cents(big, []) == 50


@pytest.mark.parametrize(("price", "expected"), [(0, 0), (0.0001, 1)])
def test_the_estimate_is_at_least_one_cent_when_anything_is_priced(credentials, price, expected):
    model, _ = provider(credentials, pricing_cents_per_mtok=dict.fromkeys(PRICES, price))
    assert model.worst_case_cents([{"role": "user", "content": "x"}], []) == expected


def test_the_estimate_falls_back_to_the_ceiling():
    reasoning = types.SimpleNamespace(model_id=MODEL, limits={"max_cost_cents_per_call": 50})
    model = AnthropicLoopProvider(reasoning, marker={}, live=False)
    assert model.worst_case_cents([{"role": "user", "content": "x"}], []) == 50


@pytest.fixture
def build(tmp_path, credentials):
    """``AnthropicLoopProvider.build`` behind a valid admission marker."""
    marker = tmp_path / "reasoning.admitted"
    marker.write_text(
        json.dumps(
            {
                "kind": "tessera.reasoning_admission",
                "version": 1,
                "admission_id": "adm-1",
                "record_digest": "a" * 64,
                "project_id": PROJECT,
                "expires_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
            }
        )
    )
    marker.chmod(0o600)

    def found(pricing=PRICES, **extra):
        return AnthropicLoopProvider.build(
            profile(pricing_cents_per_mtok=dict(pricing)),
            admission_marker=marker,
            project_id=PROJECT,
            credentials_dir=credentials,
            transport=FakeTransport([]),
            **extra,
        )

    return found


def test_a_run_budget_below_two_calls_is_refused(build):
    check_run_budget_ratio(100, 50)
    for budget, code in [(99, "run_budget_below_two_calls"), (0, "run_budget_invalid")]:
        with pytest.raises(ValueError, match=code):
            check_run_budget_ratio(budget, 50)
    build()
    build(budget_cents_per_run=100)
    with pytest.raises(ProviderNotAdmitted) as caught:
        build(budget_cents_per_run=99)
    assert caught.value.code == "run_budget_below_two_calls"


def test_a_ceiling_that_cannot_pay_for_a_full_answer_is_refused(build):
    # 8192 output tokens against a 50 cent ceiling: 20.5 cents, then 61.4.
    build({**PRICES, "input": 500, "output": 2500})
    with pytest.raises(ProviderNotAdmitted) as caught:
        build({**PRICES, "input": 1500, "output": 7500})
    assert caught.value.code == "call_ceiling_below_full_answer"


def test_the_template_affords_several_calls_and_names_no_missing_tool():
    template = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    bounds = template["model"]["limits"]
    assert template["budget_cents_per_run"] == 4 * bounds["max_cost_cents_per_call"]
    check_run_budget_ratio(template["budget_cents_per_run"], bounds["max_cost_cents_per_call"])
    AnthropicMessagesReasoning(
        {**template["model"], "pricing_cents_per_mtok": PRICES},
        credentials_dir=ROOT,
        transport=FakeTransport([]),
    )
    assert "Read the program document" not in template["goal"]
    assert "notes and memory" in template["goal"]


# -- the system prompt -----------------------------------------------------------------------


def test_released_prompts_never_change():
    # Changing a released text would re-instruct a parked run and hide it from the run's spec:
    # add a new version instead.
    released = {
        "v1": "02295c091ee94d2391c8315dce5ec4662e6175ededf2fb360bd67a2817d2afae",
        "v2": "b3958f21f6967b71cca55f95a698887cda5dfa67e41354b2f9c57e11423768dc",
    }
    found = {k: hashlib.sha256(v.encode()).hexdigest() for k, v in SYSTEM_PROMPTS.items()}
    assert found == released
    assert SYSTEM_PROMPT_VERSION in SYSTEM_PROMPTS


def test_the_prompt_is_sent_counted_and_recorded(tmp_path, credentials):
    model, transport = provider(credentials, [text("done")])
    h = Harness(tmp_path)
    h.loop(None, provider=model).start("run-s", "Go.", allowlist=ALL_TOOLS, limits=limits())
    assert h.log.run("run-s")["spec"]["system_prompt_version"] == SYSTEM_PROMPT_VERSION
    for request in (transport.counted[0], transport.sent[0]):
        assert request["system"] == SYSTEM_PROMPTS[SYSTEM_PROMPT_VERSION]


def _old_run(h, run_id, script=None, *, version=None, **kw):
    """A run whose spec was recorded before prompts were versioned (or by another host)."""
    loop = h.loop(script, **kw)
    loop.start("shape", "Go.", allowlist=["tessera_get_campaign"], limits=limits())
    spec = dict(h.log.run("shape")["spec"])
    del spec["system_prompt_version"]
    if version is not None:
        spec["system_prompt_version"] = version
    h.log.create_run(
        run_id, spec, project_id=PROJECT, parent_run_id=None, synthetic=True, now=h.clock()
    )
    return loop.run(run_id)


def test_a_run_recorded_before_versions_replays_with_the_tools_it_was_given(tmp_path):
    h = Harness(tmp_path)
    out = _old_run(h, "run-0", [{"tool_calls": [read()]}, {"text": "done"}])
    assert out.state == "completed"
    entry = h.registry.spec("tessera_get_campaign").entry
    tools = [{"name": entry.name, "description": "read tool", "input_schema": {"type": "object"}}]
    first = next(e for e in h.events("run-0") if e["kind"] == "model_call")
    opening = fold(h.log, "run-0").messages[:1]
    assert first["input_sha256"] == digest({"messages": opening, "tools": tools})
    replay(h.store, "run-0", h.registry)
    replay(h.store, "shape", h.registry)


def test_an_old_run_is_resumed_without_a_system_prompt(tmp_path, credentials):
    model, transport = provider(credentials, [text("shape"), text("done")])
    out = _old_run(Harness(tmp_path), "run-0", provider=model)
    assert out.state == "completed"
    assert "system" in transport.sent[0]
    assert "system" not in transport.sent[1] and "system" not in transport.counted[1]


GOAL = "Look at one campaign."
CHILD = [{"tool_calls": [read("c-9")]}, {"text": "child done"}]


def _spawning(name, monkeypatch, tmp_path, *, version, current=SYSTEM_PROMPT_VERSION):
    """A parent recorded under ``version`` (None: before prompts were versioned) that spawns a
    subtask on a host whose current prompt is ``current``. Returns the harness and the child."""
    if current not in SYSTEM_PROMPTS:
        monkeypatch.setattr(agent_loop, "SYSTEM_PROMPTS", {**SYSTEM_PROMPTS, current: "Newer."})
    monkeypatch.setattr(agent_loop, "SYSTEM_PROMPT_VERSION", current)
    h = Harness(tmp_path)
    spawn = {
        "name": "spawn_subtask",
        "arguments": {
            "goal": GOAL,
            "tool_allowlist": ["tessera_get_campaign"],
            "budget_cents": 5,
            "max_steps": 3,
        },
    }
    loop = h.loop([{"text": "shape"}])
    loop.start("shape", "Go.", allowlist=ALL_TOOLS, limits=limits())
    spec = dict(h.log.run("shape")["spec"])
    del spec["system_prompt_version"]
    if version is not None:
        spec["system_prompt_version"] = version
    h.log.create_run(
        name, spec, project_id=PROJECT, parent_run_id=None, synthetic=True, now=h.clock()
    )
    loop.provider = FakeProvider([{"tool_calls": [spawn]}, {"text": "done"}], {GOAL: CHILD})
    assert loop.run(name).state == "completed"
    (child,) = h.log.runs(parent_run_id=name)
    assert fold(h.log, child["id"]).final_text == "child done"
    return h, h.log.run(child["id"])


def _first_call_digest(h, run_id, *, described):
    """The input digest the run's first model call has with, or without, tool descriptions."""
    st = fold(h.log, run_id)
    entries = [h.registry.spec(name).entry for name in sorted(st.spec["tool_names"])]
    tools = model_tools(entries, described=described)
    return digest({"messages": st.messages[:1], "tools": tools})


def test_a_subtask_of_a_run_recorded_before_versions_has_none_and_replays(tmp_path, monkeypatch):
    h, child = _spawning("run-p", monkeypatch, tmp_path, version=None)
    assert "system_prompt_version" not in child["spec"]
    for run_id in ("run-p", child["id"]):
        first = next(e for e in h.events(run_id) if e["kind"] == "model_call")
        assert first["input_sha256"] == _first_call_digest(h, run_id, described=False)
    assert set(replay(h.store, "run-p", h.registry).run_ids) == {"run-p", child["id"]}


@pytest.mark.parametrize("current", ["v1", "v-next"])
def test_a_subtask_keeps_its_parents_prompt_version_and_replays(tmp_path, monkeypatch, current):
    h, child = _spawning("run-p", monkeypatch, tmp_path, version="v1", current=current)
    assert h.log.run("shape")["spec"]["system_prompt_version"] == current
    assert child["spec"]["system_prompt_version"] == "v1"
    first = next(e for e in h.events(child["id"]) if e["kind"] == "model_call")
    assert first["input_sha256"] == _first_call_digest(h, child["id"], described=True)
    assert set(replay(h.store, "run-p", h.registry).run_ids) == {"run-p", child["id"]}


@pytest.mark.parametrize("version", ["v999", "", 1, ["v1"], {"v": 1}])
def test_a_run_pinned_to_an_unknown_prompt_fails_closed(tmp_path, version):
    h = Harness(tmp_path)
    out = _old_run(h, "run-9", [{"text": "done"}], version=version)
    assert (out.state, out.code, out.steps) == ("failed", "system_prompt_unknown", 0)
    replay(h.store, "run-9", h.registry)


# -- tool descriptions -----------------------------------------------------------------------


def test_every_tool_a_run_may_call_is_described():
    documents = {tool["name"] for tool in PROGRAM_DOCUMENT_MANIFEST["tools"]}
    assert LOOP_CALLABLE_TOOLS <= set(TOOL_DESCRIPTIONS) <= LOOP_CALLABLE_TOOLS | documents
    for name, words in TOOL_DESCRIPTIONS.items():
        assert 30 < len(words) <= 300 and words == " ".join(words.split()), name
        assert words[0].isupper() and words.endswith("."), name


RESEARCH_TOOL_PREFIXES = (
    "tessera_experiment",
    "tessera_attempt",
    "tessera_data_",
    "tessera_campaign_retries",
    "tessera_list_stuck_campaigns",
    "tessera_read_generated_output",
    "tessera_propose_research",
    "tessera_list_research_proposals",
    "tessera_record_observation",
    "tessera_request_",
    "tessera_delegation_escalations",
    "tessera_unattended_authority",
)


MEMORY_AND_SELF_TOOLS = (
    "memory_search",
    "memory_read",
    "memory_write",
    "memory_archive",
    "context_search",
    "request_decision",
    "read_run_output",
    "describe_capabilities",
)


def test_released_tool_descriptions_never_change():
    # Every model call's input digest covers these words. Changing one breaks the replay of each
    # run recorded with them, and changes what a parked run is told: release a new prompt version
    # that carries the new words, and keep serving the old ones to runs that recorded the old one.
    released = {
        "v1": "be75b6aa873a6d2a736c93aa6c1e23d03dcfd9f1dafaf09c8108dc2407b7223c",
        "v2": "be75b6aa873a6d2a736c93aa6c1e23d03dcfd9f1dafaf09c8108dc2407b7223c",
    }
    assert set(released) == set(SYSTEM_PROMPTS)
    # A tool added since is in no recorded run's toolset, so its words change none of them.
    added = {"read_memory": "539ec9d73f41bad7bc42f81691d8bfd5b40e4952449ae2404f590c4b75007ee6"}
    # The research, data and authority tools were added after ``read_memory``, all at once.
    later = {
        name: words
        for name, words in TOOL_DESCRIPTIONS.items()
        if name.startswith(RESEARCH_TOOL_PREFIXES) and name != "tessera_experiment_results"
    }
    assert len(later) == 36
    assert digest(later) == "f803ab80c84df38acfc02c3a24a8c8f06b35bb427f83527bcc04e52221724dc4"
    # Then the memory, context and question tools and the run's description of itself.
    latest = {name: TOOL_DESCRIPTIONS[name] for name in MEMORY_AND_SELF_TOOLS}
    assert digest(latest) == "1f0c7583327aa4fd5ba6b62dcaee34cf9429b823d8e54055696bcb1642fcb108"
    later |= latest
    then = {name: words for name, words in TOOL_DESCRIPTIONS.items() if name not in later}
    before = {name: words for name, words in then.items() if name not in added}
    assert digest(before) == released[SYSTEM_PROMPT_VERSION]
    assert digest(then) == added["read_memory"]


def _entry(name="t", **extra):
    return types.SimpleNamespace(
        **{
            "name": name,
            "side_effects": None,
            "permission": "read",
            "input_schema": {"type": "object"},
            **extra,
        }
    )


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        (_entry(description="Own words.", side_effects="x"), "Own words."),
        (_entry(summary="Summary.", side_effects="x"), "Summary."),
        (_entry(description="read tool", side_effects="x"), "x"),
        (_entry("tessera_get_campaign"), tool_description("tessera_get_campaign")),
        (_entry(side_effects="x"), "x"),
        (_entry(), "read tool"),
        (_entry(description="d" * 5000), "d" * DESCRIPTION_CAP),
    ],
)
def test_the_model_is_given_the_best_description(entry, expected):
    (tool,) = model_tools([entry])
    assert tool["description"] == expected


# -- clipped results -------------------------------------------------------------------------


@pytest.mark.parametrize("filler", ["x", '"', "\\", "é", "\n"])
def test_a_large_result_is_clipped_to_the_budget_with_a_marker(filler):
    content = {"tool": "t", "untrusted": True, "output": {"rows": filler * 60_000}}
    found = clip_tool_content(content)
    size = len(json.dumps(found, sort_keys=True))
    assert TOOL_RESULT_BYTES - 16 < size <= TOOL_RESULT_BYTES
    marker = found["output"]
    original = json.dumps(content["output"], sort_keys=True)
    assert marker["_truncated"] is True and "narrower filter" in marker["_note"]
    assert marker["_original_bytes"] == len(original)
    assert marker["excerpt"] == original[: marker["_shown_bytes"]]
    assert (found["tool"], found["untrusted"]) == ("t", True)
    assert found == clip_tool_content(content)


def test_a_result_at_the_budget_and_a_refusal_are_whole():
    empty = len(json.dumps({"output": ""}))
    exact = {"output": "x" * (TOOL_RESULT_BYTES - empty)}
    assert clip_tool_content(exact) == exact
    assert "_truncated" in clip_tool_content({"output": exact["output"] + "x"})["output"]
    refused = {"refusal": {"code": "invalid", "detail": "d"}}
    assert clip_tool_content(refused, 10) == refused


@pytest.mark.parametrize("filler", ["x", '"', "é"])
def test_an_oversized_refusal_is_clipped_with_a_marker_and_keeps_its_code(filler):
    refusal = {"code": "self_approval", "detail": filler * 100_000, "escalation": True}
    content = {"tool": "t", "untrusted": True, "refusal": refusal}
    found = clip_tool_content(content)
    assert TOOL_RESULT_BYTES - 16 < len(json.dumps(found, sort_keys=True)) <= TOOL_RESULT_BYTES
    marker = found["refusal"]
    original = json.dumps(refusal, sort_keys=True)
    assert (marker["code"], marker["_truncated"]) == ("self_approval", True)
    assert marker["_original_bytes"] == len(original)
    assert marker["excerpt"] == original[: marker["_shown_bytes"]]
    assert found == clip_tool_content(content)
    assert content["refusal"] is refusal and len(refusal["detail"]) == 100_000
    messages = [
        {"role": "user", "content": "Go."},
        {"role": "assistant", "tool_calls": [{"id": "a", "name": "t", "arguments": {}}]},
        {"role": "tool", "call_id": "a", "name": "t", "content": content},
    ]
    (block,) = to_anthropic_messages(messages)[-1]["content"]
    sent = json.loads(block["content"])["refusal"]
    assert block["is_error"] is True and "_truncated" not in sent
    assert sent == {"detail": REFUSED_DETAIL, **refusal_payload("self_approval")}


def test_the_run_log_keeps_the_whole_result_and_replays(tmp_path, credentials):
    model, transport = provider(credentials, [*reads(1), text("done")])
    h = Harness(tmp_path)
    original = h.control._tool

    def large(name, phase, body, key):
        status, headers, answer = original(name, phase, body, key)
        return status, headers, {**answer, "output": {"rows": ["row"] * 20_000}}

    h.control._tool = large
    out = h.loop(None, provider=model).start(
        "run-c", "Go.", allowlist=ALL_TOOLS, limits=limits(budget_cents=200)
    )
    assert out.state == "completed"
    (sent,) = transport.sent[1]["messages"][2]["content"]
    assert len(sent["content"]) <= TOOL_RESULT_BYTES
    assert json.loads(sent["content"])["output"]["_truncated"] is True
    logged = next(m for m in fold(h.log, "run-c").messages if m["role"] == "tool")
    assert logged["content"]["output"] == {"rows": ["row"] * 20_000}
    replay(h.store, "run-c", h.registry)


# -- summarised turns ------------------------------------------------------------------------


def conversation(turns, *, size=6000, parallel=2):
    messages = [{"role": "user", "content": {"goal": "THE GOAL"}}]
    for i in range(turns):
        ids = [f"t{i}_{j}" for j in range(parallel)]
        messages.append(
            {
                "role": "assistant",
                "text": f"thinking {i}",
                "tool_calls": [
                    {"id": call, "name": "tessera_status", "arguments": {"n": i}} for call in ids
                ],
            }
        )
        for j, call in enumerate(ids):
            result = {"output": f"result {i} " + "y" * size}
            if i == 1 and j == 0:
                result = {"refusal": {"code": "not_own_campaign", "detail": "No."}}
            messages.append({"role": "tool", "call_id": call, "name": "s", "content": result})
        if i == 2:
            answer = {"owner_answer": {"question_id": "q", "answer": "Prefer the small arm."}}
            messages.append({"role": "user", "content": {**answer, "untrusted": True}})
    return messages


def test_a_conversation_that_fits_is_sent_whole():
    messages = conversation(4)
    turns = fit_messages(messages, 1_000_000)
    assert turns == to_anthropic_messages(messages)
    assert_valid(turns)  # an owner answer joins the results' turn, after them


def test_a_long_conversation_keeps_the_goal_a_summary_and_the_recent_turns():
    messages = conversation(20)
    before = json.dumps(messages)
    turns = fit_messages(messages, 40_000)
    assert json.dumps(messages) == before and turns == fit_messages(messages, 40_000)
    assert estimate_tokens(turns) <= 40_000
    assert_valid(turns)
    whole = to_anthropic_messages(messages)
    recent = len(turns) - 1
    assert recent >= 4 and turns[1:] == whole[-recent:]
    goal, summary = turns[0]["content"]
    assert "THE GOAL" in goal["text"]
    earlier = json.loads(summary["text"])
    assert earlier["untrusted"] is True
    records = earlier["earlier_turns"]["turns"]
    assert [r["turn"] for r in records] == list(range(1, 20 - recent // 2 + 1))
    refused, ok = records[1]["calls"]
    assert refused["outcome"] == "refused" and "not_own_campaign" in refused["refusal"]
    assert ok["outcome"] == "ok" and ok["result"].startswith("result 1")
    assert (ok["tool"], ok["arguments"]) == ("tessera_status", '{"n": 1}')
    answers = earlier["earlier_turns"]["owner_answers"]
    assert answers[0]["owner_answer"]["answer"] == "Prefer the small arm."


@pytest.mark.parametrize("max_tokens", [0, 3_000, 9_000, 15_000, 30_000, 60_000, 120_000])
@pytest.mark.parametrize("turns", [1, 2, 3, 7, 40])
@pytest.mark.parametrize("parallel", [1, 5])
def test_any_limit_gives_a_valid_conversation(max_tokens, turns, parallel):
    found = fit_messages(conversation(turns, parallel=parallel), max_tokens)
    assert_valid(found)
    last = [b["id"] for b in found[-2]["content"] if b["type"] == "tool_use"]
    assert last == [f"t{turns - 1}_{j}" for j in range(parallel)]


def test_one_oversized_turn_is_clipped_further():
    messages = conversation(1, size=30_000, parallel=8)
    turns = fit_messages(messages, 30_000)
    assert_valid(turns)
    assert estimate_tokens(turns) <= 30_000 < estimate_tokens(to_anthropic_messages(messages))


def test_a_summary_of_many_turns_is_bounded_and_says_what_it_left_out():
    turns = fit_messages(conversation(400, size=2000), 30_000)
    summary = json.loads(turns[0]["content"][1]["text"])["earlier_turns"]
    assert len(json.dumps(summary["turns"])) < SUMMARY_BYTES + 1_000
    assert summary["older_turns_omitted"] == summary["turns"][0]["turn"] - 1 > 0


@pytest.mark.parametrize("filler", ["a", "é"])
def test_owner_answers_in_a_summary_are_all_kept_but_bounded(filler):
    messages = conversation(1)
    for i in range(30):
        answer = {"question_id": f"q{i}", "answer": f"answer {i} " + filler * 7_900}
        content = {"owner_answer": answer, "untrusted": True}
        messages += [{"role": "user", "content": content}, *conversation(1)[1:]]
    short = {"owner_answer": {"question_id": "s", "answer": "Yes."}, "untrusted": True}
    messages += [{"role": "user", "content": short}, *(conversation(1)[1:] * 6)]
    turns = fit_messages(messages, 40_000)
    assert turns == fit_messages(messages, 40_000)
    assert_valid(turns)
    assert estimate_tokens(turns) <= 40_000
    answers = json.loads(turns[0]["content"][1]["text"])["earlier_turns"]["owner_answers"]
    assert len(answers) == 31 and answers[-1] == short
    assert sum(len(json.dumps(a)) for a in answers) <= SUMMARY_ANSWERS_BYTES
    for i, found in enumerate(answers[:-1]):
        assert found["owner_answer"]["answer"].startswith(f"answer {i} ")
        assert found["owner_answer"]["_truncated"] is True and found["untrusted"] is True


def test_a_long_run_stays_under_the_input_limit_and_replays(tmp_path, credentials):
    bounds = {"max_input_tokens_per_call": 20_000}
    model, transport = provider(credentials, [*reads(20), text("done")], limits=bounds)
    h = Harness(tmp_path)
    original = h.control._tool

    def wordy(name, phase, body, key):
        status, headers, answer = original(name, phase, body, key)
        return status, headers, {**answer, "output": {"id": body["arguments"], "t": "z" * 9000}}

    h.control._tool = wordy
    out = h.loop(None, provider=model).start(
        "run-l", "THE GOAL", allowlist=ALL_TOOLS, limits=limits(max_steps=24, budget_cents=1000)
    )
    assert (out.state, out.steps) == ("completed", 21)
    for request in transport.sent:
        assert_valid(request["messages"])
        assert "THE GOAL" in request["messages"][0]["content"][0]["text"]
        assert transport.tokens(request) < bounds["max_input_tokens_per_call"]
    assert "earlier_turns" in transport.sent[-1]["messages"][0]["content"][1]["text"]
    assert (
        len(fold(h.log, "run-l").messages) == 1 + 2 * 20 + 1 + 1
    )  # every turn and the one reminder
    replay(h.store, "run-l", h.registry)


def test_compaction_also_respects_the_cost_ceiling(credentials):
    model, _ = provider(credentials, limits={"max_cost_cents_per_call": 30})
    turns = model._turns(conversation(40, size=12_000), [])
    tokens = estimate_tokens(turns) + model._fixed_tokens([])
    assert (tokens * 400 + 8192 * 2000) / 1e6 <= 30


# -- the opening context ---------------------------------------------------------------------


def test_the_opening_context_bounds_notes_and_memory(tmp_path):
    h = Harness(tmp_path)
    for i in range(12):
        note = {"scope": "program", "text": f"note {i} " + "n" * 4000}
        h.log.append_note(PROJECT, "program", PROJECT, "r", note, f"note-{i}", 1.0)
        h.log.set_memory(PROJECT, f"key{i:02}", f"value {i} " + "m" * 3500, "r", f"m-{i}", 1.0)
    h.log.set_memory(PROJECT, "short", "kept whole", "r", "m-s", 1.0)
    h.loop([{"text": "done"}]).start("run-n", "Go.", allowlist=ALL_TOOLS, limits=limits())
    content = fold(h.log, "run-n").messages[0]["content"]
    assert content["notes"][-1]["text"].startswith("note 11 ")
    assert content["older_notes_omitted"] == 12 - len(content["notes"]) > 0
    assert len(json.dumps(content["notes"])) <= CONTEXT_NOTES_BYTES
    values = content["memory"]["values"]
    assert len(values) == 13 and values["short"] == {"value": "kept whole", "version": 1}
    assert values["key00"]["truncated"] is True
    assert sum(len(v["value"]) for v in values.values()) <= CONTEXT_MEMORY_BYTES
    replay(h.store, "run-n", h.registry)
