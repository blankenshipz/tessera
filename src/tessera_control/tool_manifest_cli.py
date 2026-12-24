"""``tessera mcp``: export the agent tool registry as a manifest document (``manifest``); the
``check`` action lives in ``live_check_cli``."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from .cli_ux import add_examples, describe_error, error_hint, interactive_hint, print_message

_REF = "#/$defs/"


def add_parser(subcommands: argparse._SubParsersAction) -> None:
    command = subcommands.add_parser(
        "mcp", help="agent tool registry export and MCP server check (read-only)"
    )
    actions = command.add_subparsers(dest="mcp_action", required=True)
    manifest = actions.add_parser(
        "manifest", help="write the platform tool registry manifest; no network, no data read"
    )
    add_examples(manifest, "tessera mcp manifest --out manifest.json --agent-view")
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
    from .live_check_cli import add_mcp_action

    add_mcp_action(actions)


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
    """Entries with an MCP tool or a loop-callable flag, with ``$defs`` pruned to those used.

    The flags say what an agent can really use: a tool only an operator's server flag registers
    is not ``available``, and one no hosted agent's profile may hold is not ``loop_callable``.
    Neither can be in a hosted run's toolset, so no toolset digest depends on the change."""
    from .tool_registry_platform import HOSTED_AGENT_FORBIDDEN_TOOLS, operator_flag_tools

    flagged = operator_flag_tools()
    tools = []
    for tool in doc["tools"]:
        if not (tool.get("mcp_tool") or tool.get("loop_callable")):
            continue
        if tool.get("mcp_tool") in flagged:
            tool = {**tool, "available": False}
        if tool.get("name") in HOSTED_AGENT_FORBIDDEN_TOOLS:
            tool = {**tool, "loop_callable": False}
        tools.append(tool)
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
    if arguments.mcp_action == "check":
        from .live_check_cli import run as run_check

        return run_check(arguments)
    try:
        return _run(arguments)
    except (OSError, ValueError, sqlite3.Error) as error:
        # One line and exit 2 are this command's contract, so the hint shares the line.
        hint = error_hint(error, arguments.state_dir)
        text = describe_error(error) + (f"; {hint}" if hint else "")
        print_message(f"Cannot write the tool manifest: {text}")
        return 2


def _run(arguments: argparse.Namespace) -> int:
    out = arguments.out.expanduser()
    if out.is_dir() or not out.parent.is_dir():
        reason = "is a directory" if out.is_dir() else "is in a directory that does not exist"
        raise ValueError(
            f"--out {reason}; pass a file path in an existing directory, "
            "for example --out manifest.json"
        )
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
    _write_atomic(out, render_manifest(doc))
    interactive_hint(f"wrote {len(doc['tools'])} tools to {out}")
    return 0
