"""Stage-1 baselines: price features, a stdlib ridge, and the comparators it must beat.

**Features.** :func:`price_features` turns one name's history through a session into the 20
:data:`PRICE_FEATURES`. The inputs are total returns, dollar volume and the same-day range, so a
later split or dividend cannot change a past feature; adjusted price levels are not accepted.

**Ridge.** Features are mapped to centred cross-sectional ranks per as-of time
(:func:`rank_normalize`), then fitted by the normal equations with a Cholesky solve. All
training rows have the same weight: there is no sample-weight or outcome-weight argument.

**Comparators.** Random ranking, short-term reversal and low volatility (the trivial rules),
12-1 month momentum, and volatility-timed momentum. The published strategy scales the *portfolio*
by inverse volatility (Barroso and Santa-Clara 2015; Moreira and Muir 2017). One scale for all
names cannot change a ranking and an exposure is not a forecast, so here each name's momentum is
divided by its own volatility.

**Variance.** The long-run average and HAR (Corsi 2009) forecasts that ``scorecard_refs`` names
for variance targets.

Everything is stdlib, so the ridge is slow on a full panel. It is the reference implementation and
the tested path; ``workloads/trading-baseline`` runs LightGBM on the same rows.
"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from tessera_stats.rank_ic import average_ranks

from .records import QUANTILE_LEVELS, ForecastRecordError, parse_utc

#: Sessions of history :func:`price_features` needs.
FEATURE_HISTORY = 252
_MONTH = 21

PRICE_FEATURES: tuple[str, ...] = (
    "ret_1",
    "ret_5",
    "ret_10",
    "ret_21",
    "ret_63",
    "ret_126",
    "ret_252",
    "mom_12_1",
    "vol_21",
    "vol_63",
    "vol_252",
    "downside_vol_63",
    "max_ret_21",
    "min_ret_21",
    "skew_63",
    "drawdown_252",
    "rel_volume_1_21",
    "rel_volume_5_63",
    "range_1",
    "range_21",
)


def _finite_list(values: Sequence[float], name: str) -> list[float]:
    out = [float(value) for value in values]
    if not all(math.isfinite(value) for value in out):
        raise ValueError(f"{name} must be finite")
    return out


def _mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values)


def _std(values: Sequence[float]) -> float:
    centre = _mean(values)
    return math.sqrt(math.fsum((x - centre) ** 2 for x in values) / (len(values) - 1))


def price_features(
    total_returns: Sequence[float],
    dollar_volumes: Sequence[float],
    ranges: Sequence[float],
) -> dict[str, float]:
    """The 20 features of one name from its last :data:`FEATURE_HISTORY` sessions.

    Each sequence ends at the session the features are as of and has one value per session:
    simple total return including that day's split and dividend, dollar volume, and
    ``(high - low) / close``. Older sessions are ignored. A ratio whose denominator is 0 (no
    volume, no movement) is given its neutral value, 1 for relative volume and 0 for skew.
    """
    if not len(total_returns) == len(dollar_volumes) == len(ranges):
        raise ValueError("total_returns, dollar_volumes and ranges must have the same length")
    if len(total_returns) < FEATURE_HISTORY:
        raise ValueError(f"price features need {FEATURE_HISTORY} sessions of history")
    returns = _finite_list(total_returns[-FEATURE_HISTORY:], "total_returns")
    volumes = _finite_list(dollar_volumes[-FEATURE_HISTORY:], "dollar_volumes")
    spans = _finite_list(ranges[-FEATURE_HISTORY:], "ranges")
    if min(returns) < -1.0:
        raise ValueError("a total return cannot be below -1")
    if min(volumes) < 0.0 or min(spans) < 0.0:
        raise ValueError("dollar volumes and ranges must be non-negative")

    def growth(window: Sequence[float]) -> float:
        return math.prod(1.0 + value for value in window) - 1.0

    def relative(short: int, long: int) -> float:
        base = _mean(volumes[-long:])
        return _mean(volumes[-short:]) / base if base > 0.0 else 1.0

    quarter = returns[-63:]
    centre = _mean(quarter)
    second = _mean([(x - centre) ** 2 for x in quarter])
    third = _mean([(x - centre) ** 3 for x in quarter])
    level = peak = 1.0
    for value in returns:
        level *= 1.0 + value
        peak = max(peak, level)
    return {
        "ret_1": returns[-1],
        "ret_5": growth(returns[-5:]),
        "ret_10": growth(returns[-10:]),
        "ret_21": growth(returns[-21:]),
        "ret_63": growth(returns[-63:]),
        "ret_126": growth(returns[-126:]),
        "ret_252": growth(returns),
        "mom_12_1": growth(returns[:-_MONTH]),
        "vol_21": _std(returns[-21:]),
        "vol_63": _std(quarter),
        "vol_252": _std(returns),
        "downside_vol_63": math.sqrt(_mean([min(x, 0.0) ** 2 for x in quarter])),
        "max_ret_21": max(returns[-21:]),
        "min_ret_21": min(returns[-21:]),
        "skew_63": third / second**1.5 if second > 1e-18 else 0.0,
        "drawdown_252": level / peak - 1.0,
        "rel_volume_1_21": relative(1, 21),
        "rel_volume_5_63": relative(5, 63),
        "range_1": spans[-1],
        "range_21": _mean(spans[-21:]),
    }


# -- feature rows ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FeatureRow:
    """One name at one as-of time. A feature that is unknown is left out of ``features``.

    ``label`` is the realized target and ``label_known_at`` when it became known; both are set or
    neither is. A label known at or before its own ``as_of`` would be a lookahead and is refused.
    """

    as_of: str
    instrument: str
    features: Mapping[str, float]
    label: float | None = None
    label_known_at: str | None = None

    def __post_init__(self) -> None:
        as_of = parse_utc(self.as_of, "as_of")
        _finite_list(list(self.features.values()), f"features of {self.instrument}")
        if (self.label is None) != (self.label_known_at is None):
            raise ValueError("label and label_known_at are set together or not at all")
        if self.label is not None:
            _finite_list([self.label], "label")
            if parse_utc(self.label_known_at, "label_known_at") <= as_of:
                raise ValueError(
                    f"{self.instrument} at {self.as_of}: the label was known at or before as_of"
                )


def training_rows(rows: Sequence[FeatureRow], as_of: str) -> list[FeatureRow]:
    """The rows a model may be fitted on at ``as_of``: labelled, and the label already known.

    Judging by ``label_known_at`` also purges rows whose horizon overlaps ``as_of``.
    """
    # Times share one fixed-width UTC form, so text order is time order.
    parse_utc(as_of, "as_of")
    return [r for r in rows if r.label_known_at is not None and r.label_known_at <= as_of]


def by_as_of(rows: Sequence[FeatureRow]) -> dict[str, list[FeatureRow]]:
    """Rows grouped by as-of time (sorted) and ordered by instrument; repeats are refused."""
    groups: dict[str, list[FeatureRow]] = {}
    for row in sorted(rows, key=lambda item: (item.as_of, item.instrument)):
        members = groups.setdefault(row.as_of, [])
        if members and members[-1].instrument == row.instrument:
            raise ValueError(f"{row.instrument} appears twice at {row.as_of}")
        members.append(row)
    return groups


def rank_normalize(
    rows: Sequence[FeatureRow], feature_names: Sequence[str] = PRICE_FEATURES
) -> list[list[float]]:
    """Centred ranks in ``[-0.5, 0.5]`` of each feature across ``rows``, one vector per row.

    ``rows`` must share one as-of time, so nothing from another date enters. A missing or
    constant feature is 0, the middle of the cross-section.
    """
    if len({row.as_of for row in rows}) > 1:
        raise ValueError("rank_normalize takes the rows of one as-of time")
    matrix = [[0.0] * len(feature_names) for _ in rows]
    for column, name in enumerate(feature_names):
        present = [index for index, row in enumerate(rows) if name in row.features]
        if len(present) < 2:
            continue
        ranks = average_ranks([rows[index].features[name] for index in present])
        for index, rank in zip(present, ranks, strict=True):
            matrix[index][column] = (rank - 1.0) / (len(present) - 1.0) - 0.5
    return matrix


def design_matrix(
    rows: Sequence[FeatureRow], feature_names: Sequence[str] = PRICE_FEATURES
) -> tuple[list[list[float]], list[float]]:
    """Rank-normalized features and labels of labelled rows, by as-of time then instrument."""
    features: list[list[float]] = []
    labels: list[float] = []
    for members in by_as_of(rows).values():
        features.extend(rank_normalize(members, feature_names))
        for row in members:
            if row.label is None:
                raise ValueError("every training row needs a label")
            labels.append(float(row.label))
    return features, labels


# -- ridge ----------------------------------------------------------------------------------


def cholesky_solve(matrix: Sequence[Sequence[float]], rhs: Sequence[float]) -> list[float]:
    """Solve ``A x = b`` for a symmetric positive-definite ``A``; ``ValueError`` if it is not."""
    n = len(rhs)
    if len(matrix) != n or any(len(row) != n for row in matrix):
        raise ValueError("the matrix must be square and match the right-hand side")
    low = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1):
            rest = matrix[i][j] - math.fsum(low[i][k] * low[j][k] for k in range(j))
            if i == j:
                if not rest > 0.0:
                    raise ValueError("the matrix is not positive definite")
                low[i][i] = math.sqrt(rest)
            else:
                low[i][j] = rest / low[j][j]
    y = [0.0] * n
    for i in range(n):
        y[i] = (rhs[i] - math.fsum(low[i][k] * y[k] for k in range(i))) / low[i][i]
    x = [0.0] * n
    for i in reversed(range(n)):
        x[i] = (y[i] - math.fsum(low[k][i] * x[k] for k in range(i + 1, n))) / low[i][i]
    return x


@dataclass(frozen=True)
class RidgeModel:
    """``intercept + coefficients · x``."""

    coefficients: tuple[float, ...]
    intercept: float
    penalty: float

    def predict(self, features: Sequence[Sequence[float]]) -> list[float]:
        if any(len(row) != len(self.coefficients) for row in features):
            raise ValueError(f"each row needs {len(self.coefficients)} features")
        return [
            self.intercept + math.fsum(c * x for c, x in zip(self.coefficients, row, strict=True))
            for row in features
        ]


def fit_ridge(
    features: Sequence[Sequence[float]], labels: Sequence[float], penalty: float
) -> RidgeModel:
    """Minimize ``mean((y - b - w·x)²) + penalty |w|²``; the intercept is not penalized.

    ``penalty`` is per observation, so it means the same for any sample size. It must be positive,
    which also makes the system solvable when features are collinear.
    """
    if not math.isfinite(penalty) or penalty <= 0.0:
        raise ValueError("penalty must be a positive finite number")
    if len(features) != len(labels):
        raise ValueError("features and labels must have the same length")
    if len(features) < 2:
        raise ValueError("a ridge fit needs at least two rows")
    width = len(features[0])
    if width == 0 or any(len(row) != width for row in features):
        raise ValueError("every row must have the same, non-zero number of features")
    y = _finite_list(labels, "labels")
    columns = [_finite_list(column, "features") for column in zip(*features, strict=True)]
    n = len(y)
    centres = [_mean(column) for column in columns]
    label_mean = _mean(y)
    centred = [
        [value - centre for value in column]
        for column, centre in zip(columns, centres, strict=True)
    ]
    residual = [value - label_mean for value in y]
    gram = [[0.0] * width for _ in range(width)]
    for i in range(width):
        for j in range(i + 1):
            cell = math.fsum(a * b for a, b in zip(centred[i], centred[j], strict=True)) / n
            gram[i][j] = gram[j][i] = cell
        gram[i][i] += penalty
    moment = [
        math.fsum(a * b for a, b in zip(column, residual, strict=True)) / n for column in centred
    ]
    weights = cholesky_solve(gram, moment)
    intercept = label_mean - math.fsum(w * c for w, c in zip(weights, centres, strict=True))
    return RidgeModel(tuple(weights), intercept, penalty)


#: Residuals below this many cannot support the 0.01 and 0.99 levels.
MIN_RESIDUALS = 100


def residual_quantiles(residuals: Sequence[float]) -> tuple[float, ...]:
    """The 23 empirical quantiles of ``residuals`` (linear interpolation).

    Added to a prediction they give a forecast distribution with the same shape for every name.
    Pass residuals from dates after the fit: in-sample ones make the ranges too narrow.
    """
    ordered = sorted(_finite_list(residuals, "residuals"))
    if len(ordered) < MIN_RESIDUALS:
        raise ValueError(f"residual quantiles need at least {MIN_RESIDUALS} residuals")
    out = []
    for level in QUANTILE_LEVELS:
        place = level * (len(ordered) - 1)
        below = int(place)
        above = min(below + 1, len(ordered) - 1)
        out.append(ordered[below] + (place - below) * (ordered[above] - ordered[below]))
    return tuple(out)


def shifted_quantiles(
    predictions: Mapping[str, float], offsets: Sequence[float]
) -> dict[str, tuple[float, ...]]:
    """``{instrument: prediction + offset}`` for each quantile offset."""
    return {name: tuple(value + o for o in offsets) for name, value in predictions.items()}


# -- comparators ----------------------------------------------------------------------------


def random_ranking(rows: Sequence[FeatureRow], seed: int) -> dict[str, float]:
    """The no-skill comparator: uniform scores that depend on ``seed`` and ``as_of`` only."""
    names = sorted(row.instrument for row in rows)
    as_ofs = {row.as_of for row in rows}
    if len(as_ofs) != 1:
        raise ValueError("a comparator takes the rows of one as-of time")
    source = random.Random(f"tessera-trading-random-ranking|{int(seed)}|{as_ofs.pop()}")
    return {name: source.random() for name in names}


def _by_feature(rows: Sequence[FeatureRow], name: str, sign: float) -> dict[str, float]:
    return {row.instrument: sign * row.features[name] for row in rows if name in row.features}


def momentum_12_1(rows: Sequence[FeatureRow]) -> dict[str, float]:
    """Twelve-month return skipping the last month. Names without the feature get no score."""
    return _by_feature(rows, "mom_12_1", 1.0)


def volatility_timed_momentum(rows: Sequence[FeatureRow]) -> dict[str, float]:
    """12-1 momentum over the name's own 63-day volatility (see the module docstring)."""
    return {
        row.instrument: row.features["mom_12_1"] / row.features["vol_63"]
        for row in rows
        if "mom_12_1" in row.features and row.features.get("vol_63", 0.0) > 0.0
    }


