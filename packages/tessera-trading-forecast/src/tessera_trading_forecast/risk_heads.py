"""The volatility head: a dated HAR realized-variance forecast per name and horizon.

**Model.** The heterogeneous autoregressive regression of Corsi (2009). The mean realized variance
of the next ``h`` sessions is regressed on the last session's variance and on its means over the
last 5 and 22 sessions. Each name and each horizon has its own fit, and each horizon is a direct
forecast, never a chain of one-session forecasts. Nothing is pooled across names.

**What is known when.** A realized variance is usable at ``as_of`` only when its ``known_at`` is
at or before ``as_of``. That holds for the terms of the forecast and for the terms and target of
every training row, so a row whose target window is not complete and known by ``as_of`` is not
fitted on. An observation known later changes neither a fit nor a forecast; it is only counted, in
``excluded_not_yet_known``.

**Gaps.** The caller states the session calendar. A session without a usable variance is a gap: it
is never filled with zero or an earlier value, and no window is stretched across it. Training rows
that touch a gap are skipped and counted. A name whose latest windows touch one gets no forecast.
Every requested name and horizon is either in :attr:`HarReport.forecasts` or, with a reason and
counts, in :attr:`HarReport.unavailable`.

**Limits.** HAR is a linear regression on past variance. It reacts to a jump after the fact, says
nothing about scheduled events, and extrapolates when today's terms are outside the training range,
which ``extrapolated`` marks. It cannot tell whether the calendar it was given is up to date: check
:attr:`HarReport.days_since_last_session`. The output is a point forecast of a mean variance, with
no range around it.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from .baselines import _har_terms, _mean, _std, fit_ridge
from .records import _INSTRUMENT, parse_utc

HAR_METHOD = "har_direct_ridge"
HAR_VERSION = 1
#: Sessions in the daily, weekly and monthly terms.
HAR_WINDOWS = (1, 5, 22)
HAR_HORIZONS = (1, 5, 22)
#: Training rows a fit needs, as in :func:`~tessera_trading_forecast.baselines.fit_har`. With the
#: default windows, a name without gaps needs ``22 + 30 + h - 1`` sessions.
MIN_TRAINING_ROWS = 30
#: Ridge penalty as a share of the mean variance of the three terms. Negligible: it only keeps
#: collinear terms solvable, and equals the one in ``fit_har``.
RIDGE_SHARE = 1e-8

NO_KNOWN_OBSERVATIONS = "no_known_observations"
RECENT_WINDOW_INCOMPLETE = "recent_window_incomplete"
TOO_FEW_TRAINING_ROWS = "too_few_training_rows"
NO_POSITIVE_VARIANCE = "no_positive_variance"
NO_VARIATION = "no_variation"
#: The arithmetic left the floating-point range, as with variances near 1e160, or the regression
#: could not be solved.
NUMERIC_FAILURE = "numeric_failure"


def _instrument(value: object) -> str:
    if not isinstance(value, str) or not _INSTRUMENT.fullmatch(value):
        raise ValueError(f"{value!r} is not an instrument id")
    return value


@dataclass(frozen=True)
class RealizedVariance:
    """One name's realized variance over the session that ends at ``session``.

    ``known_at`` is when the value could first be used. It defaults to ``session``, which is right
    only when the value is computed from that session's own prices at its close. State it when the
    data arrive later.
    """

    instrument: str
    session: str
    value: float
    known_at: str | None = None

    def __post_init__(self) -> None:
        _instrument(self.instrument)
        session = parse_utc(self.session, "session")
        if self.known_at is None:
            object.__setattr__(self, "known_at", self.session)
        elif parse_utc(self.known_at, "known_at") < session:
            raise ValueError(f"{self.instrument} at {self.session}: known before the session ended")
        if isinstance(self.value, bool) or not isinstance(self.value, (int, float)):
            raise ValueError(f"{self.value!r} is not a number")
        if not 0.0 <= self.value < math.inf:
            raise ValueError("a realized variance must be non-negative and finite")
        object.__setattr__(self, "value", float(self.value) + 0.0)  # -0.0 becomes 0.0


@dataclass(frozen=True)
class HarFit:
    """One name's regression for one horizon, and what it was fitted on."""

    instrument: str
    horizon: int
    windows: tuple[int, int, int]
    #: Daily, weekly and monthly, in the order of ``windows``.
    coefficients: tuple[float, ...]
    intercept: float
    #: The penalty given to :func:`~tessera_trading_forecast.baselines.fit_ridge`.
    penalty: float
    floor: float
    training_rows: int
    #: Rows not fitted on because a window or target touched a gap.
    rows_skipped_for_gaps: int
    #: The sessions of the first and last row's terms, and the last session of any target.
    first_training_session: str
    last_training_session: str
    last_target_session: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "method": HAR_METHOD,
            "version": HAR_VERSION,
            "windows": list(self.windows),
            "coefficients": list(self.coefficients),
            "intercept": self.intercept,
            "penalty": self.penalty,
            "floor": self.floor,
            "training_rows": self.training_rows,
            "rows_skipped_for_gaps": self.rows_skipped_for_gaps,
            "first_training_session": self.first_training_session,
            "last_training_session": self.last_training_session,
            "last_target_session": self.last_target_session,
        }


