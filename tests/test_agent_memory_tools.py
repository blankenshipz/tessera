"""The hosted agent's memory, context, question and self-description tools.

Six of them reach the control plane: they are called here as an enrolled agent (never the owner),
through the loop's own executor and through the MCP server. Two answer from the run itself, so a
scripted run calls them. Synthetic state, no network, no model.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from mcp_required import require_mcp

require_mcp()

from agent_loop_support import Clock, limits  # noqa: E402
from owner_inbox_world import ahead  # noqa: E402
from test_agent_memory_records import MemoryWorld  # noqa: E402

from tessera_agent import tools as agent_tools  # noqa: E402
from tessera_agent.agent_loop import (  # noqa: E402
    AgentLoop,
    ControlToolExecutor,
    FakeProvider,
    LocalSignals,
    SignalView,
    SyntheticSpendControl,
    ToolRouter,
    replay,
    route_of,
)
from tessera_agent.agent_loop_anthropic import (  # noqa: E402
    clip_tool_content,
    to_anthropic_messages,
)
from tessera_agent.agent_run_log import RunLog, output_id  # noqa: E402
from tessera_agent.agent_supervisor import check_toolset, registry_from_manifest  # noqa: E402
from tessera_agent.mcp_tool_bridge import catalog_sha256  # noqa: E402
from tessera_agent.model_spend_client import SpendLedger  # noqa: E402
from tessera_agent.model_tool_schemas import model_tools  # noqa: E402
from tessera_agent.remote_reasoning_store import ReasoningStore  # noqa: E402
from tessera_control import tool_refusals  # noqa: E402
from tessera_control.agent_memory_records import MemoryQuota  # noqa: E402
from tessera_control.tool_manifest_cli import agent_view, render_manifest  # noqa: E402
from tessera_control.tool_registry import full_mcp_server, platform_registry  # noqa: E402
from tessera_control.tool_registry_platform import (  # noqa: E402
    LOOP_CALLABLE_TOOLS,
    LOOP_OMITTED_FIELDS,
    MCP_TOOLS,
)
from tessera_mcp.client import ControlClient  # noqa: E402
from tessera_mcp.config import Config  # noqa: E402
from tessera_mcp.server import create_server  # noqa: E402

jsonschema = pytest.importorskip("jsonschema")

ROOT = Path(__file__).resolve().parents[1]
COMMITTED = ROOT / "docs/agent-tools/platform-agent-manifest.json"
PAGE = ROOT / "docs/agent-tools/tool-access-and-refusals.md"
PROFILES = sorted((ROOT / "deploy/remote-agent-platform/agents").glob("*.json"))
CONTROL_TOOLS = {
    "memory_search",
    "memory_read",
    "memory_write",
    "memory_archive",
    "context_search",
    "request_decision",
}
LOCAL_TOOLS = {"read_run_output", "describe_capabilities"}
TOOLS = CONTROL_TOOLS | LOCAL_TOOLS
AGENT = "chem-researcher"
FACT = {"kind": "fact", "title": "Basis set", "body": "The larger basis set converged."}
QUESTION = {
    "subject_kind": "note",
    "subject_id": "one",
    "subject_digest": "digest-one",
    "title": "One more seed",
    "question": "Proceed with a third seed?",
    "risk": "low",
}


@pytest.fixture(scope="module")
def committed():
    return json.loads(COMMITTED.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def host_registry(committed):
    """The registry an agent host builds from the operator's copy of the manifest."""
    return registry_from_manifest(committed)


