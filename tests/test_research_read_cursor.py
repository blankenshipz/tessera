"""one typed experiments list, and reads pinned by ``as_of_cursor``."""

from __future__ import annotations

import asyncio

from test_goal_to_decision import _design
from test_research_experiments import _created, _lock, _post, _world, content

from tessera_control.research_experiment_api import AllExperimentsOut, ExperimentDetailOut


def _run(client, env, headers):
    created = _post(client, f"/projects/{env.project['id']}/experiments", _design(), headers, "r1")
    assert created.status_code == 201, created.text
    return created.json()


def test_type_all_is_one_typed_list_of_runs_plans_and_gates(tmp_path):
    env, client, owner, human = _world(tmp_path)
    run = _run(client, env, human)
    plan = _created(client, human, "p1")
    gate = _created(client, human, "g1", kind="gate")
    listed = client.get(f"/experiments?type=all&project_id={env.project['id']}", headers=human)
    assert listed.status_code == 200, listed.text
    body = AllExperimentsOut.model_validate(listed.json())
    assert [(item.type, item.id) for item in body.experiments] == [
        ("run", run["id"]),
        ("plan", plan["id"]),
        ("gate", gate["id"]),
    ]
    assert body.cursor.startswith("rev_")
    # Without project_id, type=all lists plan and gate only.
    plans_only = client.get("/experiments?type=all", headers=human).json()["experiments"]
    assert [item["type"] for item in plans_only] == ["plan", "gate"]
    # type=run stays byte-identical to the project route; its cursor is a header.
    project = client.get(f"/projects/{env.project['id']}/experiments", headers=human)
    typed = client.get(f"/experiments?type=run&project_id={env.project['id']}", headers=human)
    assert typed.content == project.content
    assert typed.headers["X-Tessera-Cursor"] == body.cursor


def test_a_pinned_read_returns_the_same_bytes_or_cursor_moved(tmp_path):
    env, client, owner, human = _world(tmp_path)
    plan = _created(client, human, "p1")
    path = f"/experiments/{plan['id']}"
    first = client.get(path, headers=human)
    cursor = first.json()["cursor"]
    ExperimentDetailOut.model_validate(first.json())
    again = client.get(f"{path}?as_of_cursor={cursor}", headers=human)
    assert again.status_code == 200 and again.content == first.content
    version = client.get(f"/experiments/versions/{plan['version']['id']}", headers=human)
    listed = client.get(f"/experiments?type=plan&as_of_cursor={cursor}", headers=human)
    assert version.json()["cursor"] == listed.json()["cursor"] == cursor  # one domain cursor
    assert _lock(client, plan["version"], owner, "l1").status_code == 200
    moved = client.get(f"{path}?as_of_cursor={cursor}", headers=human)
    assert (moved.status_code, moved.json()["code"]) == (409, "cursor_moved")
    fresh = client.get(path, headers=human).json()
    assert fresh["cursor"] != cursor and fresh["state"] == "locked"
    assert client.get(f"{path}?as_of_cursor=nope", headers=human).status_code == 422
    # Unrelated writes elsewhere in the domain also move it (one snapshot per domain).
    _post(client, "/experiments", {"content": content(title="Other")}, human, "p2")
    assert client.get(path, headers=human).json()["cursor"] != fresh["cursor"]


def test_the_mcp_list_tool_reads_every_type_in_one_call():
    from types import SimpleNamespace

    from tessera_mcp.client import ControlClient

    calls = []

    class Recorder(ControlClient):
        async def _request(self, method, path, **_kwargs):
            calls.append((method, path))
            return {"experiments": [], "cursor": "rev_" + "0" * 32}

    client = Recorder(SimpleNamespace(project_id="proj_1"))
    asyncio.run(client.list_experiments())
    asyncio.run(client.list_experiments(type="plan", as_of_cursor="rev_" + "1" * 32))
    asyncio.run(client.experiment_status("rexp_x", as_of_cursor="rev_" + "2" * 32))
    assert calls == [
        ("GET", "/experiments?type=all&project_id=proj_1"),
        ("GET", "/experiments?type=plan&as_of_cursor=rev_" + "1" * 32),
        ("GET", "/experiments/rexp_x?as_of_cursor=rev_" + "2" * 32),
    ]
