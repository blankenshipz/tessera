"""``tessera mcp manifest`` and the committed agent-view manifest."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tessera_control.api import create_app
from tessera_control.cli import main
from tessera_control.store import initialize_state
from tessera_control.tool_manifest_cli import agent_view, render_manifest
from tessera_control.tool_registry import platform_registry
from tessera_control.tool_registry_models import ManifestDocument

ROOT = Path(__file__).resolve().parents[1]
COMMITTED = ROOT / "docs" / "agent-tools" / "platform-agent-manifest.json"
SCHEMA = ROOT / "src" / "tessera_control" / "tool_manifest_schema.json"
COMMAND = "tessera mcp manifest --agent-view --out docs/agent-tools/platform-agent-manifest.json"


def test_cli_writes_valid_agent_view(tmp_path, capsys):
    out = tmp_path / "manifest.json"
    assert main(["mcp", "manifest", "--agent-view", "--out", str(out)]) == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    ManifestDocument.model_validate(doc)
    assert all(t["mcp_tool"] or t["loop_callable"] for t in doc["tools"])
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(doc, json.loads(SCHEMA.read_text(encoding="utf-8")))
    assert not list(tmp_path.glob(".manifest.json.*"))


def test_committed_manifest_is_current(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    expected = render_manifest(agent_view(platform_registry(create_app(state)).export_manifest()))
    assert COMMITTED.read_text(encoding="utf-8") == expected, (
        f"{COMMITTED.name} is stale; regenerate it with: {COMMAND}"
    )


def test_agent_view_prunes_defs():
    doc = {
        "tools": [
            {
                "name": "a",
                "mcp_tool": "t",
                "loop_callable": False,
                "input_schema": {"$ref": "#/$defs/A"},
            },
            {
                "name": "b",
                "mcp_tool": None,
                "loop_callable": False,
                "input_schema": {"$ref": "#/$defs/C"},
            },
        ],
        "$defs": {"A": {"items": {"$ref": "#/$defs/B"}}, "B": {}, "C": {}},
    }
    view = agent_view(doc)
    assert [t["name"] for t in view["tools"]] == ["a"]
    assert sorted(view["$defs"]) == ["A", "B"]