def reversal(rows: Sequence[FeatureRow]) -> dict[str, float]:
    """Trivial rule: last month's losers first."""
    return _by_feature(rows, "ret_21", -1.0)


def low_volatility(rows: Sequence[FeatureRow]) -> dict[str, float]:
    """Trivial rule: the calmest names first."""
    return _by_feature(rows, "vol_63", -1.0)


#: The comparators that read features. ``random_ranking`` also takes a seed.
FEATURE_COMPARATORS = {
    "momentum_12_1": momentum_12_1,
    "volatility_timed_momentum": volatility_timed_momentum,
    "reversal": reversal,
    "low_volatility": low_volatility,
}


# -- variance references --------------------------------------------------------------------


def _variances(values: Sequence[float]) -> list[float]:
    out = _finite_list(values, "realized variances")
    if not out or min(out) < 0.0:
        raise ValueError("realized variances must be non-empty and non-negative")
    return out


def long_run_average_variance(realized: Sequence[float]) -> float:
    """The no-skill variance forecast: the unweighted mean of all past realized variances."""
    return _mean(_variances(realized))


@dataclass(frozen=True)
class HarModel:
    """Corsi's (2009) regression on daily, weekly and monthly mean variance."""

    model: RidgeModel = field(repr=False)
    horizon: int
    floor: float

    def forecast(self, realized: Sequence[float]) -> float:
        """Mean variance over the next ``horizon`` sessions, never below the training minimum."""
        values = _variances(realized)
        if len(values) < 22:
            raise ValueError("a HAR forecast needs 22 sessions")
        return max(self.floor, self.model.predict([_har_terms(values, len(values))])[0])


