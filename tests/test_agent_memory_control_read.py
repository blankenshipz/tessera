"""Agent memory from the host's own store to the control plane: the store's migration and key
cap, ``read_memory``, the mirrored control events, the owner's read route and its MCP tool.
Synthetic: fake provider and temporary state, no network."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import httpx
import pytest
from agent_host_support import AGENT, HostRig
from agent_loop_support import ALL_TOOLS, PROJECT, Harness, limits
from campaign_fixture import Env
from fastapi.testclient import TestClient

from tessera_agent.agent_loop import (
    CONTEXT_MEMORY_BYTES,
    LoopLocalExecutor,
    _json_bytes,
    fold,
    replay,
)
from tessera_agent.agent_run_log import (
    DEFAULT_MEMORY_KEY_CAP,
    MemoryKeyCapExceeded,
    RunLog,
)
from tessera_agent.remote_reasoning_store import SIDECAR_SCHEMA_VERSION, ReasoningStore
from tessera_control.api import create_app
from tessera_control.tool_registry import RunToolset, ToolRefused, ToolRegistry
from tessera_control.tool_registry_platform import (
    LOOP_CALLABLE_TOOLS,
    LOOP_ONLY_ENTRIES,
    PROGRAM_DOCUMENT_MANIFEST,
)

DEST = {"X-Agent-Destination": "planner.local"}


# -- the store: migration, agent column, key cap ------------------------------------------------


def _version(store: ReasoningStore) -> int:
    return store.db.execute("PRAGMA user_version").fetchone()[0]


def _old_store(directory: Path) -> None:
    """A store written before ``agent_memory.agent`` (and before the version was stamped)."""
    directory.mkdir(mode=0o700)
    path = directory / "reasoning.sqlite3"
    path.touch(mode=0o600)
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE agent_memory (
          project_id TEXT NOT NULL, key TEXT NOT NULL, version INTEGER NOT NULL,
          value TEXT NOT NULL, run_id TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE,
          created_at REAL NOT NULL, PRIMARY KEY(project_id,key,version));
        CREATE TRIGGER agent_memory_no_update BEFORE UPDATE ON agent_memory
          BEGIN SELECT RAISE(ABORT, 'agent_memory is append-only'); END;
        INSERT INTO agent_memory VALUES ('p','old',1,'kept','r0','i0',1.0);
        """
    )
    db.close()


def test_a_new_store_is_stamped_and_records_the_agent(tmp_path):
    store = ReasoningStore(tmp_path / "state")
    assert _version(store) == SIDECAR_SCHEMA_VERSION == 2
    log = RunLog(store)
    log.set_memory("p", "k", "v", "r", "i1", 1.0, agent="chem")
    log.set_memory("p", "plain", "v", "r", "i2", 1.0)  # an existing caller names no agent
    store.close()
    again = ReasoningStore(tmp_path / "state")  # idempotent
    values = RunLog(again).memory_entries("p")["values"]
    assert (values["k"]["agent"], values["plain"]["agent"]) == ("chem", "")
    assert _version(again) == SIDECAR_SCHEMA_VERSION


def test_an_old_store_is_upgraded_in_place(tmp_path):
    _old_store(tmp_path / "state")
    for _ in range(2):
        store = ReasoningStore(tmp_path / "state")
        assert _version(store) == SIDECAR_SCHEMA_VERSION
        assert RunLog(store).memory_entries("p")["values"]["old"] == {
            "value": "kept", "version": 1, "agent": "", "updated_at": 1.0,
        }  # fmt: skip
        store.close()
    store = ReasoningStore(tmp_path / "state")
    assert RunLog(store).set_memory("p", "old", "new", "r1", "i1", 2.0, "chem")["version"] == 2
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store.db.execute("UPDATE agent_memory SET agent='x'")


def test_a_store_of_a_newer_build_is_refused_unchanged(tmp_path):
    ReasoningStore(tmp_path / "state").close()
    path = tmp_path / "state" / "reasoning.sqlite3"
    db = sqlite3.connect(path)
    db.execute("PRAGMA user_version=99")
    db.close()
    with pytest.raises(ValueError, match="reasoning_store_schema_newer"):
        ReasoningStore(tmp_path / "state")
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == 99
    db.close()


