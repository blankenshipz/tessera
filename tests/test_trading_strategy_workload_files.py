"""The image recipe of ``workloads/trading-strategy``. Nothing here builds the image."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKLOAD = ROOT / "workloads" / "trading-strategy"
RECIPE = (WORKLOAD / "Dockerfile").read_text("utf-8")
IGNORE = (WORKLOAD / "Dockerfile.dockerignore").read_text("utf-8").splitlines()
LIB = "/tessera/lib/"


def _instructions() -> list[tuple[str, str]]:
    """``(instruction, arguments)`` with comments dropped and continued lines joined."""
    lines = [line for line in RECIPE.splitlines() if not line.startswith("#")]
    joined = re.sub(r"\\\n\s*", "", "\n".join(lines))
    return [tuple(line.split(None, 1)) for line in joined.splitlines() if line.strip()]


def _copies() -> list[tuple[str, str]]:
    return [tuple(rest.split()) for name, rest in _instructions() if name == "COPY"]


def _context() -> set[str]:
    """Files the build context has: the ignore file is ``**`` and then exceptions only."""
    assert IGNORE[0] == "**"
    assert all(line.startswith("!") for line in IGNORE[1:])
    found: set[str] = set()
    for line in IGNORE[1:]:
        matches = list(ROOT.glob(line[1:]))
        assert matches, f"{line} matches nothing"
        found |= {str(path.relative_to(ROOT)) for path in matches if path.is_file()}
    return found


def _pins() -> dict[str, tuple[str, str]]:
    pin = re.compile(r"([a-z0-9-]+)==([0-9.]+) --hash=(sha256:[0-9a-f]{64})")
    lines = (WORKLOAD / "requirements.lock").read_text("utf-8").splitlines()
    matches = [pin.fullmatch(line) for line in lines if not line.startswith("#")]
    assert matches and all(matches)
    return {match[1]: (match[2], match[3]) for match in matches}


@pytest.fixture(scope="module")
def image(tmp_path_factory) -> Path:
    """``/tessera/lib`` as the COPY instructions and the ignore file would fill it."""
    root = tmp_path_factory.mktemp("image")
    context = _context()
    for source, target in _copies():
        if not target.startswith(LIB):
            continue
        for name in context:
            if name == source or name.startswith(source + "/"):
                path = root / (target + name[len(source) :]).removeprefix(LIB)
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / name, path)
    return root


def _python(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", *arguments], capture_output=True, text=True, timeout=120
    )


def test_the_base_is_pinned_by_digest_and_has_no_default() -> None:
    names = [name for name, _ in _instructions()]
    assert [rest for name, rest in _instructions() if name == "FROM"] == [
        "--platform=linux/amd64 ${STRATEGY_PYTHON_BASE}"
    ]
    assert [rest for name, rest in _instructions() if name == "ARG"] == [
        "STRATEGY_PYTHON_BASE",
        "STRATEGY_PYTHON_BASE",
    ]
    first_run = next(rest for name, rest in _instructions() if name == "RUN")
    checked = re.match(
        r"printf '%s' \"\$STRATEGY_PYTHON_BASE\" \| grep -Eq '([^']+)' && ", first_run
    )
    assert checked, "the build checks the base before anything else"
    pattern = re.compile(checked[1])
    digest = "a" * 64
    assert pattern.search(f"docker.io/library/python@sha256:{digest}")
    for bad in ("python:3.12", f"python:3.12@sha256:{digest}", f"python@sha256:{digest[1:]}"):
        assert not pattern.search(bad), bad
    assert names.index("RUN") < names.index("COPY")


def test_the_image_runs_as_a_non_root_user_and_uses_no_network() -> None:
    instructions = _instructions()
    names = [name for name, _ in instructions]
    assert set(names) <= {"ARG", "FROM", "USER", "RUN", "COPY", "WORKDIR", "ENTRYPOINT"}
    assert instructions[-2:] == [
        ("USER", "65532:65532"),
        ("ENTRYPOINT", '["/tessera/bin/run"]'),
    ]
    # The one build step that uses the network installs hashed wheels; nothing after it does.
    networked = re.compile(r"\b(pip|apt|apt-get|curl|wget|git)\b|https?://")
    fetching = [rest for name, rest in instructions if name == "RUN" and networked.search(rest)]
    assert len(fetching) == 1
    for option in ("--require-hashes", "--only-binary=:all:", "--no-deps"):
        assert option in fetching[0]
    for name in ("run", "entry.py"):
        assert not networked.search((WORKLOAD / name).read_text("utf-8"))


def test_everything_copied_exists_and_every_declared_package_is_copied() -> None:
    context = _context()
    for source, _ in _copies():
        assert (ROOT / source).exists(), source
        assert any(name == source or name.startswith(source + "/") for name in context), source
    # Nothing enters the build context that no instruction copies, and none of it is data.
    sources = [source for source, _ in _copies()]
    assert not [n for n in context if not any(n == s or n.startswith(s + "/") for s in sources)]
    assert {Path(name).suffix for name in context} == {".py", ".json", ".lock", ""}

    project = ROOT / "packages" / "tessera-trading-strategy" / "pyproject.toml"
    declared = tomllib.loads(project.read_text("utf-8"))["project"]["dependencies"]
    assert len(declared) == 6
    copied = dict(_copies())
    for name in [*declared, "tessera-trading-strategy"]:
        module = name.replace("-", "_")
        source = f"packages/{name}/src/{module}"
        assert copied[source] == LIB + module
        # Every file of a trading package, so a new data file cannot be left behind.
        files = {
            str(path.relative_to(ROOT))
            for path in (ROOT / source).rglob("*")
            if path.is_file() and "__pycache__" not in path.parts
        }
        assert files <= context, files - context
    assert copied["src/tessera_control"] == LIB + "tessera_control"
    assert copied["src/tessera_stats"] == LIB + "tessera_stats"


def test_the_lock_is_hashed_and_agrees_with_uv_lock() -> None:
    pins = _pins()
    assert {"fastapi", "httpx", "pydantic", "pydantic-core"} <= set(pins)
    packages = {
        package["name"]: package
        for package in tomllib.loads((ROOT / "uv.lock").read_text("utf-8"))["package"]
        if package["name"] in pins
    }
    for name, (version, digest) in pins.items():
        assert packages[name]["version"] == version, name
        (wheel,) = [w["url"] for w in packages[name]["wheels"] if w["hash"] == digest]
        assert wheel.endswith("-none-any.whl") or re.search(
            r"-cp312-cp312-manylinux\w*x86_64[\w.]*\.whl$", wheel
        ), wheel


def test_the_run_script_starts_the_entrypoint() -> None:
    lines = (WORKLOAD / "run").read_text("utf-8").splitlines()
    assert lines[0] == "#!/bin/sh"
    assert [line for line in lines if not line.startswith("#")] == [
        'exec /usr/local/bin/python3 -I /tessera/lib/entry.py "$@"'
    ]
    assert dict(_copies())["workloads/trading-strategy/run"] == "/tessera/bin/run"
    assert dict(_copies())["workloads/trading-strategy/entry.py"] == LIB + "entry.py"


def test_the_copied_tessera_modules_are_enough(image) -> None:
    """Loads all a run can import from the image's layout alone. The test environment has more
    installed than the image, so where each Tessera module came from is checked. Third-party
    modules come from the test environment: the image build is what proves the lock."""
    probe = """
