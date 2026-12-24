"""Honest-evaluation views and factor controls for the Tessera Trading module.

A pure library, standard library only at import. ``views`` shows a scored panel in the fixed
report order, ``factors`` builds trailing-only factor returns, ``controls`` regresses a strategy on
them with HAC errors, ``cohorts`` and ``relative_skill`` hold the other descriptive measures, and
``report`` assembles the digest-pinned record. Nothing here decides anything: no output carries a
gate verdict.
"""

from __future__ import annotations

from ._common import EVIDENCE_CLASSES, MIXED_EVIDENCE, EvaluationRefused
from .cohorts import decile_gap, ic_stability, worst_drawdown
from .controls import (
    CONTROLS,
    control_regression,
    default_lag,
    ols_hac,
    strategy_from_view,
)
from .factors import CONTROL_UNAVAILABLE, FACTORS, FactorWindows, factor_returns
from .relative_skill import (
    pairwise_relative_skill,
    relative_skill_table,
    traded_names_scores,
)
from .report import build_record, build_section, canonical_bytes, digest, seal
from .views import REPORT_ORDER, check_report_order, evaluation_views

__all__ = [
    "CONTROLS",
    "CONTROL_UNAVAILABLE",
    "EVIDENCE_CLASSES",
    "FACTORS",
    "MIXED_EVIDENCE",
    "REPORT_ORDER",
    "EvaluationRefused",
    "FactorWindows",
    "build_record",
    "build_section",
    "canonical_bytes",
    "check_report_order",
    "control_regression",
    "decile_gap",
    "default_lag",
    "digest",
    "evaluation_views",
    "factor_returns",
    "ic_stability",
    "ols_hac",
    "pairwise_relative_skill",
    "relative_skill_table",
    "seal",
    "strategy_from_view",
    "traded_names_scores",
    "worst_drawdown",
]
