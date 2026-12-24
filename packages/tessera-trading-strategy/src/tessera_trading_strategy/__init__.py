"""Strategy glue for the Tessera Trading platform.

Joins the separately distributed trading packages into one run, described by a
:class:`StrategySpec`. This module exports the spec, the refusal codes and the check in
:mod:`.resampled_replay`. :mod:`.runner` does a whole run, :mod:`.score_client` has core score one,
and :mod:`.cli` is the command. The ``*_adapter`` modules join the optional packages. Places no
orders.

The names of :mod:`.daily`, one whole paper day, are exported too, but loaded on first use: the
spec and the codes need none of the packages a day joins.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from .errors import (
    DAY_INPUTS_CHANGED,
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
    PAPER_MODE_REQUIRED,
    SCORE_OUTPUT_UNBOUND,
    SEALED_WINDOW_FORBIDDEN,
    SEGMENT_DIGEST_MISMATCH,
    SESSION_WITHOUT_ROWS,
    UNMAPPED_CORRECTION_SYMBOL,
    UNRESOLVED_DELISTING_SHARE_EXCEEDED,
    StrategyError,
)
from .resampled_replay import (
    DEFAULT_RESAMPLES,
    FLAG_FRAGILE,
    FLAG_NONE,
    FLAG_OVERFIT,
    INVALID_RESAMPLED_REPLAY,
    REPLAY_BOOK_REFUSED,
    REPLAY_FORECAST_INVALID,
    REPLAY_NOT_COMPARABLE,
    RESAMPLE_REFUSED,
    MetricComparison,
    OverfitThresholds,
    ReplayBook,
    ReplayDraw,
    ReplayOutcome,
    ReplayTape,
    ResampledReplayReport,
    replay_tape_from_panel,
    run_resampled_replay,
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

if TYPE_CHECKING:
    from .daily import (
        PAPER_DAY_STAGES,
        PaperDayRequest,
        PaperDayResult,
        PaperDayStatus,
        abandon_paper_day,
        run_paper_day,
    )

__all__ = [
    "CALENDARS",
    "DAY_INPUTS_CHANGED",
    "DEFAULT_RESAMPLES",
    "EXCLUDED_LABEL_SHARE_EXCEEDED",
    "FLAG_FRAGILE",
    "FLAG_NONE",
    "FLAG_OVERFIT",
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
    "INVALID_RESAMPLED_REPLAY",
    "INVALID_STRATEGY_SPEC",
    "LATEST_MODE_FORBIDDEN",
    "MetricComparison",
    "NON_SESSION_ROW",
    "OPTIONAL_PACKAGE_ABSENT",
    "OUT_OF_CALENDAR_RANGE",
    "OverfitThresholds",
    "PAPER_DAY_STAGES",
    "PAPER_MODE_REQUIRED",
    "PaperDayRequest",
    "PaperDayResult",
    "PaperDayStatus",
    "REPLAY_BOOK_REFUSED",
    "REPLAY_FORECAST_INVALID",
    "REPLAY_NOT_COMPARABLE",
    "REPLAY_POLICIES",
    "RESAMPLE_REFUSED",
    "ReplayBook",
    "ReplayDraw",
    "ReplayOutcome",
    "ReplayTape",
    "ResampledReplayReport",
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
    "abandon_paper_day",
    "load_strategy_spec",
    "replay_tape_from_panel",
    "run_paper_day",
    "run_resampled_replay",
    "strategy_spec_digest",
    "validate_date_not_sealed",
]

_DAILY = frozenset(
    {
        "PAPER_DAY_STAGES",
        "PaperDayRequest",
        "PaperDayResult",
        "PaperDayStatus",
        "abandon_paper_day",
        "run_paper_day",
    }
)


def __getattr__(name: str) -> Any:
    if name in _DAILY:
        return getattr(import_module(".daily", __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