class World(MemoryWorld):
    """The real control app, called as the enrolled agent ``who``."""

    def __init__(self, tmp_path, registry):
        super().__init__(tmp_path)
        self.registry = registry
        self.sent = []

    def request(self, method, path, body, key, headers=None, who="host"):
        self.sent.append((method, path, body))
        sent = {**self.agent(who), **(headers or {}), **({"Idempotency-Key": key} if key else {})}
        found = self.client.request(method, path, headers=sent, json=body)
        return found.status_code, dict(found.headers), found.json()

    def as_agent(self, who):
        def request(*args, headers=None):
            return self.request(*args, headers=headers, who=who)

        return SimpleNamespace(request=request)

    def tool(self, name, arguments=None, *, who="host", project=None):
        """One call as the hosted loop makes it."""
        spec = self.registry.spec(name)
        assert route_of(spec) == "direct", name
        jsonschema.Draft202012Validator(spec.entry.input_schema).validate(arguments or {})
        router = ToolRouter(ControlToolExecutor(self.as_agent(who), project or self.project))
        key = secrets.token_hex(8) if spec.entry.mutates else None
        outcome = router.direct(spec, dict(arguments or {}), idempotency_key=key, run_id="run-1")
        if outcome.refusal is None:
            jsonschema.Draft202012Validator(spec.entry.output_schema).validate(outcome.output)
        return outcome

    def ok(self, name, arguments=None, **kw):
        outcome = self.tool(name, arguments, **kw)
        assert outcome.refusal is None, (name, outcome.http_status, outcome.refusal)
        return outcome.output

    def refused(self, name, arguments=None, **kw):
        outcome = self.tool(name, arguments, **kw)
        assert outcome.refusal is not None, name
        return outcome


@pytest.fixture
def world(tmp_path, host_registry):
    return World(tmp_path, host_registry)


# -- the catalog -------------------------------------------------------------------------------


def test_every_new_tool_is_typed_described_and_callable_by_a_run(host_registry):
    assert TOOLS <= LOOP_CALLABLE_TOOLS and CONTROL_TOOLS <= MCP_TOOLS.keys()
    toolset = agent_tools.RunToolset.build(host_registry, TOOLS)
    assert toolset.names == TOOLS
    for name, spec in toolset.specs.items():
        entry = spec.entry
        assert entry.available and entry.permission in ("read", "propose"), name
        assert (entry.method == "LOCAL") == (name in LOCAL_TOOLS), name
        for schema in (entry.input_schema, entry.output_schema):
            jsonschema.Draft202012Validator.check_schema(schema)
            assert schema["type"] == "object" and schema["properties"], name
        assert not LOOP_OMITTED_FIELDS.get(name, set()) & entry.input_schema["properties"].keys()
        assert entry.mutates == (entry.permission == "propose"), name
    offered = {tool["name"]: tool for tool in model_tools(s.entry for s in toolset.specs.values())}
    for name, tool in offered.items():
        assert tool["description"].endswith("."), name
        assert len(tool["description"]) > 60 and tool["input_schema"]["properties"], name


def test_the_mcp_server_offers_them_by_scope_alone():
    client = ControlClient(SimpleNamespace(project_id=None, default_project_id=None))

    def names(**options):
        listed = asyncio.run(create_server(client, **options).list_tools())
        return {tool.name for tool in listed}

    assert not names() & TOOLS
    assert not names(memory_actions=frozenset({"campaign:read"})) & TOOLS
    assert names(memory_actions=frozenset({"loop:pause"})) - names() == CONTROL_TOOLS


def test_the_committed_manifest_and_catalog_digest_are_those_of_this_code(world, committed):
    built = render_manifest(agent_view(platform_registry(world.app).export_manifest()))
    assert built == COMMITTED.read_text(encoding="utf-8"), (
        "regenerate it: tessera mcp manifest --agent-view --out " + str(COMMITTED.relative_to(ROOT))
    )
    # The pin of an MCP bridge: what its server lists. The manifest leaves descriptions out.
    listed = asyncio.run(full_mcp_server().list_tools())
    live = {tool.name: tool.inputSchema for tool in listed}
    kept = {t["name"]: t["mcp_input_schema"] for t in committed["tools"] if t["mcp_input_schema"]}
    assert CONTROL_TOOLS <= kept.keys()

    def digest(schemas):
        return catalog_sha256(
            [
                {"name": name, "description": "", "input_schema": schemas[name]}
                for name in kept.keys() & live.keys()
            ]
        )

    assert digest(kept) == digest(live)


