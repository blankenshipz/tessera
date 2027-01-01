"""Where the paper contestant status and promotion readiness diagnostic (``contestants.py``) is
served.

``tessera.trading.routers`` -> :func:`build_router`: ``GET /trading/diagnostics/contestants``.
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
from tessera_trading.contestants import ContestantsOut, contestants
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

CONTESTANTS_PATH = "/trading/diagnostics/contestants"


def build_router() -> APIRouter:
    router = APIRouter(route_class=CodedErrorRoute, tags=["trading", "experimental"])

    @router.get(CONTESTANTS_PATH, response_model=ContestantsOut, responses=_RESPONSES)
    def trading_contestants_route(
        request: Request,
        actor: Actor,
        store: Store,
        mode: ModeQuery = "paper",
        execute: LiveQuery = "false",
        place_orders: LiveQuery = "false",
    ) -> ContestantsOut:
        """Where each contestant of the latest recorded paper season stands: whether its paper days
        are complete, waiting, missing, abandoned or damaged, how many there are of each, and which
        promotion gates it passes, fails or has no record for. A count that is not known is null,
        never 0. Record digests are shown to the owner only. It approves and promotes nothing: live
        execution and live promotion are disabled. Writes nothing."""
        store.authorize(actor, "read")  # before the module gate: no enable-state leak
        require_paper(request.query_params.multi_items())
        if not trading_enabled():
            raise Conflict(MODULE_DISABLED)
        return contestants(store, owner=_is_owner(store, actor), mode=_mode(mode))

    declare_routes(router, {"GET " + CONTESTANTS_PATH: "read"})
    return router
