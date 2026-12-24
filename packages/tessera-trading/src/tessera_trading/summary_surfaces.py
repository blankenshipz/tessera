"""Where the Trading summary (``summary.py``) is served. All three surfaces are read-only.

* ``tessera.trading.routers`` -> :func:`build_router`: ``GET /trading/summary``. ``data:read``,
  or a human of the instance.
* ``tessera.trading.mcp_tools`` -> :func:`register_summary_tools`: ``tessera_trading_summary``
  (``data:read``); registers nothing while the module is off.
* ``tessera.trading.cli`` -> :func:`add_parser`: ``tessera trading summary``, run locally by the
  operator.

The route checks credentials first, then refuses a live-execution request
(``live_execution_refused``), then refuses while the module is off
(``trading_module_disabled``). The route and the tool take no path and return none. The tool
refuses a live request itself, so it never reaches the control API.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request

from tessera_control.external_agent_api import Actor
from tessera_control.research_api_errors import CodedErrorRoute, RefusalOut
from tessera_control.route_access import declare_routes
from tessera_control.store import Conflict
from tessera_control.tool_registry_mcp_table import McpToolDecl
from tessera_control.trading_plugins import (
    configure_for_state,
    open_research_data,
    trading_enabled,
)
from tessera_trading.safety import (
    LIVE_EXECUTION_REFUSED,
    MODE_INVALID,
    ExecutionRefused,
    LiveFlag,
    guard_tool_arguments,
)
from tessera_trading.safety import require_paper as _require_paper
from tessera_trading.summary import TradingSummaryOut, trading_summary

SUMMARY_PATH = "/trading/summary"
SUMMARY_TOOL = "tessera_trading_summary"
SUMMARY_TOOL_SCOPES = {SUMMARY_TOOL: "data:read"}
MODULE_DISABLED = "trading_module_disabled: the trading module is not enabled on this instance"
CONFLICT_CODES = {
    "trading_module_disabled": "the trading module is not enabled on this instance",
    LIVE_EXECUTION_REFUSED: "live execution was requested; only paper and dry_run exist",
    MODE_INVALID: "mode is not paper or dry_run",
}
_RESPONSES: dict[int | str, dict[str, Any]] = {
    409: {
        "model": RefusalOut,
        "description": "Conflict. Codes: "
        + "; ".join(f"`{code}`: {text}" for code, text in CONFLICT_CODES.items()),
    }
}


def _mode(value: str | None) -> Any:
    """The checked mode in its canonical spelling."""
    return (value or "paper").strip().lower().replace("-", "_")


# -- HTTP ----------------------------------------------------------------------------------


def _store(request: Request):
    return request.app.state.research_data


Store = Annotated[Any, Depends(_store)]
ModeQuery = Annotated[str, Query(description="`paper` or `dry_run`. `live` is refused.")]
LiveQuery = Annotated[str, Query(description="Anything but false is refused.")]


def build_router() -> APIRouter:
    router = APIRouter(route_class=CodedErrorRoute, tags=["trading", "experimental"])

    @router.get(SUMMARY_PATH, response_model=TradingSummaryOut, responses=_RESPONSES)
    def trading_summary_route(
        request: Request,
        actor: Actor,
        store: Store,
        mode: ModeQuery = "paper",
        execute: LiveQuery = "false",
        place_orders: LiveQuery = "false",
    ) -> TradingSummaryOut:
        """Installed Trading packages, vendor data custody and freshness, paper posture and kill
        switch state. Opens no vendor file, returns no path, writes nothing."""
        store.authorize(actor, "read")  # before the module gate: no enable-state leak
        _require_paper(request.query_params.multi_items())
        if not trading_enabled():
            raise Conflict(MODULE_DISABLED)
        return trading_summary(store, mode=_mode(mode))

    declare_routes(router, {"GET " + SUMMARY_PATH: "read"})
    return router


# -- MCP -----------------------------------------------------------------------------------


def _refusal_result(refusal: ExecutionRefused) -> Any:
    from mcp.types import CallToolResult, TextContent

    payload = refusal.payload()
    return CallToolResult(
        isError=True,
        content=[TextContent(type="text", text=json.dumps(payload))],
        structuredContent=payload,
    )


def register_summary_tools(server, client, actions: frozenset[str] | None = None) -> list[str]:
    """Register the summary tool when ``data:read`` is held and the module is enabled."""
    if not trading_enabled():
        return []
    from mcp.types import ToolAnnotations

    held = actions if actions is not None else frozenset(SUMMARY_TOOL_SCOPES.values())
    if SUMMARY_TOOL_SCOPES[SUMMARY_TOOL] not in held:
        return []
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

    @server.tool(annotations=read)
    async def tessera_trading_summary(
        mode: str = "paper",
        execute: bool = False,
        place_orders: bool = False,
        allow_live: LiveFlag = False,
        live: LiveFlag = False,
        live_execution: LiveFlag = False,
        live_trading: LiveFlag = False,
        place_order: LiveFlag = False,
        submit_order: LiveFlag = False,
        submit_orders: LiveFlag = False,
    ) -> dict[str, Any]:
        """Summarize the Trading module: installed packages and versions, vendor data custody
        tier and freshness, paper posture, kill switch state and open ``issues``.

        ``health`` is ``attention`` when any issue is a ``warning``. Freshness is the age of the
        archive's newest manifest file, not of its data. ``kill_switch.state``
        ``not_configured`` means the state is not known here, not that trading is safe.
        Research only: ``mode`` is ``paper`` or ``dry_run``, and ``mode="live"``, ``execute`` or
        ``place_orders`` is refused with ``live_execution_refused``. Changes nothing.
        """
        try:
            _require_paper(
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
        except ExecutionRefused as refusal:
            return _refusal_result(refusal)
        return await client.research_get(SUMMARY_PATH, None, {"mode": _mode(mode)})

    guard_tool_arguments(server, [SUMMARY_TOOL])
    return [SUMMARY_TOOL]


# Tool registry declarations (ADR 0201) for core's fail-closed MCP registry check.
register_summary_tools.mcp_tool_declarations = {
    SUMMARY_TOOL: McpToolDecl("trading_data_tools", "data:read", "GET", SUMMARY_PATH, "read"),
}


# -- CLI -----------------------------------------------------------------------------------


def add_parser(subcommands) -> argparse.ArgumentParser:
    command = subcommands.add_parser(
        "summary", help="packages, vendor data, paper posture and kill switch (read-only)"
    )
    command.add_argument("--state-dir", type=Path, default=None, help="the instance state dir")
    command.add_argument(
        "--operator-config",
        type=Path,
        default=None,
        help="the operator's paper limits file, to check the kill switch it names",
    )
    command.add_argument("--mode", default="paper", help="paper or dry_run; live is refused")
    command.add_argument("--execute", action="store_true", help="always refused")
    command.add_argument("--place-orders", action="store_true", help="always refused")
    command.add_argument("--json", action="store_true", help="print one JSON object")
    command.set_defaults(handler=run)
    return command


def render_text(summary: TradingSummaryOut) -> str:
    lines = [
        f"Trading summary (mode: {summary.mode})",
        f"live execution: {summary.live_execution.status}. {summary.live_execution.reason}",
        f"health: {summary.health}",
        f"plan: {summary.posture.plan}",
        f"kill switch: {summary.kill_switch.state}. {summary.kill_switch.detail}",
        "packages:",
    ]
    lines += [f"  {p.name}: {p.version or p.state}" for p in summary.packages]
    lines.append(f"vendor data ({summary.vendor_data.config}):")
    for source in summary.vendor_data.sources:
        fresh = source.freshness
        newest = f", newest manifest {fresh.newest_manifest_at}" if fresh.newest_manifest_at else ""
        lines.append(f"  {source.connector_id}: {source.custody_tier}, {fresh.state}{newest}")
    lines.append("issues:" if summary.issues else "issues: none")
    lines += [f"  [{i.severity}] {i.code}: {i.subject}" for i in summary.issues]
    return "\n".join(lines)


def run(arguments: argparse.Namespace) -> int:
    """Exit 0 with a summary, whatever its health; 2 when refused or the module is off."""
    try:
        _require_paper(
            {
                "mode": arguments.mode,
                "execute": arguments.execute,
                "place_orders": arguments.place_orders,
            }
        )
    except ExecutionRefused as refusal:
        print(json.dumps(refusal.payload(), indent=2), file=sys.stderr)
        return 2
    state = Path(arguments.state_dir or os.environ.get("TESSERA_STATE_DIR", "."))
    configure_for_state(state, audit_skips=False)  # read-only: no activation-skip audit row
    if not trading_enabled():
        print(MODULE_DISABLED, file=sys.stderr)
        return 2
    summary = trading_summary(
        open_research_data(state),
        mode=_mode(arguments.mode),
        operator_config=arguments.operator_config,
    )
    print(summary.model_dump_json(indent=2) if arguments.json else render_text(summary))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    add_parser(parser.add_subparsers(dest="trading_command", required=True))
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
