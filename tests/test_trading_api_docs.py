"""docs/trading-api-and-mcp.md names every route, tool, command and refusal the surfaces have."""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import get_args

import pytest
from tessera_trading import inspection, inspection_surfaces, preview_surfaces, summary_surfaces
from tessera_trading.preview import SCENARIOS
from tessera_trading.safety import LIVE_FLAGS

DOCS = Path(__file__).resolve().parents[1] / "docs"
PAGE = "trading-api-and-mcp.md"
TEXT = (DOCS / PAGE).read_text(encoding="utf-8")
SURFACES = (summary_surfaces, inspection_surfaces, preview_surfaces)


def _section(title: str) -> str:
    return TEXT.split(f"\n## {title}\n", 1)[1].split("\n## ", 1)[0]


def _table(title: str) -> list[list[str]]:
    rows = [line for line in _section(title).splitlines() if line.startswith("|")]
    return [[cell.strip() for cell in row.strip("|").split("|")] for row in rows]


def _declared() -> dict[str, str]:
    """Each tool and the route it reads, as registered with core."""
    found = {}
    for register in (
        summary_surfaces.register_summary_tools,
        inspection_surfaces.register_inspection_tools,
        preview_surfaces.register_preview_tools,
    ):
        for tool, declared in register.mcp_tool_declarations.items():
            found[tool] = f"{declared.method} {declared.path}"
    return found


def _commands() -> set[str]:
    """Every leaf command that the three parsers add."""
    parser = argparse.ArgumentParser(prog="tessera trading")
    subcommands = parser.add_subparsers()
    for surface in SURFACES:
        surface.add_parser(subcommands)

    def leaves(node: argparse.ArgumentParser, words: str) -> set[str]:
        nested = [a for a in node._actions if isinstance(a, argparse._SubParsersAction)]
        if not nested:
            return {words}
        return {
            leaf
            for action in nested
            for name, child in action.choices.items()
            for leaf in leaves(child, f"{words} {name}")
        }

    return leaves(parser, "tessera trading")


def test_the_table_is_exactly_the_routes_tools_and_commands():
    rows = [r for r in _table("Routes, tools and commands") if r[0].startswith("`GET ")]
    assert {r[1].strip("`"): r[0].strip("`") for r in rows} == _declared()
    documented = {re.sub(r" [<\[].*", "", r[2].strip("`")) for r in rows}
    assert documented == _commands() and len(rows) == len(documented)


def test_the_tool_table_covers_every_mounted_route():
    mounted = {
        f"{method} {route.path}"
        for surface in SURFACES
        for route in surface.build_router().routes
        for method in route.methods
    }
    assert mounted == set(_declared().values())


def test_every_refusal_code_is_in_the_refusal_table():
    documented = {(row[0], row[1].strip("`")) for row in _table("Refusals")}
    for code in preview_surfaces._CODES:  # the summary's codes and the preview's own
        assert ("409", code) in documented, code
    assert ("401", "unauthorized") in documented and ("422", "invalid_request") in documented
    assert any(status == "403" for status, _code in documented)


@pytest.mark.parametrize("model", [inspection.ViewOut, inspection.TournamentViewOut])
def test_every_state_is_in_the_state_table(model):
    documented = {row[0].strip("`") for row in _table("State values")}
    assert set(get_args(model.model_fields["state"].annotation)) <= documented


def test_scenarios_live_arguments_and_partial_views_are_documented():
    documented = {row[0].strip("`"): row[1] for row in _table("Dry-run preview")[2:]}
    assert documented == {name: item.summary for name, item in SCENARIOS.items()}
    for flag in LIVE_FLAGS:
        assert f"`{flag}`" in _section("Mode and live execution"), flag
    partial = _section("Inspection views").split("### What is partial", 1)[1]
    for view in inspection_surfaces.VIEWS:
        report = view.model.model_fields.get("report")
        models = [] if report is None else [m for m in get_args(report.annotation) if m]
        if any("verdict" in getattr(m, "model_fields", {}) for m in models):
            assert f"| `{view.action}` |" in partial, view.action


def test_the_page_is_linked():
    for name in ("README.md", "trading-read-surfaces.md"):
        assert f"]({PAGE})" in (DOCS / name).read_text(encoding="utf-8"), name