# -- the shipped profiles ------------------------------------------------------------------------


def test_shipped_profiles_name_only_callable_tools_the_seat_can_use(world):
    profiles = [found for path in PROFILES if "tools" in (found := json.loads(path.read_text()))]
    assert profiles
    guide = (ROOT / "deploy/remote-agent-platform/README.md").read_text(encoding="utf-8")
    for profile in profiles:
        names = profile["tools"]
        assert names == sorted(set(names)) and TOOLS <= set(names), profile["agent"]
        toolset = agent_tools.RunToolset.build(world.registry, names)
        assert toolset.names == set(names)
        check_toolset(world, world.registry, names)  # the live control plane agrees
        # Every scope a tool needs is one an agent can be enrolled with, and the guide names it.
        scopes = {spec.entry.mcp_scope for spec in toolset.specs.values()} - {None}
        assert "loop:pause" in scopes
        for scope in ("loop:pause", "review:read", "review:submit", "campaign:logs"):
            assert f"`{scope}`" in guide
        world.env.agent(sorted(scopes), "seat")


# -- the default calls of an enrolled agent --------------------------------------------------------


def test_the_default_calls_of_an_enrolled_agent_succeed(world):
    written = world.ok("memory_write", FACT)
    assert (written["revision"], written["status"], written["quota_warning"]) == (
        1,
        "active",
        False,
    )
    named = {"memory_id": written["memory_id"]}
    record = world.ok("memory_read", named)
    assert (record["body"], record["evidence_refs"]) == (FACT["body"], [])
    assert [r["memory_id"] for r in world.ok("memory_search")["records"]] == [written["memory_id"]]
    found = world.ok("context_search")
    assert [hit["source_id"] for hit in found["hits"]] == [written["memory_id"]]
    # A source this credential may not read is named, not refused.
    assert {w["source_kind"] for w in found["withheld"]} >= {"run_summary", "experiment"}
    asked = world.ok("request_decision", QUESTION)
    assert asked["authority_effect"] == "none" and "item_id" in asked
    gone = world.ok("memory_archive", {**named, "expected_revision": 1})
    assert (gone["status"], gone["revision"], gone["quota"]["active_records"]) == ("archived", 2, 0)


def test_memory_search_filters_and_pages_past_an_archived_record(world):
    for number in range(5):
        world.ok("memory_write", {**FACT, "title": f"Note {number}", "tags": ["seed"]})
    evidence = {"evidence_refs": ["receipt:1"], "subject_refs": ["campaign:c-1"]}
    world.ok("memory_write", {**FACT, "kind": "lesson", "title": "Other", **evidence})

    def titles(**filters):
        return [r["title"] for r in world.ok("memory_search", filters)["records"]]

    assert titles(kind="lesson") == titles(subject="campaign:c-1") == ["Other"]
    assert titles(query="note 3") == ["Note 3"] and titles(pinned=True) == []
    assert len(titles(tag="seed", status="active")) == 5
    page = {"tag": "seed", "limit": 2}
    first = world.ok("memory_search", page)
    assert first["total"] == 5
    seen = [r["title"] for r in first["records"]]
    for record in first["records"]:  # what is archived between two pages hides no record
        arguments = {"memory_id": record["memory_id"], "expected_revision": record["revision"]}
        world.ok("memory_archive", arguments)
    cursor = first["next_cursor"]
    while cursor is not None:
        found = world.ok("memory_search", {**page, "status": "active", "cursor": cursor})
        seen += [r["title"] for r in found["records"]]
        cursor = found["next_cursor"]
    assert sorted(seen) == [f"Note {n}" for n in range(5)]
    for bad in ("zzz", "bnVsbA", "WzFd"):
        assert world.refused("memory_search", {"cursor": bad}).http_status == 400


