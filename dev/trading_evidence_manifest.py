#!/usr/bin/env python3
"""Write ``docs/agent-tools/trading-evidence-manifest.json`` from the Trading packages' own routes.

The document describes the read-only Trading tools a hosted agent may be given when its profile
names ``trading-evidence-manifest`` (``docs/hosted-agents.md``). Every entry is a GET that the
packages declare as an agent tool for ``data:read``. Each has the way of being called that the
control plane's registry gives it: a plain read, without ``as_of_cursor``. The arguments that these
routes take only to refuse them (``mode``, ``execute``, ``place_orders``) are left out.

Run it after a change to those routes; ``--check`` only compares. The packages must be importable,
installed or with their ``src`` directories on ``PYTHONPATH``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

OUT = (
    Path(__file__).resolve().parents[1] / "docs" / "agent-tools" / "trading-evidence-manifest.json"
)
MODULE = "tessera.trading.evidence"
# Arguments that are never an agent's to send: refused by the routes, or a cursor not served here.
LEFT_OUT = frozenset({"mode", "execute", "place_orders", "as_of_cursor"})
CODES = ("forbidden", "invalid", "invalid_request", "not_found", "trading_module_disabled")


def _schema(schema: dict[str, Any]) -> dict[str, Any]:
    """An argument's schema with its default in the declared type (the routes take page numbers as
    text and check them themselves)."""
    if schema.get("type") == "integer" and isinstance(schema.get("default"), str):
        return {**schema, "default": int(schema["default"])}
    return schema


def build() -> dict[str, Any]:
    from fastapi import FastAPI
    from tessera_trading import inspection_surfaces, summary_surfaces
    from tessera_trading_historicaldata import status_surfaces
    from tessera_trading_securitymaster import api as secmaster_api
    from tessera_trading_securitymaster.mcp_tools import register_secmaster_tools

    from tessera_control.tool_registry_models import (
        PERMISSION_TEXT,
        REFUSAL_SHAPE,
        ManifestDocument,
    )

    app = FastAPI()
    for surface in (inspection_surfaces, summary_surfaces, status_surfaces, secmaster_api):
        app.include_router(surface.build_router())
    paths = app.openapi()["paths"]
    declared = {
        **register_secmaster_tools.mcp_tool_declarations,
        **inspection_surfaces.register_inspection_tools.mcp_tool_declarations,
        **summary_surfaces.register_summary_tools.mcp_tool_declarations,
        **status_surfaces.register_status_tools.mcp_tool_declarations,
    }
    tools = []
    for name, decl in sorted(declared.items()):
        if (decl.method, decl.permission, decl.scope) != ("GET", "read", "data:read"):
            continue
        operation = paths[decl.path]["get"]
        arguments = [
            p
            for p in operation.get("parameters", ())
            if p["in"] in ("path", "query") and p["name"] not in LEFT_OUT
        ]
        about = " ".join((operation.get("description") or operation["summary"]).split())
        tools.append(
            {
                "name": name,
                "method": "GET",
                "path": decl.path,
                "aliases": [],
                "permission": "read",
                "loop_callable": True,
                "mcp_tool": name,
                "mcp_scope": decl.scope,
                "input_schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {p["name"]: _schema(p["schema"]) for p in arguments},
                    "required": sorted(p["name"] for p in arguments if p.get("required")),
                },
                "mutates": False,
                "idempotent": True,
                "idempotency_key_required": False,
                "refusal_codes": list(CODES),
                "side_effects": f"none: {about}",
                "preview_commit": False,
                "as_of_cursor": "none",
                "cost_class": "free",
                "data_class_out": "private_derived",
                "subtask_inheritable": True,
                "available": True,
            }
        )
    document = {
        "manifest_version": 2,
        "module": MODULE,
        "module_version": "0.1.0",
        "refusal_shape": dict(REFUSAL_SHAPE),
        "permissions": dict(PERMISSION_TEXT),
        "tools": tools,
        "$defs": {},
    }
    ManifestDocument.model_validate(document)
    return document


def render() -> str:
    return json.dumps(build(), indent=1, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="compare only; exit 1 if stale")
    arguments = parser.parse_args(argv)
    text = render()
    if arguments.check:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        print("current" if current == text else f"stale: {OUT.name}", file=sys.stderr)
        return 0 if current == text else 1
    OUT.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