def _har_terms(
    values: Sequence[float], end: int, windows: Sequence[int] = (1, 5, 22)
) -> list[float]:
    return [_mean(values[end - window : end]) for window in windows]


def fit_har(realized: Sequence[float], horizon: int = 1) -> HarModel:
    """Fit HAR directly for ``horizon`` on past realized variances, oldest first.

    Least squares with a negligible ridge (1e-8 of the mean term variance) so that collinear
    terms stay solvable. The result is a direct forecast of the horizon mean, not an iterated one.
    """
    values = _variances(realized)
    if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
        raise ValueError("horizon must be a positive whole number of sessions")
    ends = range(22, len(values) - horizon + 1)
    if len(ends) < 30:
        raise ValueError("a HAR fit needs at least 30 training sessions after the first 22")
    positive = [value for value in values if value > 0.0]
    if not positive:
        raise ValueError("a HAR fit needs a positive realized variance")
    terms = [_har_terms(values, end) for end in ends]
    targets = [_mean(values[end : end + horizon]) for end in ends]
    scale = _mean([_std(column) ** 2 for column in zip(*terms, strict=True)])
    if scale == 0.0:
        raise ValueError("a HAR fit needs realized variances that vary")
    return HarModel(fit_ridge(terms, targets, 1e-8 * scale), horizon, min(positive))


