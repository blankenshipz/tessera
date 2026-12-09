"""``tessera mcp manifest``: export the agent tool registry as a manifest document."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any

_REF = "#/$defs/"


def add_parser(subcommands: argparse._SubParsersAction) -> None:
    command = subcommands.add_parser("mcp", help="agent tool registry exports (read-only)")
    actions = command.add_subparsers(dest="mcp_action", required=True)
    manifest = actions.add_parser(
        "manifest", help="write the platform tool registry manifest; no network, no data read"
    )
    manifest.add_argument("--out", required=True, type=Path, help="file to write")
    manifest.add_argument(
        "--agent-view",
        action="store_true",
        help="only tools an MCP server exposes or a run may call, with the definitions they use",
    )
    manifest.add_argument(
        "--state-dir",
        type=Path,
        help="initialized control state (default: a throwaway one; the route walk needs no data)",
    )


def _refs(node: Any, found: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith(_REF):
            found.add(ref[len(_REF) :])
        for value in node.values():
            _refs(value, found)
    elif isinstance(node, list):
        for value in node:
            _refs(value, found)


def agent_view(doc: dict[str, Any]) -> dict[str, Any]:
    """Entries with an MCP tool or a loop-callable flag, with ``$defs`` pruned to those used."""
    tools = [t for t in doc["tools"] if t.get("mcp_tool") or t.get("loop_callable")]
    defs = doc.get("$defs", {})
    needed: set[str] = set()
    _refs(tools, needed)
    queue = sorted(needed)
    while queue:
        name = queue.pop()
        more: set[str] = set()
        _refs(defs.get(name), more)
        for extra in sorted(more - needed):
            needed.add(extra)
            queue.append(extra)
    return {**doc, "tools": tools, "$defs": {k: defs[k] for k in sorted(needed) if k in defs}}


def render_manifest(doc: dict[str, Any]) -> str:
    return json.dumps(doc, indent=1, sort_keys=True) + "\n"


def _write_atomic(path: Path, text: str) -> None:
    path = path.expanduser()
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def build_document(state_dir: Path) -> dict[str, Any]:
    from .api import create_app
    from .tool_registry import platform_registry

    return platform_registry(create_app(state_dir)).export_manifest()


def run(arguments: argparse.Namespace) -> int:
    if arguments.state_dir is not None:
        doc = build_document(arguments.state_dir)
    else:
        from .store import initialize_state

        with tempfile.TemporaryDirectory() as scratch:
            state = Path(scratch) / "state"
            initialize_state(state)
            doc = build_document(state)
    if arguments.agent_view:
        doc = agent_view(doc)
    _write_atomic(arguments.out, render_manifest(doc))
    return 0
