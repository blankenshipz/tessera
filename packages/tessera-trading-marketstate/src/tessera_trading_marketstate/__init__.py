"""Point-in-time market state and regime-overlap diagnostics for the Tessera Trading module.

A pure library. ``state`` builds a session's market features from what was known at its decision
time, and says which are missing and why. ``overlap`` compares a recent window of states with the
history before it, using the shift benchmark's own arithmetic. Neither fills a missing value, and
nothing here places an order.
"""

from __future__ import annotations

from ._common import MarketStateRefused
from .overlap import FeatureAvailability, OverlapReport, OverlapRule, StateRow, compare_windows
from .state import (
    FEATURES,
    MARKET_FEATURES,
    OPTIONAL_FEATURES,
    RATE_FEATURES,
    REASONS,
    FeatureValue,
    MarketState,
    NormalisationRule,
    NormalisedState,
    ReturnTable,
    SeriesRule,
    SourceUse,
    StateConfig,
    average_correlation,
    build_state,
    build_states,
    normalise_states,
)

__all__ = [
    "FEATURES",
    "MARKET_FEATURES",
    "OPTIONAL_FEATURES",
    "RATE_FEATURES",
    "REASONS",
    "FeatureAvailability",
    "FeatureValue",
    "MarketState",
    "MarketStateRefused",
    "NormalisationRule",
    "NormalisedState",
    "OverlapReport",
    "OverlapRule",
    "ReturnTable",
    "SeriesRule",
    "SourceUse",
    "StateConfig",
    "StateRow",
    "average_correlation",
    "build_state",
    "build_states",
    "compare_windows",
    "normalise_states",
]