@pytest.mark.parametrize("kind", ["lesson", "anti_pattern", "decision"])
def test_a_claim_without_evidence_is_kept_as_a_hypothesis(world, kind):
    kept = world.ok("memory_write", {**FACT, "kind": kind})
    assert (kept["kind"], kept["downgraded_from"]) == ("hypothesis", kind)
    backed = world.ok("memory_write", {**FACT, "kind": kind, "evidence_refs": ["receipt:1"]})
    assert backed["kind"] == kind and "downgraded_from" not in backed


def test_a_full_quota_warns_refuses_and_is_freed_by_an_archive(world):
    world.store.quota = MemoryQuota(max_records=5)
    written = [world.ok("memory_write", FACT) for _ in range(5)]
    assert [w["quota_warning"] for w in written] == [False] * 3 + [True] * 2
    full = world.refused("memory_write", FACT)
    assert (full.http_status, full.refusal.code) == (409, "memory_quota_exceeded")
    world.ok("memory_archive", {"memory_id": written[0]["memory_id"], "expected_revision": 1})
    world.ok("memory_write", FACT)


def test_a_question_takes_a_deadline_and_only_a_fallback_the_server_knows(world):
    deadline = {"deadline": ahead(), "on_timeout": "continue_without"}
    asked = world.ok("request_decision", {**QUESTION, **deadline})
    assert asked["on_timeout"] == "continue_without" and asked["deadline"]
    schema = world.registry.spec("request_decision").entry.input_schema
    unsafe = {**QUESTION, "deadline": ahead(), "on_timeout": "approve"}
    assert not jsonschema.Draft202012Validator(schema).is_valid(unsafe)
    status, _, _ = world.request("POST", f"{world.base}/owner-decision-requests", unsafe, "k1")
    assert status == 422
    for table in ("agent_authority_grants", "campaign_approvals"):
        assert world.env.query(f"SELECT count(*) AS n FROM {table}")[0]["n"] == 0


# -- refusals ------------------------------------------------------------------------------------


def _advised(refusal):
    """The refusal as the model is sent it."""
    body = {"code": refusal.code, "detail": refusal.detail}
    call = {"id": "a", "name": "t", "arguments": {}}
    log = [
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "call_id": "a", "name": "t", "content": {"refusal": body}},
    ]
    (block,) = to_anthropic_messages(log)[-1]["content"]
    return json.loads(block["content"])["refusal"]


def test_every_refusal_is_a_code_with_fixed_advice(world):
    held = world.ok("memory_write", FACT)
    named = {"memory_id": held["memory_id"]}
    world.ok("memory_write", {**named, "expected_revision": 1, "body": "Changed."})
    missing = {"memory_id": "memory_" + "0" * 32}
    other = {"project": "another-project"}
    cases = [
        ("memory_archive", {**named, "expected_revision": 1}, {}, 409, "memory_revision_conflict"),
        ("memory_write", {**named, "expected_revision": 1, "body": "x"}, {}, 409,
         "memory_revision_conflict"),
        ("memory_write", {"kind": "fact"}, {}, 400, "invalid"),
        ("memory_read", missing, {}, 404, "not_found"),
        ("memory_search", {}, {"who": "reader"}, 403, "forbidden"),
        ("context_search", {}, {"who": "reader"}, 403, "forbidden"),
        ("request_decision", QUESTION, {"who": "reader"}, 403, "forbidden"),
        ("memory_search", {}, other, None, None),
        ("context_search", {}, other, None, None),
        ("request_decision", QUESTION, other, None, None),
    ]  # fmt: skip
    for name, arguments, options, status, code in cases:
        outcome = world.refused(name, arguments, **options)
        assert outcome.http_status in ((403, 404) if status is None else (status,)), name
        assert code in (None, outcome.refusal.code), name
        given = _advised(outcome.refusal)
        assert {"code", "status", "retryable", "next_step"} <= given.keys(), name
        assert re.fullmatch(r"[a-z0-9_]{1,64}", given["code"]), name
        assert given["next_step"] == tool_refusals.advice(given["code"]).next_step
        assert outcome.refusal.detail not in json.dumps(given), name  # never the server's text


