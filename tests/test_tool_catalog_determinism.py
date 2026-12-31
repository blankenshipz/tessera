"""The agent tool catalog is a function of the code alone.

Two clean builds of the agent-view manifest, in different directories and under different
environments, write the same bytes and give the same digests. An operator can therefore compare a
copy with a fresh build, and a digest pinned for one host holds on another.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tessera_agent.agent_supervisor import registry_from_manifest
from tessera_agent.mcp_tool_bridge import catalog_sha256
from tessera_control.tool_registry import RunToolset
from tessera_control.tool_registry_platform import HOSTED_AGENT_FORBIDDEN_TOOLS

ROOT = Path(__file__).resolve().parents[1]
COMMITTED = ROOT / "docs/agent-tools/platform-agent-manifest.json"


def _build(directory: Path, **environment: str) -> bytes:
    """``tessera mcp manifest --agent-view`` in a process of its own, run from ``directory``."""
    for name in ("home", "tmp"):
        (directory / name).mkdir(parents=True)
    env = {
        "PATH": os.environ.get("PATH", ""),
        # Absolute: the child runs from another directory.
        "PYTHONPATH": os.pathsep.join(str(Path(entry).resolve()) for entry in sys.path if entry),
        "HOME": str(directory / "home"),
        "TMPDIR": str(directory / "tmp"),
        **environment,
    }
    command = [sys.executable, "-m", "tessera_control.cli", "mcp", "manifest", "--agent-view"]
    done = subprocess.run(
        [*command, "--out", "manifest.json"],
        cwd=directory,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert done.returncode == 0, done.stderr
    return (directory / "manifest.json").read_bytes()


@pytest.fixture(scope="module")
def builds(tmp_path_factory):
    root = tmp_path_factory.mktemp("catalog")
    first = {"TZ": "UTC", "LANG": "C", "PYTHONHASHSEED": "1", "HOSTNAME": "host-one"}
    second = {
        "TZ": "Asia/Tokyo",
        "LANG": "C.UTF-8",
        "PYTHONHASHSEED": "2",
        "HOSTNAME": "host-two",
        "USER": "someone-else",
    }
    return root, _build(root / "one", **first), _build(root / "another" / "place", **second)


def _digests(manifest: bytes) -> tuple[str, str, str]:
    """The digests taken of a catalog: the file's, a run toolset's and the reasoning pin."""
    document = json.loads(manifest)
    registry = registry_from_manifest(document)
    names = [
        tool["name"]
        for tool in document["tools"]
        if tool["loop_callable"]
        and tool["available"]
        and tool["name"] not in HOSTED_AGENT_FORBIDDEN_TOOLS
    ]
    assert len(names) > 50
    offered = [
        {"name": t["mcp_tool"], "description": "", "input_schema": t["mcp_input_schema"]}
        for t in document["tools"]
        if t["mcp_tool"] and t["mcp_input_schema"]
    ]
    assert catalog_sha256(offered) == catalog_sha256(offered[::-1])
    toolset = RunToolset.build(registry, names).catalog_digest
    assert toolset == RunToolset.build(registry, names[::-1]).catalog_digest
    return hashlib.sha256(manifest).hexdigest(), toolset, catalog_sha256(offered)


def test_two_builds_in_different_places_are_identical(builds):
    _, first, second = builds
    assert first == second
    assert _digests(first) == _digests(second)


def test_the_committed_manifest_is_a_fresh_build(builds):
    _, first, _ = builds
    assert COMMITTED.read_bytes() == first, (
        "regenerate it: tessera mcp manifest --agent-view --out " + str(COMMITTED.relative_to(ROOT))
    )


def test_the_manifest_is_canonical_and_names_no_time_or_place(builds):
    root, first, _ = builds
    text = first.decode("utf-8")
    document = json.loads(text)
    assert text == json.dumps(document, indent=1, sort_keys=True) + "\n"
    names = [tool["name"] for tool in document["tools"]]
    assert names == sorted(names)
    for place in (root, ROOT, Path.home(), Path(sys.prefix)):
        assert str(place) not in text
    assert "host-one" not in text
    # A time in the schemas' own examples is a round one; the clock's has a fraction or an offset.
    assert not re.search(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+|[+-]\d\d:\d\d)", text)
