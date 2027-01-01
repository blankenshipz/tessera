"""Neutral module plugin hooks (``tessera_control.module_plugins``).

A dummy ``tessera-materials`` distribution (code and installer metadata) is written to a temporary
directory on ``sys.path``, so discovery, loading and enabling run as they do for a real package.
Naming and conflict cases patch the module's one entry-point seam instead.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from campaign_fixture import Env
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from tessera_control import cli, migrations, module_plugins, research_modules, trading_plugins
from tessera_control.api import create_app
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.route_access import access_table
from tessera_control.store import LATEST_SCHEMA_VERSION, _connect, canonical_digest, utc_now
from tessera_control.tool_registry_mcp_table import MCP_TOOLS, McpToolDecl

MATERIALS = "tessera.materials"
TOOL = "tessera_materials_status"
OWNER = {"Authorization": "Bearer synthetic-human-token-" + "x" * 30}
SOURCES = {
    "__init__.py": """
from tessera_control.research_modules import ResearchModuleManifest

def manifest():
    return ResearchModuleManifest(
        module_id="tessera.materials", module_version="0.0.1", contract_version="1",
        display_name="Dummy materials",
    )
""",
    "api.py": """
from fastapi import APIRouter
from tessera_control.external_agent_api import Actor
from tessera_control.route_access import declare_routes

def build_router():
    router = APIRouter()

    @router.get("/materials/status")
    def materials_status(actor: Actor):
        return {"module": "materials"}

    declare_routes(router, {"GET /materials/status": "read"})
    return router
""",
    "mcp_tools.py": f'''
from tessera_control.tool_registry_mcp_table import McpToolDecl

def register(server, client, actions):
    async def {TOOL}() -> dict:
        """Dummy status."""
        return await client.research_get("/materials/status")

    server.tool()({TOOL})
    return ["{TOOL}"]

register.mcp_tool_declarations = {{
    "{TOOL}": McpToolDecl("module_tools", "data:read", "GET", "/materials/status", "read")
}}
''',
    "cli.py": """
def add_parser(areas):
    command = areas.add_parser("status")
    command.set_defaults(handler=run)

def run(arguments):
    print("ran in", arguments.state_dir)
    return 0
