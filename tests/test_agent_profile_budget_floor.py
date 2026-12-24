"""A live agent's money and context bounds: the run budget must cover two calls at the per-call
ceiling, compaction follows the provider's own token count, the opening context is strictly
bounded, and each model call's row holds the digest of the request that was sent. Synthetic: a
fake transport, no network, no model."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta

import pytest
from agent_loop_support import ALL_TOOLS, PROJECT, Harness, limits, read

from tessera_agent import agent_supervisor
from tessera_agent.agent_loop import (
    CONTEXT_MEMORY_BYTES,
    CONTEXT_NOTES_BYTES,
    _bounded_memory,
    _bounded_notes,
    _json_bytes,
    fold,
    replay,
)
from tessera_agent.agent_loop_anthropic import (
    MAX_CALIBRATIONS,
    AnthropicLoopProvider,
    ProviderNotAdmitted,
    estimate_tokens,
)
from tessera_agent.agent_run_log import RunLog
from tessera_agent.agent_supervisor import AgentProfile, ProfileError, load_agent
from tessera_agent.anthropic_messages import API_URL, COUNT_URL, AnthropicMessagesReasoning

MODEL = "claude-opus-5-5"
BELOW = "run_budget_below_two_calls"


def model(ceiling=50, max_input=100_000):
    return {
        "model": {"providerID": "anthropic", "id": MODEL},
        "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
        "limits": {
            "max_output_tokens_per_call": 1000,
            "max_input_tokens_per_call": max_input,
            "max_cost_cents_per_call": ceiling,
            "daily_token_cap": 2_000_000,
            "daily_cost_cap_cents": 500,
        },
        "pricing_cents_per_mtok": {
            "input": 100, "output": 1000, "cache_read": 10, "cache_write": 100,
        },
    }  # fmt: skip


def raw(budget, **extra):
    return {
        "version": 1, "agent": "chem-researcher", "project_id": PROJECT, "goal": "g",
        "tools": ["stop"], "budget_cents_per_run": budget, **extra,
    }  # fmt: skip


class Transport:
    """Counts ``bytes_per_token`` and answers from a script; ``wire`` holds what it was sent."""

    def __init__(self, answers=(), bytes_per_token=4.0):
        self.answers, self.bytes_per_token, self.wire = list(answers), bytes_per_token, []

    def tokens(self, body):
        return int(len(json.dumps(body, separators=(",", ":"))) / self.bytes_per_token)

    def post_json(self, url, headers, body, *, timeout=None):
        if url == COUNT_URL:
            return 200, {}, {"input_tokens": self.tokens(body)}
        assert url == API_URL
        self.wire.append(json.loads(json.dumps(body)))
        content = self.answers[len(self.wire) - 1]
        return 200, {}, {
            "id": f"msg_{len(self.wire)}", "model": MODEL, "content": content,
            "stop_reason": "end_turn",
            "usage": {"input_tokens": self.tokens(body), "output_tokens": 10},
        }  # fmt: skip


class Streaming(Transport):
    def post_stream(self, url, headers, body, *, idle_timeout, total_timeout):
        return self.post_json(url, headers, body)


@pytest.fixture
def credentials(tmp_path):
    directory = tmp_path / "credentials"
    directory.mkdir(mode=0o700)
    key = directory / "anthropic-api-key"
    key.write_text("sk-ant-" + "synthetic-test-value-0123456789")
    key.chmod(0o600)
    return directory


def provider(credentials, transport, **over):
    reasoning = AnthropicMessagesReasoning(
        model(**over), credentials_dir=credentials, transport=transport
    )
    return AnthropicLoopProvider(reasoning, marker={}, live=True)


def text(value="done"):
    return [{"type": "text", "text": value}]


def call(i, name="tessera_get_campaign", **arguments):
    arguments = arguments or {"campaign_id": f"c-{i}"}
    return [{"type": "tool_use", "id": f"t{i}", "name": name, "input": arguments}]


# -- the run budget's floor -------------------------------------------------------------------


@pytest.mark.parametrize("budget", [50, 99])
def test_a_live_profile_below_two_calls_is_refused_at_load(budget):
    with pytest.raises(ProfileError, match=BELOW):
        AgentProfile.from_dict(raw(budget, live_model=True, model=model()))


@pytest.mark.parametrize("budget", [100, 200])
def test_a_live_profile_with_two_calls_loads(budget):
    found = AgentProfile.from_dict(raw(budget, live_model=True, model=model()))
    assert found.limits.budget_cents == budget


@pytest.mark.parametrize("ceiling", ["50", 0, True, None])
def test_an_unreadable_ceiling_is_a_profile_error(ceiling):
    with pytest.raises(ProfileError, match="run_budget_invalid"):
        AgentProfile.from_dict(raw(200, live_model=True, model=model(ceiling)))


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"provider": "disabled"},
        {"live_model": False, "model": model()},
        {"provider": "scripted", "script_path": "/etc/tessera/agents/s.json", "model": model()},
    ],
)
def test_a_scripted_or_disabled_profile_is_not_checked(extra):
    assert AgentProfile.from_dict(raw(50, **extra)).limits.budget_cents == 50


def _write_agent(directory, budget):
    directory.mkdir(mode=0o755, exist_ok=True)
    policy = {"version": 1, "agent": "chem-researcher", "project_id": PROJECT}
    profile = raw(budget, live_model=True, model=model())
    for name, body in (("json", profile), ("policy.json", policy)):
        path = directory / f"chem-researcher.{name}"
        path.write_text(json.dumps(body))
        path.chmod(0o644)


def test_load_agent_refuses_it_like_any_other_profile(tmp_path):
    trusted = (os.getuid(), 0)
    _write_agent(tmp_path / "agents", 50)
    with pytest.raises(ProfileError, match=BELOW):
        load_agent(tmp_path / "agents", "chem-researcher", trusted_uids=trusted)
    _write_agent(tmp_path / "agents", 100)
    profile, _ = load_agent(tmp_path / "agents", "chem-researcher", trusted_uids=trusted)
    assert profile.live_model


def _marker(directory):
    marker = directory / "reasoning.admitted"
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
    return marker


def test_build_refuses_it_too(tmp_path, credentials):
    def build(budget):
        return AnthropicLoopProvider.build(
            model(), admission_marker=_marker(tmp_path), project_id=PROJECT,
            credentials_dir=credentials, transport=Transport(), budget_cents_per_run=budget,
        )  # fmt: skip

    build(100)
    with pytest.raises(ProviderNotAdmitted) as caught:
        build(50)
    assert caught.value.code == BELOW


def test_the_host_passes_the_run_budget_to_build(tmp_path, monkeypatch, capsys):
    """The service entry point, up to the provider: everything before it is stubbed."""
    from tessera_agent import agent_credential_guard, service_startup

    profile = AgentProfile.from_dict(raw(120, live_model=True, model=model()))
    for module, name, value in [
        (agent_credential_guard, "check_agent_credential", lambda transport: None),
        (service_startup, "refuse_forbidden_environment", lambda environment: None),
        (service_startup, "credential_root", lambda environment: tmp_path),
        (service_startup, "token_reference", lambda root, name: "t" * 40),
        (service_startup, "require_model_credential", lambda root, model: None),
        (service_startup, "require_api_key_file", lambda root: None),
        (agent_supervisor, "read_platform_manifest", lambda path: {}),
        (agent_supervisor, "registry_from_manifest", lambda document: None),
        (agent_supervisor, "agents_in", lambda directory: ["chem-researcher"]),
        (agent_supervisor, "load_agent", lambda directory, name: (profile, None)),
        (agent_supervisor, "check_toolset", lambda transport, registry, tools: None),
    ]:
        monkeypatch.setattr(module, name, value)
    asked = []

    def build(profile, **options):
        asked.append(options)
        raise ProviderNotAdmitted("stop_here")

    monkeypatch.setattr(AnthropicLoopProvider, "build", build)
    code = agent_supervisor.main(
        [
            "once", "--agents-dir", str(tmp_path), "--state-dir", str(tmp_path / "state"),
            "--control-url", "https://control.example", "--destination", "planner.local",
            "--manifest", str(tmp_path / "m.json"),
        ]
    )  # fmt: skip
    assert "start refused (stop_here)" in capsys.readouterr().err
    assert code == 78 and [o["budget_cents_per_run"] for o in asked] == [120]


# -- compaction from measured tokens ------------------------------------------------------------


def conversation(turns, size=8000, goal="THE GOAL"):
    messages = [{"role": "user", "content": {"goal": goal}}]
    for i in range(turns):
        asked = [{"id": f"t{i}", "name": "tessera_status", "arguments": {"n": i}}]
        messages.append({"role": "assistant", "text": None, "tool_calls": asked})
        result = {"output": f"result {i} " + "y" * size}
        messages.append({"role": "tool", "call_id": f"t{i}", "name": "s", "content": result})
    return messages


def compacted(turns):
    return "earlier_turns" in turns[0]["content"][-1].get("text", "")


def test_the_first_call_uses_the_estimate_and_later_ones_the_count(credentials):
    transport = Transport([text()] * 2)
    found = provider(credentials, transport)
    long = conversation(20)  # about 110,000 estimated tokens, 41,000 counted
    assert compacted(found._turns(long, []))
    found.step(conversation(19), [])
    assert not compacted(found._turns(long, []))
    found.step(long, [])
    assert transport.tokens(transport.wire[-1]) < 75_000
    # Another conversation has no measurement of its own, nor has a restarted host.
    assert compacted(found._turns(conversation(20, goal="Another."), []))
    assert compacted(provider(credentials, Transport())._turns(long, []))


@pytest.mark.parametrize("bytes_per_token", [1.0, 1.5, 3.0, 4.0, 50.0])
def test_a_calibrated_request_never_exceeds_the_limit(credentials, bytes_per_token):
    """The measured part at its density, and newer content at the full estimate, fit the
    compaction share, also when the count is implausibly low (the ratio has a floor)."""
    found = provider(credentials, Transport([text()] * 80, bytes_per_token))
    covered = 1
    for turns in range(1, 60):
        messages = conversation(turns)
        sent = found._turns(messages, [])
        new = estimate_tokens(sent[-1:]) if turns >= covered else 0
        old = estimate_tokens(sent) - new
        density = max(1.5 / bytes_per_token, 0.3)
        assert old * density + new * max(density, 1) <= 75_000 * 1.02
        found.step(messages, [])
        covered = turns + 1


def test_a_dense_conversation_is_compacted_earlier(credentials):
    found = provider(credentials, Transport([text()], bytes_per_token=1.0))
    messages = conversation(12)  # about 66,000 estimated tokens: whole, by the estimate
    assert not compacted(found._turns(messages, []))
    found.step(messages[:9], [])
    assert compacted(found._turns(messages, []))


def test_calibration_respects_the_cost_ceiling_with_a_margin(credentials):
    # 5 cents: 1 for a full answer, so 40,000 input tokens.
    transport = Transport([text()] * 2)
    found = provider(credentials, transport, ceiling=5)
    found.step(conversation(59), [])
    first = transport.tokens(transport.wire[-1])
    found.step(conversation(60), [])
    assert first + 3_000 < transport.tokens(transport.wire[-1]) <= 30_000


@pytest.mark.parametrize("counted", [None, 0, -5, True, 1.5, "9"])
def test_an_unusable_count_leaves_the_estimate(credentials, counted):
    found = provider(credentials, Transport())
    before = found._allowed_tokens(conversation(3))
    found._measure(conversation(2), 1000, counted)
    assert found._measured == {} and found._allowed_tokens(conversation(3)) == before


def test_measurements_are_shared_with_prompt_copies_and_bounded(credentials):
    found = provider(credentials, Transport())
    copied = found.with_system_prompt("Other.")
    for i in range(MAX_CALIBRATIONS + 5):
        copied._measure(conversation(1, size=10, goal=f"g{i}"), 1000, 400)
    assert len(found._measured) == MAX_CALIBRATIONS
    assert found._conversation(conversation(1, goal="g0")) not in found._measured


# -- the opening context ------------------------------------------------------------------------


def _note(body, version=1):
    return {
        "scope": "program", "version": version, "run_id": "r", "note_sha256": "0" * 64,
        "cites": [], "untrusted": True, "text": body,
    }  # fmt: skip


@pytest.mark.parametrize("filler", ["n", '"', "\\", "é", "\n", "\x00", "🧪"])
def test_a_huge_newest_note_is_cut_and_marked(filler):
    huge = _note("START " + filler * 500_000, version=2)
    kept, omitted = _bounded_notes([_note("old " * 100), huge])
    assert _json_bytes(kept) <= CONTEXT_NOTES_BYTES and omitted == 1
    (note,) = kept
    assert note["truncated"] is True and note["text"].startswith("START ")
    assert _json_bytes(kept) > CONTEXT_NOTES_BYTES - 64  # the room is used
    assert {k: v for k, v in note.items() if k not in ("text", "truncated")} == {
        k: v for k, v in huge.items() if k != "text"
    }


def test_a_note_with_large_other_fields_is_bounded():
    note = {**_note("t" * 9000), "cites": ["é" * 200] * 500, "extra": {"deep": "x" * 90_000}}
    (found,), _ = _bounded_notes([note])
    assert _json_bytes([found]) <= CONTEXT_NOTES_BYTES
    assert found["cites"] and found["extra"] is None and found["truncated"] is True


def test_notes_that_fit_exactly_are_whole():
    room = CONTEXT_NOTES_BYTES - _json_bytes([_note("")])
    exact = _note("x" * room)
    assert _bounded_notes([exact]) == ([exact], 0)
    assert _bounded_notes([_note(exact["text"] + "x")])[0][0]["truncated"] is True
    pair = [_note("a" * 7000), _note("b" * 7000)]
    assert _bounded_notes(pair) == (pair, 0)
    assert _bounded_notes([]) == ([], 0)


def _memory(count, value):
    values = {f"key{i:05}": {"value": value, "version": 1} for i in range(count)}
    return {"untrusted": True, "values": values}


@pytest.mark.parametrize("value", ["", "v", "m" * 4000, '"\\' * 2000])
def test_five_thousand_memory_keys_are_bounded_and_counted(value):
    memory = _memory(5000, value)
    found = _bounded_memory(memory)
    assert _json_bytes(found) <= CONTEXT_MEMORY_BYTES
    kept = len(found["values"])
    assert kept > 50 and found["omitted_keys"] == 5000 - kept
    assert list(found["values"]) == list(memory["values"])[:kept]
    assert found["untrusted"] is True and len(memory["values"]) == 5000


def test_memory_keeps_every_key_while_their_values_can_be_cut():
    memory = _memory(40, "m" * 4000)
    memory["values"]["short"] = {"value": "whole", "version": 3}
    found = _bounded_memory(memory)
    assert CONTEXT_MEMORY_BYTES - 100 < _json_bytes(found) <= CONTEXT_MEMORY_BYTES
    assert set(found["values"]) == set(memory["values"]) and "omitted_keys" not in found
    assert found["values"]["short"] == {"value": "whole", "version": 3}
    assert found["values"]["key00000"]["truncated"] is True
    small = _memory(3, "v")
    assert _bounded_memory(small) is small


def test_a_run_opens_within_both_bounds_and_replays(tmp_path):
    h = Harness(tmp_path)
    h.log.append_note(PROJECT, "program", PROJECT, "r", {"text": "n" * 500_000}, "n-1", 1.0)
    # A store from before the key cap: a run still opens on more keys than it may now add.
    uncapped = RunLog(h.store, memory_key_cap=600)
    for i in range(600):
        uncapped.set_memory(PROJECT, f"key{i:04}", "m" * 50, "r", f"m-{i}", 1.0)
    h.loop([{"text": "done"}]).start("run", "Go.", allowlist=ALL_TOOLS, limits=limits())
    content = fold(h.log, "run").messages[0]["content"]
    assert _json_bytes(content["notes"]) <= CONTEXT_NOTES_BYTES
    assert _json_bytes(content["memory"]) <= CONTEXT_MEMORY_BYTES
    assert content["memory"]["omitted_keys"] > 0
    replay(h.store, "run", h.registry)


# -- the digest of the request that was sent ----------------------------------------------------


def _bodies(h, run_id):
    return [h.log.body(e["body_sha256"]) for e in h.events(run_id) if e["kind"] == "model_call"]


@pytest.mark.parametrize("transport", [Transport, Streaming])
def test_each_model_call_logs_the_digest_of_what_was_sent(tmp_path, credentials, transport):
    transport = transport([call(0), call(1), text()])
    h = Harness(tmp_path)
    out = h.loop(None, provider=provider(credentials, transport)).start(
        "run", "Go.", allowlist=ALL_TOOLS, limits=limits(budget_cents=200)
    )
    assert out.state == "completed"
    wire = [
        hashlib.sha256(
            json.dumps(b, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
        for b in transport.wire
    ]
    assert [b["sent_request_sha256"] for b in _bodies(h, "run")] == wire
    assert len(set(wire)) == 3
    assert ("stream" in transport.wire[0]) == isinstance(transport, Streaming)
    rows = [e["input_sha256"] for e in h.events("run") if e["kind"] == "model_call"]
    assert not set(rows) & set(wire)
    replay(h.store, "run", h.registry)


def test_a_provider_without_a_digest_logs_the_same_row_as_before(tmp_path):
    h = Harness(tmp_path)
    h.loop([{"tool_calls": [read()]}, {"text": "done"}]).start(
        "run", "Go.", allowlist=ALL_TOOLS, limits=limits()
    )
    for body in _bodies(h, "run"):
        assert set(body) == {"text", "tool_calls", "usage"}
    replay(h.store, "run", h.registry)