def test_every_code_of_the_new_tools_has_advice_and_is_on_the_public_page(host_registry):
    page = PAGE.read_text(encoding="utf-8")
    generic = set(tool_refusals.STATUS_CODES.values())
    for name in sorted(TOOLS):
        assert f"`{name}`" in page, name
        for code in host_registry.spec(name).entry.refusal_codes:
            assert code in generic or code in tool_refusals._CODE_ADVICE, (name, code)


# -- over MCP -------------------------------------------------------------------------------------


@pytest.fixture
def mcp(world, tmp_path):
    token = tmp_path / "agent-token"
    token.write_text(world.agent()["Authorization"].removeprefix("Bearer "))
    os.chmod(token, 0o600)
    environ = {
        "TESSERA_CONTROL_URL": "http://127.0.0.1:1",
        "TESSERA_AGENT_TOKEN_FILE": str(token),
        "TESSERA_PROJECT_ID": world.project,
        "TESSERA_AGENT_DESTINATION": world.agent()["X-Agent-Destination"],
    }
    with pytest.MonkeyPatch.context() as patch:
        for name, value in environ.items():
            patch.setenv(name, value)
        client = ControlClient(Config.from_env(), transport=httpx.ASGITransport(app=world.app))
        server = create_server(client, memory_actions=frozenset({"loop:pause"}))
        yield lambda name, arguments: asyncio.run(server._answer_call(name, arguments))


def _content(result):
    return result[1] if isinstance(result, tuple) else result.structuredContent


def test_an_mcp_agent_makes_the_same_default_calls(world, mcp):
    written = _content(mcp("memory_write", {**FACT, "idempotency_key": "w1"}))
    named = {"memory_id": written["memory_id"]}
    answers = {
        "memory_write": written,
        "memory_read": _content(mcp("memory_read", named)),
        "memory_search": _content(mcp("memory_search", {})),
        "context_search": _content(mcp("context_search", {})),
        "request_decision": _content(mcp("request_decision", {**QUESTION, "idempotency_key": "q"})),
        "memory_archive": _content(
            mcp("memory_archive", {**named, "expected_revision": 1, "idempotency_key": "a1"})
        ),
    }
    assert answers.keys() == CONTROL_TOOLS
    for name, answer in answers.items():
        schema = world.registry.spec(name).entry.output_schema
        jsonschema.Draft202012Validator(schema).validate(answer)
    stale = mcp("memory_archive", {**named, "expected_revision": 1, "idempotency_key": "a2"})
    assert stale.isError
    given = {k: v for k, v in stale.structuredContent.items() if k != "detail"}
    assert given == tool_refusals.refusal_payload("memory_revision_conflict", 409)


# -- in a run -------------------------------------------------------------------------------------


class Budget:
    """The agent's policy view, as ``read_agent_budget`` serves it."""

    def __init__(self, **over):
        self.found = {
            "compute_cents_remaining_today": 100,
            "compute_cents_remaining_this_week": 100,
            "live_campaigns": 0,
            "effective_max_live_campaigns": 1,
            **over,
        }

    def view(self):
        if self.found.get("broken"):
            raise OSError("the policy store is gone")
        return self.found


class Level(LocalSignals):
    level = None

    def poll(self, run_id):
        found = super().poll(run_id)
        return SignalView(found.stop, found.kill, found.answers, involvement_level=self.level)


