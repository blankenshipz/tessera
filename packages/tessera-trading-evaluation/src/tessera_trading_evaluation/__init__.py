"""Honest-evaluation views and factor controls for the Tessera Trading module.

A pure library, standard library only at import. ``views`` shows a scored panel in the fixed
report order, ``costs`` restates a result at other transaction costs, ``factors`` builds
trailing-only factor returns, ``controls`` regresses a strategy on them with HAC errors,
``cohorts`` and ``relative_skill`` hold the other descriptive measures, and ``report`` assembles
the digest-pinned record. Nothing here decides anything: no output carries a gate verdict.

``probabilistic`` scores forecast files against matured outcomes. It is the one module that needs
other distributions (the ``probabilistic`` extra), so its names are imported on first use and are
not in ``__all__``. Without them, or with a ``tessera-control`` too old for the scorecard,
``tessera_trading_evaluation.probabilistic_scorecard`` refuses with ``forecast_package_absent`` and
``hasattr`` is false. ``from tessera_trading_evaluation import probabilistic_scorecard`` then raises
Python's plain ``ImportError``. Everything else works either way.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from ._common import EVIDENCE_CLASSES, MIXED_EVIDENCE, EvaluationRefused, PeerPackageAbsent
from .cohorts import decile_gap, ic_stability, worst_drawdown
from .controls import (
    CONTROLS,
    control_regression,
    default_lag,
    ols_hac,
    strategy_from_view,
)
from .costs import (
    DEFAULT_BPS_GRID,
    CostSettings,
    LiquidityCostModel,
    break_even_bps,
    cost_sensitivity,
    liquidity_scaled_sensitivity,
)
from .factors import CONTROL_UNAVAILABLE, FACTORS, FactorWindows, factor_returns
from .relative_skill import (
    pairwise_relative_skill,
    relative_skill_table,
    traded_names_scores,
)
from .report import build_record, build_section, canonical_bytes, digest, seal
from .views import REPORT_ORDER, check_report_order, evaluation_views

if TYPE_CHECKING:
    from .probabilistic import CoMovement as CoMovement
    from .probabilistic import probabilistic_scorecard as probabilistic_scorecard

# Not in ``__all__``: a star import must work without the optional peers.
_PROBABILISTIC = ("CoMovement", "probabilistic_scorecard")
_PEERS = ("tessera_trading_forecast", "tessera_stats")

__all__ = [
    "CONTROLS",
    "CONTROL_UNAVAILABLE",
    "DEFAULT_BPS_GRID",
    "EVIDENCE_CLASSES",
    "FACTORS",
    "MIXED_EVIDENCE",
    "REPORT_ORDER",
    "CostSettings",
    "EvaluationRefused",
    "FactorWindows",
    "LiquidityCostModel",
    "break_even_bps",
    "build_record",
    "build_section",
    "canonical_bytes",
    "check_report_order",
    "control_regression",
    "cost_sensitivity",
    "decile_gap",
    "default_lag",
    "digest",
    "evaluation_views",
    "factor_returns",
    "ic_stability",
    "liquidity_scaled_sensitivity",
    "ols_hac",
    "pairwise_relative_skill",
    "relative_skill_table",
    "seal",
    "strategy_from_view",
    "traded_names_scores",
    "worst_drawdown",
]


def __getattr__(name: str) -> Any:
    """The names of ``probabilistic``, imported on first use."""
    if name not in _PROBABILISTIC:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    try:
        module = importlib.import_module(".probabilistic", __name__)
    except ImportError as error:  # a peer is absent, or too old to have a name used here
        if (error.name or "").split(".")[0] not in _PEERS:
            raise
        raise PeerPackageAbsent(
            "forecast_package_absent",
            f"{name} needs tessera-trading-forecast and a tessera-control whose tessera_stats has "
            f"the variogram score ({error})",
        ) from None
    return getattr(module, name)
