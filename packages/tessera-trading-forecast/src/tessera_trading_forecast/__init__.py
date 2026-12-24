"""Forecast records, baselines, surprise log and lookahead guards (Tessera Trading).

* ``records``: the frozen ``tessera-trading-forecast-v1`` file, its fingerprint and validator;
* ``baselines``: a stdlib ridge, its price features and the comparators it must beat;
* ``surprise``: PIT and surprise per stock-day against a forecast fingerprinted beforehand;
* ``scorecard_refs``: the no-skill reference and strong simple baseline of each target;
* ``lookahead``: guards against text and lifecycle leakage, over forecast records;
* ``cli``: ``tessera trading forecast validate|fingerprint|surprise``.

A forecaster states what it expects. It never states what to do: no format or function here
carries an action, a position or a P&L, and no score is weighted by outcome. The package needs
the standard library and ``tessera_stats`` only, and ships no data and no result.
"""

from .records import (
    COLUMNS,
    FORMAT,
    QUANTILE_LEVELS,
    ForecastFile,
    ForecastRecordError,
    ForecastRow,
    fingerprint,
    parse_forecast_bytes,
    read_forecast_file,
    write_forecast_file,
)

__all__ = [
    "COLUMNS",
    "FORMAT",
    "QUANTILE_LEVELS",
    "ForecastFile",
    "ForecastRecordError",
    "ForecastRow",
    "fingerprint",
    "parse_forecast_bytes",
    "read_forecast_file",
    "write_forecast_file",
]