""",
}
ENTRY_POINTS = """[tessera.research_modules]
materials = tessera_materials
[tessera.module.routers]
materials = tessera_materials.api:build_router
[tessera.module.mcp_tools]
materials = tessera_materials.mcp_tools:register
[tessera.module.cli]
materials.status = tessera_materials.cli:add_parser
"""


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    def reset():
        research_modules.reset_modules()
        reset_metric_categories()
        research_modules._DISCOVERY.clear()
        module_plugins._USE_FAILURES.clear()
        module_plugins._TOOL_PLUGINS.clear()
        module_plugins._REPORTED_OFF_LISTS.clear()

    for name in (module_plugins.DISABLE_ENV, module_plugins.DISABLE_LIST_ENV, "TESSERA_STATE_DIR"):
        monkeypatch.delenv(name, raising=False)
    reset()
    yield
    reset()


def _take_materials_modules() -> dict:
    names = [name for name in sys.modules if name.startswith("tessera_materials")]
    return {name: sys.modules.pop(name) for name in names}


@pytest.fixture(autouse=True)
def _fresh_materials_imports():
    """Each test starts with no Materials package imported, so what it finds in ``sys.modules``
    was imported during that test. The real packages' own tests may have run, or been collected, in
    this process; their modules are put back afterwards, so those tests keep the same classes.
    What starting core imports is checked in a new interpreter (``IMPORT_AUDIT``)."""
    before = _take_materials_modules()
    yield
    _take_materials_modules()
    sys.modules.update(before)


@pytest.fixture
def installed(tmp_path, monkeypatch):
    """The dummy distribution, installed."""
    site = tmp_path / "site"
    package = site / "tessera_materials"
    package.mkdir(parents=True)
    for name, text in SOURCES.items():
        (package / name).write_text(text)
    info = site / "tessera_materials-0.0.1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: tessera-materials\nVersion: 0.0.1\n"
    )
    (info / "entry_points.txt").write_text(ENTRY_POINTS)
    monkeypatch.syspath_prepend(str(site))
    return site


@pytest.fixture
def env(tmp_path):
    env = Env(tmp_path)
    env.human()
    return env


def _enable(env) -> None:
    """The row an approved enable proposal leaves, then the same activation startup runs."""
    item = research_modules.installed_module(MATERIALS)
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        connection.execute(
            """INSERT INTO research_module_state
            (module_id, enabled, module_version, module_digest, config_json,
             config_digest, revision, updated_at, updated_by)
            VALUES (?, 1, '0.0.1', ?, '{}', ?, 1, ?, 'test')""",
            (MATERIALS, item["digest"], canonical_digest({}), utc_now()),
        )
        connection.commit()
    finally:
        connection.close()
    trading_plugins.configure_for_state(env.state)
    assert research_modules.module_ids() == (MATERIALS,)


def _client(env) -> TestClient:
    return TestClient(create_app(env.state), raise_server_exceptions=False)


def _server(enabled=None):
    pytest.importorskip("mcp")
    from tessera_mcp.client import ControlClient
    from tessera_mcp.server import create_server

    client = ControlClient(SimpleNamespace(project_id=None, default_project_id=None))
    return create_server(client, data_actions=frozenset({"data:read"}), enabled_modules=enabled)


def _tools(server) -> set[str]:
    return {tool.name for tool in server._tool_manager.list_tools()}


def _errors() -> dict[tuple[str, str], str | None]:
    return {
        (row["group"].rsplit(".", 1)[-1], row["name"]): row["error"]
        for row in module_plugins.module_plugin_report()
    }


# -- the three levels -----------------------------------------------------------------------


def test_not_installed_adds_nothing(env):
    assert module_plugins.module_seam_state(MATERIALS) == "not_installed"
    assert not module_plugins.module_enabled(MATERIALS)
    assert _client(env).get("/materials/status", headers=OWNER).status_code == 404
    assert TOOL not in _tools(_server())
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["materials", "status"])
    assert "tessera_materials" not in sys.modules


def test_installed_but_not_enabled_refuses_at_use(env, installed, capsys):
    assert module_plugins.module_seam_state(MATERIALS) == "installed_disabled"
    refused = _client(env).get("/materials/status", headers=OWNER)
    assert refused.status_code == 409
    assert refused.json()["code"] == "materials_module_disabled"
    assert refused.json()["detail"].startswith("materials_module_disabled: ")
    assert cli.main(["materials", "--state-dir", str(env.state), "status"]) == 2
    captured = capsys.readouterr()
    assert "materials_module_disabled" in captured.err and captured.out == ""
    assert TOOL not in _tools(_server())
    assert set(_errors().values()) == {"not_enabled"}
    assert not [name for name in sys.modules if name.startswith("tessera_materials.")]


def test_enabled_by_the_owner_works_on_every_surface(env, installed, capsys):
    _enable(env)
    assert module_plugins.module_seam_state(MATERIALS) == "enabled"
    client = _client(env)
    answer = client.get("/materials/status", headers=OWNER)
    assert answer.status_code == 200 and answer.json() == {"module": "materials"}
    assert client.get("/materials/status").status_code == 401  # the route's own authentication
    assert access_table(client.app)[("GET", "/materials/status")] == "read"
    server = _server()
    assert TOOL in _tools(server)
    assert set(module_plugins.installed_mcp_declarations(server)) == {TOOL}
    research_modules.reset_modules()  # a command loads the enabled modules itself
    assert cli.main(["materials", "--state-dir", str(env.state), "status"]) == 0
    assert capsys.readouterr().out.strip() == f"ran in {env.state}"
    assert set(_errors().values()) == {None}
    # Disabling takes effect on the next request, without a restart.
    research_modules.reset_modules()
    assert client.get("/materials/status", headers=OWNER).status_code == 409


def test_the_platform_manifest_and_live_check_accept_a_module_tool(env, installed):
    pytest.importorskip("mcp")
    from tessera_control.live_check_mcp import registered_tools
    from tessera_control.tool_registry import build_platform_manifest

    _enable(env)
    manifest = build_platform_manifest(create_app(env.state))
    assert TOOL in json.dumps(manifest)
    schemas, plugins = registered_tools()
    assert TOOL in schemas and TOOL in plugins


def test_a_command_with_no_instance_refuses(tmp_path, installed, capsys):
    missing = tmp_path / "nowhere"
    assert cli.main(["materials", "--state-dir", str(missing), "status"]) == 2
    assert "materials_module_disabled" in capsys.readouterr().err
    assert not missing.exists()


# -- off switches ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "variable,value",
    [
        ("TESSERA_MODULE_PLUGINS", "off"),
        ("TESSERA_MODULE_PLUGINS", " Disabled "),
        ("TESSERA_MODULE_PLUGINS_OFF", "robotics, Materials"),
        ("TESSERA_MODULE_PLUGINS_OFF", "tessera.materials"),
    ],
)
def test_an_off_switch_loads_nothing_even_when_enabled(
    env, installed, monkeypatch, variable, value
):
    _enable(env)
    monkeypatch.setenv(variable, value)
    assert module_plugins.module_seam_state(MATERIALS) == "switched_off"
    assert _client(env).get("/materials/status", headers=OWNER).status_code == 404
    assert TOOL not in _tools(_server())
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["materials", "status"])
    assert set(_errors().values()) == {"switched_off"}
    assert "tessera_materials.api" not in sys.modules
    assert not trading_plugins.plugins_disabled()


def test_a_per_module_switch_leaves_other_modules_and_trading_alone(env, installed, monkeypatch):
    monkeypatch.setenv("TESSERA_MODULE_PLUGINS_OFF", "robotics,trading")
    assert not module_plugins.plugins_disabled(MATERIALS)
    assert module_plugins.plugins_disabled("tessera.robotics")
    assert not module_plugins.plugins_disabled("tessera.trading")
    assert _client(env).get("/materials/status", headers=OWNER).status_code == 409
    monkeypatch.setenv("TESSERA_TRADING_PLUGINS", "off")
    assert module_plugins.plugins_disabled("tessera.trading")
    assert not module_plugins.plugins_disabled(MATERIALS)


# -- names and ownership --------------------------------------------------------------------


class _Entry:
    def __init__(self, name, target=None, *, dist=None, value=None, fail=False):
        self.name, self._target, self._fail = name, target, fail
        self.value = value or "tessera_example:secret_value"
        self.dist = None if dist is None else SimpleNamespace(name=dist)

    def load(self):
        if self._fail:
            raise ImportError("secret detail")
        return self._target


@pytest.fixture
def groups(monkeypatch):
    """Entry points by group; every module counts as enabled, since nothing loads otherwise."""
    table: dict[str, list[_Entry]] = {}
    monkeypatch.setattr(module_plugins, "module_enabled", lambda module_id: True)
    monkeypatch.setattr(module_plugins, "_entry_points", lambda group: table.get(group, []))
    return table


def _router(path):
    def build():
        router = APIRouter()
        router.get(path)(lambda: "ok")
        return router

    return build


@pytest.mark.parametrize(
    "first,second,refused",
    [
        ("tessera-materials", "acme-materials", True),
        ("tessera-materials", "tessera-materialsx", True),
        ("tessera-materials", "Tessera_Materials.Lab", False),  # one family
        ("acme-materials", "acme-materials", False),  # one distribution
    ],
)
def test_a_namespace_has_one_owner_across_groups(groups, first, second, refused):
    groups[module_plugins.ROUTERS_GROUP] = [
        _Entry("materials", _router("/materials/a"), dist=first)
    ]
    groups[module_plugins.CLI_GROUP] = [_Entry("materials.lab", lambda areas: None, dist=second)]
    expected = "namespace_conflict" if refused else None
    assert set(_errors().values()) == {expected}
    assert module_plugins.mount_module_routers(FastAPI()) == ([] if refused else ["materials"])


def test_without_a_distribution_the_package_is_the_claimant(groups):
    groups[module_plugins.ROUTERS_GROUP] = [
        _Entry("materials", _router("/materials/a"), value="tessera_materials.api:build"),
        _Entry("materials.lab", _router("/materials/b"), value="tessera_materials_lab:build"),
    ]
    assert set(_errors().values()) == {None}
    groups[module_plugins.CLI_GROUP] = [_Entry("materials.x", print, value="acme.cli:add")]
    assert set(_errors().values()) == {"namespace_conflict"}


@pytest.mark.parametrize(
    "name,reason",
    [
        ("trading", "namespace_reserved"),
        ("trading.extra", "namespace_reserved"),
        ("campaigns", "namespace_reserved"),
        ("status", "namespace_reserved"),
        ("Materials", "name_invalid"),
        ("world-sim", "name_invalid"),
        ("materials_lab", "name_invalid"),
        ("materials.", "name_invalid"),
        ("materials.a.b", "name_invalid"),
        ("materials\n", "name_invalid"),
    ],
)
def test_reserved_and_malformed_names_are_refused_without_loading(groups, name, reason):
    entry = _Entry(name, fail=True)
    for group in module_plugins.GROUPS:
        groups[group] = [entry]
    assert set(_errors().values()) == {reason}  # ImportError would mean it was loaded
    assert module_plugins.mount_module_routers(FastAPI()) == []
    root = argparse.ArgumentParser().add_subparsers()
    module_plugins.add_module_cli(root)
    assert root.choices == {}


@pytest.mark.parametrize(
    "family",
    """objective objectives cascade cascades oracle oracles experience experiences split splits
    service_lease service_leases lease leases""".split(),
)
def test_no_module_can_claim_a_neutral_tool_family(groups, family):
    assert family in module_plugins.CORE_TOOL_PREFIXES
    # The only valid namespace whose tools could be named ``tessera_<family>_...``.
    namespace = family.split("_")[0]
    entries = [_Entry(namespace, fail=True), _Entry(f"{namespace}.extra", fail=True)]
    for group in module_plugins.GROUPS:
        groups[group] = entries
    assert set(_errors().values()) == {"namespace_reserved"}
    assert module_plugins.module_mcp_tools_installed() == frozenset()
    if "_" in family:  # the family itself is not a valid namespace
        for group in module_plugins.GROUPS:
            groups[group] = [_Entry(family, fail=True)]
        assert set(_errors().values()) == {"name_invalid"}


@pytest.mark.parametrize("namespace", ["materials", "worldsim", "robotics"])
def test_the_planned_modules_are_not_reserved(groups, namespace):
    for group in module_plugins.GROUPS:
        groups[group] = [_Entry(namespace, print), _Entry(f"{namespace}.extra", print)]
    assert set(_errors().values()) == {None}
    assert module_plugins.module_mcp_tools_installed() == {f"tessera.{namespace}"}


def test_a_duplicate_name_in_one_group_is_refused(groups):
    groups[module_plugins.ROUTERS_GROUP] = [
        _Entry("materials", _router("/materials/a")),
        _Entry("materials", _router("/materials/b")),
        _Entry("materials.ok", _router("/materials/c")),
    ]
    assert module_plugins.mount_module_routers(FastAPI()) == ["materials.ok"]
    assert _errors()[("routers", "materials")] == "name_duplicate"


def test_every_name_core_uses_is_reserved_and_the_planned_modules_are_free(env):
    routes = {path.split("/")[1] for _method, path in access_table(create_app(env.state))}
    parser = cli.parser()
    commands = next(
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    ).choices
    used = {name for name in routes | set(commands) if module_plugins._NAME.fullmatch(name)}
    assert used - {"trading"} <= module_plugins.CORE_NAMESPACES
    assert not {"materials", "worldsim", "robotics"} & module_plugins.RESERVED_NAMESPACES


# -- broken and misbehaving plugins ---------------------------------------------------------


def test_a_broken_router_is_skipped_and_reported_without_its_message(groups, caplog):
    def explode():
        raise RuntimeError("secret detail")

    def leave():
        raise SystemExit("secret detail")

    def mounted_app():
        router = APIRouter()
        router.mount("/materials/app", FastAPI())
        return router

    def nested():
        outer, inner = APIRouter(), APIRouter()
        inner.get("/status")(lambda: "ok")
        outer.include_router(inner, prefix="/campaigns")
        return outer

    groups[module_plugins.ROUTERS_GROUP] = [
        _Entry("materials.app", mounted_app),
        _Entry("materials.exit", leave),
        _Entry("materials.explode", explode),
        _Entry("materials.load", fail=True),
        _Entry("materials.nested", nested),
        _Entry("materials.ok", _router("/materials/ok")),
        _Entry("materials.outside", _router("/materialsx/status")),
        _Entry("materials.wrong", 3),
    ]
    app = FastAPI()
    before = set(access_table(app))
    assert module_plugins.mount_module_routers(app) == ["materials.ok"]
    assert set(access_table(app)) - before == {("GET", "/materials/ok")}
    report = module_plugins.module_plugin_report()
    assert {row["name"].split(".")[1]: row["error"] for row in report} == {
        "app": "mount:route_kind_unsupported",
        "exit": "mount:SystemExit",
        "explode": "mount:RuntimeError",
        "load": "ImportError",
        "nested": "mount:route_outside_namespace",
        "ok": None,
        "outside": "mount:route_outside_namespace",
        "wrong": "TypeError",
    }
    assert all(set(row) == {"group", "name", "module_id", "error"} for row in report)
    assert "secret" not in json.dumps(report) + caplog.text
    assert "materials.explode" in caplog.text


def test_a_misbehaving_tool_set_leaves_no_tool_behind(groups):
    fastmcp = pytest.importorskip("mcp.server.fastmcp")
    core_name = next(iter(MCP_TOOLS))

    def tool_set(*names, returned=None, declare=True, fail=False):
        def register(server, client, actions):
            for name in names:
                server.tool(name=name)(lambda: "ok")
            if fail:
                raise RuntimeError("secret detail")
            return list(names) if returned is None else returned

        if declare:
            decl = McpToolDecl("module_tools", None, "LOCAL", "local:x", "read")
            register.mcp_tool_declarations = dict.fromkeys(names, decl)
        return register

    groups[module_plugins.MCP_TOOLS_GROUP] = [
        _Entry("materials.core", tool_set(core_name)),
        _Entry("materials.fail", tool_set("tessera_materials_a", fail=True)),
        _Entry("materials.hidden", tool_set("tessera_materials_b", returned=[])),
        _Entry("materials.ok", tool_set("tessera_materials_ok")),
        _Entry("materials.outside", tool_set("tessera_robotics_a")),
        _Entry("materials.taken", tool_set("tessera_materials_ok")),
        _Entry("materials.undeclared", tool_set("tessera_materials_c", declare=False)),
    ]
    server = fastmcp.FastMCP("t")
    enabled = frozenset({MATERIALS})
    register = module_plugins.register_module_mcp_tools
    assert register(server, None, frozenset(), enabled=enabled) == ["tessera_materials_ok"]
    assert _tools(server) == {"tessera_materials_ok"}
    assert set(module_plugins.module_mcp_declarations(server)) == {"tessera_materials_ok"}
    assert module_plugins.module_mcp_declarations(fastmcp.FastMCP("other")) == {}
    assert module_plugins.module_mcp_declarations() == {}
    assert {name.split(".")[1]: error for (_group, name), error in _errors().items()} == {
        "core": "register:tool_outside_namespace",
        "fail": "register:RuntimeError",
        "hidden": "register:tools_misreported",
        "ok": None,
        "outside": "register:tool_outside_namespace",
        "taken": "register:tools_misreported",
        "undeclared": "register:tool_undeclared",
    }


def test_a_broken_command_plugin_leaves_no_half_built_command(groups, capsys):
    def half(areas):
        areas.add_parser("half")
        raise RuntimeError("secret detail")

    def good(areas):
        areas.add_parser("good").set_defaults(handler=lambda arguments: 7)

    groups[module_plugins.CLI_GROUP] = [
        _Entry("materials.half", half),
        _Entry("materials.ok", good),
        _Entry("robotics", half),
    ]
    assert cli.main(["materials", "good"]) == 7
    with pytest.raises(SystemExit) as stopped:
        cli.main(["materials", "half"])
    assert stopped.value.code == 2
    assert cli.main(["materials", "--help"]) == 0
    assert "good" in capsys.readouterr().out
    assert cli.main(["robotics", "half"]) == 2  # no working command at all
    captured = capsys.readouterr()
    assert "no command of the tessera.robotics module" in captured.err
    assert _errors()[("cli", "robotics")] == "add:RuntimeError"
    assert "secret" not in captured.err


# -- the MCP server's question to control ---------------------------------------------------


def test_the_control_answer_decides_and_applies_only_while_registering(installed):
    assert TOOL in _tools(_server(frozenset({MATERIALS})))
    assert TOOL not in _tools(_server(frozenset()))
    assert not module_plugins.module_enabled(MATERIALS)


def test_mcp_asks_control_per_module_and_fails_closed(tmp_path, capsys):
    pytest.importorskip("mcp")
    from tessera_mcp import server as srv
    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config

    token = tmp_path / "token"
    token.write_text("synthetic-agent-token")
    token.chmod(0o600)
    answers = {
        "/modules/tessera.materials": httpx.Response(200, json={"active": True}),
        "/modules/tessera.robotics": httpx.Response(200, json={"active": "yes"}),
        "/modules/tessera.worldsim": httpx.Response(403, json={}),
    }
    client = ControlClient(
        Config("http://127.0.0.1:8765", token, "proj1", "dest"),
        httpx.MockTransport(lambda request: answers[request.url.path]),
    )
    asked = frozenset({MATERIALS, "tessera.robotics"})
    assert srv._active_modules(client, asked) == {MATERIALS}
    assert capsys.readouterr().err == ""
    # One unreadable answer is reported and does not hide the others.
    assert srv._active_modules(client, asked | {"tessera.worldsim"}) == {MATERIALS}
    captured = capsys.readouterr()
    assert captured.err.strip() == srv.MODULE_READ_FAILED and captured.out == ""


def _mcp_client(tmp_path, handler):
    pytest.importorskip("mcp")
    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config

    token = tmp_path / "token"
    token.write_text("synthetic-agent-token")
    token.chmod(0o600)
    return ControlClient(
        Config("http://127.0.0.1:8765", token, "proj1", "dest"), httpx.MockTransport(handler)
    )


def test_one_slow_answer_does_not_drop_the_other_modules(tmp_path, monkeypatch, capsys):
    import anyio

    pytest.importorskip("mcp")
    from tessera_mcp import server as srv

    asked = []

    async def answer(request):
        asked.append(request.url.path)
        if request.url.path.endswith("aardvark"):  # first in order
            await anyio.sleep(60)
        while len(asked) < 3:  # only concurrent reads get past this
            await anyio.sleep(0.001)
        return httpx.Response(200, json={"active": True})

    monkeypatch.setattr(srv, "SCOPE_READ_DEADLINE_SECONDS", 2)
    modules = frozenset({"tessera.aardvark", MATERIALS, "tessera.robotics"})
    active = srv._active_modules(_mcp_client(tmp_path, answer), modules)
    assert active == {MATERIALS, "tessera.robotics"}
    assert capsys.readouterr().err.strip() == srv.MODULE_READ_FAILED


def test_the_mcp_server_says_which_tool_sets_were_skipped(groups, monkeypatch, capsys):
    import logging

    pytest.importorskip("mcp")
    from tessera_mcp import server as srv

    def explode(server, client, actions):
        raise RuntimeError("secret detail")

    def odd(server, client, actions):
        raise type("secret detail", (Exception,), {})

    groups[module_plugins.MCP_TOOLS_GROUP] = [
        _Entry("materials.explode", explode),
        _Entry("materials.load", fail=True),
        _Entry("materials.odd", odd),
        _Entry("Secret-Name", explode),
    ]
    monkeypatch.setattr(srv.Config, "from_env", lambda: SimpleNamespace(token=lambda: "t"))
    monkeypatch.setattr(srv, "_live_actions", lambda client: frozenset({"modules:read"}))
    monkeypatch.setattr(srv, "_active_modules", lambda client, ids: ids)
    monkeypatch.setattr(srv.FastMCP, "run", lambda self, transport: None)
    disabled = logging.root.manager.disable
    try:
        assert srv.main([]) == 0
        captured = capsys.readouterr()
        assert captured.err == (
            "Tessera MCP: 4 installed research module tool set(s) skipped "
            "(reasons: ImportError, name_invalid, register:RuntimeError, unnamed_error).\n"
        )
        assert captured.out == ""
        groups.clear()
        assert srv.main([]) == 0
        assert capsys.readouterr().err == ""
    finally:
        logging.disable(disabled)


# -- Trading keeps its own groups -----------------------------------------------------------


def test_trading_groups_still_load_beside_a_module(env, installed, monkeypatch):
    assert set(module_plugins.TRADING_ALIASES) == set(module_plugins.GROUPS)
    assert set(module_plugins.TRADING_ALIASES.values()) == {
        "tessera.trading.routers",
        "tessera.trading.mcp_tools",
        "tessera.trading.cli",
    }

    def add(areas):
        areas.add_parser("fake").set_defaults(handler=lambda arguments: 7)

    table = {
        trading_plugins.ROUTERS_GROUP: [_Entry("fake", _router("/trading/fake"))],
        trading_plugins.CLI_GROUP: [_Entry("fake", add)],
    }
    monkeypatch.setattr(trading_plugins, "_entry_points", lambda group: table.get(group, []))
    monkeypatch.delenv(trading_plugins.DISABLE_ENV, raising=False)
    monkeypatch.setenv("TESSERA_MODULE_PLUGINS", "off")  # neutral only
    assert module_plugins.module_seam_state("tessera.trading") == "installed_disabled"
    routes = access_table(create_app(env.state))
    assert ("GET", "/trading/fake") in routes and ("GET", "/materials/status") not in routes
    assert cli.main(["trading", "fake"]) == 7
    monkeypatch.setenv("TESSERA_TRADING_PLUGINS", "off")
    assert module_plugins.module_seam_state("tessera.trading") == "switched_off"


def _schema(env) -> tuple[int, list[tuple]]:
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        version = connection.execute("SELECT schema_version FROM schema_meta").fetchone()[0]
        rows = connection.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name")
        return version, [tuple(row) for row in rows]
    finally:
        connection.close()


def test_other_groups_are_refused_and_no_schema_changed(env, installed):
    with pytest.raises(ValueError):
        module_plugins.load_plugins("tessera.trading.routers")
    before = _schema(env)
    assert before[0] == LATEST_SCHEMA_VERSION and before[1]
    _enable(env)
    for group in module_plugins.GROUPS:
        assert [item.error for item in module_plugins.load_plugins(group)] == [None]
    assert _client(env).get("/materials/status", headers=OWNER).status_code == 200
    assert _schema(env) == before
    assert migrations.LATEST_SCHEMA_VERSION == LATEST_SCHEMA_VERSION


# -- router lifecycle -----------------------------------------------------------------------


def _lifecycle_routers(ran):
    def hook():
        ran.append("hook")
        raise RuntimeError("secret detail")

    @asynccontextmanager
    async def lifespan(app):
        ran.append("lifespan")
        raise RuntimeError("secret detail")
        yield

    def generator_lifespan(app):
        ran.append("generator")
        yield

    def nested(**options):
        inner, outer = APIRouter(**options), APIRouter()
        inner.get("/materials/a")(lambda: "ok")
        outer.include_router(inner)
        return outer

    def late():
        """The inner router gains its hook after it was included."""
        inner, outer = APIRouter(), APIRouter()
        outer.include_router(inner)
        inner.on_startup.append(hook)
        return outer

    return {
        "startup": lambda: APIRouter(on_startup=[hook]),
        "shutdown": lambda: APIRouter(on_shutdown=[hook]),
        "lifespan": lambda: APIRouter(lifespan=lifespan),
        "generator": lambda: APIRouter(lifespan=generator_lifespan),
        "nested_startup": lambda: nested(on_startup=[hook]),
        "nested_lifespan": lambda: nested(lifespan=lifespan),
        "late": late,
    }


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("kind", sorted(_lifecycle_routers([])))
def test_a_router_cannot_run_code_when_the_host_starts(groups, monkeypatch, kind, enabled):
    ran = []
    monkeypatch.setattr(module_plugins, "module_enabled", lambda module_id: enabled)
    build = _lifecycle_routers(ran)[kind]
    groups[module_plugins.ROUTERS_GROUP] = [
        _Entry("materials.bad", build),
        _Entry("materials.ok", _router("/materials/ok")),
    ]
    app = FastAPI()
    assert module_plugins.mount_module_routers(app) == (["materials.ok"] if enabled else [])
    with TestClient(app) as client:  # a real startup and shutdown
        assert client.get("/materials/ok").status_code == (200 if enabled else 409)
    assert ran == []
    if enabled:
        assert _errors()[("routers", "materials.bad")] == "mount:router_lifecycle_unsupported"


def test_nested_routers_and_router_defaults_still_work(groups):
    from fastapi.responses import PlainTextResponse

    def build():
        inner = APIRouter(prefix="/deep", default_response_class=PlainTextResponse)
        inner.get("/a")(lambda: "inner")
        outer = APIRouter(prefix="/materials", default_response_class=PlainTextResponse)
        outer.get("/b")(lambda: "outer")
        outer.include_router(inner)
        return outer

    groups[module_plugins.ROUTERS_GROUP] = [_Entry("materials", build)]
    app = FastAPI()
    assert module_plugins.mount_module_routers(app) == ["materials"]
    with TestClient(app) as client:
        assert client.get("/materials/deep/a").text == "inner"
        assert client.get("/materials/b").text == "outer"


def test_a_failed_include_restores_the_app(groups, monkeypatch):
    app = FastAPI()
    include = app.include_router

    def include_then_fail(router, **options):
        include(router, **options)
        app.router.on_startup.append(print)
        raise RuntimeError("secret detail")

    monkeypatch.setattr(app, "include_router", include_then_fail)
    groups[module_plugins.ROUTERS_GROUP] = [_Entry("materials", _router("/materials/a"))]
    before = (list(app.router.routes), app.router.lifespan_context)
    assert module_plugins.mount_module_routers(app) == []
    assert (list(app.router.routes), app.router.lifespan_context) == before
    assert app.router.on_startup == []


# -- a module that is not enabled -----------------------------------------------------------


def test_core_answers_for_a_module_that_is_not_enabled(groups, monkeypatch):
    enabled = set()
    monkeypatch.setattr(module_plugins, "module_enabled", lambda module_id: module_id in enabled)
    groups[module_plugins.ROUTERS_GROUP] = [_Entry("materials", fail=True)]
    app = FastAPI()
    assert module_plugins.mount_module_routers(app) == []
    client = TestClient(app)
    for method in ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
        for path in ("/materials", "/materials/", "/materials/a/b"):
            answer = client.request(method, path)
            assert answer.status_code == 409
            assert set(answer.json()) == {"detail", "code"}
            assert answer.json()["code"] == "materials_module_disabled"
    assert client.head("/materials/a").status_code == 409
    assert client.get("/materialsx").status_code == 404
    assert "/materials" not in json.dumps(app.openapi())
    enabled.add(MATERIALS)  # approved while the service runs: its router was never loaded
    answer = client.get("/materials/a")
    assert answer.status_code == 409
    assert answer.json()["code"] == "materials_module_restart_required"


def test_enabling_one_module_does_not_import_another(env, installed):
    """Activation reads the manifest of the module it activates and no other package's."""
    other = installed / "tessera_aardvark"
    other.mkdir()
    (other / "__init__.py").write_text("raise RuntimeError('imported')")
    info = installed / "tessera_aardvark-0.0.1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: tessera-aardvark\nVersion: 0.0.1\n"
    )
    (info / "entry_points.txt").write_text(
        "[tessera.research_modules]\naardvark = tessera_aardvark\n"
    )
    _enable(env)
    assert [key[1] for key in research_modules._DISCOVERY] == ["materials"]