import json, sys
sys.path.insert(0, sys.argv[1])
import entry
import tessera_trading_securitymaster.master
import tessera_trading_securitymaster.policy
import tessera_trading_securitymaster.returns
print(json.dumps({name: getattr(module, "__file__", None) for name, module in
                  sys.modules.items() if name.split(".")[0] not in sys.stdlib_module_names}))
"""
    done = _python("-c", probe, str(image))
    assert done.returncode == 0, done.stderr
    loaded = json.loads(done.stdout)
    ours = {name: file for name, file in loaded.items() if name.startswith("tessera_")}
    assert "tessera_trading_strategy.runner" in ours and "tessera_control.score_terms" in ours
    outside = {n: f for n, f in ours.items() if not f or not f.startswith(str(image) + os.sep)}
    assert not outside, "imported from outside the image"


def test_help_and_a_coded_refusal(image, tmp_path) -> None:
    entry = str(image / "entry.py")
    shown = _python(entry, "--help")
    assert shown.returncode == 0, shown.stderr
    assert "/inputs" in shown.stdout and "/outputs" in shown.stdout

    outputs = tmp_path / "outputs"
    refused = _python(entry, "--inputs", str(tmp_path), "--outputs", str(outputs))
    assert refused.returncode == 2
    assert refused.stderr.startswith("inputs_invalid: ")
    assert refused.stdout == "" and not outputs.exists()
