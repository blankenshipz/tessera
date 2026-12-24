"""What is left of a strategy's return after the common factors.

Ordinary least squares of the strategy's per-session return on an intercept (alpha) and the factor
returns of :mod:`.factors`, with Newey-West (HAC) standard errors: Bartlett weights
``1 - l / (lag + 1)`` and a ``T / (T - k)`` small-sample factor. The default lag is
``floor(4 (T / 100)^(2/9))``.

**Dates.** The strategy's ``date`` must be the session its return was *earned* in, not the day it
was decided; one day off and the controls explain nothing. :func:`strategy_from_view` takes it
from the views' ``return_date`` and refuses without one. Returns must span one session, as the
factors do.

**Missing controls.** A control that cannot be built is reported as ``control_unavailable`` and
``controls_complete`` is then false: the alpha shown did not face the full set. Sectors enter as
returns over the market with the first sector (alphabetically) left out as the reference, since
all of them together nearly repeat the market.

Descriptive only: estimates and standard errors, no threshold and no verdict.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from ._common import (
    EvaluationRefused,
    check_day,
    check_rows,
    check_series,
    finite,
    mean,
    merge_tags,
    tags,
)
from .factors import AVAILABLE, CONTROL_UNAVAILABLE
from .views import FIRST_VIEW, check_report_order

CONTROLS = ("market", "sector", "size", "momentum", "reversal", "volatility_timed_momentum")
MIN_RESIDUAL_DF = 20
LAG_RULE = "floor(4*(T/100)^(2/9))"
_PIVOT_FLOOR = 1e-10

Matrix = list[list[float]]


def default_lag(observations: int) -> int:
    """The Newey-West rule of thumb, never more than ``observations - 1``."""
    return min(math.floor(4 * (observations / 100) ** (2 / 9)), observations - 1)


def _invert(matrix: Matrix) -> Matrix:
    """Gauss-Jordan elimination with partial pivoting; refuses a (nearly) singular matrix."""
    size = len(matrix)
    work = [[*row, *(float(i == j) for j in range(size))] for i, row in enumerate(matrix)]
    for column in range(size):
        pivot = max(range(column, size), key=lambda r: abs(work[r][column]))
        if abs(work[pivot][column]) < _PIVOT_FLOOR:
            raise EvaluationRefused("design_singular", "the factors are collinear")
        work[column], work[pivot] = work[pivot], work[column]
        scale = work[column][column]
        work[column] = [value / scale for value in work[column]]
        for r in range(size):
            if r != column and work[r][column] != 0.0:
                factor = work[r][column]
                work[r] = [a - factor * b for a, b in zip(work[r], work[column], strict=True)]
    return [row[size:] for row in work]


def _multiply(left: Matrix, right: Matrix) -> Matrix:
    columns = list(zip(*right, strict=True))
    return [
        [math.fsum(a * b for a, b in zip(row, column, strict=True)) for column in columns]
        for row in left
    ]


def _transpose(matrix: Matrix) -> Matrix:
    return [list(column) for column in zip(*matrix, strict=True)]


def ols_hac(
    y: Sequence[float], columns: Mapping[str, Sequence[float]], *, lag: int | None = None
) -> dict[str, Any]:
    """Regress ``y`` on an intercept and ``columns``.

    Columns are centred and scaled to unit variance to solve, so the singularity check does not
    depend on units, and estimates and covariance are mapped back. ``t_stat`` is ``None`` when the
    fit is exact and the standard error is 0."""
    target = [finite(value, "y") for value in y]
    names, n, k = list(columns), len(target), len(columns) + 1
    if n <= k:
        raise EvaluationRefused("too_few_observations", f"{n} observations for {k} coefficients")
    if lag is None:
        lag, rule = default_lag(n), LAG_RULE
    else:
        rule = "explicit"
        if isinstance(lag, bool) or not isinstance(lag, int) or not 0 <= lag < n:
            raise EvaluationRefused("parameter_invalid", f"lag must be an integer in [0, {n})")

    scaled: Matrix = [[1.0] * n]
    # Maps the centred, scaled coefficients back to the original units.
    back = [[float(i == j) for j in range(k)] for i in range(k)]
    for j, name in enumerate(names, start=1):
        values = [finite(value, name) for value in columns[name]]
        if len(values) != n:
            raise EvaluationRefused("series_invalid", f"{name} and y differ in length")
        centre = mean(values)
        spread = math.sqrt(math.fsum((v - centre) ** 2 for v in values) / n)
        if spread <= 1e-12 * max(abs(v) for v in values):
            raise EvaluationRefused("design_singular", f"{name} does not vary")
        scaled.append([(v - centre) / spread for v in values])
        back[j][j] = 1.0 / spread
        back[0][j] = -centre / spread

    design = _transpose(scaled)
    inverse = _invert([[value / n for value in row] for row in _multiply(scaled, design)])
    moments = [[math.fsum(a * b for a, b in zip(row, target, strict=True)) / n] for row in scaled]
    fitted = _multiply(inverse, moments)
    residuals = [
        value - math.fsum(a * g[0] for a, g in zip(row, fitted, strict=True))
        for value, row in zip(target, design, strict=True)
    ]
    rss = math.fsum(e * e for e in residuals)
    if rss <= 1e-20 * math.fsum(v * v for v in target):  # an exact fit, up to rounding
        rss, residuals = 0.0, [0.0] * n

    scores = [[e * z for z in row] for e, row in zip(residuals, design, strict=True)]
    middle = [[0.0] * k for _ in range(k)]
    for shift in range(lag + 1):
        weight = 1.0 - shift / (lag + 1)
        cross = _multiply(_transpose(scores[shift:]), scores[: n - shift])
        for i in range(k):
            for j in range(k):
                term = cross[i][j] if shift == 0 else cross[i][j] + cross[j][i]
                middle[i][j] += weight * term / n
    covariance = _multiply(_multiply(inverse, middle), inverse)
    covariance = _multiply(_multiply(back, covariance), _transpose(back))
    estimates = _multiply(back, fitted)

    def coefficient(i: int) -> dict[str, float | None]:
        variance = max(covariance[i][i], 0.0) / (n - k)  # (1 / n) x n / (n - k)
        error = math.sqrt(variance)
        value = estimates[i][0]
        return {
            "estimate": value,
            "std_error": error,
            "t_stat": value / error if error > 0 else None,
        }

    centre = mean(target)
    tss = math.fsum((v - centre) ** 2 for v in target)
    return {
        "alpha": coefficient(0),
        "betas": {name: coefficient(j) for j, name in enumerate(names, start=1)},
        "observations": n,
        "residual_df": n - k,
        "r_squared": 1.0 - rss / tss if tss > 0 else None,
        "standard_errors": {
            "method": "newey_west",
            "kernel": "bartlett",
            "lag": lag,
            "lag_rule": rule,
            "small_sample_factor": "T/(T-k)",
        },
    }


def strategy_from_view(section: Mapping[str, Any], view: str = FIRST_VIEW) -> list[dict[str, Any]]:
    """A view's net returns, dated by the session they were earned in."""
    check_report_order(section.get("views"))
    chosen = next((item for item in section["views"] if item["view"] == view), None)
    if chosen is None:
        raise EvaluationRefused("parameter_invalid", f"there is no view {view!r}")
    if any("return_date" not in point for point in chosen["series"]):
        raise EvaluationRefused(
            "return_date_missing", "the controls need the session each return was earned in"
        )
    carried = merge_tags(section)
    return [
        {"date": point["return_date"], "value": point["net_return"], **carried}
        for point in chosen["series"]
    ]