def test_the_key_cap_refuses_new_keys_and_takes_updates(tmp_path):
    store = ReasoningStore(tmp_path / "state")
    assert RunLog(store).memory_key_cap == DEFAULT_MEMORY_KEY_CAP == 200
    log = RunLog(store, memory_key_cap=2)
    log.set_memory("p", "a", "1", "r", "i1", 1.0)
    log.set_memory("p", "b", "1", "r", "i2", 1.0)
    with pytest.raises(MemoryKeyCapExceeded, match="memory_key_cap"):
        log.set_memory("p", "c", "1", "r", "i3", 1.0)
    assert log.set_memory("p", "a", "2", "r", "i4", 1.0) == {"key": "a", "version": 2}
    assert log.set_memory("p", "b", "1", "r", "i2", 1.0)["version"] == 1  # a retry replays
    log.set_memory("other", "c", "1", "r", "i5", 1.0)  # per project
    assert set(log.memory("p")["values"]) == {"a", "b"}


def test_the_loop_gets_the_cap_as_a_refusal(tmp_path):
    h = Harness(tmp_path)
    executor = LoopLocalExecutor(RunLog(h.store, memory_key_cap=1), PROJECT, h.clock, agent="chem")
    spec = h.registry.spec("write_memory")

    def write(key, idem):
        return executor.direct(spec, {"key": key, "value": "v"}, idempotency_key=idem, run_id="r")

    assert write("a", "1").refusal is None
    assert write("b", "2").refusal.code == "memory_key_cap"
    assert write("a", "3").output == {"key": "a", "version": 2}


# -- read_memory and the program-document reads -------------------------------------------------


def _reader(tmp_path):
    h = Harness(tmp_path)
    executor = LoopLocalExecutor(h.log, PROJECT, h.clock)

    def read(**arguments):
        return executor.direct(
            h.registry.spec("read_memory"), arguments, idempotency_key=None, run_id="r"
        )

    return h, read


def test_read_memory_returns_current_values_by_key_and_agent(tmp_path):
    h, read = _reader(tmp_path)
    assert read().output == {"untrusted": True, "values": {}}
    for i, (key, value, agent) in enumerate(
        [("a", "1", "chem"), ("b", "2", "phys"), ("a", "3", "phys"), ("c", "4", "chem")]
    ):
        h.log.set_memory(PROJECT, key, value, "r", f"i{i}", float(i), agent)
    h.log.set_memory("another-project", "z", "x", "r", "iz", 9.0, "chem")
    assert {k: v["value"] for k, v in read().output["values"].items()} == {
        "a": "3", "b": "2", "c": "4",
    }  # fmt: skip
    assert read(key="a").output["values"] == {
        "a": {"value": "3", "version": 2, "agent": "phys", "updated_at": 2.0}
    }
    # chem's "a" was replaced by phys: the stale value is not chem's current one.
    assert list(read(agent="chem").output["values"]) == ["c"]
    assert read(key="missing").output["values"] == {}
    for bad in ({"key": "Bad Key"}, {"agent": 1}, {"other": "x"}, {"key": "a", "after": "a"}):
        assert read(**bad).refusal.code == "invalid_request", bad


def test_read_memory_is_bounded_and_pages_through_every_key(tmp_path):
    h, read = _reader(tmp_path)
    for i in range(DEFAULT_MEMORY_KEY_CAP):
        h.log.set_memory(PROJECT, f"k{i:03}", "m" * 4000, "r", f"i{i}", 1.0, "chem")
    seen, after = [], {}
    while True:
        found = read(**after).output
        assert _json_bytes(found) <= CONTEXT_MEMORY_BYTES + 100
        seen += found["values"]
        if "next_after" not in found:
            break
        after = {"after": found["next_after"]}
    assert seen == [f"k{i:03}" for i in range(DEFAULT_MEMORY_KEY_CAP)]
    assert read(key="k000").output["values"]["k000"]["value"] == "m" * 4000  # whole on its own