def feature_row(payload: Mapping[str, object], feature_names: Sequence[str]) -> FeatureRow:
    """A :class:`FeatureRow` from one table record (CSV text or JSON values).

    Needs ``as_of``, ``instrument`` and a column for each feature; ``label`` and
    ``label_known_at`` are optional. A blank or null cell means unknown. Other columns are ignored.
    """
    missing = [n for n in ("as_of", "instrument", *feature_names) if n not in payload]
    if missing:
        raise ForecastRecordError("feature_table_invalid", f"a row lacks columns {missing}")

    def cell(name: str) -> object | None:
        value = payload.get(name)
        return None if value is None or value == "" else value

    def number(name: str) -> float | None:
        value = cell(name)
        try:
            if isinstance(value, bool):
                raise TypeError
            return None if value is None else float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            raise ForecastRecordError(
                "feature_table_invalid", f"{name}: {value!r} is not a number"
            ) from None

    known_at = cell("label_known_at")
    features = {name: value for name in feature_names if (value := number(name)) is not None}
    try:
        return FeatureRow(
            as_of=str(payload["as_of"]),
            instrument=str(payload["instrument"]),
            features=features,
            label=number("label"),
            label_known_at=None if known_at is None else str(known_at),
        )
    except ForecastRecordError:
        raise
    except ValueError as error:
        raise ForecastRecordError("feature_table_invalid", str(error)) from None
