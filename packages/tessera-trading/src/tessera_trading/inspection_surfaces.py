"""Where the research views (``inspection.py``) are served. Every surface is read-only.

* ``tessera.trading.routers`` -> :func:`build_router`: ``GET /trading/inspect/...``;
* ``tessera.trading.mcp_tools`` -> :func:`register_inspection_tools`: one tool a route, with
  ``data:read``; registers nothing while the module is off;
* ``tessera.trading.cli`` -> :func:`add_parser`: ``tessera trading inspect <view>``.

:data:`VIEWS` is the one table all three are made from. The order of checks is the summary's:
credentials, then a live-execution request (``live_execution_refused``), then the module gate
(``trading_module_disabled``). No surface takes a path; a season is named by its id only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field

from tessera_control.external_agent_api import Actor
from tessera_control.research_api_errors import CodedErrorRoute
from tessera_control.route_access import declare_routes
from tessera_control.store import Conflict
from tessera_control.tool_registry_mcp_table import McpToolDecl
from tessera_control.trading_plugins import (
    configure_for_state,
    open_research_data,
    trading_enabled,
)
from tessera_trading import inspection as views
from tessera_trading.inspection import DEFAULT_LIMIT, MAX_LIMIT, SEASON_ID_PATTERN
from tessera_trading.safety import (
    ExecutionRefused,
    LiveFlag,
    guard_tool_arguments,
    require_paper,
)
from tessera_trading.summary_surfaces import (
    _RESPONSES,
    MODULE_DISABLED,
    LiveQuery,
    ModeQuery,
    Store,
    _mode,
    _refusal_result,
)

PREFIX = "/trading/inspect"
SCOPE = "data:read"


@dataclass(frozen=True)
class View:
    action: str  # the command's verb
    path: str
    tool: str
    model: type[BaseModel]
    build: Callable[..., BaseModel]  # (store, season_id, mode, limit, offset)
    summary: str
    season: bool = False  # takes a season id


def _study(name: str) -> Callable[..., BaseModel]:
    # Looked up on each call; a study reads neither the store nor a season.
    return lambda store, season_id, *page: getattr(views, name)(*page)


VIEWS = (
    View(
        "diagnostics-prereg",
        f"{PREFIX}/diagnostics/prereg",
        "tessera_trading_diagnostics_prereg",
        views.PreregViewOut,
        _study("prereg_view"),
        "The illustrative pre-registration, with its digest, that the timing and persistence "
        "views use. `items` are its grid cells.",
    ),
    View(
        "timing-ic",
        f"{PREFIX}/diagnostics/timing-ic",
        "tessera_trading_timing_ic",
        views.TimingViewOut,
        _study("timing_view"),
        "Timing diagnostics on a fixed synthetic panel: rank IC by lead (`items`) and the "
        "stale-score IC, each beside random rankings.",
    ),
    View(
        "persistence",
        f"{PREFIX}/diagnostics/persistence",
        "tessera_trading_persistence",
        views.PersistenceViewOut,
        _study("persistence_view"),
        "Persistence diagnostics on a fixed synthetic panel: IC, turnover, cost and break-even "
        "IC of each objective (`items`). The cut rules are not run.",
    ),
    View(
        "stress",
        f"{PREFIX}/stress",
        "tessera_trading_stress_summary",
        views.StressViewOut,
        _study("stress_view"),
        "Stress of the package's reference engine on a fixed synthetic tape: resampled paths and "
        "injected faults (`items`), and the settings the result hangs on.",
    ),
    View(
        "parity",
        f"{PREFIX}/parity",
        "tessera_trading_parity_report",
        views.ParityViewOut,
        _study("parity_view"),
        "Training against serving forecasts of the built-in models (`items`) on a fixed "
        "synthetic panel. Not a parity record: `report.verdict` is `not_run`.",
    ),
    View(
        "shiftbench",
        f"{PREFIX}/shiftbench",
        "tessera_trading_shiftbench_report",
        views.ShiftbenchViewOut,
        _study("shiftbench_view"),
        "Shift benchmark, no-shift case only, on a fixed synthetic panel: what each contestant "
        "(`items`) loses by adapting. `report.verdict` is `not_run`.",
    ),
    View(
        "evaluation",
        f"{PREFIX}/evaluation",
        "tessera_trading_evaluation",
        views.EvaluationViewOut,
        _study("evaluation_view"),
        "Evaluation record of a fixed synthetic scored panel: the three fixed views (`items`), "
        "factor controls, cohorts and relative skill. `report.verdict` is `not_run`.",
    ),
    View(
        "tournament-seasons",
        f"{PREFIX}/tournament/seasons",
        "tessera_trading_tournament_seasons",
        views.SeasonsViewOut,
        lambda store, season_id, *page: views.seasons_view(store, *page),
        "The paper seasons (`items`) recorded under the instance's configured data root.",
    ),
    View(
        "tournament-rankings",
        f"{PREFIX}/tournament/seasons/{{season_id}}",
        "tessera_trading_tournament_rankings",
        views.RankingsViewOut,
        lambda store, season_id, *page: views.rankings_view(store, season_id, *page),
        "One paper season: its verified hash chain, and its contestants (`items`) by mean daily "
        "score with their eligibility. Descriptive; it decides nothing.",
        season=True,
    ),
)
TOOL_SCOPES = {view.tool: SCOPE for view in VIEWS}

# Taken as text and checked by the handler, after credentials, the live-execution refusal and
# the module gate, so a malformed page never turns a 401, 403 or 409 into a 422. The schema still
# says integer with the same bounds.
Limit = Annotated[
    str,
    Query(
        description="Items on this page.",
        json_schema_extra={
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_LIMIT,
            "default": DEFAULT_LIMIT,
        },
    ),
]
Offset = Annotated[
    str,
    Query(
        description="Items to skip; see `page.next_offset`.",
        json_schema_extra={"type": "integer", "minimum": 0, "default": 0},
    ),
]
SeasonId = Annotated[
    str,
    PathParam(
        description="The season's id: 1 to 64 lowercase letters, digits, `-` or `_`.",
        json_schema_extra={"pattern": SEASON_ID_PATTERN},
    ),
]


def _invalid(where: str, name: str) -> RequestValidationError:
    return RequestValidationError(
        [{"type": "invalid_request", "loc": (where, name), "msg": "Invalid request."}]
    )


def checked_limit(text: str | int) -> int:
    """``limit`` as an int from 1 to MAX_LIMIT, else the 422 ``invalid_request`` refusal."""
    value = str(text)
    if not value.isascii() or not value.isdigit() or not 1 <= int(value) <= MAX_LIMIT:
        raise _invalid("query", "limit")
    return int(value)


def checked_offset(text: str | int) -> int:
    """``offset`` as an int of at least 0, else the 422 ``invalid_request`` refusal."""
    value = str(text)
    if not value.isascii() or not value.isdigit():
        raise _invalid("query", "offset")
    return int(value)


def checked_season_id(text: str) -> str:
    """A well-formed season id, else the 422 ``invalid_request`` refusal."""
    if not re.fullmatch(SEASON_ID_PATTERN, text) or "\n" in text:
        raise _invalid("path", "season_id")
    return text


# -- HTTP ----------------------------------------------------------------------------------


def _add_route(router: APIRouter, view: View) -> None:
    def answer(request, actor, store, season_id, mode, limit, offset):
        store.authorize(actor, "read")  # before the module gate: no enable-state leak
        require_paper(request.query_params.multi_items())
        if not trading_enabled():
            raise Conflict(MODULE_DISABLED)
        if season_id is not None:
            season_id = checked_season_id(season_id)
        return view.build(
            store, season_id, _mode(mode), checked_limit(limit), checked_offset(offset)
        )

    if view.season:

        def route(
            request: Request,
            actor: Actor,
            store: Store,
            season_id: SeasonId,
            mode: ModeQuery = "paper",
            execute: LiveQuery = "false",
            place_orders: LiveQuery = "false",
            limit: Limit = str(DEFAULT_LIMIT),
            offset: Offset = "0",
        ):
            return answer(request, actor, store, season_id, mode, limit, offset)

    else:

        def route(
            request: Request,
            actor: Actor,
            store: Store,
            mode: ModeQuery = "paper",
            execute: LiveQuery = "false",
            place_orders: LiveQuery = "false",
            limit: Limit = str(DEFAULT_LIMIT),
            offset: Offset = "0",
        ):
            return answer(request, actor, store, None, mode, limit, offset)

    router.add_api_route(
        view.path,
        route,
        methods=["GET"],
        name=view.tool,
        response_model=view.model,
        responses=_RESPONSES,
        description=view.summary,
    )


def build_router() -> APIRouter:
    router = APIRouter(route_class=CodedErrorRoute, tags=["trading", "experimental"])
    for view in VIEWS:
        _add_route(router, view)
    declare_routes(router, {f"GET {view.path}": "read" for view in VIEWS})
    return router


# -- MCP -----------------------------------------------------------------------------------

_TOOL_RULES = (
    " `state` says whether there is a result (`not_installed`: the optional package is absent). "
    "Lists are paged with `limit` and `offset`; follow `page.next_offset`. Research only: "
    '`mode` is `paper` or `dry_run`, and `mode="live"`, `execute` or `place_orders` is refused '
    "with `live_execution_refused`. Changes nothing."
)
_FIRST_CALL = " The first call computes the study and may take several seconds."


def _add_tool(server: Any, client: Any, view: View) -> None:
    from mcp.types import ToolAnnotations

    async def answer(season_id, mode, execute, place_orders, limit, offset, extra):
        try:
            require_paper(
                {
                    "mode": mode,
                    "execute": execute,
                    "place_orders": place_orders,
                    **extra,
                }
            )
        except ExecutionRefused as refusal:
            return _refusal_result(refusal)
        # The pattern on ``season_id`` leaves nothing in it that a URL would need escaped.
        path = view.path.format(season_id=season_id)
        query = {"mode": _mode(mode), "limit": limit, "offset": offset}
        return await client.research_get(path, None, query)

    limit_type = Annotated[int, Field(ge=1, le=MAX_LIMIT)]
    offset_type = Annotated[int, Field(ge=0)]
    if view.season:

        async def tool(
            season_id: Annotated[str, Field(pattern=SEASON_ID_PATTERN)],
            mode: str = "paper",
            execute: bool = False,
            place_orders: bool = False,
            limit: limit_type = DEFAULT_LIMIT,
            offset: offset_type = 0,
            allow_live: LiveFlag = False,
            live: LiveFlag = False,
            live_execution: LiveFlag = False,
            live_trading: LiveFlag = False,
            place_order: LiveFlag = False,
            submit_order: LiveFlag = False,
            submit_orders: LiveFlag = False,
        ) -> dict[str, Any]:
            extra = {
                "allow_live": allow_live,
                "live": live,
                "live_execution": live_execution,
                "live_trading": live_trading,
                "place_order": place_order,
                "submit_order": submit_order,
                "submit_orders": submit_orders,
            }
            return await answer(season_id, mode, execute, place_orders, limit, offset, extra)

    else:

        async def tool(
            mode: str = "paper",
            execute: bool = False,
            place_orders: bool = False,
            limit: limit_type = DEFAULT_LIMIT,
            offset: offset_type = 0,
            allow_live: LiveFlag = False,
            live: LiveFlag = False,
            live_execution: LiveFlag = False,
            live_trading: LiveFlag = False,
            place_order: LiveFlag = False,
            submit_order: LiveFlag = False,
            submit_orders: LiveFlag = False,
        ) -> dict[str, Any]:
            extra = {
                "allow_live": allow_live,
                "live": live,
                "live_execution": live_execution,
                "live_trading": live_trading,
                "place_order": place_order,
                "submit_order": submit_order,
                "submit_orders": submit_orders,
            }
            return await answer(None, mode, execute, place_orders, limit, offset, extra)

    # The annotations name this function's locals, which a string annotation cannot reach.
    tool.__annotations__.update(limit=limit_type, offset=offset_type)
    slow = "" if "/tournament/" in view.path else _FIRST_CALL
    server.add_tool(
        tool,
        name=view.tool,
        description=view.summary + _TOOL_RULES + slow,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
    )


def register_inspection_tools(server, client, actions: frozenset[str] | None = None) -> list[str]:
    """Register the tools when ``data:read`` is held and the module is enabled."""
    if not trading_enabled() or (actions is not None and SCOPE not in actions):
        return []
    for view in VIEWS:
        _add_tool(server, client, view)
    guard_tool_arguments(server, [view.tool for view in VIEWS])
    return [view.tool for view in VIEWS]


# Tool registry declarations (ADR 0201) for core's fail-closed MCP registry check.
register_inspection_tools.mcp_tool_declarations = {
    view.tool: McpToolDecl("trading_data_tools", SCOPE, "GET", view.path, "read") for view in VIEWS
}


# -- CLI -----------------------------------------------------------------------------------


def _limit(text: str) -> int:
    if not text.isascii() or not text.isdigit() or not 1 <= int(text) <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"must be 1 to {MAX_LIMIT}")
    return int(text)


def _offset(text: str) -> int:
    if not text.isascii() or not text.isdigit():
        raise argparse.ArgumentTypeError("must be 0 or more")
    return int(text)


def _season_id(text: str) -> str:
    if not re.fullmatch(SEASON_ID_PATTERN, text) or text.endswith("\n"):
        raise argparse.ArgumentTypeError("use 1 to 64 lowercase letters, digits, '-' or '_'")
    return text


def add_parser(subcommands) -> argparse.ArgumentParser:
    command = subcommands.add_parser(
        "inspect", help="read-only views of the research packages (synthetic) and paper seasons"
    )
    actions = command.add_subparsers(dest="inspect_action", required=True)
    for view in VIEWS:
        action = actions.add_parser(
            view.action, help=view.summary.split(":")[0].split(". ")[0], description=view.summary
        )
        if view.season:
            action.add_argument("season_id", type=_season_id)
        action.add_argument("--state-dir", type=Path, default=None, help="the instance state dir")
        action.add_argument("--mode", default="paper", help="paper or dry_run; live is refused")
        action.add_argument("--execute", action="store_true", help="always refused")
        action.add_argument("--place-orders", action="store_true", help="always refused")
        action.add_argument("--limit", type=_limit, default=DEFAULT_LIMIT, help="items to print")
        action.add_argument("--offset", type=_offset, default=0, help="items to skip")
        action.add_argument("--json", action="store_true", help="print one JSON object")
        action.set_defaults(handler=run, view=view)
    return command


def run(arguments: argparse.Namespace) -> int:
    """Exit 0 with a view, whatever its state; 2 when refused or the module is off."""
    try:
        require_paper(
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
    found = arguments.view.build(
        open_research_data(state),
        getattr(arguments, "season_id", None),
        _mode(arguments.mode),
        arguments.limit,
        arguments.offset,
    )
    print(found.model_dump_json(indent=2) if arguments.json else views.render_text(found))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    add_parser(parser.add_subparsers(dest="trading_command", required=True))
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
