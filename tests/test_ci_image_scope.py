"""CI lints, tests and packages the whole tree, including packages/. No Docker is run."""

import json
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dev"))
import check_plugin_distributions as plugins  # noqa: E402

PATTERNS = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()


def _regex(pattern):
    parts = re.split(r"(\*\*/|\*\*|\*)", pattern.rstrip("/"))
    wild = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*"}
    # A pattern that names a directory also covers everything below it.
    return re.compile("".join(wild.get(part, re.escape(part)) for part in parts) + "(?:/.*)?")


RULES = [(not item.startswith("!"), _regex(item.removeprefix("!"))) for item in PATTERNS]


def in_image(path):
    """Docker's rule: the last matching pattern decides."""
    ignored = False
    for excludes, regex in RULES:
        if regex.fullmatch(path):
            ignored = excludes
    return not ignored


def test_context_admits_plugins_workloads_and_build_files():
    assert PATTERNS[0] == "**"
    for name in ("Dockerfile.egress-proxy", "Dockerfile.image-build", "Makefile"):
        assert (ROOT / name).is_file() and in_image(name)
    for tree in ("packages", "workloads"):
        files = [
            path.relative_to(ROOT).as_posix()
            for path in (ROOT / tree).rglob("*")
            if path.is_file() and path.suffix in {".py", ".toml", ".json", ".md", ".lock"}
        ]
        kept = [name for name in files if not re.search(r"\.egg-info/|/(build|dist|\.venv)/", name)]
        assert kept and all(map(in_image, kept))


@pytest.mark.parametrize(
    "path",
    [
        "desktop/index.html",
        "desktop/EXECUTION.md",
        "desktop/style.css",
        "desktop/appearance.js",
        "desktop/renderer.mjs",
        "web/login.html",
        "web/login.mjs",
        "web/mobile.css",
        "web/shims/node-crypto.mjs",
        "web/icons/icon-192.png",
        "web/proxy-allowlist.json",
        "web/manifest.webmanifest",
    ],
)
def test_context_admits_the_files_the_web_server_serves(path):
    # By name, not by globbing the tree: web/ may land in a later merge.
    assert in_image(path)


@pytest.mark.parametrize(
    "path",
    [
        ".git/config",
        ".tessera/owner.header",
        ".venv/bin/python",
        "node_modules/a/index.js",
        "packages/a/src/a/__pycache__/a.cpython-311.pyc",
        "packages/a/.venv/bin/python",
        "packages/a/node_modules/b.js",
        "packages/a/build/lib/a.py",
        "packages/a/dist/a.whl",
        "packages/a/src/a.egg-info/PKG-INFO",
        "packages/a/.env",
        "workloads/a/__pycache__/a.pyc",
        "workloads/a/.env.local",
        "web/node_modules/a/index.js",
        "web/.venv/bin/python",
        "web/build/a.js",
        "web/dist/a.js",
        "web/.env",
        "web/.env.local",
        "web/shims/.env",
        "desktop/node_modules/a/index.js",
        "desktop/test/node_modules/a/index.js",
        "desktop/build/a.js",
        "desktop/dist/a.js",
        "desktop/.env",
        "desktop/.env.local",
    ],
)
def test_context_still_excludes_state_and_generated_files(path):
    assert not in_image(path)


def test_ci_has_a_read_only_plugin_distribution_job():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["plugin-distributions"]
    assert "permissions" not in job
    assert job["steps"][0]["uses"] == "actions/checkout@v4"
    commands = [step.get("run", "") for step in job["steps"]]
    assert any(line.endswith("python dev/check_plugin_distributions.py") for line in commands)


def project(root, name, *, entry="tessera_new:VALUE", module="VALUE = 1\n"):
    package = name.replace("-", "_")
    path = root / "packages" / name
    (path / "src" / package).mkdir(parents=True)
    (path / "src" / package / "__init__.py").write_text(module)
    (path / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools>=77,<82"]\n'
        'build-backend = "setuptools.build_meta"\n'
        f'[project]\nname = "{name}"\nversion = "0.2.0"\n'
        f'[project.entry-points."tessera.test"]\nvalue = "{entry}"\n'
        f'[tool.setuptools.packages.find]\nwhere = ["src"]\ninclude = ["{package}"]\n'
        "namespaces = false\n"
    )
    return path


def check(root, tmp_path, capsys):
    dependencies = tmp_path / "no-dependencies"
    dependencies.mkdir()
    code = plugins.main(["--root", str(root), "--dependencies", str(dependencies)])
    return code, json.loads(capsys.readouterr().out)


def test_every_project_is_discovered_by_glob(tmp_path):
    expected = {path.parent for path in ROOT.glob("packages/*/pyproject.toml")}
    assert expected and set(plugins.discover(ROOT)) == expected
    added = project(tmp_path, "tessera-new")
    (tmp_path / "packages/notes").mkdir()
    assert plugins.discover(tmp_path) == [added]


def test_new_distribution_is_built_installed_and_loaded(tmp_path, capsys):
    path = project(tmp_path, "tessera-new")
    code, report = check(tmp_path, tmp_path, capsys)
    assert code == 0 and report["status"] == "passed"
    (row,) = report["distributions"]
    assert row["name"] == "tessera-new" and row["version"] == "0.2.0"
    assert row["entry_points"] == ["tessera.test:value"]
    # The checkout itself gains no build or egg-info directory.
    assert {item.name for item in path.iterdir()} == {"src", "pyproject.toml"}
    assert {item.name for item in (path / "src").iterdir()} == {"tessera_new"}


def test_one_broken_distribution_fails_the_check_without_hiding_others(tmp_path, capsys):
    project(tmp_path, "tessera-new")
    project(tmp_path, "tessera-stale", entry="tessera_stale:Renamed")
    dropped = project(tmp_path, "tessera-dropped", entry="tessera_dropped:VALUE")
    (dropped / "src/tessera_dropped/sub").mkdir()
    (dropped / "src/tessera_dropped/sub/__init__.py").write_text("")
    (tmp_path / "packages/tessera-invalid").mkdir()
    (tmp_path / "packages/tessera-invalid/pyproject.toml").write_text("not toml")
    code, report = check(tmp_path, tmp_path, capsys)
    assert code == 1 and report["status"] == "failed"
    rows = {
        row["project"].removeprefix("packages/tessera-"): row for row in report["distributions"]
    }
    assert {name for name, row in rows.items() if row["status"] == "passed"} == {"new"}
    assert "does not load" in rows["stale"]["error"]
    assert "tessera_dropped/sub/__init__.py" in rows["dropped"]["error"]
    assert "TOMLDecodeError" in rows["invalid"]["error"]


def test_finding_no_distribution_is_a_failure(tmp_path, capsys):
    code, report = check(tmp_path, tmp_path, capsys)
    assert code == 1 and report["count"] == 0