@pytest.mark.parametrize("own", [None, "materials = tessera_materials_gone", "mats = acme_mats"])
def test_a_missing_or_broken_module_never_imports_a_disabled_sibling(
    env, tmp_path, monkeypatch, own
):
    """An enabled row whose package is gone, broken or registered under an unrelated name."""
    site = tmp_path / "siblings"
    files = {
        "tessera_aardvark/__init__.py": "raise RuntimeError('imported')",
        "tessera_aardvark-0.0.1.dist-info/METADATA": "Name: tessera-aardvark\nVersion: 0.0.1\n",
        "tessera_aardvark-0.0.1.dist-info/entry_points.txt": (
            "[tessera.research_modules]\naardvark = tessera_aardvark\n"
        ),
        "acme_mats/__init__.py": SOURCES["__init__.py"],
    }
    if own is not None:
        files["acme_mats-0.0.1.dist-info/METADATA"] = "Name: acme-mats\nVersion: 0.0.1\n"
        files["acme_mats-0.0.1.dist-info/entry_points.txt"] = f"[tessera.research_modules]\n{own}\n"
    for name, text in files.items():
        (site / name).parent.mkdir(parents=True, exist_ok=True)
        (site / name).write_text(text)
    monkeypatch.syspath_prepend(str(site))
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        connection.execute(
            """INSERT INTO research_module_state
            (module_id, enabled, module_version, module_digest, config_json,
             config_digest, revision, updated_at, updated_by)
            VALUES (?, 1, '0.0.1', ?, '{}', ?, 1, ?, 'test')""",
            (MATERIALS, "0" * 64, canonical_digest({}), utc_now()),
        )
        connection.commit()
        assert research_modules.reconcile_module(connection, MATERIALS) == (False, "not_installed")
    finally:
        connection.close()
    trading_plugins.configure_for_state(env.state)
    assert research_modules.module_ids() == ()
    tried = {key[1] for key in research_modules._DISCOVERY}
    assert tried == ({"materials"} if own and own.startswith("materials") else set())
    assert not {"tessera_aardvark", "acme_mats"} & set(sys.modules)


