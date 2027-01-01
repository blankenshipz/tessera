"""Where the risk and coverage diagnostics (``risk_regime.py``) are served.

``tessera.trading.routers`` -> :func:`build_router`: ``GET /trading/diagnostics/risk-regime``.
Read-only, ``data:read`` or a human of the instance, with the summary route's order of checks:
credentials, then the live-execution refusal, then the module gate.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from tessera_control.external_agent_api import Actor
from tessera_control.research_api_errors import CodedErrorRoute
from tessera_control.route_access import declare_routes
from tessera_control.store import Conflict
from tessera_control.trading_plugins import trading_enabled
from tessera_trading.risk_regime import RiskRegimeOut, risk_regime
from tessera_trading.safety import require_paper
from tessera_trading.summary_surfaces import (
    _RESPONSES,
    MODULE_DISABLED,
    LiveQuery,
    ModeQuery,
    Store,
    _mode,
)

RISK_REGIME_PATH = "/trading/diagnostics/risk-regime"


def _is_owner(store: Any, actor: Any) -> bool:
    """Whether owner-only fields may be shown: core's read predicate, which needs no automation
    label, not the decision gate. Every error is raised, so a failed check never reads as an
    answer."""
    return store.reads_as_owner(actor)


def build_router() -> APIRouter:
    router = APIRouter(route_class=CodedErrorRoute, tags=["trading", "experimental"])

    @router.get(RISK_REGIME_PATH, response_model=RiskRegimeOut, responses=_RESPONSES)
    def trading_risk_regime_route(
        request: Request,
        actor: Actor,
        store: Store,
        mode: ModeQuery = "paper",
        execute: LiveQuery = "false",
        place_orders: LiveQuery = "false",
    ) -> RiskRegimeOut:
        """Paper risk guardrails, and the latest recorded paper season's session coverage and
        drawdown headroom. Limits and metrics that were not set or recorded are null with a
        state. Locked-plan values are shown to the owner only. Writes nothing."""
        store.authorize(actor, "read")  # before the module gate: no enable-state leak
        require_paper(request.query_params.multi_items())
        if not trading_enabled():
            raise Conflict(MODULE_DISABLED)
        return risk_regime(store, owner=_is_owner(store, actor), mode=_mode(mode))

    declare_routes(router, {"GET " + RISK_REGIME_PATH: "read"})
    return router
