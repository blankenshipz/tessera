"""Strategy glue for the Tessera Trading platform.

Joins the separately distributed trading packages into one run, described by a
:class:`StrategySpec`. This module exports the spec and the refusal codes; :mod:`.runner` does a
whole run, :mod:`.score_client` has core score one, and :mod:`.cli` is the command. The
``*_adapter`` modules join the optional packages. Places no orders.
"""

from __future__ import annotations

from .errors import (
    EXCLUDED_LABEL_SHARE_EXCEEDED,
    FORECAST_AS_OF_MISMATCH,
    FORECAST_DIGEST_MISMATCH,
    FORECAST_FILE_INVALID,
    FORECAST_NAMES_MISSING,
    FORECAST_NAMES_UNEXPECTED,
    FORECAST_NOT_BEFORE_FILL,
    FORECAST_PRODUCER_MISMATCH,
    FORECAST_SESSION_MISSING,
    FORECAST_SOURCE_INVALID,
    FORECAST_SYNTHETIC_MISMATCH,
    INVALID_PERIOD_COUNT,
    INVALID_STRATEGY_SPEC,
    LATEST_MODE_FORBIDDEN,
    NON_SESSION_ROW,
    OPTIONAL_PACKAGE_ABSENT,
    OUT_OF_CALENDAR_RANGE,
    SCORE_OUTPUT_UNBOUND,
    SEALED_WINDOW_FORBIDDEN,
    SEGMENT_DIGEST_MISMATCH,
    SESSION_WITHOUT_ROWS,
    UNMAPPED_CORRECTION_SYMBOL,
    UNRESOLVED_DELISTING_SHARE_EXCEEDED,
    StrategyError,
)
from .spec import (
    CALENDARS,
    REPLAY_POLICIES,
    SEALED_WINDOW_START,
    SPEC_FORMAT,
    ForecastSource,
    StrategySpec,
    load_strategy_spec,
    strategy_spec_digest,
    validate_date_not_sealed,
)

__all__ = [
    "CALENDARS",
    "EXCLUDED_LABEL_SHARE_EXCEEDED",
    "FORECAST_AS_OF_MISMATCH",
    "FORECAST_DIGEST_MISMATCH",
    "FORECAST_FILE_INVALID",
    "FORECAST_NAMES_MISSING",
    "FORECAST_NAMES_UNEXPECTED",
    "FORECAST_NOT_BEFORE_FILL",
    "FORECAST_PRODUCER_MISMATCH",
    "FORECAST_SESSION_MISSING",
    "FORECAST_SOURCE_INVALID",
    "FORECAST_SYNTHETIC_MISMATCH",
    "ForecastSource",
    "INVALID_PERIOD_COUNT",
    "INVALID_STRATEGY_SPEC",
    "LATEST_MODE_FORBIDDEN",
    "NON_SESSION_ROW",
    "OPTIONAL_PACKAGE_ABSENT",
    "OUT_OF_CALENDAR_RANGE",
    "REPLAY_POLICIES",
    "SCORE_OUTPUT_UNBOUND",
    "SEALED_WINDOW_FORBIDDEN",
    "SEALED_WINDOW_START",
    "SEGMENT_DIGEST_MISMATCH",
    "SESSION_WITHOUT_ROWS",
    "SPEC_FORMAT",
    "StrategyError",
    "StrategySpec",
    "UNMAPPED_CORRECTION_SYMBOL",
    "UNRESOLVED_DELISTING_SHARE_EXCEEDED",
    "load_strategy_spec",
    "strategy_spec_digest",
    "validate_date_not_sealed",
]
