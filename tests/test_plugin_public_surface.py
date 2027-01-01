"""Distributions under ``packages/`` use core's public surface only (docs/trading-module-v1.md).

A source scan, so it holds for lazy imports too: no package imports an underscore name (or
module) of core or reads one through a core module alias, and every package imports from an
allow-list of modules. The packages are discovered, never listed, so a new one is checked from
its first commit. Adding a module to the list is a contract change, not a test fix.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

PACKAGES = Path(__file__).resolve().parents[1] / "packages"
CORE = "tessera_control"
# Every directory, whatever its layout: one the scan cannot read fails, it is never skipped.
DISCOVERED = tuple(
    sorted(p.name for p in PACKAGES.iterdir() if p.is_dir() and p.name != "__pycache__")
)
# Discovery must find at least these. This is a check on discovery, not the list of packages.
EXPECTED = {
    "tessera-trading",
    "tessera-trading-historicaldata",
    "tessera-trading-securitymaster",
    "tessera-trading-tournament",
}
ALLOWED_MODULES = {
    "campaign_models",
    "campaign_receipt_reader",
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
    "storage_provider_kit",
    "store",
    "tool_registry_mcp_table",
    "trading_data_delegation",
    "trading_plugins",
}
# ``store`` is core's own database layer: plugins get its error types, nothing that opens it.
ALLOWED_STORE_NAMES = {"Conflict", "NotFound"}
# The operator diagnostics compare a database with the schema core needs; they never migrate one.
ALLOWED_MIGRATIONS_NAMES = {"LATEST_SCHEMA_VERSION"}
# The published receipt contract (docs/campaigns.md): standard library only, opens no database.
ALLOWED_RECEIPT_NAMES = {"ReceiptContractError", "load_receipt"}
# The storage-provider facade (docs/storage-providers.md): these names and no others. It gives a
# provider core's manifest and refusal classes, the local working copy it extends, the shared S3
# signer and error redaction, and the licence answer; nothing that opens the control database.
ALLOWED_STORAGE_KIT_NAMES = {
    "ALGORITHM",
    "EMPTY_SHA256",
    "MAX_PRESIGN_SECONDS",
    "PRESIGN_METHODS",
    "UNSIGNED_PAYLOAD",
    "UNSIGNED_SAFE",
    "LocalDatedDataStorage",
    "SegmentStore",
    "StorageProviderManifest",
    "StorageUnavailable",
    "amz_date",
    "canonical_query",
    "canonical_uri",
    "declared_licence_label",
    "install_httpx_log_filter",
    "presign",
    "sign",
    "signing_key",
    "status_why",
    "xml_body_is_safe",
}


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
    """The package's shipped source. A layout this scan does not cover fails."""
    assert (package / "pyproject.toml").is_file(), f"{package.name} has no pyproject.toml"
    files = sorted((package / "src").rglob("*.py"))
    assert files, f"{package.name} has no Python source under src/"
    stray = [
        str(path.relative_to(package))
        for path in sorted(package.rglob("*.py"))
        if path.relative_to(package).parts[0] not in {"src", "tests"}
    ]
    assert stray == [], f"{package.name} has Python source outside src/ and tests/"
    return files


def _package_uses(package: Path) -> set[tuple[str, str | None]]:
    return {use for path in _files(package) for use in _core_uses(path.read_text("utf-8"))}


def _private(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__")


def test_no_package_uses_a_private_name_of_core():
    scanned, bad = 0, []
    for package in (PACKAGES / name for name in DISCOVERED):
        for path in _files(package):
            scanned += 1
            for module, name in _core_uses(path.read_text("utf-8")):
                if any(_private(part) for part in (*module.split("."), name or "")):
                    bad.append(f"{path.relative_to(PACKAGES)}: {CORE}.{module}.{name}")
    assert scanned > 20
    assert bad == []


def test_discovery_finds_the_packages():
    assert DISCOVERED, "no package found: is the scan still looking in the right place?"
    assert set(DISCOVERED) >= EXPECTED
    # A package may use nothing of core, but these do: the scan must still see it.
    for name in sorted(EXPECTED):
        assert _package_uses(PACKAGES / name), f"the scan found no core import in {name}"


@pytest.mark.parametrize("package", DISCOVERED)
def test_packages_import_only_the_public_modules(package):
    used = _package_uses(PACKAGES / package)
    assert {module for module, _ in used} <= ALLOWED_MODULES
    migrations = {name for module, name in used if module == "migrations"}
    assert migrations <= ALLOWED_MIGRATIONS_NAMES
    assert {name for module, name in used if module == "store"} <= ALLOWED_STORE_NAMES
    receipts = {name for module, name in used if module == "campaign_receipt_reader"}
    assert receipts <= ALLOWED_RECEIPT_NAMES
    # A bare ``import`` of the facade would reach past its names, so that is refused too.
    storage = {name for module, name in used if module == "storage_provider_kit"}
    assert storage <= ALLOWED_STORAGE_KIT_NAMES


def test_the_storage_facade_exports_only_its_listed_names():
    """The facade cannot grow quietly, and it hands out core's own objects, not copies."""
    from tessera_control import (
        dated_data_store,
        s3_errors,
        s3_sigv4,
        segment_store,
        storage_provider_kit,
        storage_providers,
    )

    assert set(storage_provider_kit.__all__) == ALLOWED_STORAGE_KIT_NAMES
    public = {
        name
        for name, value in vars(storage_provider_kit).items()
        if not name.startswith("_") and name != "annotations"
    }
    assert public == ALLOWED_STORAGE_KIT_NAMES
    sources = (storage_providers, dated_data_store, segment_store, s3_errors, s3_sigv4)
    for name in sorted(ALLOWED_STORAGE_KIT_NAMES - {"declared_licence_label"}):
        owners = [module for module in sources if name in vars(module)]
        assert owners, name
        assert getattr(storage_provider_kit, name) is getattr(owners[0], name)


def test_the_storage_facade_asks_core_for_the_licence_label_each_time(monkeypatch):
    from tessera_control import platform_artifacts_storage, storage_provider_kit

    monkeypatch.setattr(
        platform_artifacts_storage, "declared_licence_label", lambda connector_id: "cc0"
    )
    assert storage_provider_kit.declared_licence_label("example") == "cc0"

    def unknown(connector_id):
        raise storage_provider_kit.StorageUnavailable("licensed_connector_unknown")

    monkeypatch.setattr(platform_artifacts_storage, "declared_licence_label", unknown)
    with pytest.raises(storage_provider_kit.StorageUnavailable):
        storage_provider_kit.declared_licence_label("example")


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


@pytest.mark.parametrize(
    "files",
    [
        ("src/example/__init__.py",),
        ("pyproject.toml", "example/__init__.py"),
        ("pyproject.toml", "src/example/data.json"),
        ("pyproject.toml", "src/example/__init__.py", "plugin/example.py"),
    ],
)
def test_a_package_with_an_unexpected_layout_fails(tmp_path, files):
    for name in files:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    with pytest.raises(AssertionError):
        _files(tmp_path)
