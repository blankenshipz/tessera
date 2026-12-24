"""Where the dry-run workflow preview (``preview.py``) is served. Every surface is read-only.

* ``tessera.trading.routers`` -> :func:`build_router`: ``GET /trading/preview``;
* ``tessera.trading.mcp_tools`` -> :func:`register_preview_tools`: ``tessera_trading_preview``
  (``data:read``); registers nothing while the module is off;
* ``tessera.trading.cli`` -> :func:`add_parser`: ``tessera trading preview``.

The caller chooses a named scenario and a page: no path and no data. The checks run in the
inspection views' order: credentials, a live-execution request (``live_execution_refused``), the
module gate (``trading_module_disabled``), then the scenario (``scenario_unknown``).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from pydantic import Field

from tessera_control.external_agent_api import Actor
from tessera_control.research_api_errors import CodedErrorRoute, RefusalOut
from tessera_control.route_access import declare_routes
from tessera_control.store import Conflict
from tessera_control.tool_registry_mcp_table import McpToolDecl
from tessera_control.trading_plugins import configure_for_state, trading_enabled
from tessera_trading.inspection import DEFAULT_LIMIT, MAX_LIMIT, render_text
from tessera_trading.inspection_surfaces import (
    Limit,
    Offset,
    _limit,
    _offset,
    checked_limit,
    checked_offset,
)
from tessera_trading.preview import (
    DEFAULT_SCENARIO,
    SCENARIO_UNKNOWN,
    SCENARIOS,
    PreviewOut,
    check_scenario,
    preview,
)
from tessera_trading.safety import (
    ExecutionRefused,
    LiveFlag,
    guard_tool_arguments,
    require_paper,
)
from tessera_trading.summary_surfaces import (
    CONFLICT_CODES,
    MODULE_DISABLED,
    LiveQuery,
    Store,
    _refusal_result,
)

PREVIEW_PATH = "/trading/preview"
PREVIEW_TOOL = "tessera_trading_preview"
SCOPE = "data:read"
_CODES = {**CONFLICT_CODES, SCENARIO_UNKNOWN: "scenario is not one of the named scenarios"}
_RESPONSES: dict[int | str, dict[str, Any]] = {
    409: {
        "model": RefusalOut,
        "description": "Conflict. Codes: "
        + "; ".join(f"`{code}`: {text}" for code, text in _CODES.items()),
    }
}
_ABOUT = "One of: " + "; ".join(f"`{name}`: {item.summary}" for name, item in SCENARIOS.items())
# The names are in the schema, but an unknown one is refused by code, so it is never echoed.
_ENUM = {"enum": list(SCENARIOS)}
_MODE = "`dry_run`, or `paper`, which is answered as a dry run too. `live` is refused."


# -- HTTP ----------------------------------------------------------------------------------


def build_router() -> APIRouter:
    router = APIRouter(route_class=CodedErrorRoute, tags=["trading", "experimental"])

    @router.get(PREVIEW_PATH, response_model=PreviewOut, responses=_RESPONSES)
    def trading_preview_route(
        request: Request,
        actor: Actor,
        store: Store,
        scenario: Annotated[
            str, Query(description=_ABOUT, json_schema_extra=_ENUM)
        ] = DEFAULT_SCENARIO,
        mode: Annotated[str, Query(description=_MODE)] = "dry_run",
        execute: LiveQuery = "false",
        place_orders: LiveQuery = "false",
        limit: Limit = str(DEFAULT_LIMIT),
        offset: Offset = "0",
    ) -> PreviewOut:
        """Dry run of the book workflow on a named synthetic scenario: target weights (`items`),
        risk, turnover and cost, limits, and season readiness. Makes no order, writes nothing."""
        store.authorize(actor, "read")  # before the module gate: no enable-state leak
        require_paper(request.query_params.multi_items())
        if not trading_enabled():
            raise Conflict(MODULE_DISABLED)
        return preview(scenario, checked_limit(limit), checked_offset(offset))

    declare_routes(router, {"GET " + PREVIEW_PATH: "read"})
    return router


# -- MCP -----------------------------------------------------------------------------------


def register_preview_tools(server, client, actions: frozenset[str] | None = None) -> list[str]:
    """Register the tool when ``data:read`` is held and the module is enabled."""
    if not trading_enabled() or (actions is not None and SCOPE not in actions):
        return []
    from mcp.types import ToolAnnotations

    scenario_type = Annotated[str, Field(description=_ABOUT, json_schema_extra=_ENUM)]
    limit_type = Annotated[int, Field(ge=1, le=MAX_LIMIT)]
    offset_type = Annotated[int, Field(ge=0)]

    async def tool(
        scenario: str = DEFAULT_SCENARIO,
        mode: str = "dry_run",
        execute: bool = False,
        place_orders: bool = False,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        allow_live: LiveFlag = False,
        live: LiveFlag = False,
        live_execution: LiveFlag = False,
        live_trading: LiveFlag = False,
        place_order: LiveFlag = False,
        submit_order: LiveFlag = False,
        submit_orders: LiveFlag = False,
    ) -> dict[str, Any]:
        try:
            require_paper(
                {
                    "mode": mode,
                    "execute": execute,
                    "place_orders": place_orders,
                    "allow_live": allow_live,
                    "live": live,
                    "live_execution": live_execution,
                    "live_trading": live_trading,
                    "place_order": place_order,
                    "submit_order": submit_order,
                    "submit_orders": submit_orders,
                }
            )
            name = check_scenario(scenario)
        except ExecutionRefused as refusal:
            return _refusal_result(refusal)
        query = {"scenario": name, "mode": "dry_run", "limit": limit, "offset": offset}
        return await client.research_get(PREVIEW_PATH, None, query)

    tool.__annotations__.update(scenario=scenario_type, limit=limit_type, offset=offset_type)
    server.add_tool(
        tool,
        name=PREVIEW_TOOL,
        description="Dry-run preview of the Trading book workflow on a named synthetic scenario. "
        "`items` are target weights by name; `report` has risk, turnover and cost, the limits "
        "that bound, and season readiness, which is always `ready: false` for a synthetic "
        "preview. Page with `limit` and `offset`; follow `page.next_offset`. `state` is "
        '`not_installed` when the book package is absent. `mode="live"`, `execute` or '
        "`place_orders` is refused with `live_execution_refused`. Places no order and changes "
        "nothing. The first call of a scenario may take several seconds.",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
    )
    guard_tool_arguments(server, [PREVIEW_TOOL])
    return [PREVIEW_TOOL]


# Tool registry declaration (ADR 0201) for core's fail-closed MCP registry check.
register_preview_tools.mcp_tool_declarations = {
    PREVIEW_TOOL: McpToolDecl("trading_data_tools", SCOPE, "GET", PREVIEW_PATH, "read")
}


# -- CLI -----------------------------------------------------------------------------------


def add_parser(subcommands) -> argparse.ArgumentParser:
    command = subcommands.add_parser(
        "preview", help="dry-run preview of the book workflow on a named synthetic scenario"
    )
    command.add_argument("scenario", nargs="?", default=DEFAULT_SCENARIO, help=", ".join(SCENARIOS))
    command.add_argument("--state-dir", type=Path, default=None, help="the instance state dir")
    command.add_argument("--mode", default="dry_run", help="dry_run or paper; live is refused")
    command.add_argument("--execute", action="store_true", help="always refused")
    command.add_argument("--place-orders", action="store_true", help="always refused")
    command.add_argument("--limit", type=_limit, default=DEFAULT_LIMIT, help="names to print")
    command.add_argument("--offset", type=_offset, default=0, help="names to skip")
    command.add_argument("--json", action="store_true", help="print one JSON object")
    command.set_defaults(handler=run)
    return command


def run(arguments: argparse.Namespace) -> int:
    """Exit 0 with a preview, whatever its readiness; 2 when refused or the module is off."""
    flags = {name: getattr(arguments, name) for name in ("mode", "execute", "place_orders")}
    try:
        require_paper(flags)
        state = Path(arguments.state_dir or os.environ.get("TESSERA_STATE_DIR", "."))
        configure_for_state(state, audit_skips=False)  # read-only: no activation-skip audit row
        if not trading_enabled():
            print(MODULE_DISABLED, file=sys.stderr)
            return 2
        found = preview(arguments.scenario, arguments.limit, arguments.offset)
    except ExecutionRefused as refusal:
        print(json.dumps(refusal.payload(), indent=2), file=sys.stderr)
        return 2
    print(found.model_dump_json(indent=2) if arguments.json else render_text(found))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    add_parser(parser.add_subparsers(dest="trading_command", required=True))
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
