"""Where the promotion readiness diagnostic (``promotion_readiness.py``) is served.

``tessera.trading.routers`` -> :func:`build_router`:
``GET /trading/diagnostics/promotion-readiness``. Read-only, ``data:read`` or a human of the
instance, with the summary route's order of checks: credentials, then the live-execution refusal,
then the module gate.
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from tessera_control.external_agent_api import Actor
from tessera_control.research_api_errors import CodedErrorRoute
from tessera_control.route_access import declare_routes
from tessera_control.store import Conflict
from tessera_control.trading_plugins import trading_enabled
from tessera_trading.promotion_readiness import PromotionReadinessOut, promotion_readiness
from tessera_trading.safety import require_paper
from tessera_trading.summary_surfaces import (
    _RESPONSES,
    MODULE_DISABLED,
    LiveQuery,
    ModeQuery,
    Store,
    _mode,
)

PROMOTION_READINESS_PATH = "/trading/diagnostics/promotion-readiness"


def build_router() -> APIRouter:
    router = APIRouter(route_class=CodedErrorRoute, tags=["trading", "experimental"])

    @router.get(
        PROMOTION_READINESS_PATH, response_model=PromotionReadinessOut, responses=_RESPONSES
    )
    def trading_promotion_readiness_route(
        request: Request,
        actor: Actor,
        store: Store,
        mode: ModeQuery = "paper",
        execute: LiveQuery = "false",
        place_orders: LiveQuery = "false",
    ) -> PromotionReadinessOut:
        """Trading mode, and which promotion gates each contestant of the latest recorded paper
        season passes, fails or has no record for. A missing record never counts as a pass. It
        approves nothing: live execution is disabled. Writes nothing."""
        store.authorize(actor, "read")  # before the module gate: no enable-state leak
        require_paper(request.query_params.multi_items())
        if not trading_enabled():
            raise Conflict(MODULE_DISABLED)
        return promotion_readiness(store, mode=_mode(mode))

    declare_routes(router, {"GET " + PROMOTION_READINESS_PATH: "read"})
    return router
