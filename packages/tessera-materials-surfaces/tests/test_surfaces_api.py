"""``GET /materials/surfaces/*`` on a real control app over temporary state."""

from __future__ import annotations

import tomllib
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
import surface_samples as samples
from surface_samples import NAMES
from tessera_materials_surfaces import PREFIX, api, cli, mcp_tools

from tessera_control.research_data_config import CONFIG_FILE
from tessera_control.route_access import access_table, unclassified


def test_the_entry_points_load():
    text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text("utf-8")
    groups = tomllib.loads(text)["project"]["entry-points"]
    loaded = {
        group: EntryPoint("materials", items["materials"], group).load()
        for group, items in groups.items()
    }
    assert loaded == {
        "tessera.module.routers": api.build_router,
        "tessera.module.mcp_tools": mcp_tools.register,
        "tessera.module.cli": cli.add_parser,
    }


def test_the_router_has_only_get_routes():
    routes = api.build_router().routes
    assert [route.path for route in routes] == [f"{PREFIX}/{name}" for name in NAMES]
    assert all(route.methods == {"GET"} for route in routes)


def test_each_mounted_route_is_declared_as_a_read(instance):
    table = {key: value for key, value in access_table(instance.app).items() if PREFIX in key[1]}
    assert table == {("GET", f"{PREFIX}/{name}"): "read" for name in NAMES}
    assert not [route for route in unclassified(instance.app) if PREFIX in route[1]]
    for name in NAMES:
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            path = f"{PREFIX}/{name}"
            assert instance.client.request(method, path, headers=instance.owner).status_code == 405


@pytest.mark.parametrize("name", NAMES)
def test_a_route_answers_the_owner(instance, name):
    response = instance.get(name)
    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["surface"] == name and answer["records"]


@pytest.mark.parametrize("name", NAMES)
def test_a_route_refuses_while_the_module_is_off(instance, name):
    instance.enabled = False
    response = instance.get(name)
    assert response.status_code == 409
    body = response.json()
    assert set(body) == {"detail", "code"} and body["code"] == "materials_module_disabled"
    assert instance.get(name, {}).status_code == 401  # a credential is asked for first


@pytest.mark.parametrize("name", NAMES)
def test_the_read_scope_is_cores_decision(instance, monkeypatch, name):
    from tessera_control.store import Forbidden

    asked = []

    def refuse(actor, level):
        asked.append(level)
        raise Forbidden("the credential lacks data:read")

    monkeypatch.setattr(instance.app.state.research_data, "authorize", refuse)
    response = instance.get(name)
    assert (response.status_code, response.json()["code"]) == (403, "forbidden")
    assert asked == ["read"]


def test_pins_come_from_the_locked_plan(instance):
    assert instance.get("cascade-runs").json()["records"][0]["spec_lock"] == "locked"
    instance.plan = None
    assert instance.get("cascade-runs").json()["records"][0]["spec_lock"] == "not_pinned"


def test_an_instance_without_a_data_root_says_so(instance):
    (instance.state / CONFIG_FILE).unlink()
    response = instance.get("structures")
    assert (response.status_code, response.json()["code"]) == (409, "data_not_configured")


def test_reading_everything_changes_neither_the_database_nor_a_file(instance):
    database, files = instance.database_text(), samples.digests(instance.data_root)
    for enabled in (True, False):
        instance.enabled = enabled
        for name in NAMES:
            instance.get(name)
    assert instance.database_text() == database
    assert samples.digests(instance.data_root) == files


def test_an_injected_source_and_gate_replace_the_instances(instance):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from tessera_control.external_agent_api import external_actor

    class Store:
        def authorize(self, _actor, level):
            assert level == "read"

    app = FastAPI()
    app.state.research_data = Store()
    app.dependency_overrides[external_actor] = lambda: {}
    app.include_router(api.build_router(source=lambda _: samples.evidence(), enabled=True))
    answer = TestClient(app).get(f"{PREFIX}/holdout-splits").json()
    assert answer["records"][0]["verdict"] == "disjoint"
