"""Read-only gate MCP tools (plan seals, split locks, attempt split bindings) and CLI verbs.

Synthetic locks and attempts only; the tools must return exactly what the HTTP reads return.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from gate_evidence_fixture import GateWorld
from test_gate_evidence_splits import METRICS, _body, _lock
from test_plan_seals_api import HERE, _clean_modules, _lock_pin, _path, _world  # noqa: F401

from tessera_control.gate_evidence_read_models import AttemptSplitBindingOut, SplitLockOut
from tessera_mcp.client import ControlClient
from tessera_mcp.gate_read_tools import GATE_READ_TOOL_SCOPES

SPLIT_TOOLS = {"tessera_split_lock", "tessera_attempt_split_binding"}


class _Through(ControlClient):
    """A control client whose requests go through a FastAPI TestClient with fixed headers."""

    def __init__(self, http, headers, project_id):
        super().__init__(SimpleNamespace(project_id=project_id, default_project_id=project_id))
        self.http, self.headers, self.methods = http, headers, []

    async def _request(self, method, path, **_kwargs):
        self.methods.append(method)
        response = self.http.request(method, path, headers=self.headers)
        assert response.status_code == 200, response.text
        return response.json()


def _call(client, actions, name, arguments):
    from mcp.server.fastmcp import FastMCP

    from tessera_mcp.gate_read_tools import register_gate_read_tools

    async def run():
        server = FastMCP("test")
        register_gate_read_tools(server, client, actions)
        _content, structured = await server.call_tool(name, arguments)
        return structured["result"] if "result" in structured else structured

    return asyncio.run(run())


READ = frozenset({"experiments:read"})


def test_split_lock_tool_matches_the_http_read(tmp_path):
    world = GateWorld(tmp_path)
    lock = _lock(world, _body(["a", "b"], ["c"]))
    http = world.get(f"/split-locks/{lock['id']}")
    client = _Through(world.client, world.headers, world.project["id"])
    assert _call(client, READ, "tessera_split_lock", {"lock_id": lock["id"]}) == http
    assert http["membership_digest"] == lock["membership_digest"]
    SplitLockOut.model_validate(http)  # the manifest's output model matches the payload
    assert client.methods == ["GET"]


def test_attempt_split_binding_tool_matches_the_http_read(tmp_path):
    world = GateWorld(tmp_path)
    lock = _lock(world, _body(["a"], ["b"]))
    attempt = world.admitted_attempt()
    path = f"/experiment-attempts/{attempt}/split-binding"
    world.post(
        path, {"expected_revision": 1, "split_lock_id": lock["id"], "seed": 0, "metrics": METRICS}
    )
    revision = world.revision(attempt)
    http = world.get(path)
    client = _Through(world.client, world.headers, world.project["id"])
    tool = _call(client, READ, "tessera_attempt_split_binding", {"attempt_id": attempt})
    assert tool == http and tool["split_lock_id"] == lock["id"]
    AttemptSplitBindingOut.model_validate(http)
    assert world.revision(attempt) == revision
    assert client.methods == ["GET"]


def test_plan_seals_tool_matches_the_http_read(tmp_path):
    env, http_client, owner = _world(tmp_path)
    _lock_pin(env, HERE)
    http = http_client.get(_path(env), headers=owner)
    assert http.status_code == 200, http.text
    client = _Through(http_client, owner, env.project["id"])
    tool = _call(client, READ, "tessera_plan_seals", {})
    assert tool == http.json() and tool["state"] == "ok" and tool["seals"]


def test_tools_are_registered_only_with_their_scope():
    from tessera_mcp.config import Config
    from tessera_mcp.server import create_server

    client = ControlClient(Config("http://127.0.0.1:1", "token", "p", "d"))

    def names(**extra):
        return {t.name for t in asyncio.run(create_server(client, **extra).list_tools())}

    gate = set(GATE_READ_TOOL_SCOPES)
    assert SPLIT_TOOLS <= gate and set(GATE_READ_TOOL_SCOPES.values()) == {"experiments:read"}
    assert not names() & gate
    assert not names(experiment_actions=frozenset({"experiments:propose"})) & gate
    assert gate <= names(experiment_actions=READ)


def test_the_owner_cli_reads_the_split_lock_and_binding(tmp_path, capsys):
    from tessera_control.agent_research_review import LocalTransport
    from tessera_control.cli import parser
    from tessera_control.research_owner_cli import run_research_owner

    world = GateWorld(tmp_path)
    lock = _lock(world, _body(["a"], ["b"]))
    attempt = world.admitted_attempt()
    binding_path = f"/experiment-attempts/{attempt}/split-binding"
    world.post(
        binding_path,
        {"expected_revision": 1, "split_lock_id": lock["id"], "seed": 0, "metrics": METRICS},
    )

    class Through(LocalTransport):
        def __call__(self, method, path, body=None, key=None):
            assert method == "GET" and key is None and body is None
            response = world.client.request(method, path, headers=self.request_headers(key))
            return response.status_code, response.json()

    header = str(world.state / "owner.header")
    for verb, ident, expected in (
        ("split-lock", lock["id"], world.get(f"/split-locks/{lock['id']}")),
        ("split-binding", attempt, world.get(binding_path)),
    ):
        argv = ["experiments", verb, ident, "--owner-header", header]
        assert run_research_owner(parser().parse_args(argv), transport_factory=Through) == 0
        assert json.loads(capsys.readouterr().out) == expected


class _WithBody(_Through):
    async def _request(self, method, path, *, body=None, **_kwargs):
        self.methods.append(method)
        response = self.http.request(method, path, headers=self.headers, json=body)
        assert response.status_code == 200, response.text
        return response.json()


def test_validate_and_schema_tools_match_the_http_reads_and_write_nothing(tmp_path):
    from test_experiment_validate_api import _state, plan

    env, http_client, owner = _world(tmp_path)
    before = _state(env)
    client = _WithBody(http_client, owner, env.project["id"])
    for content in (plan(), plan(title="")):
        http = http_client.post(
            "/experiment-definitions/validate", json={"content": content}, headers=owner
        ).json()
        tool = _call(client, READ, "tessera_experiment_validate", {"content": content})
        assert tool == http
    assert tool["valid"] is False and tool["errors"][0]["path"] == "title"
    http = http_client.get("/experiment-schema?namespace=synthetic", headers=owner).json()
    tool = _call(client, READ, "tessera_experiment_schema", {"namespace": "synthetic"})
    assert tool == http and tool["extensions"][0]["module_id"] == "tessera.synthetic"
    assert client.methods == ["POST", "POST", "GET"]
    assert _state(env) == before


def test_the_owner_cli_validates_a_plan_file_and_reads_the_schema(tmp_path, capsys):
    from test_experiment_validate_api import _state, plan

    from tessera_control.agent_research_review import LocalTransport
    from tessera_control.cli import parser
    from tessera_control.research_owner_cli import run_research_owner

    env, http_client, owner = _world(tmp_path)
    before = _state(env)

    class Through(LocalTransport):
        def __call__(self, method, path, body=None, key=None):
            assert key is None
            response = http_client.request(method, path, headers=owner, json=body)
            return response.status_code, response.json()

    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan()))
    header = str(env.state / "owner.header")
    argv = ["experiments", "validate", str(plan_file), "--owner-header", header]
    assert run_research_owner(parser().parse_args(argv), transport_factory=Through) == 0
    validated = json.loads(capsys.readouterr().out)
    assert validated["valid"] is True and len(validated["digest"]) == 64
    argv = ["experiments", "schema", "--namespace", "synthetic", "--owner-header", header]
    assert run_research_owner(parser().parse_args(argv), transport_factory=Through) == 0
    assert json.loads(capsys.readouterr().out)["extensions"][0]["namespace"] == "synthetic"
    assert _state(env) == before


# -- review: an enrolled agent reads split locks and bindings like the owner -----------------


def _enrolled(world, actions, project_id=None):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    token = "synthetic_agent_" + uuid4().hex + "y" * 16
    world.post(
        "/credentials",
        {
            "token": token,
            "kind": "agent",
            "audience": "control",
            "project_id": project_id or world.project["id"],
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            "external_agent": {"actions": actions, "destination": "planner.local"},
        },
    )
    return {"Authorization": "Bearer " + token, "X-Agent-Destination": "planner.local"}


def _bound(world):
    lock = _lock(world, _body(["a", "b"], ["c"]))
    attempt = world.admitted_attempt()
    world.post(
        f"/experiment-attempts/{attempt}/split-binding",
        {"expected_revision": 1, "split_lock_id": lock["id"], "seed": 0, "metrics": METRICS},
    )
    return lock, attempt


OWNER_ONLY_LOCK_FIELDS = {"created_by_principal_id"}
OWNER_ONLY_AUDIT_FIELDS = {"overlap_sample"}


def test_an_enrolled_reader_gets_the_lock_without_owner_only_fields(tmp_path):
    world = GateWorld(tmp_path)
    lock, attempt = _bound(world)
    agent = _enrolled(world, ["experiments:read"])
    owner_lock = world.get(f"/split-locks/{lock['id']}")
    owner_binding = world.get(f"/experiment-attempts/{attempt}/split-binding")
    assert owner_lock["leakage_audits"], "the lock needs at least one audit to check redaction"
    # The agent is refused by the owner-audience routes, which is why the tools use their own.
    world.get(f"/split-locks/{lock['id']}", headers=agent, status=403)
    client = _Through(world.client, agent, world.project["id"])
    read = _call(client, READ, "tessera_split_lock", {"lock_id": lock["id"]})
    expected = {k: v for k, v in owner_lock.items() if k not in OWNER_ONLY_LOCK_FIELDS}
    expected["leakage_audits"] = [
        {k: v for k, v in audit.items() if k not in OWNER_ONLY_AUDIT_FIELDS}
        for audit in owner_lock["leakage_audits"]
    ]
    assert read == expected
    SplitLockOut.model_validate(read)
    binding = _call(client, READ, "tessera_attempt_split_binding", {"attempt_id": attempt})
    assert binding == owner_binding and binding["split_lock_id"] == lock["id"]
    assert client.methods == ["GET", "GET"]


def test_the_owner_still_gets_the_full_split_lock_from_the_read_route(tmp_path):
    world = GateWorld(tmp_path)
    lock, _attempt = _bound(world)
    read = world.get(f"/gate-evidence/split-locks/{lock['id']}")
    assert OWNER_ONLY_LOCK_FIELDS <= set(read)
    assert read["leakage_audits"]
    assert all(OWNER_ONLY_AUDIT_FIELDS <= set(audit) for audit in read["leakage_audits"])
    SplitLockOut.model_validate(read)


def test_the_read_route_and_the_owner_route_return_the_same_lock_for_the_owner(tmp_path):
    world = GateWorld(tmp_path)
    lock, _attempt = _bound(world)
    assert world.get(f"/gate-evidence/split-locks/{lock['id']}") == world.get(
        f"/split-locks/{lock['id']}"
    )


def test_an_agent_without_experiments_read_is_refused(tmp_path):
    world = GateWorld(tmp_path)
    lock, attempt = _bound(world)
    agent = _enrolled(world, ["experiments:propose"])
    world.get(f"/gate-evidence/split-locks/{lock['id']}", headers=agent, status=403)
    path = f"/gate-evidence/experiment-attempts/{attempt}/split-binding"
    world.get(path, headers=agent, status=403)


def test_another_projects_lock_and_binding_are_not_readable(tmp_path):
    world = GateWorld(tmp_path)
    lock, attempt = _bound(world)
    other = world.post("/projects", {"name": "Synthetic other project"})
    agent = _enrolled(world, ["experiments:read"], project_id=other["id"])
    world.get(f"/gate-evidence/split-locks/{lock['id']}", headers=agent, status=404)
    path = f"/gate-evidence/experiment-attempts/{attempt}/split-binding"
    world.get(path, headers=agent, status=404)
    # The same agent credential reads a lock in its own project.
    own = world.post(f"/projects/{other['id']}/split-locks", _body(["x"], ["y"], name="own"))
    read = world.get(f"/gate-evidence/split-locks/{own['id']}", headers=agent)
    assert read["project_id"] == other["id"]


def test_every_gate_read_tool_path_is_routed_for_its_method(tmp_path):
    from starlette.routing import Match

    from tessera_mcp.tool_manifest import TOOL_ROUTES

    world = GateWorld(tmp_path)
    for name in GATE_READ_TOOL_SCOPES:
        method, path = TOOL_ROUTES[name]
        concrete = path.replace("{", "x_").replace("}", "")
        scope = {"type": "http", "path": concrete, "method": method}
        matches = [r.matches(scope)[0] for r in world.client.app.routes]
        assert Match.FULL in matches, (name, method, path)
    # The canonical validation path answers, not 404/405.
    from test_experiment_validate_api import plan

    answer = world.client.post(
        "/experiments/validate", json={"content": plan()}, headers=world.headers
    )
    assert answer.status_code not in {404, 405}, answer.text
