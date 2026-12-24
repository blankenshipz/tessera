"""The vendor layer is an island: nothing that runs today can reach it."""

from __future__ import annotations

import ast
from pathlib import Path

from tessera_control import campaign_providers
from tessera_control.compute_vendors import BUILTIN_VENDOR_MODULES
from tessera_control.migrations import LATEST_SCHEMA_VERSION

SOURCE = Path(campaign_providers.__file__).resolve().parent
VENDOR_MODULES = sorted(SOURCE.glob("compute_vendor*.py"))
# Every module of the layer. A new one is added here on purpose, never by a changed count:
# the campaign provider extends this list by one line.
ALLOWED_VENDOR_MODULES = {
    "compute_vendor_bridge.py",
    "compute_vendor_cli.py",
    "compute_vendor_conformance.py",
    "compute_vendor_errors.py",
    "compute_vendor_fixture.py",
    "compute_vendor_http.py",
    "compute_vendor_lambda.py",
    "compute_vendor_ledger.py",
    "compute_vendor_modal.py",
    "compute_vendor_money.py",
    "compute_vendor_ops.py",
    "compute_vendor_receipts.py",
    "compute_vendor_runpod.py",
    "compute_vendor_secrets.py",
    "compute_vendor_vast.py",
    "compute_vendor_watchdog.py",
    "compute_vendors.py",
}
# The one module outside the layer that may import it: the opt-in campaign provider plugin.
# Nothing else may import that module, so the layer stays unreachable until an operator names it.
VENDOR_PLUGIN = "campaign_provider_vendor"
# The control schema when the layer was added. Other work may raise it; the layer never does.
SCHEMA_WITHOUT_VENDORS = 102


def _imports(path: Path) -> set[tuple[str, str]]:
    """Every ``(module, name)`` imported anywhere in the file, package prefix removed."""
    found = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found |= {(alias.name.removeprefix("tessera_control."), "") for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").removeprefix("tessera_control").lstrip(".")
            found |= {(module or alias.name, alias.name) for alias in node.names}
    return found


def test_the_layer_adds_no_control_schema():
    assert LATEST_SCHEMA_VERSION >= SCHEMA_WITHOUT_VENDORS
    for path in VENDOR_MODULES:
        modules = {module for module, _ in _imports(path)}
        assert not {name for name in modules if "migrations" in name or "schema" in name}, path
    migrations = (SOURCE / "migrations.py").read_text()
    assert "compute_vendor" not in migrations


def test_the_modules_of_the_layer():
    assert {path.name for path in VENDOR_MODULES} == ALLOWED_VENDOR_MODULES


def test_the_built_in_vendors():
    assert set(BUILTIN_VENDOR_MODULES) == {"runpod", "vast", "modal", "lambda"}


def test_no_campaign_provider_was_added():
    assert campaign_providers.BUILTIN_MODULES == (
        "tessera_control.campaign_provider_worker",
        "tessera_control.campaign_provider_salad",
    )
    assert campaign_providers.KNOWN_KINDS == ("worker_grant", "salad_route")
    assert not set(BUILTIN_VENDOR_MODULES) & set(campaign_providers.provider_ids())


def test_nothing_outside_the_layer_imports_it():
    for root in SOURCE.parent.iterdir():
        for path in root.rglob("*.py"):
            if path in VENDOR_MODULES or path == SOURCE / f"{VENDOR_PLUGIN}.py":
                continue
            modules = {module for module, _ in _imports(path)}
            assert not any(name.startswith("compute_vendor") for name in modules), path
            assert VENDOR_PLUGIN not in modules, path


def test_the_layer_takes_two_private_file_helpers_from_salad():
    taken = {
        (module, name)
        for path in VENDOR_MODULES
        for module, name in _imports(path)
        if module.startswith("salad_")
    }
    assert taken == {("salad_live_check", "_private_bytes"), ("salad_workload_jwt", "strict_json")}


def test_only_the_bridge_knows_the_campaign_types():
    users = {
        path.name
        for path in VENDOR_MODULES
        if any(module.startswith("campaign_") for module, _ in _imports(path))
    }
    assert users == {"compute_vendor_bridge.py"}
