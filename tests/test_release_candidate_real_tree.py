"""Candidate selection and gate inventory over this repository itself, not a synthetic tree."""

import json
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dev"))
sys.path.insert(0, str(ROOT / "scripts"))
import build_release_candidate as builder  # noqa: E402
import run_release_candidate_gates as gates  # noqa: E402

CONFIG = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
SETUPTOOLS = CONFIG["tool"]["setuptools"]


@pytest.fixture(scope="module")
def selected():
    return builder.inputs(ROOT)


@pytest.fixture(scope="module")
def inventory():
    return set(gates.source_inventory(ROOT))


def test_every_declared_file_is_a_candidate_input(selected):
    # Expanded here with pathlib, independently of the builder's own reader.
    expected = {
        path.relative_to(ROOT).as_posix()
        for items in SETUPTOOLS["data-files"].values()
        for item in items
        for path in ROOT.glob(item)
    } | {
        f"src/{package}/{item}"
        for package, items in SETUPTOOLS["package-data"].items()
        for item in items
    }
    assert len(expected) > 100
    assert expected <= selected.keys()
    assert expected == builder.declared_files(ROOT)
    builder.require_declared(ROOT, selected)


@pytest.mark.parametrize(
    "name",
    [
        "src/tessera_control/tool_manifest_schema.json",
        "src/tessera_operator/garage-compose.yaml",
        "deploy/worker/dev.tessera.worker.plist",
        "deploy/worker/worker.env.example",
        "deploy/systemd/tessera-health-check@.service",
        "workloads/salad_gpu_smoke/run",
    ],
)
def test_files_the_extension_allowlist_dropped_are_selected(selected, name):
    assert selected[name] == (ROOT / name).read_bytes()


def test_gate_inventory_covers_plugins_workloads_and_build_files(inventory):
    assert {"Makefile", "Dockerfile.egress-proxy", "Dockerfile.image-build"} <= inventory
    for tree in ("packages", "workloads"):
        python = {
            path.relative_to(ROOT).as_posix()
            for path in (ROOT / tree).rglob("*.py")
            if not gates._excluded(path.relative_to(ROOT).parts)
        }
        assert python and python <= inventory
    assert {
        path.relative_to(ROOT).as_posix() for path in ROOT.glob("packages/*/pyproject.toml")
    } <= inventory


def test_gate_inventory_covers_every_candidate_input(selected, inventory):
    assert selected.keys() <= inventory


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "src/tessera_example").mkdir(parents=True)
    (tmp_path / "src/tessera_example/__init__.py").write_text("")
    (tmp_path / "LICENSE").write_text("fixture\n")
    (tmp_path / "README.md").write_text("fixture\n")
    return tmp_path


def declare(root, *, data=(), package=None):
    (root / "pyproject.toml").write_text(
        '[project]\nname = "tessera-example"\nversion = "0.1.0"\n'
        '[tool.setuptools.packages.find]\nwhere = ["src"]\n'
        f'[tool.setuptools.data-files]\n"share/x" = {json.dumps(list(data))}\n'
        "[tool.setuptools.package-data]\n"
        + "".join(f"{json.dumps(k)} = {json.dumps(v)}\n" for k, v in (package or {}).items())
    )


def test_literals_globs_and_package_data_are_read_from_pyproject(tree):
    for name in ("extra/run", "extra/a.cfg", "extra/b.cfg", "extra/undeclared.bin"):
        (tree / name).parent.mkdir(exist_ok=True)
        (tree / name).write_text("x")
    (tree / "src/tessera_example/schema.json").write_text("{}")
    declare(tree, data=["extra/run", "extra/*.cfg", "extra/absent"], package={"*": ["*.json"]})
    declared = {"extra/run", "extra/a.cfg", "extra/b.cfg", "src/tessera_example/schema.json"}
    assert builder.declared_files(tree) == declared
    chosen = builder.inputs(tree)
    assert declared <= chosen.keys()
    assert "extra/undeclared.bin" not in chosen


