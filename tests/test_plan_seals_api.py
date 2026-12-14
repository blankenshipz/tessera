"""Read-only plan seals route, MCP tool and CLI verb (synthetic module, placeholder digests)."""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP
from synthetic_module_fixture import insert_locked_synthetic_plan, install_synthetic, synthetic

from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.research_modules import reset_modules
from tessera_mcp.gate_read_tools import GATE_READ_TOOL_SCOPES, register_gate_read_tools

HERE = {"snapshot_id": "snap_example_here", "digest": "a" * 64}
THERE = {"snapshot_id": "snap_example_there", "digest": "b" * 64}
OTHER_PROJECT = "proj_example_other"


@pytest.fixture(autouse=True)
def _clean_modules(monkeypatch):
    reset_modules()
    reset_metric_categories()
    install_synthetic(monkeypatch)
    yield
    reset_modules()
    reset_metric_categories()


def _world(tmp_path):
    env = Env(tmp_path)
    client = TestClient(create_app(env.state), raise_server_exceptions=False)
    name, value = (env.state / "owner.header").read_text().strip().split(": ", 1)
    owner = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
    database = env.state / "tessera.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            "INSERT INTO projects (id, org_id, name, created_at) VALUES (?, 'org_local', 'o', 't')",
            (OTHER_PROJECT,),
        )
        for pin, project_id in ((HERE, env.project["id"]), (THERE, OTHER_PROJECT)):
            connection.execute(
                "INSERT INTO source_snapshots (id,project_id,digest,manifest_json,created_at,"
                "actor_principal_id) VALUES (?,?,?,'{}','t',(SELECT id FROM principals LIMIT 1))",
                (pin["snapshot_id"], project_id, pin["digest"]),
            )
    return env, client, owner


def _lock_pin(env, pin) -> str:
    holdout = dict(synthetic().example_experiment()["sealed_holdout"]) | {"snapshot": pin}
    ref = insert_locked_synthetic_plan(env.state / "tessera.sqlite3", sealed_holdout=holdout)
    return ref.split("@", 1)[0]


def _agent(env, scopes, name):
    env.agent(scopes, name=name)
    return {
        "Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }


def _path(env):
    return f"/projects/{env.project['id']}/plan-seals"


def _events(env) -> int:
    return env.query("SELECT COUNT(*) AS n FROM events")[0]["n"]


def test_lists_the_projects_seals_with_plan_version(tmp_path):
    env, client, owner = _world(tmp_path)
    experiment_id = _lock_pin(env, HERE)
    before = _events(env)
    response = client.get(_path(env), headers=owner)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "project_id": env.project["id"],
        "state": "ok",
        "seals": [
            {
                "name": "sealed_holdout",
                "snapshot_id": HERE["snapshot_id"],
                "digest": HERE["digest"],
                "experiment_id": experiment_id,
                "version": 1,
                "module_id": "tessera.synthetic",
            }
        ],
        "other_projects_sealed_count": 0,
        "withheld_sealed_count": 0,
        "refusal": None,
        "note": "a plan locked with a seal waiver seals nothing and is not listed",
    }
    assert _events(env) == before