def test_a_run_writes_and_reads_its_memory_and_replays(tmp_path):
    h = Harness(tmp_path)
    script = [
        {"tool_calls": [{"name": "write_memory", "arguments": {"key": "next", "value": "x"}}]},
        {"tool_calls": [{"name": "read_memory", "arguments": {}}]},
        {"text": "done"},
    ]
    out = h.loop(script).start(
        "run-1", "Go.", allowlist=[*ALL_TOOLS, "read_memory"], limits=limits()
    )
    assert out.state == "completed"
    calls = [e for e in h.events("run-1") if e["call_id"]]
    (row,) = [e for e in calls if e["tool_name"] == "read_memory"]
    assert (row["kind"], row["phase"]) == ("tool_call", "local")
    (_, result) = [m for m in fold(h.log, "run-1").messages if m["role"] == "tool"]
    assert result["content"]["untrusted"] is True
    assert result["content"]["output"]["values"]["next"]["value"] == "x"
    replay(h.store, "run-1", h.registry)


def test_read_memory_is_a_loop_only_read():
    (entry,) = [e for e in LOOP_ONLY_ENTRIES if e["name"] == "read_memory"]
    assert entry["permission"] == "read" and entry["mutates"] is False
    assert "read_memory" in LOOP_CALLABLE_TOOLS


def test_program_document_reads_are_loop_callable_where_mounted():
    reads = [t for t in PROGRAM_DOCUMENT_MANIFEST["tools"] if t["permission"] == "read"]
    names = [t["name"] for t in reads]
    assert len(names) == 4
    served = ToolRegistry((t["method"], t["path"]) for t in reads)
    served.register_manifest(PROGRAM_DOCUMENT_MANIFEST)
    assert RunToolset.build(served, names).names == set(names)
    required = {n: served.spec(n).entry.input_schema["required"] for n in names}
    assert required == {
        "tessera_list_program_documents": [],  # the loop binds project_id
        "tessera_read_program_document": ["document_id"],
        "tessera_program_document_sections": ["document_id"],
        "tessera_read_outcome_ladder": ["ladder_id"],
    }
    # Without the routes a run is refused them: loop-callable is not a claim they are served.
    bare = ToolRegistry([])
    bare.register_manifest(PROGRAM_DOCUMENT_MANIFEST)
    with pytest.raises(ToolRefused) as refused:
        RunToolset.build(bare, names)
    assert refused.value.code == "tool_unavailable"


# -- the host mirrors its writes ----------------------------------------------------------------


def _note(text):
    return {"name": "write_note", "arguments": {"scope": "program", "text": text}}


def _memory(key, value):
    return {"name": "write_memory", "arguments": {"key": key, "value": value}}


def _host_run(rig: HostRig, *calls) -> None:
    rig.provider.queue.append([{"tool_calls": list(calls)}, {"text": "done"}])
    cursor = len(rig.control.messages) + 1
    rig.control.messages.append({"message_id": f"m{cursor}", "cursor": cursor, "text": f"{cursor}"})
    rig.supervisor.tick()


def _mirrored(rig: HostRig, kind: str) -> list[dict]:
    return [entry for _, body, _ in rig.control.reports for entry in body.get(kind, ())]


@pytest.fixture
def rig(tmp_path):
    return HostRig(tmp_path / "host", tools=["write_note", "write_memory", "read_memory", "stop"])


def test_a_refused_memory_write_names_the_rule_it_broke(tmp_path):
    h = Harness(tmp_path)
    executor = LoopLocalExecutor(RunLog(h.store), PROJECT, h.clock, agent="chem")
    spec = h.registry.spec("write_memory")

    def write(key, value, idem):
        return executor.direct(
            spec, {"key": key, "value": value}, idempotency_key=idem, run_id="r"
        ).refusal

    refused = [write("Bad-Key", "x", "1"), write("k", "v" * 4001, "2"), write("k", 1, "3")]
    assert [r.code for r in refused] == ["invalid_request"] * 3
    assert "a lowercase letter first" in refused[0].detail
    assert "Bad-Key" not in refused[0].detail
    assert "at most 4000 characters" in refused[1].detail
    assert refused[2].detail == "write_memory takes a key and a string value."


