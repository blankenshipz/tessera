"""Where the paper positions and exposure diagnostic (``exposure.py``) is served.

``tessera.trading.routers`` -> :func:`build_router`: ``GET /trading/diagnostics/exposure``.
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
from tessera_trading.exposure import ExposureOut, exposure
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

EXPOSURE_PATH = "/trading/diagnostics/exposure"


def build_router() -> APIRouter:
    router = APIRouter(route_class=CodedErrorRoute, tags=["trading", "experimental"])

    @router.get(EXPOSURE_PATH, response_model=ExposureOut, responses=_RESPONSES)
    def trading_exposure_route(
        request: Request,
        actor: Actor,
        store: Store,
        mode: ModeQuery = "paper",
        execute: LiveQuery = "false",
        place_orders: LiveQuery = "false",
    ) -> ExposureOut:
        """The open paper positions and exposure of each contestant's book in the latest recorded
        paper season, by its newest completed paper day. Marks are recorded, not current. A day
        file that cannot be verified is reported as damaged. Guard limits and the record's digest
        are shown to the owner only. Live execution is disabled. Writes nothing."""
        store.authorize(actor, "read")  # before the module gate: no enable-state leak
        require_paper(request.query_params.multi_items())
        if not trading_enabled():
            raise Conflict(MODULE_DISABLED)
        return exposure(store, owner=_is_owner(store, actor), mode=_mode(mode))

    declare_routes(router, {"GET " + EXPOSURE_PATH: "read"})
    return router