@pytest.mark.parametrize(
    "name", ["extra/token.json", "extra/client.pem", "release/opencode-observer/extra.json"]
)
def test_declared_but_forbidden_or_closed_file_refuses_the_build(tree, tmp_path, name):
    (tree / name).parent.mkdir(parents=True)
    (tree / name).write_text("SYNTHETIC_NOT_A_SECRET")
    declare(tree, data=[name])
    assert name not in builder.inputs(tree)
    with pytest.raises(ValueError, match="not candidate inputs"):
        builder.build(tree, tmp_path / "out", "0.1.0rc1", 1767225600, development=True)
    assert not (tmp_path / "out").exists()


def test_declared_symlink_and_escaping_pattern_are_rejected(tree):
    (tree / "linked.cfg").symlink_to(tree / "README.md")
    declare(tree, data=["linked.cfg"])
    with pytest.raises(ValueError, match="ordinary"):
        builder.inputs(tree)
    declare(tree, data=["../outside.cfg"])
    with pytest.raises(ValueError, match="escapes"):
        builder.inputs(tree)


def test_unlisted_files_are_reported_and_excluded_names_stay_silent(tree):
    declare(tree)
    for name in ("newtree/module.py", "Dockerfile.new", "docs/with space.md"):
        (tree / name).parent.mkdir(exist_ok=True)
        (tree / name).write_text("x")
    for name in (".env", "newtree/token.json", "newtree/state/run.py", "docs/a b.pem"):
        (tree / name).parent.mkdir(exist_ok=True)
        (tree / name).write_text("SYNTHETIC_NOT_A_SECRET")
    with pytest.raises(gates.GateInputError, match="unlisted_source_files") as caught:
        gates.source_inventory(tree)
    assert caught.value.paths == ["Dockerfile.new", "docs/with space.md", "newtree/module.py"]


def write_all(root, names):
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("SYNTHETIC_NOT_A_SECRET")


def test_web_and_mobile_sources_and_named_dot_files_are_inventoried(tree):
    declare(tree)
    names = {
        "web/login.mjs",
        "web/shims/node-crypto.mjs",
        "mobile/tsconfig.json",
        "mobile/src/app.tsx",
        "mobile/.gitignore",
        "mobile/.env.example",
    }
    write_all(tree, names)
    assert all(gates.source_path(name) == name for name in names)
    paths = gates.source_inventory(tree)
    assert names <= set(paths)
    assert names <= set(gates.manifest(tree, paths)["source_paths"])


def test_web_and_mobile_excluded_names_stay_silent(tree):
    declare(tree)
    before = gates.source_inventory(tree)
    names = [
        ".env",
        "web/.env",
        "web/.env.example",
        "web/node_modules/a/index.js",
        "web/dist/a.js",
        "mobile/.env",
        "mobile/.env.local",
        "mobile/.env.production",
        "mobile/src/.env.example",
        "mobile/node_modules/a/index.js",
        "mobile/build/a.js",
        "mobile/.venv/a.py",
        "mobile/__pycache__/a.pyc",
    ]
    write_all(tree, names)
    for name in names:
        with pytest.raises(gates.GateInputError, match="excluded_source_path"):
            gates.source_path(name)
    assert gates.source_inventory(tree) == before


def test_other_web_and_mobile_dot_names_are_unlisted(tree):
    declare(tree)
    names = [
        "mobile/.expo/state.json",
        "mobile/.secret",
        "mobile/src/.gitignore",
        "web/.gitignore",
        "web/.hidden",
    ]
    write_all(tree, names)
    for name in names:
        with pytest.raises(gates.GateInputError, match="unlisted_source_root"):
            gates.source_path(name)
    with pytest.raises(gates.UnlistedSourceError) as caught:
        gates.source_inventory(tree)
    assert caught.value.paths == names


def test_gate_command_names_the_unlisted_files(tree, tmp_path_factory, capsys):
    declare(tree)
    manifest = tmp_path_factory.mktemp("gate") / "manifest.json"
    manifest.write_text(json.dumps(gates.manifest(tree, gates.source_inventory(tree))))
    (tree / "Dockerfile.new").write_text("FROM scratch\n")
    assert gates.main(["--root", str(tree), "--manifest", str(manifest)]) == 2
    assert json.loads(capsys.readouterr().out) == {
        "status": "blocked",
        "category": "unlisted_source_files",
        "count": 1,
        "paths": ["Dockerfile.new"],
    }
