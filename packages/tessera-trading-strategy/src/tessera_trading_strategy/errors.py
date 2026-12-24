"""The one refusal type of this package and its stable codes."""

from __future__ import annotations

INVALID_STRATEGY_SPEC = "invalid_strategy_spec"
SEALED_WINDOW_FORBIDDEN = "sealed_window_forbidden"
LATEST_MODE_FORBIDDEN = "latest_mode_forbidden"
SEGMENT_DIGEST_MISMATCH = "segment_digest_mismatch"
UNMAPPED_CORRECTION_SYMBOL = "unmapped_correction_symbol"
SESSION_WITHOUT_ROWS = "session_without_rows"
NON_SESSION_ROW = "non_session_row"
OUT_OF_CALENDAR_RANGE = "out_of_calendar_range"
EXCLUDED_LABEL_SHARE_EXCEEDED = "excluded_label_share_exceeded"
UNRESOLVED_DELISTING_SHARE_EXCEEDED = "unresolved_delisting_share_exceeded"
FORECAST_NOT_BEFORE_FILL = "forecast_not_before_fill"
INVALID_PERIOD_COUNT = "invalid_period_count"
OPTIONAL_PACKAGE_ABSENT = "optional_package_absent"
SCORE_OUTPUT_UNBOUND = "score_output_unbound"  # the code core's scorer uses


class StrategyError(Exception):
    """Something this package will not do. ``code`` names the reason, ``detail`` explains it."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")
