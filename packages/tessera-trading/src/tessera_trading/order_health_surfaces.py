"""Where the paper order and execution health diagnostic (``order_health.py``) is served.

``tessera.trading.routers`` -> :func:`build_router`: ``GET /trading/diagnostics/order-health``.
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
from tessera_trading.order_health import OrderHealthOut, order_health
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

ORDER_HEALTH_PATH = "/trading/diagnostics/order-health"


def build_router() -> APIRouter:
    router = APIRouter(route_class=CodedErrorRoute, tags=["trading", "experimental"])

    @router.get(ORDER_HEALTH_PATH, response_model=OrderHealthOut, responses=_RESPONSES)
    def trading_order_health_route(
        request: Request,
        actor: Actor,
        store: Store,
        mode: ModeQuery = "paper",
        execute: LiveQuery = "false",
        place_orders: LiveQuery = "false",
    ) -> OrderHealthOut:
        """How the simulated paper orders of each contestant in the latest recorded paper season
        went, counted from its newest completed paper days, and the days that were abandoned. No
        order was sent anywhere. A file that cannot be verified is reported as damaged. Skipped,
        blocked and rejected orders are not recorded, so they are null. Reasons of abandoned days
        and record digests are shown to the owner only. Live execution is disabled. Writes
        nothing."""
        store.authorize(actor, "read")  # before the module gate: no enable-state leak
        require_paper(request.query_params.multi_items())
        if not trading_enabled():
            raise Conflict(MODULE_DISABLED)
        return order_health(store, owner=_is_owner(store, actor), mode=_mode(mode))

    declare_routes(router, {"GET " + ORDER_HEALTH_PATH: "read"})
    return router
