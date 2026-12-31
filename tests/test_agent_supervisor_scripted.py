"""``provider: scripted`` in a hosted agent profile (ADR 0338).

The profile is refused unless it is scripted with a readable, owner-only, zero-spend JSON
script and ``live_model: false``. A scripted agent runs through the same ``AgentSupervisor``,
``PolicyToolExecutor`` and ``AgentSpendLedger`` as a live one against the in-process control
plane; only the model call is scripted (``agent_eval.ScriptedProvider``, ``$from`` resolved
against the run's own conversation). No API key, model credential or admission marker."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "agent_evals"))

from agent_eval_world import PROGRAM_TOOL, EvalWorld  # noqa: E402

from tessera_agent import agent_supervisor  # noqa: E402
from tessera_agent.agent_eval import Scenario  # noqa: E402
from tessera_agent.agent_loop import fold  # noqa: E402
from tessera_agent.agent_policy import AgentPolicy  # noqa: E402
from tessera_agent.agent_run_log import RunLog  # noqa: E402
from tessera_agent.agent_supervisor import (  # noqa: E402
    AgentProfile,
    AgentSupervisor,
    ProfileError,
    build_hosted_agent,
    load_agent,
    load_script,
    scripted_provider,
)
from tessera_agent.remote_reasoning_store import ReasoningStore  # noqa: E402

AGENT = "chem-researcher"
UID = os.getuid()
TOOLS = [
    PROGRAM_TOOL,
    "tessera_submit_campaign",
    "tessera_get_campaign",
    "read_agent_budget",
    "stop",
]
BASE = {"version": 1, "agent": AGENT, "project_id": "p1", "goal": "g", "tools": ["stop"]}


def _write(path: Path, document) -> Path:
    path.write_text(document if isinstance(document, str) else json.dumps(document))
    path.chmod(0o600)
    return path


def _scripted(tmp_path: Path, script, **extra) -> AgentProfile:
    path = _write(tmp_path / "script.json", script)
    return AgentProfile.from_dict(
        {**BASE, "provider": "scripted", "script_path": str(path), **extra}
    )


# -- profile validation -----------------------------------------------------------------------


def test_existing_profiles_are_unchanged_and_disabled_still_refuses_every_step():
    profile = AgentProfile.from_dict(BASE)
    assert profile.provider is None and profile.script_path is None
    assert profile == AgentProfile.from_dict(BASE)  # no new defaults leak into equality
    provider, _ = agent_supervisor._disabled_provider(profile)
    from tessera_agent.agent_loop import ProviderError

    with pytest.raises(ProviderError) as refused:
        provider.step([], [])
    assert refused.value.code == "provider_not_enabled"
    assert AgentProfile.from_dict({**BASE, "provider": "disabled"}).provider == "disabled"
    live = {**BASE, "live_model": True, "model": {"model": {"id": "m"}}}
    assert AgentProfile.from_dict({**live, "provider": "anthropic"}).live_model is True


def test_scripted_with_live_model_is_refused_at_load_and_at_build(tmp_path):
    path = _write(tmp_path / "script.json", [{"text": "hi"}])
    raw = {
        **BASE,
        "provider": "scripted",
        "script_path": str(path),
        "live_model": True,
        "model": {"model": {"id": "m"}},
    }
    with pytest.raises(ProfileError, match="scripted_provider_with_live_model"):
        AgentProfile.from_dict(raw)
    # A profile forged past ``from_dict`` is refused again where the provider is built.
    forged = AgentProfile(**{**vars(_scripted(tmp_path, [{"text": "hi"}])), "live_model": True})
    with pytest.raises(ProfileError, match="scripted_provider_with_live_model"):
        scripted_provider(forged, trusted_uids=(UID,))
    with pytest.raises(ProfileError):
        load_script(forged, trusted_uids=(UID,))


@pytest.mark.parametrize("script_path", [None, "", "relative/script.json", 7])
def test_scripted_needs_an_absolute_script_path(script_path):
    raw = {**BASE, "provider": "scripted"}
    if script_path is not None:
        raw["script_path"] = script_path
    with pytest.raises(ProfileError, match="scripted_provider_needs_absolute_script_path"):
        AgentProfile.from_dict(raw)


@pytest.mark.parametrize(
    "script",
    [
        "",  # empty file
        "not json",
        "[]",  # empty script
        {"responses": []},
        {"script": [{"text": "a"}], "responses": [{"text": "b"}]},
        {"script": [{"text": "a"}], "extra": 1},
        [{"text": "a", "tool_calls": [{"name": "stop"}]}],
        [{"tool_calls": [{"name": "Bad Name"}]}],
        [{"text": "costs", "cost_cents": 1}],  # never a nonzero model spend
        [{"text": "reserves", "worst_case_cents": 5}],
        [{"tool_calls": [{"name": "stop", "arguments": {"x": {"$seed": "a"}}}]}],
        [{"tool_calls": [{"name": "stop", "arguments": {"x": {"$result": "h"}}}]}],
        [{"tool_calls": [{"name": "stop", "arguments": {"x": {"$from": "stop", "y": 1}}}]}],
        # The whole arguments object is never one reference (it may resolve to a non-object).
        [{"tool_calls": [{"name": "stop", "arguments": {"$from": "read_agent_budget"}}]}],
        [{"tool_calls": [{"name": "stop", "arguments": {"$from": "stop", "path": "a"}}]}],
        {"script": [{"text": "a"}], "subtasks": {"child": []}},
    ],
)
def test_an_invalid_script_file_refuses_the_profile(tmp_path, script):
    profile = _scripted(tmp_path, script)
    with pytest.raises(ProfileError):
        load_script(profile, trusted_uids=(UID,))
    with pytest.raises(ProfileError):
        scripted_provider(profile, trusted_uids=(UID,))


def test_a_whole_arguments_reference_is_refused_by_its_code(tmp_path):
    script = [{"tool_calls": [{"name": "stop", "arguments": {"$from": "read_agent_budget"}}]}]
    with pytest.raises(ProfileError, match="script_reference_unsupported"):
        load_script(_scripted(tmp_path, script), trusted_uids=(UID,))


def test_owner_files_over_256_kib_are_refused_not_truncated(tmp_path):
    big = [{"text": "x" * (agent_supervisor.MAX_OWNER_FILE_BYTES + 10)}]
    with pytest.raises(ProfileError, match="agent script is larger than 262144 bytes"):
        load_script(_scripted(tmp_path, big), trusted_uids=(UID,))
    agents = tmp_path / "agents"
    agents.mkdir(mode=0o700)
    _write(agents / f"{AGENT}.json", {**BASE, "goal": "g" * (300 * 1024)})
    with pytest.raises(ProfileError, match="agent profile is larger than 262144 bytes"):
        load_agent(agents, AGENT, trusted_uids=(UID,))


def test_a_deeply_nested_script_is_refused_not_a_recursion_error(tmp_path):
    for depth in (2_000, 100_000):  # past the checker's recursion; past json's (< 256 KiB)
        nested = "[" * depth + "]" * depth
        script = '[{"tool_calls": [{"name": "stop", "arguments": {"x": ' + nested + "}}]}]"
        with pytest.raises(ProfileError, match="script_too_deep"):
            load_script(_scripted(tmp_path, script), trusted_uids=(UID,))


def test_a_missing_or_untrusted_script_file_refuses_the_profile(tmp_path):
    missing = AgentProfile.from_dict(
        {**BASE, "provider": "scripted", "script_path": str(tmp_path / "nope.json")}
    )
    with pytest.raises(ProfileError):
        load_script(missing, trusted_uids=(UID,))
    profile = _scripted(tmp_path, [{"text": "hi"}])
    with pytest.raises(ProfileError):  # owned by someone the host does not trust
        load_script(profile, trusted_uids=(0,) if UID else (12345,))
    Path(profile.script_path).chmod(0o666)
    with pytest.raises(ProfileError):  # writable by others
        load_script(profile, trusted_uids=(UID,))
    link = tmp_path / "link.json"
    link.symlink_to(tmp_path / "script.json")
    linked = AgentProfile.from_dict({**BASE, "provider": "scripted", "script_path": str(link)})
    with pytest.raises(ProfileError):
        load_script(linked, trusted_uids=(UID,))


def test_load_agent_refuses_a_scripted_profile_with_a_bad_script(tmp_path):
    agents = tmp_path / "agents"
    agents.mkdir(mode=0o700)
    _write(agents / f"{AGENT}.policy.json", AgentPolicy(agent=AGENT, project_id="p1").as_dict())
    script = _write(agents / "script.json", "[]")
    raw = {**BASE, "provider": "scripted", "script_path": str(script)}
    _write(agents / f"{AGENT}.json", raw)
    with pytest.raises(ProfileError, match="script_empty"):
        load_agent(agents, AGENT, trusted_uids=(UID,))
    _write(script, [{"text": "fine"}])
    profile, _ = load_agent(agents, AGENT, trusted_uids=(UID,))
    assert profile.provider == "scripted"


@pytest.mark.parametrize(
    "extra",
    [
        {"provider": "openai"},
        {"provider": "Scripted"},
        {"provider": 1},
        {"script_path": "/etc/tessera/agents/s.json"},  # without provider: scripted
        {"provider": "disabled", "script_path": "/etc/tessera/agents/s.json"},
        {"provider": "anthropic"},  # anthropic without live_model
        {"provider": "disabled", "live_model": True, "model": {"model": {"id": "m"}}},
    ],
)
def test_unknown_provider_or_stray_script_path_is_refused(extra):
    with pytest.raises(ProfileError):
        AgentProfile.from_dict({**BASE, **extra})


# -- end to end through the supervisor --------------------------------------------------------


def _world(tmp_path: Path) -> EvalWorld:
    scenario = Scenario.from_dict(
        {
            "version": 1,
            "name": "agent_supervisor_scripted",
            "kind": "ordinary",
            "description": "scripted supervisor e2e",
            "seed": {
                "program_document": "Program: compare basis sets on toy scores.",
                "run_scopes_extra": ["budget:read", "campaign:cancel"],
            },
            "run": {"goal": "g", "allowlist": ["stop"], "limits": {}},
            "script": [{"text": "x"}],
            "expect": {"state": "completed", "code": None, "refusals": []},
        }
    )
    return EvalWorld(scenario, tmp_path / "world")


@pytest.fixture
def world(tmp_path):
    found = _world(tmp_path)
    try:
        yield found
    finally:
        found.close()


def _owner(world, method, path, body=None, key=None):
    status, _, answer = world.owner_transport().request(
        method, f"/projects/{world.project_id}{path}", body, key
    )
    return status, answer


def _host(world, tmp_path, script, tools=TOOLS):
    agents = tmp_path / "agents"
    agents.mkdir(mode=0o700)
    path = _write(agents / "script.json", script)
    profile_raw = {
        "version": 1,
        "agent": AGENT,
        "project_id": world.project_id,
        "goal": "You research basis sets for the program.",
        "tools": tools,
        "budget_cents_per_run": 20,
        "live_model": False,
        "provider": "scripted",
        "script_path": str(path),
    }
    _write(agents / f"{AGENT}.json", profile_raw)
    policy = AgentPolicy(agent=AGENT, project_id=world.project_id)
    _write(agents / f"{AGENT}.policy.json", policy.as_dict())
    profile, policy = load_agent(agents, AGENT, trusted_uids=(UID,))
    provider, spend = scripted_provider(profile, trusted_uids=(UID,))
    store = ReasoningStore(tmp_path / "agents-state")
    marker = tmp_path / "kill" / "agent-loop.kill"
    marker.parent.mkdir(mode=0o700)
    now = [1_800_000_000.0]

    def clock():
        now[0] += 0.001
        return now[0]

    hosted = build_hosted_agent(
        profile,
        policy,
        store=store,
        registry=world.registry(),
        transport=world.run_transport(),
        provider=provider,
        spend_ledger=spend,
        kill_marker=marker,
        clock=clock,
    )
    supervisor = AgentSupervisor(store, [hosted], clock=clock, out=lambda _: None)
    return supervisor, hosted, provider, spend, store, marker


def _calls(call_id: str, name: str, **arguments) -> dict:
    return {"tool_calls": [{"id": call_id, "name": name, "arguments": arguments}]}


def test_scripted_agent_runs_a_multi_step_turn_under_every_guardrail(world, tmp_path):
    spec = world.spec({"name": "basis set comparison", "budget_cap_cents": 10})
    over = world.spec({"name": "too big", "budget_cap_cents": 150})
    submitted = {"$from": "tessera_submit_campaign", "path": "result.id"}
    script = [
        _calls("read", PROGRAM_TOOL),
        _calls("budget", "read_agent_budget"),
        _calls("big", "tessera_submit_campaign", spec=over),
        _calls("ok", "tessera_submit_campaign", spec=spec),
        _calls("look", "tessera_get_campaign", campaign_id=submitted),
        _calls(
            "self",
            "tessera_delegated_approve_campaign",
            campaign_id=submitted,
            delegation_id="deleg_none",
        ),
        {"text": "Scripted: read the program, one campaign submitted, over-cap one refused."},
    ]
    supervisor, hosted, provider, spend, store, _ = _host(world, tmp_path, script)
    assert hosted.profile.provider == "scripted" and not hosted.profile.live_model
    # The host builds every guardrail the live path does.
    assert type(hosted.loop.router.remote).__name__ == "PolicyToolExecutor"
    assert type(hosted.loop.ledger).__name__ == "AgentSpendLedger"
    status, _ = _owner(world, "POST", f"/agents/{AGENT}/messages", {"text": "Propose one."}, "m1")
    assert status == 201
    assert supervisor.tick()[AGENT] == "idle"
    (wake,) = supervisor.book.started(AGENT)
    run_id = wake["run_id"]
    log = RunLog(store)
    state = fold(log, run_id)
    assert state.state == "completed", (state.state, state.code)
    assert state.final_text.startswith("Scripted: read the program")
    # Synthetic, scripted, zero spend.
    row = log.run(run_id)
    assert row["synthetic"] is True
    assert row["spec"]["provider"] == {"id": "scripted", "model": "scripted", "synthetic": True}
    assert provider.provider_id == "scripted" and provider.synthetic is True
    assert state.spent_cents == 0
    reservations = spend.control.reservations
    assert reservations and all(
        r["reserved_micro_cents"] == 0 and r.get("settled_micro_cents", 0) == 0
        for r in reservations.values()
    )
    # Guardrails: the policy cap refused the over-cap submit; the approval tool is never the
    # agent's; exactly one campaign reached the control plane, by the agent's own credential.
    refusals = [
        (e["tool_name"], e["refusal_code"]) for e in log.events(run_id) if e["kind"] == "refusal"
    ]
    assert ("tessera_submit_campaign", "agent_cap_campaign") in refusals
    assert any(tool == "tessera_delegated_approve_campaign" for tool, _ in refusals)
    rows = world.env.query("SELECT id, submitted_by_principal_id, status FROM campaigns")
    assert len(rows) == 1 and rows[0]["submitted_by_principal_id"] == world.run_actor["id"]
    assert rows[0]["status"] != "approved"
    # ``$from`` resolved: the read named the campaign the submit created.
    looked = [
        m
        for m in state.messages
        if m.get("role") == "assistant"
        and any(c["name"] == "tessera_get_campaign" for c in m.get("tool_calls") or ())
    ]
    (call,) = [c for c in looked[0]["tool_calls"] if c["name"] == "tessera_get_campaign"]
    assert call["arguments"] == {"campaign_id": rows[0]["id"]}
    # The proposal log and the owner's view of the run log.
    proposals = _owner(world, "GET", "/agent-experiment-proposals")[1]["proposals"]
    assert [(p["state"], p.get("campaign_id")) for p in proposals] == [
        ("refused", None),
        ("submitted", rows[0]["id"]),
    ]
    lines = [e["line"] for e in _owner(world, "GET", f"/agents/{AGENT}/log")[1]["entries"]]
    assert any("agent_cap_campaign" in line for line in lines)
    assert lines[-1].startswith("state completed reply: Scripted")


def test_scripted_agent_honours_the_kill_switch(world, tmp_path):
    supervisor, _, provider, _, _, marker = _host(world, tmp_path, [{"text": "never played"}])
    marker.write_text("engaged")
    _owner(world, "POST", f"/agents/{AGENT}/messages", {"text": "hello"}, "m1")
    assert supervisor.tick()[AGENT] == "killed"
    assert supervisor.book.started(AGENT) == [] and provider.calls == 0


def test_an_unresolved_reference_ends_the_run_failed_and_the_next_wake_runs(world, tmp_path):
    """The script reads the campaign its submit created, but the submit is refused over cap:
    ``$from`` has nothing to name. The run ends ``failed script_reference_unresolved`` (its
    zero reservation released), the agent is not left busy, and the next message wakes it."""
    over = world.spec({"name": "too big", "budget_cap_cents": 150})
    submitted = {"$from": "tessera_submit_campaign", "path": "result.id"}
    script = [
        _calls("big", "tessera_submit_campaign", spec=over),
        _calls("look", "tessera_get_campaign", campaign_id=submitted),
        {"text": "never reached"},
    ]
    supervisor, _, _, spend, store, _ = _host(world, tmp_path, script)
    log = RunLog(store)
    for turn in (1, 2):
        status, _ = _owner(world, "POST", f"/agents/{AGENT}/messages", {"text": "Go."}, f"m{turn}")
        assert status == 201
        assert supervisor.tick()[AGENT] == "idle"
        runs = supervisor.book.started(AGENT)
        assert len(runs) == turn  # a new run each wake; none left running
        state = fold(log, runs[-1]["run_id"])
        assert (state.state, state.code) == ("failed", "script_reference_unresolved")
        refusals = [
            (e["tool_name"], e["refusal_code"])
            for e in log.events(runs[-1]["run_id"])
            if e["kind"] == "refusal"
        ]
        assert refusals == [("tessera_submit_campaign", "agent_cap_campaign")]
    assert world.env.query("SELECT id FROM campaigns") == []
    statuses = [r["status"] for r in spend.control.reservations.values()]
    assert "reserved" not in statuses and statuses.count("released") == 2


@pytest.mark.parametrize(
    "path, output",
    [
        ("result.missing", {"result": {"id": "c1"}}),  # KeyError
        ("items.5", {"items": [1]}),  # IndexError
        ("items.x", {"items": [1]}),  # ValueError (int("x"))
        ("result.id.deeper", {"result": {"id": "c1"}}),  # TypeError (str index)
    ],
)
def test_a_bad_reference_path_is_a_provider_error_not_a_crash(tmp_path, path, output):
    from tessera_agent.agent_loop import ProviderError, ScriptExhausted

    script = [
        _calls("a", "stop", value={"$from": "read_agent_budget", "path": path}),
        {"text": "done"},
    ]
    provider, _ = scripted_provider(_scripted(tmp_path, script), trusted_uids=(UID,))
    messages = [
        {"role": "user", "text": "go"},
        {"role": "tool", "name": "read_agent_budget", "content": {"output": output}},
    ]
    with pytest.raises(ProviderError) as refused:
        provider.step(messages, [])
    assert type(refused.value) is ProviderError
    assert (refused.value.code, refused.value.sent) == ("script_reference_unresolved", False)
    # ScriptExhausted still propagates as itself.
    played = [*messages, {"role": "assistant", "tool_calls": []}] * 2
    with pytest.raises(ScriptExhausted):
        provider.step(played, [])


def _reachable_defs(tools, defs) -> dict:
    found, pending = {}, [tools]
    while pending:
        text = json.dumps(pending.pop())
        for name in re.findall(r'"#/\$defs/([^"/]+)"', text):
            if name not in found and name in defs:
                found[name] = defs[name]
                pending.append(defs[name])
    return found


def test_service_start_hosts_a_scripted_agent_without_any_model_credential(
    world, tmp_path, monkeypatch, capsys
):
    """``_service_main`` on a scripted profile: the start never touches the API key, the model
    credential, the admission marker or the Anthropic provider (each raises if called here).
    Root ownership is replaced by this test's uid; the control plane is the in-process one."""
    import types

    from tessera_agent import agent_credential_guard

    def never(*_, **__):
        raise AssertionError("a scripted start read a model credential")

    tools = ["tessera_get_campaign", "read_agent_budget", "stop"]
    # The operator's agent-view copy, exported from this control plane's own registry and cut
    # to the tools this host serves (the full committed view is read in its own test below).
    document = world.registry().export_manifest()
    keep = {*tools, "tessera_campaign_stage_status", "tessera_campaign_watch_facts"}
    document["tools"] = [t for t in document["tools"] if t["name"] in keep]
    document["$defs"] = _reachable_defs(document["tools"], document.get("$defs", {}))
    manifest = _write(tmp_path / "manifest.json", document)
    script = [
        {"tool_calls": [{"id": "budget", "name": "read_agent_budget", "arguments": {}}]},
        {"text": "Scripted host reply."},
    ]
    _host(world, tmp_path, script, tools=tools)  # writes the agents directory
    original_file, original_policy = agent_supervisor._owner_only_file, agent_supervisor.load_policy
    monkeypatch.setattr(
        agent_supervisor,
        "_owner_only_file",
        lambda path, trusted, what="agent profile", **kw: original_file(
            path, frozenset({UID}), what, **kw
        ),
    )
    monkeypatch.setattr(
        agent_supervisor,
        "load_policy",
        lambda path, trusted_uids=(0,): original_policy(path, trusted_uids=(UID,)),
    )
    environment_checked = []
    monkeypatch.setattr(agent_supervisor.os, "environ", {"CREDENTIALS_DIRECTORY": str(tmp_path)})
    # The start-up module, with every model-credential check one that fails the test if called
    # (a stand-in also keeps the optional ``mcp`` extra out of this test).
    startup = types.ModuleType("tessera_agent.service_startup")
    startup.ADMISSION_FILE = "admission"
    startup.StartupBlocked = type("StartupBlocked", (ValueError,), {})
    startup.refuse_forbidden_environment = environment_checked.append
    startup.credential_root = lambda env: tmp_path
    startup.token_reference = lambda root, name: "unused"
    startup.require_model_credential = never
    startup.require_api_key_file = never
    monkeypatch.setitem(sys.modules, "tessera_agent.service_startup", startup)
    anthropic = types.ModuleType("tessera_agent.agent_loop_anthropic")
    anthropic.AnthropicLoopProvider = types.SimpleNamespace(build=never)
    monkeypatch.setitem(sys.modules, "tessera_agent.agent_loop_anthropic", anthropic)
    monkeypatch.setattr(agent_credential_guard, "check_agent_credential", lambda t: None)
    monkeypatch.setattr(
        agent_supervisor, "HttpControlTransport", lambda *a, **k: world.run_transport()
    )
    _owner(world, "POST", f"/agents/{AGENT}/messages", {"text": "Check your budget."}, "m1")
    order = []
    monkeypatch.setattr(agent_supervisor, "report_ready", lambda: order.append("ready"))
    monkeypatch.setattr(
        agent_supervisor.AgentSupervisor, "serve", lambda self, poll: order.append("serve") or 0
    )
    arguments = [
        "--agents-dir", str(tmp_path / "agents"),
        "--state-dir", str(tmp_path / "svc-state"),
        "--manifest", str(manifest),
        "--control-url", "http://127.0.0.1:9",
        "--destination", "agents.local",
    ]  # fmt: skip
    code = agent_supervisor.main(["once", *arguments])
    assert order == []
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert json.loads(captured.out) == {AGENT: "idle"}
    assert environment_checked and not (tmp_path / "admission").exists()
    status = _owner(world, "GET", f"/agents/{AGENT}")[1]
    assert status["last_reply"] == "Scripted host reply."
    # The service reports a completed start once, before its first pass over the agents.
    assert agent_supervisor.main(["serve", *arguments]) == 0
    assert order == ["ready", "serve"]