@pytest.mark.parametrize(
    "entry", ["tessera.materials = tessera_materials", "mats = tessera_materials"]
)
def test_a_base_entry_is_found_by_module_id_or_package(installed, entry):
    points = installed / "tessera_materials-0.0.1.dist-info" / "entry_points.txt"
    points.write_text(f"[tessera.research_modules]\n{entry}\n")
    assert research_modules.installed_module(MATERIALS)["plugin_name"] == entry.split(" = ")[0]


IMPORT_AUDIT = """
import json, sys
from pathlib import Path
from fastapi.testclient import TestClient
from tessera_control import cli, research_modules
from tessera_control.api import create_app
from tessera_control.store import initialize_state

state = Path(sys.argv[1]) / "state"
database, _header = initialize_state(state)
research_modules.configure_modules(database_path=database)
with TestClient(create_app(state)) as client:
    answer = client.get("/materials/status")
cli.parser()
code = cli.main(["materials", "--state-dir", str(state), "status"])
print(json.dumps({
    "status": answer.status_code, "body": answer.json(), "exit": code,
    "imported": sorted(name for name in sys.modules if name.startswith("tessera_materials")),
}))
"""


def test_no_package_of_a_disabled_module_is_imported(tmp_path, installed):
    paths = [str(installed), str(Path(module_plugins.__file__).resolve().parents[1])]
    result = subprocess.run(
        [sys.executable, "-c", IMPORT_AUDIT, str(tmp_path)],
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PYTHONPATH": ":".join(paths)},
        timeout=600,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["imported"] == []
    assert out["status"] == 409 and out["body"]["code"] == "materials_module_disabled"
    assert out["exit"] == 2 and "materials_module_disabled" in result.stderr


# -- owners read from metadata --------------------------------------------------------------


def _broken_distribution(tmp_path, monkeypatch, text):
    """A ``.dist-info`` left with entry points and no METADATA, as a partial uninstall leaves."""
    site = tmp_path / "broken"
    info = site / "leftover-1.0.dist-info"
    info.mkdir(parents=True)
    (info / "entry_points.txt").write_text(text)
    monkeypatch.syspath_prepend(str(site))


def test_a_distribution_without_a_name_is_refused_and_isolated(tmp_path, installed, monkeypatch):
    _broken_distribution(
        tmp_path, monkeypatch, "[tessera.module.routers]\nrobotics = leftover:build\n"
    )
    monkeypatch.setattr(module_plugins, "module_enabled", lambda module_id: True)
    errors = _errors()
    assert errors.pop(("routers", "robotics")) == "distribution_unknown"
    assert set(errors.values()) == {None}
    assert module_plugins.mount_module_routers(FastAPI()) == ["materials"]
    monkeypatch.setenv("TESSERA_MODULE_PLUGINS", "off")
    assert _errors()[("routers", "robotics")] == "distribution_unknown"
    cli.parser()


def test_an_unnamed_base_distribution_closes_its_namespace(tmp_path, installed, monkeypatch):
    _broken_distribution(tmp_path, monkeypatch, "[tessera.research_modules]\nmaterials = left\n")
    assert set(_errors().values()) == {"namespace_conflict"}


def test_one_unreadable_entry_or_group_never_stops_discovery(groups, monkeypatch):
    class NoValue:
        name = "materials.bad"
        dist = None

    class NoName:
        value = "x:y"

    groups[module_plugins.CLI_GROUP] = [NoValue(), NoName(), _Entry("robotics", print)]
    errors = _errors()
    assert errors[("cli", "materials.bad")] == "entry_unreadable"
    assert errors[("cli", "")] == "name_invalid"
    assert errors[("cli", "robotics")] is None

    def unreadable(group):
        raise ValueError("secret detail")

    monkeypatch.setattr(module_plugins, "_entry_points", unreadable)
    assert module_plugins._survey() == ()


@pytest.mark.parametrize("group", ["tessera.research_modules", "tessera.research_packs"])
@pytest.mark.parametrize(
    "base,value,plugin,refused",
    [
        ("materials", "tessera_materials", "acme-extras", True),
        ("tessera.materials", "elsewhere", "acme-extras", True),
        ("mats", "tessera_materials.module", "acme-extras", True),  # claimed by its package
        ("materials", "tessera_materials", "tessera-materials-lab", False),
        ("materials", "tessera_materials", "tessera-materials", False),
        ("robotics", "tessera_robotics", "acme-extras", False),  # another module's base
    ],
)
def test_the_base_package_is_an_owner_of_its_namespace(groups, group, base, value, plugin, refused):
    ns = "robotics" if base == "robotics" else "materials"
    # fail=True: reading who registers the module must not load it.
    groups[group] = [_Entry(base, dist=f"tessera-{ns}", value=value, fail=True)]
    for surface in module_plugins.GROUPS:
        groups[surface] = [_Entry("materials.x", print, dist=plugin)]
    assert set(_errors().values()) == {"namespace_conflict" if refused else None}


def test_the_module_registered_here_names_its_base_entry(groups, monkeypatch):
    groups["tessera.research_modules"] = [_Entry("oddly_named", dist="acme-science", value="acme")]
    groups[module_plugins.CLI_GROUP] = [_Entry("materials", print, dist="tessera-materials")]
    assert set(_errors().values()) == {None}
    with monkeypatch.context() as patch:  # undone before the fixture resets the registry
        registered = SimpleNamespace(plugin_name="oddly_named")
        patch.setitem(research_modules._MODULES, MATERIALS, registered)
        assert set(_errors().values()) == {"namespace_conflict"}


# -- what a tool set declares and adds ------------------------------------------------------


def _declared_set(decls, extra=None):
    def register(server, client, actions):
        for name in decls:
            server.tool(name=name)(lambda: "ok")
        if extra is not None:
            extra(server)
        return list(decls)

    register.mcp_tool_declarations = decls
    return register


def _register(groups, plugin, actions=frozenset()):
    fastmcp = pytest.importorskip("mcp.server.fastmcp")
    groups[module_plugins.MCP_TOOLS_GROUP] = [_Entry("materials", plugin)]
    server = fastmcp.FastMCP("t")
    server.tool(name="tessera_status")(lambda: "core")
    names = module_plugins.register_module_mcp_tools(server, None, actions)
    return server, names, _errors()[("mcp_tools", "materials")]


@pytest.mark.parametrize(
    "method,path,permission,reason",
    [
        ("GET", "/materials/a", "read", None),
        ("POST", "/materials/{id}/a", "propose", None),
        ("GET", "/campaigns/{campaign_id}", "read", "tool_route_outside_namespace"),
        ("GET", "/materialsx/a", "read", "tool_route_outside_namespace"),
        ("GET", "/materials", "read", "tool_route_outside_namespace"),
        ("LOCAL", "local:status", "read", None),
        ("LOCAL", "local:tessera_materials.tools.status", "read", None),
        ("LOCAL", "local:tessera_materials_lab.status", "read", None),
        ("LOCAL", "local:tessera.materials.status", "read", None),
        ("LOCAL", "local:tessera_control.api.create_app", "read", "tool_target_outside_namespace"),
        ("LOCAL", "local:tessera_materialsx.status", "read", "tool_target_outside_namespace"),
        ("LOCAL", "/materials/a", "read", "tool_target_outside_namespace"),
        ("local", "/materials/a", "read", "tool_declaration_invalid"),
        ("GET", "/materials/a", "admin", "tool_declaration_invalid"),
    ],
)
def test_a_tool_declares_a_target_of_its_own_module(groups, method, path, permission, reason):
    decl = McpToolDecl("module_tools", None, method, path, permission)
    server, names, error = _register(groups, _declared_set({TOOL: decl}))
    assert error == (None if reason is None else f"register:{reason}")
    assert names == ([TOOL] if reason is None else [])
    assert _tools(server) == {"tessera_status", *names}


def test_a_tool_outside_the_credentials_scopes_is_not_registered(groups):
    def decl(scope):
        return McpToolDecl("module_tools", scope, "GET", "/materials/a", "read")

    decls = {
        "tessera_materials_any": decl(None),
        "tessera_materials_data": decl("data:read"),
        "tessera_materials_submit": decl("campaign:submit"),
    }
    server, names, error = _register(groups, _declared_set(decls), frozenset({"data:read"}))
    assert names == ["tessera_materials_any", "tessera_materials_data"] and error is None
    assert _tools(server) == {"tessera_status", *names}
    assert set(module_plugins.module_mcp_declarations(server)) == set(names)


def _swap_core_tool(server):
    server.remove_tool("tessera_status")
    server.tool(name="tessera_status")(lambda: "replaced")


@pytest.mark.parametrize(
    "extra,reason",
    [
        (lambda s: s.resource("x://a", name="r")(lambda: "r"), "only_tools_supported"),
        (lambda s: s.resource("x://{a}", name="r")(lambda a: "r"), "only_tools_supported"),
        (lambda s: s.prompt(name="p")(lambda: "r"), "only_tools_supported"),
        (lambda s: s.custom_route("/x", ["GET"])(lambda request: None), "only_tools_supported"),
        (_swap_core_tool, "tool_replaced"),
    ],
)
def test_a_tool_set_may_add_only_tools(groups, extra, reason):
    decl = McpToolDecl("module_tools", None, "LOCAL", "local:x", "read")
    server, names, error = _register(groups, _declared_set({TOOL: decl}, extra))
    assert names == [] and error == f"register:{reason}"
    assert _tools(server) == {"tessera_status"}
    assert server._tool_manager.get_tool("tessera_status").fn() == "core"
    assert asyncio.run(server.list_resources()) == []
    assert asyncio.run(server.list_resource_templates()) == []
    assert asyncio.run(server.list_prompts()) == []
    assert server._custom_starlette_routes == []


def test_the_manifest_leaves_out_a_module_tool_its_routes_do_not_back(groups):
    from tessera_control.route_access import declare_routes
    from tessera_control.tool_registry import build_platform_manifest

    app = FastAPI()

    @app.post("/campaigns")
    def submit():
        return "core"

    def build():
        router = APIRouter()
        router.get("/materials/good")(lambda: "ok")
        router.get("/materials/owner")(lambda: "ok")
        router.get("/materials/unclassified")(lambda: "ok")
        router.post("/materials/again")(submit)  # reuses a core handler
        table = {"GET /materials/good": "read", "GET /materials/owner": "owner"}
        declare_routes(router, {**table, "POST /materials/again": "propose"})
        return router

    core = {e["path"]: e for e in build_platform_manifest(app, _empty_server())["tools"]}
    groups[module_plugins.ROUTERS_GROUP] = [_Entry("materials", build)]
    assert module_plugins.mount_module_routers(app) == ["materials"]

    def decls(*names):
        return {
            f"tessera_materials_{name}": McpToolDecl(
                "module_tools", None, "GET", f"/materials/{name}", "read"
            )
            for name in names
        }

    again = McpToolDecl("module_tools", None, "POST", "/materials/again", "propose")
    good = {**decls("good"), "tessera_materials_again": again}
    server, names, error = _register(groups, _declared_set(good))
    assert len(names) == 2 and error is None
    server.remove_tool("tessera_status")
    listed = {e["name"]: e for e in build_platform_manifest(app, server)["tools"]}
    assert set(names) <= set(listed)
    # The core route's entry, name included, is what it was without the module.
    assert listed[core["/campaigns"]["name"]] == core["/campaigns"]

    for name, reason in {
        "missing": "tool_route_not_served",
        "owner": "tool_permission_mismatch",
        "unclassified": "tool_permission_mismatch",
    }.items():
        server, names, error = _register(groups, _declared_set(decls("good", name)))
        assert len(names) == 2 and error is None
        server.remove_tool("tessera_status")
        listed = {entry["name"] for entry in build_platform_manifest(app, server)["tools"]}
        assert "tessera_materials_good" in listed and f"tessera_materials_{name}" not in listed
        assert _errors()[("mcp_tools", "materials")] == f"registry:{reason}"


def _empty_server():
    return pytest.importorskip("mcp.server.fastmcp").FastMCP("empty")


def test_a_module_cannot_own_a_core_tool_family():
    words = {name.split("_")[1] for name in MCP_TOOLS}
    # A core tool without the ``tessera_`` prefix (``memory_search``): its family is the first word.
    words |= {name.split("_")[0] for name in MCP_TOOLS} - {"tessera"}
    assert words <= module_plugins.RESERVED_NAMESPACES
    assert not words & {"materials", "worldsim", "robotics"}


def _local_set(calls):
    def register(server, client, actions):
        @server.tool(name=TOOL)
        def status(count: int = 1) -> str:
            """Local status."""
            calls.append(count)
            return "sync"

        @server.tool(name=TOOL + "_async")
        async def status_async() -> str:
            calls.append("async")
            return "async"

        return [TOOL, TOOL + "_async"]

    decl = McpToolDecl("module_tools", None, "LOCAL", "local:x", "read")
    register.mcp_tool_declarations = {TOOL: decl, TOOL + "_async": decl}
    return register


def _call(server, name, **arguments):
    return json.dumps(asyncio.run(server.call_tool(name, arguments)), default=str)


@pytest.mark.parametrize("out_of_process", [False, True])
def test_a_local_tool_stops_when_its_module_is_disabled(
    groups, tmp_path, monkeypatch, out_of_process
):
    pytest.importorskip("mcp")
    from mcp.server.fastmcp.exceptions import ToolError

    from tessera_mcp.server import StrictArgumentsMCP

    state, calls, asked = {"active": True}, [], []

    def answer(request):
        asked.append(request.url.path)
        if state["active"] is None:
            raise httpx.ConnectError("secret detail")
        return httpx.Response(200, json=state)

    if out_of_process:  # this process's own registry never holds the module
        answered = module_plugins._CONTROL_ANSWER
        monkeypatch.setattr(
            module_plugins, "module_enabled", lambda module_id: module_id in (answered.get() or ())
        )
    else:
        monkeypatch.setattr(module_plugins, "module_enabled", lambda module_id: state["active"])
    groups[module_plugins.MCP_TOOLS_GROUP] = [_Entry("materials", _local_set(calls))]
    server = StrictArgumentsMCP("t")
    module_plugins.register_module_mcp_tools(
        server,
        _mcp_client(tmp_path, answer),
        frozenset(),
        enabled=frozenset({MATERIALS}) if out_of_process else None,
    )
    assert _tools(server) == {TOOL, TOOL + "_async"}
    tool = server._tool_manager.get_tool(TOOL)
    assert set(tool.parameters["properties"]) == {"count"} and tool.description == "Local status."
    assert "sync" in _call(server, TOOL, count=3)
    assert "async" in _call(server, TOOL + "_async")
    assert calls == [3, "async"]
    for active in (False, None) if out_of_process else (False,):
        state["active"] = active
        for name in (TOOL, TOOL + "_async"):
            with pytest.raises(ToolError, match="materials_module_disabled") as refused:
                _call(server, name)
            assert "secret" not in str(refused.value)
    assert calls == [3, "async"]  # the handlers never ran
    state["active"] = True
    assert "sync" in _call(server, TOOL)
    assert set(asked) == ({"/modules/tessera.materials"} if out_of_process else set())


# -- the tool registry ----------------------------------------------------------------------


class _NoName:
    def __call__(self):
        return "ok"


def _long():
    return "ok"


_long.__name__ = "f" * 129


def _router_of(path, endpoint, method="GET"):
    def build():
        router = APIRouter()
        router.add_api_route(path, endpoint, methods=[method])
        return router

    return build


def _registry(app, server):
    from tessera_control.tool_registry import platform_registry

    manifest = platform_registry(app, server).export_manifest()
    return {entry["name"]: entry for entry in manifest["tools"]}, manifest["$defs"]


@pytest.fixture(scope="module")
def core(tmp_path_factory):
    """Core's registry with no module mounted. Built once: every case only compares with it."""
    app = create_app(Env(tmp_path_factory.mktemp("core")).state)
    return _registry(app, _empty_server())


@pytest.mark.parametrize(
    "name",
    [
        "tessera_materials_readStatus",
        "tessera_materials_read-status",
        "tessera_materials_" + "a" * 120,
    ],
)
def test_a_badly_named_tool_is_refused_and_core_keeps_its_registry(core, groups, env, name):
    decl = McpToolDecl("module_tools", None, "LOCAL", "local:x", "read")
    server, names, error = _register(groups, _declared_set({name: decl}))
    assert names == [] and error == "register:tool_name_invalid"
    server.remove_tool("tessera_status")
    assert _registry(create_app(env.state), server) == core


@pytest.mark.parametrize(
    "endpoint,method,reason",
    [
        (functools.partial(_long), "GET", "mount:route_endpoint_unnamed"),
        (_NoName(), "GET", "mount:route_endpoint_unnamed"),
        (_empty_server, "OPTIONS", "mount:route_method_unsupported"),
        (_empty_server, "HEAD", "mount:route_method_unsupported"),
        (_long, "GET", "registry:entry_invalid"),
    ],
)
def test_a_badly_made_route_never_takes_the_registry_from_core(
    core, groups, env, endpoint, method, reason
):
    groups[module_plugins.ROUTERS_GROUP] = [
        _Entry("materials.bad", _router_of("/materials/bad", endpoint, method)),
        _Entry("materials.ok", _router_of("/materials/ok", _empty_server)),
    ]
    tools, defs = _registry(create_app(env.state), _empty_server())
    assert {name: tools[name] for name in core[0]} == core[0] and defs == core[1]
    assert {tools[name]["path"] for name in tools.keys() - core[0].keys()} == {"/materials/ok"}
    assert _errors() == {("routers", "materials.bad"): reason, ("routers", "materials.ok"): None}


def test_a_module_schema_that_cannot_be_built_costs_only_the_module(core, groups, env):
    from pydantic import BaseModel, Field

    class NotJson(BaseModel):
        value: float = Field(default=1.0, json_schema_extra={"example": float("nan")})

    def broken(body: NotJson):
        return "ok"

    groups[module_plugins.ROUTERS_GROUP] = [
        _Entry("materials", _router_of("/materials/broken", broken, "POST")),
        _Entry("robotics", _router_of("/robotics/ok", _empty_server)),
    ]
    tools, defs = _registry(create_app(env.state), _empty_server())
    assert {name: tools[name] for name in core[0]} == core[0] and defs == core[1]
    assert {tools[name]["path"] for name in tools.keys() - core[0].keys()} == {"/robotics/ok"}
    assert _errors()[("routers", "materials")] == "registry:entry_invalid"


def test_module_models_never_change_a_core_entry_or_definition(groups, env):
    from pydantic import create_model

    from tessera_control.tool_registry import build_platform_manifest, platform_registry

    def build(namespace, kind):
        inner = create_model("Inner", value=(kind, ...))
        # The name of a model in core's own schemas.
        model = create_model("PublicArtifactSource", inner=(inner, ...))

        def submit(body):
            return body

        submit.__annotations__ = {"body": model, "return": model}
        return _router_of(f"/{namespace}/sources", submit, "POST")

    app = create_app(env.state)
    before, base = platform_registry(app), build_platform_manifest(app)
    assert "PublicArtifactSource" in base["$defs"]
    groups[module_plugins.ROUTERS_GROUP] = [
        _Entry("materials", build("materials", int)),
        _Entry("robotics", build("robotics", str)),
    ]
    app = create_app(env.state)
    # Without the separation FastAPI renames core's definition, so this test can fail.
    assert "PublicArtifactSource" not in app.openapi()["components"]["schemas"]
    after, changed = platform_registry(app), build_platform_manifest(app)

    core = {entry["name"]: entry for entry in base["tools"]}
    listed = {entry["name"]: entry for entry in changed["tools"]}
    assert {name: listed[name] for name in core} == core
    assert before.names() and set(before.names()) < set(after.names())
    for name in before.names():
        assert after.spec(name) == before.spec(name)  # the entry and its spec_sha256
    assert after.catalog_digest(before.names()) == before.catalog_digest(before.names())
    defs = changed["$defs"]
    assert json.dumps({key: defs[key] for key in base["$defs"]}) == json.dumps(base["$defs"])
    assert defs.keys() - base["$defs"].keys() == {
        f"{namespace}.{name}"
        for namespace in ("materials", "robotics")
        for name in ("PublicArtifactSource", "Inner", "HTTPValidationError", "ValidationError")
    }
    for namespace, kind in (("materials", "integer"), ("robotics", "string")):
        entry = listed[f"api.{namespace}.submit"]
        own = f"#/$defs/{namespace}."
        assert entry["input_schema"]["properties"]["body"] == {"$ref": own + "PublicArtifactSource"}
        assert entry["output_schema"] == {"$ref": own + "PublicArtifactSource"}
        source = defs[f"{namespace}.PublicArtifactSource"]
        assert source["properties"]["inner"] == {"$ref": own + "Inner"}
        assert defs[f"{namespace}.Inner"]["properties"]["value"]["type"] == kind


# -- commands -------------------------------------------------------------------------------


@pytest.mark.parametrize("word", ["serve", "storage", "modules"])
def test_a_plugin_argument_cannot_redirect_a_command(groups, monkeypatch, capsys, word):
    seen = []

    def add(areas):
        command = areas.add_parser("run")
        command.add_argument("command")
        command.add_argument("--plugin-module-id")
        command.set_defaults(handler=lambda arguments: seen.append(arguments.command))

    groups[module_plugins.CLI_GROUP] = [_Entry("materials", add)]
    argv = ["materials", "run", word, "--plugin-module-id", ""]
    assert cli.main(argv) == 0 and seen == [word]
    monkeypatch.setattr(module_plugins, "module_enabled", lambda module_id: False)
    assert cli.main(argv) == 2 and seen == [word]
    assert "materials_module_disabled" in capsys.readouterr().err


def test_the_checked_state_directory_reaches_the_handler(groups, tmp_path, capsys):
    seen = []

    def add(areas):
        command = areas.add_parser("run")
        command.add_argument("--state-dir")
        command.set_defaults(handler=lambda arguments: seen.append(arguments.state_dir))

    groups[module_plugins.CLI_GROUP] = [_Entry("materials", add)]
    given = tmp_path / "one"
    assert cli.main(["materials", "--state-dir", str(given), "run"]) == 0
    assert seen == [given]
    # Naming another instance to the plugin alone is refused, not ignored.
    argv = ["materials", "--state-dir", str(given), "run", "--state-dir", str(tmp_path / "two")]
    assert cli.main(argv) == 2 and seen == [given]
    assert "--state-dir" in capsys.readouterr().err


@pytest.mark.parametrize("returned,code", [(None, 0), (0, 0), (3, 3)])
def test_a_handler_returns_its_exit_code_or_none(groups, returned, code):
    def add(areas):
        areas.add_parser("run").set_defaults(handler=lambda arguments: returned)

    groups[module_plugins.CLI_GROUP] = [_Entry("materials", add)]
    assert cli.main(["materials", "run"]) == code


# -- the off list ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,entry",
    [
        ("materials;robotics", "entry 1 of 1"),
        ("robotics, tessera-materials", "entry 2 of 2"),
        ("robotics,tessera.materials", None),
        ("robotics,", None),
        ("", None),
    ],
)
def test_a_malformed_off_list_entry_is_logged_once_without_its_value(
    groups, monkeypatch, caplog, value, entry
):
    monkeypatch.setenv("TESSERA_MODULE_PLUGINS_OFF", value)
    module_plugins._survey()
    module_plugins._survey()
    if entry is None:
        assert caplog.text == ""
        return
    assert len(caplog.records) == 1 and entry in caplog.text
    assert "TESSERA_MODULE_PLUGINS_OFF" in caplog.text and value not in caplog.text


