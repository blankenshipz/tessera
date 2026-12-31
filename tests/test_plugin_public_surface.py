"""Distributions under ``packages/`` use core's public surface only (docs/trading-module-v1.md).

A source scan, so it holds for lazy imports too: no package imports an underscore name (or
module) of core or reads one through a core module alias, and the Trading packages import from
an allow-list of modules. Adding a module to the list is a contract change, not a test fix.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

PACKAGES = Path(__file__).resolve().parents[1] / "packages"
CORE = "tessera_control"
TRADING = ("tessera-trading", "tessera-trading-historicaldata", "tessera-trading-securitymaster")
ALLOWED_MODULES = {
    "campaign_models",
    "connector_kit",
    "dated_rows",
    "execution_api",
    "external_agent_api",
    "fold_input_tail",
    "licensed_labels",
    "migrations",
    "research_api_errors",
    "research_models",
    "research_modules",
    "research_read_cursor",
    "route_access",
    "score_terms",
    "scoring_harness",
    "sealed_windows",
    "store",
    "tool_registry_mcp_table",
    "trading_data_delegation",
    "trading_plugins",
}
# ``store`` is core's own database layer: plugins get its error types, nothing that opens it.
ALLOWED_STORE_NAMES = {"Conflict", "NotFound"}
# The operator diagnostics compare a database with the schema core needs; they never migrate one.
ALLOWED_MIGRATIONS_NAMES = {"LATEST_SCHEMA_VERSION"}


def _core_uses(source: str) -> list[tuple[str, str | None]]:
    """(core module, name or None) for every import of core and attribute read on a core alias."""
    tree = ast.parse(source)
    uses: list[tuple[str, str | None]] = []
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                if item.name.split(".")[0] == CORE:
                    uses.append((item.name.partition(".")[2], None))
                    aliases[item.asname or CORE] = item.name.partition(".")[2]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            head, _, module = node.module.partition(".")
            if head != CORE:
                continue
            for item in node.names:
                uses.append((module, item.name) if module else (item.name, None))
                if not module:
                    aliases[item.asname or item.name] = item.name
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            chain, base = [node.attr], node.value
            while isinstance(base, ast.Attribute):
                chain.append(base.attr)
                base = base.value
            if isinstance(base, ast.Name) and base.id in aliases:
                uses.extend((aliases[base.id], name) for name in chain)
    return uses


def _files(package: Path) -> list[Path]:
    return sorted((package / "src").rglob("*.py"))


def _private(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__")


def test_no_package_uses_a_private_name_of_core():
    scanned, bad = 0, []
    for package in sorted(p for p in PACKAGES.iterdir() if (p / "src").is_dir()):
        for path in _files(package):
            scanned += 1
            for module, name in _core_uses(path.read_text("utf-8")):
                if any(_private(part) for part in (*module.split("."), name or "")):
                    bad.append(f"{path.relative_to(PACKAGES)}: {CORE}.{module}.{name}")
    assert scanned > 20
    assert bad == []


@pytest.mark.parametrize("package", TRADING)
def test_trading_packages_import_only_the_public_modules(package):
    used = {
        (module, name)
        for path in _files(PACKAGES / package)
        for module, name in _core_uses(path.read_text("utf-8"))
    }
    assert used, "the scan found no core import: is it still looking in the right place?"
    assert {module for module, _ in used} <= ALLOWED_MODULES
    migrations = {name for module, name in used if module == "migrations"}
    assert migrations <= ALLOWED_MIGRATIONS_NAMES
    assert {name for module, name in used if module == "store"} <= ALLOWED_STORE_NAMES


@pytest.mark.parametrize(
    "source",
    [
        "from tessera_control.store import _connect",
        "def f():\n    from tessera_control import store\n    return store._connect",
        "import tessera_control.store as s\ns._database_path",
        "import tessera_control.store\ntessera_control.store._connect",
        "from tessera_control import _private",
    ],
)
def test_the_scan_catches_each_way_to_reach_a_private_name(source):
    uses = _core_uses(source)
    assert any(_private(name or "") or _private(module) for module, name in uses)
