"""Content pins cover every file of the package that defines a research module (ADR 0192)."""

from __future__ import annotations

import hashlib
import importlib
import sys

import pytest

from tessera_control.research_modules import content_pins

PACKAGE = "s40_pinned_package"
NAMESPACE = "s40_pinned_namespace"
SINGLE = "s40_pinned_single"
FILES = {
    "__init__.py": "",
    "plugin.py": "class Module:\n    pass\n\n\nINSTANCE = Module()\n",
    "helper.py": "VALUE = 1\n",
    "inner/__init__.py": "",
    "inner/deep.py": "class Deep:\n    pass\n",
    "data/card.json": "{}\n",
}


@pytest.fixture(autouse=True)
def _forget_test_packages():
    yield
    for name in list(sys.modules):
        if name.partition(".")[0] in {PACKAGE, NAMESPACE, SINGLE}:
            sys.modules.pop(name, None)


def _write_package(root):
    for relative, text in FILES.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def package(tmp_path, monkeypatch):
    root = _write_package(tmp_path / PACKAGE)
    monkeypatch.syspath_prepend(str(tmp_path))
    return root


def _expected():
    return {name: hashlib.sha256(text.encode()).hexdigest() for name, text in FILES.items()}


def test_class_instance_and_submodule_targets_pin_the_whole_package(package):
    plugin = importlib.import_module(f"{PACKAGE}.plugin")
    deep = importlib.import_module(f"{PACKAGE}.inner.deep")
    for target in (plugin.Module, plugin.INSTANCE, plugin, deep.Deep, deep.Deep()):
        assert content_pins(target) == _expected()


def test_a_package_module_target_pins_the_same_set(package):
    assert content_pins(importlib.import_module(PACKAGE)) == _expected()


def test_a_subpackage_module_target_still_pins_its_own_directory(package):
    inner = importlib.import_module(f"{PACKAGE}.inner")
    assert set(content_pins(inner)) == {"__init__.py", "deep.py"}


def test_a_sibling_file_change_changes_a_class_targets_pins(package):
    target = importlib.import_module(f"{PACKAGE}.plugin").Module
    before = content_pins(target)
    (package / "helper.py").write_text("VALUE = 2\n", encoding="utf-8")
    after = content_pins(target)
    assert {name for name in after if after[name] != before[name]} == {"helper.py"}


def test_a_regular_package_inside_a_namespace_package_is_the_root(tmp_path, monkeypatch):
    _write_package(tmp_path / NAMESPACE / "vendor")
    other = tmp_path / NAMESPACE / "another_distribution"
    other.mkdir()
    (other / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    plugin = importlib.import_module(f"{NAMESPACE}.vendor.plugin")
    assert content_pins(plugin.Module) == _expected()


def test_a_top_level_single_file_module_pins_only_its_file(tmp_path, monkeypatch):
    source = "class Module:\n    pass\n"
    (tmp_path / f"{SINGLE}.py").write_text(source, encoding="utf-8")
    (tmp_path / "unrelated.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    module = importlib.import_module(SINGLE)
    expected = {f"{SINGLE}.py": hashlib.sha256(source.encode()).hexdigest()}
    for target in (module, module.Module, module.Module()):
        assert content_pins(target) == expected


@pytest.mark.parametrize("name", ["hidden.pyc", "hidden.pyo", "inner/hidden.pyc"])
def test_a_sourceless_bytecode_file_is_refused(package, name):
    (package / name).write_bytes(b"bytecode")
    plugin = importlib.import_module(f"{PACKAGE}.plugin")
    for target in (importlib.import_module(PACKAGE), plugin.Module):
        with pytest.raises(ValueError, match=f"sourceless bytecode file: {name}"):
            content_pins(target)


def test_pycache_and_bytecode_next_to_its_source_are_ignored(package):
    for directory in (package, package / "inner"):
        cache = directory / "__pycache__"
        cache.mkdir(exist_ok=True)
        (cache / "orphan.cpython-311.pyc").write_bytes(b"bytecode")
    (package / "helper.pyc").write_bytes(b"bytecode")
    assert content_pins(importlib.import_module(PACKAGE)) == _expected()


def test_the_trading_package_pin_set_is_its_package_directory():
    from trading_package import TRADING_SRC, trading

    module = trading()
    pins = content_pins(module)
    assert {"__init__.py", "example_experiment.json", "experiment.schema.json"} <= set(pins)
    assert content_pins(module.TradingModuleConfig) == pins
    root = TRADING_SRC / "tessera_trading"
    if module.__file__ == str(root / "__init__.py"):
        assert set(pins) == {
            path.relative_to(root).as_posix()
            for path in root.rglob("*")
            if path.is_file() and "__pycache__" not in path.parts
        }
