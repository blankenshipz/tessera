"""Where the recent paper activity diagnostic (``paper_activity.py``) is served.

``tessera.trading.routers`` -> :func:`build_router`:
``GET /trading/diagnostics/paper-activity``. Read-only, ``data:read`` or a human of the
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
from tessera_trading.paper_activity import PaperActivityOut, paper_activity
from tessera_trading.safety import require_paper
from tessera_trading.summary_surfaces import (
    _RESPONSES,
    MODULE_DISABLED,
    LiveQuery,
    ModeQuery,
    Store,
    _mode,
)

PAPER_ACTIVITY_PATH = "/trading/diagnostics/paper-activity"


def build_router() -> APIRouter:
    router = APIRouter(route_class=CodedErrorRoute, tags=["trading", "experimental"])

    @router.get(PAPER_ACTIVITY_PATH, response_model=PaperActivityOut, responses=_RESPONSES)
    def trading_paper_activity_route(
        request: Request,
        actor: Actor,
        store: Store,
        mode: ModeQuery = "paper",
        execute: LiveQuery = "false",
        place_orders: LiveQuery = "false",
    ) -> PaperActivityOut:
        """The latest recorded paper season: its counts, its latest sessions and its newest ledger
        records. Entries are recorded forecasts, not orders or fills. Writes nothing."""
        store.authorize(actor, "read")  # before the module gate: no enable-state leak
        require_paper(request.query_params.multi_items())
        if not trading_enabled():
            raise Conflict(MODULE_DISABLED)
        return paper_activity(store, mode=_mode(mode))

    declare_routes(router, {"GET " + PAPER_ACTIVITY_PATH: "read"})
    return router
