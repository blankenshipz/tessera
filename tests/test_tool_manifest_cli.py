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


def _generated(tmp_path) -> str:
    state = tmp_path / "state"
    initialize_state(state)
    return render_manifest(agent_view(platform_registry(create_app(state)).export_manifest()))


def _without_mcp_schemas(doc: dict) -> dict:
    """The manifest minus the fields only the ``mcp`` extra can produce: each tool's
    ``mcp_input_schema`` and the input schema of a LOCAL tool, which is that same schema."""
    tools = []
    for tool in doc["tools"]:
        tool = {**tool, "mcp_input_schema": None}
        if tool["method"] == "LOCAL" and tool["mcp_tool"]:
            tool["input_schema"] = None
        tools.append(tool)
    return {**doc, "tools": tools}


def test_committed_manifest_is_current(tmp_path):
    # The committed file is generated with the mcp extra installed; without it the generator
    # writes the registry declarations alone (no MCP input schemas), so the exact comparison
    # only means something where the extra is present.
    pytest.importorskip(
        "mcp",
        reason="the committed manifest carries MCP input schemas, which need the mcp extra; "
        "test_committed_manifest_matches_without_mcp_schemas covers the rest",
    )
    assert COMMITTED.read_text(encoding="utf-8") == _generated(tmp_path), (
        f"{COMMITTED.name} is stale; regenerate it with the mcp extra installed: {COMMAND}"
    )


def test_committed_manifest_matches_without_mcp_schemas(tmp_path):
    # Runs with or without the mcp extra: everything not derived from MCP must match.
    committed = json.loads(COMMITTED.read_text(encoding="utf-8"))
    generated = json.loads(_generated(tmp_path))
    assert _without_mcp_schemas(committed) == _without_mcp_schemas(generated), (
        f"{COMMITTED.name} is stale; regenerate it with the mcp extra installed: {COMMAND}"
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