def control_regression(
    strategy: Sequence[Mapping[str, Any]],
    factors: Mapping[str, Any],
    *,
    lag: int | None = None,
) -> dict[str, Any]:
    """Alpha and betas of ``strategy`` (``{date, value}`` records) on the output of
    :func:`~.factors.factor_returns`, over the sessions where every control applied has a value.

    Needs ``MIN_RESIDUAL_DF`` more observations than coefficients."""
    rows = check_rows(strategy, "strategy")
    days, values = check_series(rows, "strategy")
    sessions = {
        check_day(row.get("date"), "factor returns date"): row
        for row in check_rows(factors.get("returns"), "factor returns")
    }

    status: dict[str, dict[str, Any]] = {}
    columns: dict[str, dict[str, Any]] = {}
    for name in CONTROLS:
        if name == "sector":
            status[name] = _sector_columns(factors.get("sector"), sessions, columns)
            continue
        series = {day: row.get(name) for day, row in sessions.items()}
        if any(value is not None for value in series.values()):
            columns[name] = series
            status[name] = {"status": "applied"}
        else:
            reported = (factors.get("factors") or {}).get(name) or {}
            reason = reported.get("reason", "factor_missing")
            status[name] = {"status": CONTROL_UNAVAILABLE, "reason": reason}
    if not columns:
        raise EvaluationRefused("no_controls", "no control could be built")

    matched = [(day, value) for day, value in zip(days, values, strict=True) if day in sessions]
    used = [
        (day, value)
        for day, value in matched
        if all(column[day] is not None for column in columns.values())
    ]
    needed = len(columns) + 1 + MIN_RESIDUAL_DF
    if len(used) < needed:
        raise EvaluationRefused(
            "too_few_observations",
            f"{len(used)} sessions have the strategy and every control applied; {needed} needed",
        )
    fit = ols_hac(
        [value for _, value in used],
        {name: [column[day] for day, _ in used] for name, column in columns.items()},
        lag=lag,
    )
    return {
        **merge_tags(tags(rows), factors),
        **fit,
        "controls": status,
        "controls_complete": all(item["status"] == "applied" for item in status.values()),
        "unit": "return per session",
        "first_date": used[0][0],
        "last_date": used[-1][0],
        "sessions_without_factors": len(days) - len(matched),
        "sessions_with_incomplete_factors": len(matched) - len(used),
    }


def _sector_columns(
    sector: Any, sessions: Mapping[str, Mapping[str, Any]], columns: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """Add a column per sector but the reference; a missing sector is always reported."""
    if not isinstance(sector, Mapping) or sector.get("status") != AVAILABLE:
        reason = sector.get("reason") if isinstance(sector, Mapping) else None
        return {"status": CONTROL_UNAVAILABLE, "reason": reason or "sector_missing"}
    reference, *others = sorted(sector["sectors"])
    if not others:
        return {"status": CONTROL_UNAVAILABLE, "reason": "single_sector"}
    for label in others:
        columns[f"sector:{label}"] = {
            day: (row.get("sector") or {}).get(label) for day, row in sessions.items()
        }
    return {"status": "applied", "reference_sector": reference, "sectors": [reference, *others]}