@dataclass(frozen=True)
class HarForecast:
    """The mean variance expected over the ``horizon`` sessions after ``last_session``."""

    instrument: str
    horizon: int
    as_of: str
    last_session: str
    variance: float
    #: The regression's own value. ``variance`` is this or the floor, whichever is larger.
    unfloored: float
    floor_applied: bool
    #: Daily, weekly and monthly mean variance through ``last_session``.
    terms: tuple[float, ...]
    #: Whether any of ``terms`` is below the least or above the greatest value that term had in the
    #: training rows. Each term is compared alone, so False does not rule out a new combination.
    extrapolated: bool
    fit: HarFit
    #: Observations of this name left out because they became known after ``as_of``. It describes
    #: the input, not the forecast, so it does not take part in equality.
    excluded_not_yet_known: int = field(default=0, compare=False)

    def as_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument,
            "horizon": self.horizon,
            "as_of": self.as_of,
            "last_session": self.last_session,
            "variance": self.variance,
            "unfloored": self.unfloored,
            "floor_applied": self.floor_applied,
            "terms": list(self.terms),
            "extrapolated": self.extrapolated,
            "fit": self.fit.as_dict(),
            "excluded_not_yet_known": self.excluded_not_yet_known,
        }


@dataclass(frozen=True)
class HarUnavailable:
    """A requested name and horizon without a forecast, and why."""

    instrument: str
    horizon: int
    as_of: str
    #: One of the reason codes of this module, e.g. :data:`TOO_FEW_TRAINING_ROWS`.
    reason: str
    detail: str
    #: Usable observations, and the training rows they allow.
    observations: int
    training_rows: int
    excluded_not_yet_known: int = field(default=0, compare=False)

    def as_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument,
            "horizon": self.horizon,
            "as_of": self.as_of,
            "reason": self.reason,
            "detail": self.detail,
            "observations": self.observations,
            "training_rows": self.training_rows,
            "excluded_not_yet_known": self.excluded_not_yet_known,
        }


@dataclass(frozen=True)
class HarReport:
    """Every requested name and horizon at ``as_of``, by instrument then horizon."""

    as_of: str
    forecasts: tuple[HarForecast, ...]
    unavailable: tuple[HarUnavailable, ...]
    #: The last session of the calendar at or before ``as_of``, which every forecast starts from.
    #: ``None`` when there is none.
    last_session: str | None = None

    @property
    def days_since_last_session(self) -> float | None:
        """Calendar days from ``last_session`` to ``as_of``.

        More than a weekend or holiday explains means that ``sessions`` was not kept up to date, and
        the forecasts are for sessions that have already passed.
        """
        if self.last_session is None:
            return None
        age = parse_utc(self.as_of, "as_of") - parse_utc(self.last_session, "last_session")
        return age / timedelta(days=1)

    def variances(self, horizon: int) -> dict[str, float]:
        """``{instrument: variance}`` for one horizon. Unavailable names are absent."""
        return {row.instrument: row.variance for row in self.forecasts if row.horizon == horizon}

    def as_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of,
            "last_session": self.last_session,
            "days_since_last_session": self.days_since_last_session,
            "forecasts": [row.as_dict() for row in self.forecasts],
            "unavailable": [row.as_dict() for row in self.unavailable],
        }


