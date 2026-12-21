"""Read-only audit of the lane's read surfaces (docs/trading-read-surfaces.md).

Every new route is a GET (or the dry-run validation POST), every one refuses a caller with no
credentials, and running every new route and MCP tool against a fresh synthetic instance
leaves the SQLite database byte-for-byte unchanged (a full ``iterdump`` before and after).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.routing import APIRoute
from mcp.server.fastmcp import FastMCP
from tessera_trading_historicaldata._common import trading_scope_problem
from tessera_trading_historicaldata.status_surfaces import (
    ARCHIVE_CONNECTOR_ID,
    PREFIX,
    STATUS_PATH,
    build_router,
    register_status_tools,
)
from test_experiment_validate_api import plan
from test_plan_seals_api import HERE, _clean_modules, _lock_pin, _path, _world  # noqa: F401
from test_trading_historicaldata_status import _archive

from tessera_control import research_modules
from tessera_control.gate_evidence_read_api import router as gate_reads_router
from tessera_control.plan_seals_api import router as plan_seals_router
from tessera_control.research_data_config import write_private
from tessera_control.research_experiment_validate_api import router as validate_router
from tessera_mcp.client import ControlClient
from tessera_mcp.gate_read_tools import GATE_READ_TOOL_SCOPES, register_gate_read_tools

VALIDATE = ("POST", "/experiment-definitions/validate")
ARCHIVE_STATUS = PREFIX + STATUS_PATH
LOCK = "lock_example_missing"
ATTEMPT = "att_example_missing"


@pytest.fixture
def trading(monkeypatch):
    real = research_modules.module_ids
    monkeypatch.setattr(research_modules, "module_ids", lambda: (*real(), "tessera.trading"))


def _new_routes() -> set[tuple[str, str]]:
    routes = [
        *plan_seals_router.routes,
        *validate_router.routes,
        *gate_reads_router.routes,
        *build_router().routes,
    ]
    return {
        (method, route.path)
        for route in routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }


def _calls(env) -> list[tuple[str, str, dict | None]]:
    """One authenticated-shape call per new route (the split reads predate these routes)."""
    return [
        ("GET", _path(env), None),
        ("POST", "/experiment-definitions/validate", {"content": plan()}),
        ("POST", "/experiment-definitions/validate", {"content": plan(title="")}),
        ("GET", "/experiment-schema", None),
        ("GET", "/experiment-schema?namespace=synthetic", None),
        ("GET", ARCHIVE_STATUS, None),
    ]


def _dump(env) -> list[str]:
    with sqlite3.connect(env.state / "tessera.sqlite3") as connection:
        return list(connection.iterdump())


class _Through(ControlClient):
    """A control client sending every request through the TestClient, any status."""

    def __init__(self, http, headers, project_id):
        super().__init__(SimpleNamespace(project_id=project_id, default_project_id=project_id))
        self.http, self.headers, self.sent = http, headers, []

    async def _request(self, method, path, *, body=None, key=None, **_kwargs):
        self.sent.append((method, path.split("?", 1)[0], key))
        return self.http.request(method, path, headers=self.headers, json=body).json()


def _instance(tmp_path):
    env, client, owner = _world(tmp_path)
    _lock_pin(env, HERE)  # setup write, before the "before" dump
    root = _archive(tmp_path)
    config = {
        "data_root": str(tmp_path / "data"),
        "connectors": {ARCHIVE_CONNECTOR_ID: {"settings": {"local_root": str(root)}}},
    }
    write_private(env.state / "research-data.json", json.dumps(config))
    client.app.include_router(build_router())
    return env, client, owner


def test_every_new_route_is_a_read_or_the_validation_post():
    routes = _new_routes()
    assert VALIDATE in routes and ("GET", ARCHIVE_STATUS) in routes
    assert ("GET", "/projects/{project_id}/plan-seals") in routes
    assert ("GET", "/experiment-schema") in routes
    assert {r for r in routes if r[0] != "GET"} == {VALIDATE, ("POST", "/experiments/validate")}
    assert ("GET", "/gate-evidence/split-locks/{lock_id}") in routes


def test_every_new_route_refuses_a_caller_without_credentials(tmp_path, trading):
    env, client, _owner = _instance(tmp_path)
    split_reads = [
        ("GET", f"/gate-evidence/split-locks/{LOCK}", None),
        ("GET", f"/gate-evidence/experiment-attempts/{ATTEMPT}/split-binding", None),
    ]
    for method, path, body in [*_calls(env), *split_reads]:
        answer = client.request(method, path, json=body)
        assert answer.status_code in {401, 403}, (method, path, answer.text)


def test_the_archive_status_route_refuses_no_credentials_before_the_module_gate(
    tmp_path, monkeypatch
):
    """With trading off, an uncredentialed call is still 401/403, not trading_module_disabled."""
    real = research_modules.module_ids
    monkeypatch.setattr(
        research_modules,
        "module_ids",
        lambda: tuple(m for m in real() if m != "tessera.trading"),
    )
    assert trading_scope_problem() is not None
    _env, client, _owner = _instance(tmp_path)
    answer = client.get(ARCHIVE_STATUS)
    assert answer.status_code in {401, 403}, answer.text
    assert "trading_module_disabled" not in answer.text


def test_every_new_route_and_tool_leaves_the_database_unchanged(tmp_path, trading):
    env, client, owner = _instance(tmp_path)
    before = _dump(env)
    assert before

    for method, path, body in _calls(env):
        answer = client.request(method, path, headers=owner, json=body)
        assert answer.status_code == 200, (method, path, answer.text)
    assert client.get(_path(env), headers=owner).json()["state"] == "ok"
    assert client.get(ARCHIVE_STATUS, headers=owner).json()["state"] == "ok"

    tools = _Through(client, owner, env.project["id"])
    calls = {
        "tessera_plan_seals": {},
        "tessera_split_lock": {"lock_id": LOCK},
        "tessera_attempt_split_binding": {"attempt_id": ATTEMPT},
        "tessera_experiment_validate": {"content": plan()},
        "tessera_experiment_schema": {"namespace": "synthetic"},
        "tessera_trading_historicaldata_archive_status": {},
    }

    async def run():
        server = FastMCP("audit")
        register_gate_read_tools(server, tools, frozenset({"experiments:read"}))
        assert register_status_tools(server, tools, frozenset({"data:read"}))
        listed = await server.list_tools()
        assert {t.name for t in listed} == set(calls) == {*GATE_READ_TOOL_SCOPES, *calls}
        for tool in listed:
            assert tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
        for name, arguments in calls.items():
            await server.call_tool(name, arguments)

    asyncio.run(run())
    assert len(tools.sent) == len(calls)
    assert all(key is None for _m, _p, key in tools.sent)  # no idempotency keys
    assert {(m, p) for m, p, _k in tools.sent if m != "GET"} == {VALIDATE}
    assert _dump(env) == before