class Runs:
    """Scripted runs of a named agent against the real control app."""

    def __init__(self, world, tmp_path):
        self.world = world
        self.store = ReasoningStore(tmp_path / "loop-state")
        self.log = RunLog(self.store)
        marker = tmp_path / "kill" / "agent-loop.kill"
        marker.parent.mkdir(mode=0o700)
        self.signals = Level(self.log, marker)

    def run(self, run_id, *calls, allow=TOOLS, budget=None, subtasks=None):
        script = [{"tool_calls": [{"name": n, "arguments": a}]} for n, a in calls]
        loop = AgentLoop(
            store=self.store,
            registry=self.world.registry,
            provider=FakeProvider([*script, {"text": "done"}], subtasks),
            executor=ControlToolExecutor(self.world, self.world.project),
            ledger=SpendLedger(
                SyntheticSpendControl(), self.world.project, "fake", "fake-scripted"
            ),
            signals=self.signals,
            project_id=self.world.project,
            clock=Clock(),
            agent=AGENT,
            agent_budget=budget,
        )
        end = loop.start(run_id, "Look.", allowlist=allow, limits=limits(max_steps=20))
        assert end.state == "completed", (end.state, end.code)
        return self.results(run_id)

    def results(self, run_id):
        rows = [e for e in self.log.events(run_id) if e["kind"] in ("tool_call", "refusal")]
        found = []
        for row in rows:
            body = self.log.body(row["body_sha256"])
            found.append(row["refusal_code"] or body["result"]["output"])
        return found

    def outputs(self, run_id):
        rows = [e for e in self.log.events(run_id) if e["kind"] == "tool_call"]
        return [output_id(row["output_sha256"]) for row in rows]


@pytest.fixture
def runs(world, tmp_path):
    return Runs(world, tmp_path)


def test_a_run_signs_its_records_itself_and_replays(world, runs):
    forged = {**FACT, "run_id": "someone-else", "author_agent": "someone-else"}
    written, asked, _ = runs.run(
        "run-a",
        ("memory_write", forged),
        ("request_decision", {**QUESTION, "run_id": "someone-else"}),
        ("describe_capabilities", {}),
    )
    assert (written["run_id"], written["author_agent"]) == ("run-a", AGENT)
    # The name has not reported yet: a question that carried it unasked would be refused (403).
    assert asked["state"] == "open"
    row = world.env.query("SELECT run_id, agent FROM owner_decision_requests")[0]
    assert (row["run_id"], row["agent"]) == ("run-a", None)
    change = {"memory_id": written["memory_id"], "expected_revision": 1, "body": "Changed."}
    (changed,) = runs.run("run-b", ("memory_write", change))
    assert (changed["revision"], changed["run_id"]) == (2, "run-a")  # its author stays
    before = len(world.sent)
    for run_id in ("run-a", "run-b"):
        replay(runs.store, run_id, world.registry)
    assert len(world.sent) == before


@pytest.mark.parametrize("filler", ['"', "é", "z"])
def test_a_long_output_is_read_back_whole_in_pages_the_model_is_sent_whole(world, runs, filler):
    text = (filler + "a") * 7_900
    (_, record) = runs.run(
        "run-w",
        ("memory_write", {**FACT, "body": text}),
        ("memory_search", {}),
    )
    key = runs.outputs("run-w")[1]
    pages, offset = [], 0
    while offset is not None:
        arguments = {"output_id": key, "offset": offset, "limit": 16_384}
        (page,) = runs.run(f"run-{len(pages)}", ("read_run_output", arguments))
        assert clip_tool_content({"output": page}) == {"output": page}  # nothing is cut off later
        spec = world.registry.spec("read_run_output")
        jsonschema.Draft202012Validator(spec.entry.output_schema).validate(page)
        pages.append(page["content"])
        offset = page["next_offset"]
    assert len(pages) > 1 and json.loads("".join(pages)) == record
    (default,) = runs.run("run-d", ("read_run_output", {"output_id": key}))
    assert default["offset"] == 0 and default["untrusted"] is True