def _whole(value: object, name: str, least: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < least:
        raise ValueError(f"{name} must be a whole number, at least {least}")
    return value


def _positive(value: float, name: str) -> float:
    if isinstance(value, bool) or not 0.0 < value < math.inf:
        raise ValueError(f"{name} must be a positive finite number")
    return float(value)


def _increasing(values: Sequence[int], name: str) -> tuple[int, ...]:
    out = tuple(_whole(value, name) for value in values)
    if not out or any(b <= a for a, b in zip(out, out[1:], strict=False)):
        raise ValueError(f"{name} must be non-empty and strictly increasing")
    return out


def har_forecasts(
    observations: Iterable[RealizedVariance],
    *,
    as_of: str,
    sessions: Sequence[str],
    instruments: Iterable[str] | None = None,
    horizons: Sequence[int] = HAR_HORIZONS,
    windows: Sequence[int] = HAR_WINDOWS,
    min_training_rows: int = MIN_TRAINING_ROWS,
    ridge_share: float = RIDGE_SHARE,
    floor: float | None = None,
) -> HarReport:
    """Fit and forecast every name and horizon with what was known at ``as_of``.

    ``sessions`` is the trading calendar: the time of every session in the history, strictly
    increasing. It is required because a session missing for every name cannot be seen in the
    observations. Sessions after ``as_of`` are ignored. The forecast covers the ``h`` sessions after
    the last one at or before ``as_of``, whose variance must itself be known. If it arrives the next
    morning, use an ``as_of`` after that. A calendar that ends long before ``as_of`` is not refused;
    :attr:`HarReport.days_since_last_session` shows it.

    ``instruments`` names what is wanted; by default every name with an observation, known or not.
    One that is not an instrument id is refused.
    ``floor`` is the least variance a forecast may state; by default the smallest positive variance
    in the name's own training rows. ``ridge_share`` scales the penalty (:data:`RIDGE_SHARE`).

    A usable observation that is repeated, or is at a time that is not in ``sessions``, is refused.
    A restated value therefore has to be resolved by the caller.
    """
    parse_utc(as_of, "as_of")
    for session in sessions:
        parse_utc(session, "sessions")
    # Times share one fixed-width UTC form, so text order is time order.
    if any(b <= a for a, b in zip(sessions, sessions[1:], strict=False)):
        raise ValueError("sessions must be strictly increasing")
    calendar = [session for session in sessions if session <= as_of]
    lags = _increasing(windows, "windows")
    if len(lags) != 3:
        raise ValueError("windows needs a daily, a weekly and a monthly length")
    steps = _increasing(horizons, "horizons")
    # Three terms and an intercept need more than four rows to leave a residual.
    _whole(min_training_rows, "min_training_rows", 5)
    _positive(ridge_share, "ridge_share")
    if floor is not None:
        _positive(floor, "floor")
    if isinstance(instruments, str):
        raise ValueError("instruments must be a collection of names, not one text")
    wanted = None if instruments is None else {_instrument(name) for name in instruments}

    dates = set(calendar)
    known: dict[str, dict[str, float]] = {}
    late: dict[str, int] = {}
    for item in observations:
        if item.known_at > as_of:
            late[item.instrument] = late.get(item.instrument, 0) + 1
            continue
        if item.session not in dates:
            raise ValueError(f"{item.instrument}: {item.session} is not one of the sessions")
        values = known.setdefault(item.instrument, {})
        if item.session in values:
            raise ValueError(f"{item.instrument} has two variances at {item.session}")
        values[item.session] = item.value

    names = set(known) | set(late) if wanted is None else wanted
    forecasts: list[HarForecast] = []
    unavailable: list[HarUnavailable] = []
    for name in sorted(names):
        values = known.get(name, {})
        # Sessions before the name's first observation are not gaps: it had no history yet.
        start = calendar.index(min(values)) if values else len(calendar)
        dated = calendar[start:]
        series = [values.get(session) for session in dated]
        for horizon in steps:
            found = _one_forecast(
                name, dated, series, horizon, as_of, lags, min_training_rows, ridge_share, floor
            )
            excluded = {"excluded_not_yet_known": late.get(name, 0)}
            if isinstance(found, dict):
                forecasts.append(HarForecast(**found, **excluded))
            else:
                reason, detail, rows = found
                unavailable.append(
                    HarUnavailable(
                        name, horizon, as_of, reason, detail, len(values), rows, **excluded
                    )
                )
    last_session = calendar[-1] if calendar else None
    return HarReport(as_of, tuple(forecasts), tuple(unavailable), last_session)


def _one_forecast(
    name: str,
    dated: Sequence[str],
    series: Sequence[float | None],
    horizon: int,
    as_of: str,
    windows: tuple[int, ...],
    min_rows: int,
    ridge_share: float,
    floor: float | None,
) -> dict[str, Any] | tuple[str, str, int]:
    """The fields of a :class:`HarForecast`, or ``(reason, detail, training rows)``."""
    if not dated:
        return NO_KNOWN_OBSERVATIONS, "no realized variance is known at as_of", 0
    longest = windows[-1]
    # Sessions observed without a break up to and including each one.
    run = 0
    runs = [run := 0 if value is None else run + 1 for value in series]
    # A row's terms end before session ``end`` and its target is ``end .. end + horizon - 1``.
    candidates = range(longest, len(series) - horizon + 1)
    ends = [end for end in candidates if runs[end + horizon - 1] >= longest + horizon]
    if runs[-1] < longest:
        return (
            RECENT_WINDOW_INCOMPLETE,
            f"the terms need {longest} sessions in a row through {dated[-1]}, {runs[-1]} are known",
            len(ends),
        )
    if len(ends) < min_rows:
        return (
            TOO_FEW_TRAINING_ROWS,
            f"a fit needs {min_rows} training rows, {len(ends)} are complete",
            len(ends),
        )
    used = {index for end in ends for index in range(end - longest, end + horizon)}
    positive = [series[index] for index in used if series[index] > 0.0]
    if not positive:
        return NO_POSITIVE_VARIANCE, "every training variance is zero", len(ends)
    least = min(positive) if floor is None else float(floor)
    try:
        terms = [_har_terms(series, end, windows) for end in ends]
        targets = [_mean(series[end : end + horizon]) for end in ends]
        columns = list(zip(*terms, strict=True))
        penalty = ridge_share * _mean([_std(column) ** 2 for column in columns])
        # Compared exactly as well: rounding can give a constant column a tiny spread.
        if penalty == 0.0 or all(min(column) == max(column) for column in columns):
            return NO_VARIATION, "the training terms do not vary", len(ends)
        model = fit_ridge(terms, targets, penalty)
        latest = _har_terms(series, len(series), windows)
        raw = model.predict([latest])[0]
    except (OverflowError, ValueError) as error:
        # The inputs are checked by now, so a ValueError is about the arithmetic too.
        return NUMERIC_FAILURE, f"the regression cannot be computed: {error}", len(ends)
    if not all(math.isfinite(value) for value in (*model.coefficients, model.intercept, raw)):
        return NUMERIC_FAILURE, "the regression has a result that is not finite", len(ends)
    fit = HarFit(
        instrument=name,
        horizon=horizon,
        windows=windows,
        coefficients=model.coefficients,
        intercept=model.intercept,
        penalty=penalty,
        floor=least,
        training_rows=len(ends),
        rows_skipped_for_gaps=len(candidates) - len(ends),
        first_training_session=dated[ends[0] - 1],
        last_training_session=dated[ends[-1] - 1],
        last_target_session=dated[ends[-1] + horizon - 1],
    )
    return {
        "instrument": name,
        "horizon": horizon,
        "as_of": as_of,
        "last_session": dated[-1],
        "variance": max(least, raw),
        "unfloored": raw,
        "floor_applied": raw < least,
        "terms": tuple(latest),
        "extrapolated": any(
            not min(column) <= value <= max(column)
            for value, column in zip(latest, columns, strict=True)
        ),
        "fit": fit,
    }
