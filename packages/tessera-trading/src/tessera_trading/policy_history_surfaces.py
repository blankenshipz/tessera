"""Where the policy and change history diagnostic (``policy_history.py``) is served.

``tessera.trading.routers`` -> :func:`build_router`:
``GET /trading/diagnostics/policy-history``. Read-only, ``data:read`` or a human of the
instance, with the summary route's order of checks: credentials, then the live-execution refusal,
then the module gate. The module's proposals also need what ``GET /modules/proposals`` needs.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from tessera_control.external_agent_api import Actor
from tessera_control.research_api_errors import CodedErrorRoute, refusal_status
from tessera_control.route_access import declare_routes
from tessera_control.store import Conflict
from tessera_control.trading_plugins import trading_enabled
from tessera_trading.policy_history import PolicyHistoryOut, policy_history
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

POLICY_HISTORY_PATH = "/trading/diagnostics/policy-history"


def _reads_modules(modules: Any, actor: Any) -> bool:
    """False when the module routes' own read gate answers 403. Any other error is raised."""
    try:
        modules.authorize_read(actor)
    except Exception as error:
        if refusal_status(error) != 403:
            raise
        return False
    return True


def build_router() -> APIRouter:
    router = APIRouter(route_class=CodedErrorRoute, tags=["trading", "experimental"])

    @router.get(POLICY_HISTORY_PATH, response_model=PolicyHistoryOut, responses=_RESPONSES)
    def trading_policy_history_route(
        request: Request,
        actor: Actor,
        store: Store,
        mode: ModeQuery = "paper",
        execute: LiveQuery = "false",
        place_orders: LiveQuery = "false",
    ) -> PolicyHistoryOut:
        """The Trading policy in force, and the newest stored changes of the module and its plans.
        Plans, their references and account ids are shown to the owner only, and module changes to
        callers who may read modules. Returns no configuration or rationale. Kill switch changes
        are not stored. Live execution is disabled. Writes nothing."""
        store.authorize(actor, "read")  # before the module gate: no enable-state leak
        require_paper(request.query_params.multi_items())
        if not trading_enabled():
            raise Conflict(MODULE_DISABLED)
        return policy_history(
            store,
            owner=_is_owner(store, actor),
            modules=_reads_modules(request.app.state.research_modules, actor),
            mode=_mode(mode),
        )

    declare_routes(router, {"GET " + POLICY_HISTORY_PATH: "read"})
    return router
