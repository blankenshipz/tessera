"""Where the active risk limits diagnostic (``risk_limits.py``) is served.

``tessera.trading.routers`` -> :func:`build_router`: ``GET /trading/diagnostics/risk-limits``.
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
from tessera_trading.risk_limits import RiskLimitsOut, risk_limits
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

RISK_LIMITS_PATH = "/trading/diagnostics/risk-limits"


def build_router() -> APIRouter:
    router = APIRouter(route_class=CodedErrorRoute, tags=["trading", "experimental"])

    @router.get(RISK_LIMITS_PATH, response_model=RiskLimitsOut, responses=_RESPONSES)
    def trading_risk_limits_route(
        request: Request,
        actor: Actor,
        store: Store,
        mode: ModeQuery = "paper",
        execute: LiveQuery = "false",
        place_orders: LiveQuery = "false",
    ) -> RiskLimitsOut:
        """Trading mode, the paper risk limits in force, and what is refused or needs attention
        now. A limit that is not set is null with a state. Locked-plan values and the plan's
        digest are shown to the owner only. Live execution is disabled. Writes nothing."""
        store.authorize(actor, "read")  # before the module gate: no enable-state leak
        require_paper(request.query_params.multi_items())
        if not trading_enabled():
            raise Conflict(MODULE_DISABLED)
        return risk_limits(store, owner=_is_owner(store, actor), mode=_mode(mode))

    declare_routes(router, {"GET " + RISK_LIMITS_PATH: "read"})
    return router
