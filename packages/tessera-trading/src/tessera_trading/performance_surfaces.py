"""Where the paper performance and drawdown diagnostic (``performance.py``) is served.

``tessera.trading.routers`` -> :func:`build_router`: ``GET /trading/diagnostics/performance``.
Read-only, ``data:read`` or a human of the instance, with the summary route's order of checks:
credentials, then the live-execution refusal, then the module gate.
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from tessera_control.external_agent_api import Actor
from tessera_control.research_api_errors import CodedErrorRoute
from tessera_control.route_access import declare_routes
from tessera_control.store import Conflict
from tessera_control.trading_plugins import trading_enabled
from tessera_trading.performance import PerformanceOut, performance
from tessera_trading.risk_regime_surfaces import _is_owner
from tessera_trading.safety import require_paper
from tessera_trading.summary_surfaces import (
    _RESPONSES,
    MODULE_DISABLED,
    LiveQuery,
    ModeQuery,
    Store,
    _mode,
)

PERFORMANCE_PATH = "/trading/diagnostics/performance"


def build_router() -> APIRouter:
    router = APIRouter(route_class=CodedErrorRoute, tags=["trading", "experimental"])

    @router.get(PERFORMANCE_PATH, response_model=PerformanceOut, responses=_RESPONSES)
    def trading_performance_route(
        request: Request,
        actor: Actor,
        store: Store,
        mode: ModeQuery = "paper",
        execute: LiveQuery = "false",
        place_orders: LiveQuery = "false",
    ) -> PerformanceOut:
        """The paper equity, cumulative return, maximum drawdown and winning, losing and flat days
        of each contestant in the latest recorded paper season, from all of its completed paper
        days. Figures whose names end in ``_pct`` are percentages: 5.0 is 5%. When not every day
        can be read, only the latest equity is given. A file that cannot be verified is reported as
        damaged. Record digests are shown to the owner only. Live execution is disabled. Writes
        nothing."""
        store.authorize(actor, "read")  # before the module gate: no enable-state leak
        require_paper(request.query_params.multi_items())
        if not trading_enabled():
            raise Conflict(MODULE_DISABLED)
        return performance(store, owner=_is_owner(store, actor), mode=_mode(mode))

    declare_routes(router, {"GET " + PERFORMANCE_PATH: "read"})
    return router