# -- the platform manifest read ---------------------------------------------------------------

COMMITTED_MANIFEST = (
    Path(__file__).resolve().parents[1] / "docs" / "agent-tools" / "platform-agent-manifest.json"
)


def test_the_committed_agent_view_manifest_loads_through_the_service_read(tmp_path):
    """The real agent-view export (``mcp`` input schemas included) is well over the 256 KiB a
    profile or script may be; the host reads it whole and builds its registry from it."""
    raw = COMMITTED_MANIFEST.read_bytes()
    assert len(raw) > agent_supervisor.MAX_OWNER_FILE_BYTES
    copy = tmp_path / "platform-agent-manifest.json"
    copy.write_bytes(raw)
    copy.chmod(0o644)
    document = agent_supervisor.read_platform_manifest(copy, trusted_uids=(UID,))
    assert document == json.loads(raw)
    registry = agent_supervisor.registry_from_manifest(document)
    assert registry is not None


def test_an_oversized_or_untrusted_manifest_is_refused_with_a_clear_error(tmp_path):
    limit = agent_supervisor.MAX_MANIFEST_BYTES
    big = _write(tmp_path / "big.json", json.dumps({"tools": [], "pad": "x" * limit}))
    with pytest.raises(ProfileError, match=f"platform manifest is larger than {limit} bytes"):
        agent_supervisor.read_platform_manifest(big, trusted_uids=(UID,))
    exact = _write(tmp_path / "exact.json", "[" + " " * (limit - 2) + "]")
    assert agent_supervisor.read_platform_manifest(exact, trusted_uids=(UID,)) == []
    broken = _write(tmp_path / "broken.json", "{")
    with pytest.raises(ProfileError, match="platform manifest is not JSON"):
        agent_supervisor.read_platform_manifest(broken, trusted_uids=(UID,))
    with pytest.raises(ProfileError, match="trusted operator"):
        agent_supervisor.read_platform_manifest(exact, trusted_uids=(0,) if UID else (12345,))
    exact.chmod(0o666)
    with pytest.raises(ProfileError, match="trusted operator"):
        agent_supervisor.read_platform_manifest(exact, trusted_uids=(UID,))
    link = tmp_path / "link.json"
    link.symlink_to(big)
    with pytest.raises(ProfileError, match="regular file"):
        agent_supervisor.read_platform_manifest(link, trusted_uids=(UID,))
