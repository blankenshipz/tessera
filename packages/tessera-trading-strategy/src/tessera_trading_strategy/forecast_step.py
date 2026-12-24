"""The forecast step: feature rows in, one forecast file and one set of scores per session.

**Walk-forward.** Every decision session gets its own fit, on the rows whose label was known by
that session's decision time (``training_rows`` of ``tessera-trading-forecast``), and forecasts
only that session. That package's own entry point forecasts its last as-of time unless told
otherwise, so the loop is here.

**What leaves.** The files are in the forecast package's ``tessera-trading-forecast-v1`` format. The
book reads rank scores only and refuses a file's quantile rows, so :func:`session_forecast` hands
on ``ForecastFile.rank_scores`` for one target and horizon, with the file's own ``as_of``. A bare
score mapping would be dated by the period it trades in.
"""

from __future__ import annotations

import itertools
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path

from tessera_trading_forecast.baselines import (
    FeatureRow,
    by_as_of,
    design_matrix,
    fit_ridge,
    rank_normalize,
    training_rows,
)
from tessera_trading_forecast.records import (
    ForecastFile,
    forecast_filename,
    rank_score_rows,
    write_forecast_file,
)

from .book_step import SessionForecast
from .errors import StrategyError
from .feature_table import fixed_utc

FORECAST_SESSIONS_INVALID = "forecast_sessions_invalid"
FORECAST_WITHOUT_ROWS = "forecast_without_rows"
FORECAST_WITHOUT_SCORES = "forecast_without_scores"
FORECAST_FILE_EXISTS = "forecast_file_exists"
MODEL_UNSUPPORTED = "model_unsupported"
TRAINING_ROWS_INSUFFICIENT = "training_rows_insufficient"

RIDGE = "ridge"
RIDGE_PENALTY = 0.1  # the default of the trading-baseline workload
MIN_TRAINING_ROWS = 2  # what a ridge fit needs at all; a useful warm-up is the caller's choice


def session_forecast(
    forecast: ForecastFile, session: str, target: str, horizon: int
) -> SessionForecast:
    """The rank scores of ``forecast`` for one target and horizon, as made for ``session``.

    Quantile and sample rows are allowed in the file and left behind."""
    scores = forecast.rank_scores(target, horizon)
    if not scores:
        raise StrategyError(
            FORECAST_WITHOUT_SCORES,
            f"the {forecast.producer} file as of {forecast.as_of} has no rank scores for "
            f"{target} at horizon {horizon}",
        )
    return SessionForecast(session=session, as_of=forecast.as_of, scores=scores)


def _decision_times(decisions: Mapping[str, str | datetime]) -> dict[str, str]:
    """Session to as-of text in session order, which must be time order too."""
    times = {
        session: fixed_utc(moment, f"the decision time of {session}")
        if isinstance(moment, datetime)
        else moment
        for session, moment in sorted(decisions.items())
    }
    if not times:
        raise StrategyError(FORECAST_SESSIONS_INVALID, "a walk-forward needs a decision session")
    for (before, first), (after, second) in itertools.pairwise(times.items()):
        if first >= second:
            raise StrategyError(
                FORECAST_SESSIONS_INVALID,
                f"{after} is decided at {second}, not after {before} at {first}",
            )
    return times


def _fit_and_predict(
    known: Sequence[FeatureRow], today: Sequence[FeatureRow], penalty: float
) -> dict[str, float]:
    features, labels = design_matrix(known)
    values = fit_ridge(features, labels, penalty).predict(rank_normalize(today))
    return {row.instrument: value for row, value in zip(today, values, strict=True)}


def walk_forward(
    rows: Sequence[FeatureRow],
    decisions: Mapping[str, str | datetime],
    out_dir: str | Path,
    *,
    target: str,
    horizon: int,
    model: str = RIDGE,
    penalty: float = RIDGE_PENALTY,
    synthetic: bool = False,
) -> tuple[SessionForecast, ...]:
    """Fit and forecast at every session of ``decisions``; write the files; return the scores.

    ``rows`` are a feature table's, with the history before the fold as well. ``decisions`` maps
    each decision session of the fold to its decision time, the ``as_of`` of its rows. ``target``
    and ``horizon`` name what the rows' labels are; the rows themselves do not say.

    A session that cannot be forecast is refused, never skipped, and nothing is written unless
    every session can be. An existing forecast file is never overwritten.
    """
    if model != RIDGE:
        raise StrategyError(MODEL_UNSUPPORTED, f"{model!r} is not a model here; use {RIDGE!r}")
    times = _decision_times(decisions)
    tables = by_as_of(rows)

    files: dict[str, ForecastFile] = {}
    for session, as_of in times.items():
        today = tables.get(as_of)
        if today is None:
            raise StrategyError(
                FORECAST_WITHOUT_ROWS, f"{session}: no feature rows are as of {as_of}"
            )
        known = training_rows(rows, as_of)
        if len(known) < MIN_TRAINING_ROWS:
            raise StrategyError(
                TRAINING_ROWS_INSUFFICIENT,
                f"{session}: {len(known)} labels were known by {as_of}, "
                f"a fit needs {MIN_TRAINING_ROWS}",
            )
        scores = _fit_and_predict(known, today, penalty)
        found = rank_score_rows(as_of, target, horizon, scores)
        files[session] = ForecastFile(model, as_of, tuple(found), synthetic=synthetic)

    out = Path(out_dir)
    paths = {session: out / forecast_filename(model, item.as_of) for session, item in files.items()}
    for path in paths.values():
        if path.exists():
            raise StrategyError(FORECAST_FILE_EXISTS, f"{path.name} is already written")
    out.mkdir(parents=True, exist_ok=True)
    for session, item in files.items():
        write_forecast_file(paths[session], item)
    return tuple(
        session_forecast(item, session, target, horizon) for session, item in files.items()
    )
