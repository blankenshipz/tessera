"""Core with Trading absent (Trading is an optional, separately installed module).

Runs in a fresh interpreter whose import system refuses every optional distribution
(``tessera_trading*``, the EDGAR, FRED and Tiingo connectors, the R2 provider) and whose path
holds only core's ``src``: core must create and migrate its database, build the app, the MCP
server and the CLI, find no Trading route, tool, command or connector, and never import a
Trading package.
A static check pins that nothing in core's source imports one.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OPTIONAL = (
    "tessera_trading",
    "tessera_connector_edgar",
    "tessera_connector_fred",
    "tessera_connector_tiingo",
)
# Imported by other packages or run as a viewer: these deliberately register nothing with core.
LIBRARY_PACKAGES = {
    "tessera-materials-cascades",
    "tessera-materials-lab",
    "tessera-materials-structures",
    "tessera-robotics-datasets",
    "tessera-robotics-eval",
    "tessera-robotics-rl",
    "tessera-trading-descriptors",
    "tessera-trading-events",
    "tessera-trading-marketmodel",
    "tessera-trading-marketstate",
    "tessera-worldsim-eval",
    "tessera-worldsim-scenes",
    "tessera-worldsim-surfaces",
}

PROBE = r"""
import asyncio, json, sys, tempfile
from pathlib import Path

class Block:
    def find_spec(self, name, path=None, target=None):
        if name.startswith(("tessera_trading", "tessera_connector_edgar",
                            "tessera_connector_fred", "tessera_connector_tiingo",
                            "tessera_storage_cloudflare_r2")):
            raise ModuleNotFoundError("No module named " + repr(name))

sys.meta_path.insert(0, Block())
import httpx

from tessera_control import cli, research_modules, trading_plugins
from tessera_control.api import create_app
from tessera_control.migrations import LATEST_SCHEMA_VERSION, migrate_database
from tessera_control.research_data_commands import available_connectors
from tessera_control.store import _connect, initialize_state
from tessera_mcp.client import ControlClient
from tessera_mcp.config import Config
from tessera_mcp.data_tools import DATA_TOOL_SCOPES
from tessera_mcp.server import create_server

out = {}
base = Path(tempfile.mkdtemp())
state = base / "state"
database, _header = initialize_state(state)
out["migrated_to"] = migrate_database(database, _connect)
out["latest"] = LATEST_SCHEMA_VERSION
connection = _connect(database)
out["module_rows"] = connection.execute("SELECT COUNT(*) FROM research_module_state").fetchone()[0]
out["proposal_rows"] = connection.execute(
    "SELECT COUNT(*) FROM research_module_proposals").fetchone()[0]
connection.close()
out["registered"] = list(research_modules.configure_modules(database_path=database))
out["module_ids"] = list(research_modules.module_ids())
app = create_app(state)
paths = list(app.openapi()["paths"])
out["trading_routes"] = [p for p in paths if "trading" in p]
out["module_routes"] = [p for p in paths if p.startswith("/modules")]
out["plugin_report"] = trading_plugins.trading_plugin_report()
out["trading_connectors"] = trading_plugins.trading_connectors()
out["connector_ids"] = sorted(cid for cid, _c, _e in available_connectors())
try:
    cli.parser().parse_args(["trading", "secmaster", "status"])
    out["trading_command"] = True
except SystemExit:
    out["trading_command"] = False
out["modules_command"] = cli.parser().parse_args(["modules", "list", "--owner-header", "x"]).command
token = base / "agent.token"
token.write_text("synthetic-mcp-token-" + "x" * 30)
token.chmod(0o600)
control = ControlClient(
    Config("http://127.0.0.1:8765", token, "project_x", "planner.local"),
    httpx.ASGITransport(app=app),
)
server = create_server(control, data_actions=frozenset(DATA_TOOL_SCOPES.values()))
names = {t.name for t in asyncio.run(server.list_tools())}
out["trading_tools"] = sorted(n for n in names if "trading" in n or "secmaster" in n)
out["data_tools"] = len([n for n in names if n.startswith("tessera_data_")])
out["imported"] = sorted(m for m in sys.modules if m.startswith(
    ("tessera_trading", "tessera_connector_", "tessera_storage_cloudflare")))
print(json.dumps(out))
"""


def test_core_installs_migrates_and_starts_with_every_optional_package_absent():
    result = subprocess.run(
        [sys.executable, "-c", PROBE],
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin", "HOME": "/nonexistent"},
        timeout=240,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["migrated_to"] == out["latest"]
    # The module tables are core's and stay empty: nothing is enabled.
    assert out["module_rows"] == 0 and out["proposal_rows"] == 0
    assert out["registered"] == [] and out["module_ids"] == []
    assert out["module_routes"], "the generic research-module routes are core's"
    assert out["trading_routes"] == []
    assert out["plugin_report"] == [] and out["trading_connectors"] == []
    assert not any("trading" in cid or "secmaster" in cid for cid in out["connector_ids"])
    assert out["trading_command"] is False and out["modules_command"] == "modules"
    assert out["trading_tools"] == [] and out["data_tools"] > 0
    assert out["imported"] == []


def test_nothing_in_core_imports_an_optional_distribution():
    pattern = re.compile(
        r"^\s*(?:from|import)\s+(tessera_trading\w*|tessera_connector_\w+|tessera_storage_\w+)\b",
        re.MULTILINE,
    )
    offenders = {}
    for path in (ROOT / "src").rglob("*.py"):
        found = pattern.findall(path.read_text(encoding="utf-8"))
        if found:
            offenders[str(path.relative_to(ROOT))] = found
    assert offenders == {}


def test_core_does_not_declare_an_optional_distribution_as_a_dependency():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for name in ("tessera-trading", "tessera-connector", "tessera-storage"):
        assert name not in text, name


def test_every_optional_distribution_is_a_separate_package_with_its_own_entry_points():
    packages = sorted((ROOT / "packages").iterdir())
    names = {p.name for p in packages}
    assert names >= {"tessera-trading", "tessera-trading-securitymaster"} | LIBRARY_PACKAGES
    for package in packages:
        project = tomllib.loads((package / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        assert project["name"] == package.name
        entry_points = project.get("entry-points", {})
        if package.name in LIBRARY_PACKAGES:
            assert entry_points == {}, f"{package.name} registers entry points: drop its exemption"
        else:
            assert entry_points, f"{package.name} registers no entry points"