def test_an_output_that_is_not_there_or_not_this_projects_is_refused(world, runs):
    (found,) = runs.run("run-o", ("memory_search", {}))
    key = runs.outputs("run-o")[0]
    bad = [
        {"output_id": "out-" + "0" * 24},
        {},
        {"output_id": "../etc"},
        {"output_id": key, "offset": -1},
        {"output_id": key, "limit": 10**6},
        {"output_id": key, "project_id": "other"},
    ]
    refused = runs.run("run-r", *(("read_run_output", arguments) for arguments in bad))
    assert refused == ["run_output_not_found", *["invalid_request"] * 5]
    runs.world = SimpleNamespace(registry=world.registry, project="other", request=world.request)
    assert runs.run("run-x", ("read_run_output", {"output_id": key})) == ["run_output_not_found"]
    assert found["records"] == []


def test_describe_capabilities_says_what_is_missing_and_why(world, runs):
    allow = {*TOOLS, "tessera_submit_campaign", "stop"}
    (found,) = runs.run("run-c", ("describe_capabilities", {}), allow=allow, budget=Budget())
    schema = world.registry.spec("describe_capabilities").entry.output_schema
    jsonschema.Draft202012Validator(schema).validate(found)
    assert {tool["name"] for tool in found["tools"]} == allow
    assert (found["agent"], found["run_id"]) == (AGENT, "run-c")
    assert found["limits"]["max_steps"] == 20 and found["caps"]["live_campaigns"] == 0
    # Unknown is the strictest level, and is said to be unknown.
    assert found["involvement"]["effective_level"] == "hands_on"
    assert found["involvement"]["reported"] is False
    why = {name: group for group in found["unavailable"] for name in group["tools"]}
    assert not why.keys() & allow
    assert why["tessera_approve_campaign"]["code"] == "owner_only"
    assert why["tessera_get_campaign"]["code"] == "tool_not_allowed"
    assert why["tessera_list_program_documents"]["code"] == "tool_unavailable"
    for group in found["unavailable"]:
        given = {name: group[name] for name in ("code", "status", "retryable", "next_step")}
        assert given == tool_refusals.refusal_payload(group["code"]) and group["reason"]
    assert clip_tool_content({"output": found}) == {"output": found}  # it fits one tool result


def test_describe_capabilities_follows_the_level_the_caps_and_one_name(runs):
    runs.signals.level = "escalation"
    allow = {"describe_capabilities", "tessera_submit_campaign"}
    ask = [
        ("describe_capabilities", {"tool": name}) for name in ("tessera_submit_campaign", "nope")
    ]
    held, unknown, bad = runs.run(
        "run-n",
        *ask,
        ("describe_capabilities", {"tool": 1}),
        allow=allow,
        budget=Budget(compute_cents_remaining_today=0),
    )
    assert held["involvement"] | {"note": ""} == {
        "effective_level": "escalation",
        "reported": True,
        "note": "",
    }
    assert [tool["name"] for tool in held["tools"]] == ["tessera_submit_campaign"]
    (capped,) = held["unavailable"]
    assert (capped["tools"], capped["code"]) == (
        ["tessera_submit_campaign"],
        "agent_cap_compute_day",
    )
    assert unknown["tools"] == [] and unknown["unavailable"][0]["code"] == "tool_unknown"
    assert bad == "invalid_request"
    (lost,) = runs.run(
        "run-l", ("describe_capabilities", {}), allow=allow, budget=Budget(broken=True)
    )
    assert lost["caps"] is None and lost["caps_unavailable"]["code"] == "agent_policy_unavailable"


def test_the_older_memory_tools_still_work(runs):
    allow = {"write_memory", "read_memory"}
    write = {"key": "basis", "value": "The larger one."}
    written, read = runs.run("run-m", ("write_memory", write), ("read_memory", {}), allow=allow)
    assert written["version"] == 1
    assert read["values"]["basis"]["value"] == "The larger one."