def test_a_locked_plan_that_pins_no_snapshot_is_not_listed_and_the_response_says_so(tmp_path):
    # The synthetic module has no ``seal_waiver`` field; a locked plan with no pinned snapshot
    # is its stand-in for a waived holdout (Trading's hook returns [] for a waiver, pinned in
    # tests/test_trading_lock_requires_seal.py). Such a plan seals nothing.
    env, client, owner = _world(tmp_path)
    holdout = dict(synthetic().example_experiment()["sealed_holdout"])
    holdout.pop("snapshot", None)
    waived = insert_locked_synthetic_plan(env.state / "tessera.sqlite3", sealed_holdout=holdout)
    waived_id = waived.split("@", 1)[0]
    for headers in (owner, _agent(env, ["experiments:read"], "reader")):
        response = client.get(_path(env), headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["state"] == "ok" and body["seals"] == []
        assert body["other_projects_sealed_count"] == 0 and body["withheld_sealed_count"] == 0
        assert body["note"] == "a plan locked with a seal waiver seals nothing and is not listed"
        assert waived_id not in response.text


def test_another_projects_seal_is_counted_not_described(tmp_path):
    env, client, owner = _world(tmp_path)
    here = _lock_pin(env, HERE)
    there = _lock_pin(env, THERE)
    response = client.get(_path(env), headers=owner)
    assert response.status_code == 200, response.text
    body = response.json()
    assert [seal["experiment_id"] for seal in body["seals"]] == [here]
    assert body["other_projects_sealed_count"] == 1
    text = response.text
    for hidden in (there, THERE["snapshot_id"], THERE["digest"], OTHER_PROJECT):
        assert hidden not in text


def test_an_agent_that_may_not_read_the_plan_sees_only_a_count(tmp_path):
    env, client, _owner = _world(tmp_path)
    experiment_id = _lock_pin(env, HERE)
    response = client.get(_path(env), headers=_agent(env, ["experiments:read"], "reader"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["seals"] == [] and body["withheld_sealed_count"] == 1
    assert experiment_id not in response.text and HERE["digest"] not in response.text


def test_unreadable_seals_return_the_state_not_a_500(tmp_path, monkeypatch):
    env, client, owner = _world(tmp_path)
    experiment_id = _lock_pin(env, HERE)

    def broken(extension):
        raise RuntimeError("broken hook")

    monkeypatch.setattr(synthetic(), "plan_sealed_inputs", broken)
    response = client.get(_path(env), headers=owner)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["state"] == "unreadable" and body["seals"] == []
    assert body["refusal"]["code"] == "plan_seal_unreadable"
    assert "tessera.synthetic" in body["refusal"]["detail"]
    assert experiment_id not in response.text


def test_a_non_owner_gets_a_fixed_unreadable_detail(tmp_path, monkeypatch):
    env, client, _owner = _world(tmp_path)
    experiment_id = _lock_pin(env, HERE)

    def broken(extension):
        raise RuntimeError("broken hook")

    monkeypatch.setattr(synthetic(), "plan_sealed_inputs", broken)
    reader = _agent(env, ["experiments:read"], "reader")
    response = client.get(_path(env), headers=reader)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["state"] == "unreadable" and body["seals"] == []
    assert body["note"] == "a plan locked with a seal waiver seals nothing and is not listed"
    assert body["refusal"] == {
        "code": "plan_seal_unreadable",
        "detail": "the plan seals could not be read",
    }
    for hidden in ("tessera.synthetic", "broken hook", experiment_id):
        assert hidden not in response.text


def test_requires_read_scope(tmp_path):
    env, client, _owner = _world(tmp_path)
    _lock_pin(env, HERE)
    assert client.get(_path(env)).status_code == 401
    response = client.get(_path(env), headers=_agent(env, ["campaign:read"], "noscope"))
    assert response.status_code == 403, response.text
    reader = _agent(env, ["experiments:read"], "reader")
    assert client.get(f"/projects/{OTHER_PROJECT}/plan-seals", headers=reader).status_code == 404


def test_the_owner_cli_prints_the_payload(tmp_path, capsys):
    from tessera_control.agent_research_review import LocalTransport
    from tessera_control.cli import parser
    from tessera_control.research_owner_cli import run_research_owner

    env, client, owner = _world(tmp_path)
    experiment_id = _lock_pin(env, HERE)

    class Through(LocalTransport):
        def __call__(self, method, path, body=None, key=None):
            assert method == "GET" and key is None
            response = client.request(method, path, headers=self.request_headers(key))
            return response.status_code, response.json()

    argv = [
        "experiments",
        "plan-seals",
        "--project-id",
        env.project["id"],
        "--owner-header",
        str(env.state / "owner.header"),
    ]
    assert run_research_owner(parser().parse_args(argv), transport_factory=Through) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["state"] == "ok"
    assert [seal["experiment_id"] for seal in printed["seals"]] == [experiment_id]


class _Recorder:
    def __init__(self):
        self.calls = 0

    async def plan_seals(self):
        self.calls += 1
        return {"state": "ok", "seals": []}


def test_the_mcp_tool_is_read_only_and_registered_only_with_its_scope():
    async def names(actions):
        server = FastMCP("test")
        register_gate_read_tools(server, _Recorder(), actions)
        return {tool.name: tool for tool in await server.list_tools()}

    assert asyncio.run(names(frozenset())) == {}
    assert asyncio.run(names(frozenset({"experiments:propose"}))) == {}
    tools = asyncio.run(names(frozenset({"experiments:read"})))
    assert "tessera_plan_seals" in set(tools) == set(GATE_READ_TOOL_SCOPES)
    assert all(tool.annotations.readOnlyHint is True for tool in tools.values())


def test_the_server_registers_the_tool_only_with_experiments_read():
    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.server import create_server

    client = ControlClient(Config("http://127.0.0.1:1", "token", "p", "d"))

    def names(**extra):
        return {t.name for t in asyncio.run(create_server(client, **extra).list_tools())}

    assert "tessera_plan_seals" not in names()
    assert "tessera_plan_seals" not in names(experiment_actions=frozenset({"experiments:propose"}))
    assert "tessera_plan_seals" in names(experiment_actions=frozenset({"experiments:read"}))