def test_the_host_reports_each_write_once(rig):
    _host_run(rig, _memory("next", "one"), _note("Learned a thing."))
    (memory,), (note,) = _mirrored(rig, "memory"), _mirrored(rig, "notes")
    assert (memory["key"], memory["value"], memory["version"]) == ("next", "one", 1)
    assert (note["text"], note["scope"], note["cites"]) == ("Learned a thing.", "program", [])
    assert rig.log.memory_entries(PROJECT)["values"]["next"]["agent"] == AGENT
    rig.now += 3600
    rig.supervisor.tick()
    rig.restart()
    rig.supervisor.tick()
    assert len(_mirrored(rig, "memory")) == len(_mirrored(rig, "notes")) == 1


def test_writes_wait_for_a_report_the_control_plane_accepts(rig):
    rig.control.refuse_reports = True
    _host_run(rig, _memory("next", "one"))
    assert _mirrored(rig, "memory") == []
    rig.control.refuse_reports = False
    rig.now += 120
    rig.supervisor.tick()
    assert [m["value"] for m in _mirrored(rig, "memory")] == ["one"]


def test_a_backlog_is_mirrored_in_order_over_bounded_reports(rig):
    _host_run(rig, _memory("next", "one"))
    run_id = _mirrored(rig, "memory")[0]["run_id"]
    for i in range(120):
        rig.log.set_memory(PROJECT, f"k{i:03}", "é" * 4000, run_id, f"b{i}", rig.now, AGENT)
    rig.log.set_memory(PROJECT, "foreign", "x", "not-a-run-of-this-agent", "f", rig.now)
    for _ in range(30):  # five of these values fit one report
        rig.now += 1
        rig.supervisor.tick()
    batches = [len(body["memory"]) for _, body, _ in rig.control.reports if "memory" in body]
    assert len(batches) > 2 and max(batches) < 100
    assert [m["key"] for m in _mirrored(rig, "memory")][1:] == [f"k{i:03}" for i in range(120)]


# -- the control plane: events, route, MCP ------------------------------------------------------