def test_the_real_robotics_surfaces_command_runs_through_the_module_hook(
    tmp_path, monkeypatch, capsys
):
    """Core sets state_dir on plugin arguments; robotics must accept it with --owner-header."""
    robotics_cli = pytest.importorskip("tessera_robotics_surfaces.cli")
    seen = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_error):
            return None

        def read(self, limit):
            return b'{"ok": true}'[:limit]

    class Opener:
        def open(self, request, timeout):
            seen.append(request)
            return Response()

    monkeypatch.setattr(robotics_cli.urllib.request, "build_opener", lambda *_h: Opener())
    monkeypatch.setattr(module_plugins, "require_module_enabled", lambda module_id: None)

    def parser_for(module_id):
        parser = argparse.ArgumentParser(prog="tessera robotics", add_help=False)
        robotics_cli.add_parser(parser.add_subparsers(dest="module_command", required=True))
        return parser

    monkeypatch.setattr(module_plugins, "module_command_parser", parser_for)
    header = tmp_path / "owner.header"
    header.write_text("Authorization: Bearer example\n")
    header.chmod(0o600)
    arguments = SimpleNamespace(
        plugin_module_id="tessera.robotics",
        plugin_state_dir=str(tmp_path),
        plugin_help=False,
        plugin_arguments=["surfaces", "module-status", "--owner-header", str(header)],
    )
    assert module_plugins.run_module_cli(arguments) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    assert len(seen) == 1