def _auth(name):
    return {"Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30}


@pytest.fixture
def world(tmp_path):
    env = Env(tmp_path)
    env.agent(["loop:pause"], "host")
    env.agent(["loop:pause"], "other")
    env.human("person")
    client = TestClient(create_app(env.state), raise_server_exceptions=False)
    return env, client, f"/projects/{env.project['id']}"


def _write(key, value, version=1, run_id="run-1", at=1.0):
    return {"key": key, "value": value, "version": version, "run_id": run_id, "updated_at": at}


def _report(world, key, agent=AGENT, who="host", **mirrors):
    _, client, base = world
    return client.post(
        f"{base}/agents/{agent}/reports",
        headers={**_auth(who), **DEST, "Idempotency-Key": key},
        json={"status": {"state": "idle", "open_runs": []}, **mirrors},
    )


def _read(world, query="", who="person", extra=None):
    _, client, base = world
    return client.get(f"{base}/agent-memory{query}", headers={**_auth(who), **(extra or {})})


def _values(world, query=""):
    entries = _read(world, query).json()["entries"]
    return [(e["agent"], e["key"], e["value"], e["version"]) for e in entries]


def test_the_route_is_empty_before_anything_is_mirrored(world):
    found = _read(world)
    assert found.status_code == 200, found.text
    body = found.json()
    assert (body["entries"], body["next_after"], body["more"]) == ([], 0, False)
    assert _read(world, "?kind=notes").json()["entries"] == []


def test_only_the_owner_reads_mirrored_memory(world):
    _report(world, "r1", memory=[_write("k", "v")])
    denied = _read(world, who="host", extra=DEST)
    assert denied.status_code == 403 and denied.json()["code"] == "owner_route_denied"
    assert world[1].get(f"{world[2]}/agent-memory").status_code == 401
    # Another credential cannot mirror under a name the host holds.
    assert _report(world, "r2", who="other", memory=[_write("k", "forged")]).status_code == 403
    assert _values(world) == [(AGENT, "k", "v", 1)]


def test_the_latest_value_of_each_key_filtered_and_paged(world):
    _report(world, "r1", memory=[_write("a", "1"), _write("b", "1")])
    _report(world, "r2", memory=[_write("a", "2", 2, at=2.0)])
    _report(world, "r3", agent="physics", who="other", memory=[_write("a", "theirs")])
    assert _values(world) == [
        (AGENT, "b", "1", 1), (AGENT, "a", "2", 2), ("physics", "a", "theirs", 1),
    ]  # fmt: skip
    assert _values(world, f"?agent={AGENT}&key=a") == [(AGENT, "a", "2", 2)]
    assert len(_values(world, "?key=a")) == 2
    assert _values(world, "?agent=nobody") == []
    first = _read(world, "?limit=2").json()
    assert first["more"] is True and first["entries"][1]["updated_at"] == 2.0
    rest = _read(world, f"?limit=2&after={first['next_after']}").json()
    assert [e["value"] for e in rest["entries"]] == ["theirs"] and rest["more"] is False
    for bad in ("?kind=other", "?key=Bad%20Key", "?agent=Bad", "?limit=201", "?kind=notes&key=a"):
        assert _read(world, bad).status_code in (400, 422), bad


def test_writes_are_control_events_and_a_resend_adds_none(world):
    env = world[0]
    sql = "SELECT event_type FROM events WHERE event_type LIKE 'agent.%_written' ORDER BY cursor"
    note = {"scope": "run", "version": 1, "text": "n", "run_id": "run-1", "updated_at": 1.0}
    mirrors = {"memory": [_write("k", "v")], "notes": [note]}
    assert _report(world, "r1", **mirrors).status_code == 201
    assert _report(world, "r1", **mirrors).status_code == 201  # replayed by its key
    assert _report(world, "r2", **mirrors).status_code == 201  # re-sent in a new report
    assert [row[0] for row in env.query(sql)] == ["agent.memory_written", "agent.note_written"]
    # A host whose store was replaced counts from version 1 again: that is a new write.
    _report(world, "r3", memory=[_write("k", "after a new store", run_id="run-9")])
    assert _values(world) == [(AGENT, "k", "after a new store", 1)]
    (found,) = _read(world, "?kind=notes").json()["entries"]
    assert (found["text"], found["scope"], found["cites"]) == ("n", "run", [])


def test_a_malformed_mirror_refuses_the_whole_report(world):
    refused = _report(world, "r1", memory=[_write("k", "v"), _write("Bad Key", "v")])
    assert refused.status_code == 422
    assert world[0].query("SELECT 1 FROM events WHERE event_type LIKE 'agent.%'") == []


def test_what_a_host_reports_is_what_the_owner_reads(world, rig):
    _host_run(rig, _memory("next", "one"), _note("Learned a thing."))
    _host_run(rig, _memory("next", "two"))
    _, client, base = world
    for agent, body, key in rig.control.reports:
        sent = client.post(
            f"{base}/agents/{agent}/reports",
            headers={**_auth("host"), **DEST, "Idempotency-Key": key},
            json=body,
        )
        assert sent.status_code == 201, sent.text
    assert _values(world) == [(AGENT, "next", "two", 2)]
    assert [e["text"] for e in _read(world, "?kind=notes").json()["entries"]] == [
        "Learned a thing."
    ]


def test_the_mcp_tool_reads_through_the_control_route(world, tmp_path):
    from mcp_required import require_mcp

    require_mcp()
    from mcp.server.fastmcp.exceptions import ToolError

    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.server import create_server

    env, client, _ = world
    _report(world, "r1", memory=[_write("a", "1"), _write("b", "2")])
    reference = tmp_path / "token"
    reference.write_text(_auth("person")["Authorization"].removeprefix("Bearer "))
    reference.chmod(0o600)

    async def forward(request):
        answer = client.request(
            request.method, str(request.url.raw_path, "ascii"), headers=dict(request.headers)
        )
        return httpx.Response(answer.status_code, json=answer.json())

    server = create_server(
        ControlClient(
            Config("http://127.0.0.1:8765", reference, env.project["id"], "planner.local"),
            httpx.MockTransport(forward),
        ),
        agent_talk_tools=True,
    )

    def call(**arguments):
        result = asyncio.run(server.call_tool("tessera_agent_memory", arguments))
        return result[1] if isinstance(result, tuple) else result

    assert [e["value"] for e in call()["entries"]] == ["1", "2"]
    assert [e["value"] for e in call(agent=AGENT, key="b")["entries"]] == ["2"]
    assert call(kind="notes")["entries"] == []
    for bad in ({"after": -1}, {"limit": 0}, {"kind": "other"}):
        with pytest.raises(ToolError):
            call(**bad)
