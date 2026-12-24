"""Rank information coefficient (IC): daily series, by lead, and its standard error.

The rank IC of one day is Spearman's rank correlation between that day's
scores and the outcomes that followed, with tied values given their average
rank (Spearman 1904; Kendall 1948). With ties the ``1 - 6 Σd²`` shortcut is
wrong, so the correlation is always computed as Pearson's on the ranks.

Every observation has the same weight, on a day and across days. A day on
which no IC is defined (fewer than two shared names, or a constant side) is
never dropped silently: it is listed in ``skipped`` with the reason. The
number of scored names that had no outcome is kept with each day, because
outcomes missing for names that disappeared are a survivorship problem.

This module is imported by its full path, ``tessera_stats.rank_ic``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from tessera_stats._variance import (
    as_floats,
    mean_standard_error,
    newey_west_lags,
    sample_mean,
)

DayScores = Mapping[str, Mapping[str, float]]


def average_ranks(values: Sequence[float]) -> list[float]:
    """Ranks from 1 to ``n``; tied values share the mean of the ranks they span."""
    xs = as_floats(values)
    order = sorted(range(len(xs)), key=xs.__getitem__)
    ranks = [0.0] * len(xs)
    start = 0
    while start < len(order):
        end = start
        while end + 1 < len(order) and xs[order[end + 1]] == xs[order[start]]:
            end += 1
        shared = (start + end) / 2.0 + 1.0
        for position in range(start, end + 1):
            ranks[order[position]] = shared
        start = end + 1
    return ranks


def rank_ic(scores: Sequence[float], outcomes: Sequence[float]) -> float:
    """Spearman rank correlation of ``scores`` with ``outcomes``, in ``[-1, 1]``.

    Raises ``ValueError`` for sequences of different length, fewer than two
    pairs, a non-finite value, or a constant side (the correlation is then
    undefined, which is not the same as 0).
    """
    if len(scores) != len(outcomes):
        raise ValueError("scores and outcomes must have the same length")
    if len(scores) < 2:
        raise ValueError("a rank IC needs at least two pairs")
    a = average_ranks(as_floats(scores, name="scores"))
    b = average_ranks(as_floats(outcomes, name="outcomes"))
    centre = (len(a) + 1) / 2.0  # the mean rank, ties or not
    saa = math.fsum((x - centre) ** 2 for x in a)
    sbb = math.fsum((y - centre) ** 2 for y in b)
    if saa == 0.0:
        raise ValueError("scores are constant: the rank IC is undefined")
    if sbb == 0.0:
        raise ValueError("outcomes are constant: the rank IC is undefined")
    sab = math.fsum((x - centre) * (y - centre) for x, y in zip(a, b, strict=True))
    return max(-1.0, min(1.0, sab / math.sqrt(saa * sbb)))


@dataclass(frozen=True)
class DailyIc:
    """One day's cross-sectional rank IC."""

    day: str
    ic: float
    names: int
    #: Scored names without an outcome that day; they are not in ``ic``.
    unmatched: int


@dataclass(frozen=True)
class DailyIcSeries:
    """Daily ICs in day order, and the days on which none is defined."""

    days: tuple[DailyIc, ...]
    skipped: tuple[tuple[str, str], ...]

    @property
    def values(self) -> tuple[float, ...]:
        return tuple(item.ic for item in self.days)

    @property
    def mean(self) -> float:
        """Unweighted mean over days. Raises ``ValueError`` when there are none."""
        return sample_mean(self.values)


def _series(
    pairs: Sequence[tuple[str, Mapping[str, float], Mapping[str, float] | None]],
) -> DailyIcSeries:
    days: list[DailyIc] = []
    skipped: list[tuple[str, str]] = []
    for day, scores, outcomes in pairs:
        if outcomes is None:
            skipped.append((day, "no outcomes"))
            continue
        # Checked before matching, so a bad value on an unmatched name is still an error.
        for label, side in (("scores", scores), ("outcomes", outcomes)):
            if side:
                as_floats(list(side.values()), name=f"{label}[{day}]")
        names = sorted(set(scores) & set(outcomes))
        if len(names) < 2:
            skipped.append((day, "fewer than two shared names"))
            continue
        a = [float(scores[name]) for name in names]
        b = [float(outcomes[name]) for name in names]
        if min(a) == max(a):
            skipped.append((day, "constant scores"))
        elif min(b) == max(b):
            skipped.append((day, "constant outcomes"))
        else:
            days.append(DailyIc(day, rank_ic(a, b), len(names), len(scores) - len(names)))
    return DailyIcSeries(tuple(days), tuple(skipped))


def daily_ic_series(scores_by_day: DayScores, outcomes_by_day: DayScores) -> DailyIcSeries:
    """The rank IC of each scored day against the outcomes filed under the same day.

    Both arguments map a day (ISO text, which sorts in time order) to
    ``{instrument: value}``. Instruments are matched by name.
    """
    if not scores_by_day:
        raise ValueError("scores_by_day must be non-empty")
    return _series(
        [(day, scores_by_day[day], outcomes_by_day.get(day)) for day in sorted(scores_by_day)]
    )


@dataclass(frozen=True)
class LeadIc:
    """Rank IC of day ``t`` scores against day ``t + lead`` outcomes."""

    lead: int
    series: DailyIcSeries

    @property
    def mean(self) -> float:
        return self.series.mean


def ic_by_lead(scores_by_day: DayScores, outcomes_by_day: DayScores, k: int) -> LeadIc:
    """Rank IC at a lead of ``k`` days (``k = 0`` is :func:`daily_ic_series`).

    Days are counted on the sorted union of the days in both arguments, so a
    day present in either is a step. Pass every session of the calendar in
    ``outcomes_by_day``: a session absent from both shortens the lead. Score
    days whose lead falls past the last day are in ``skipped``.
    """
    if isinstance(k, bool) or not isinstance(k, int) or k < 0:
        raise ValueError("k must be a non-negative whole number of days")
    if not scores_by_day:
        raise ValueError("scores_by_day must be non-empty")
    calendar = sorted(set(scores_by_day) | set(outcomes_by_day))
    pairs = []
    for index, day in enumerate(calendar):
        if day in scores_by_day:
            later = calendar[index + k] if index + k < len(calendar) else None
            found = None if later is None else outcomes_by_day.get(later)
            pairs.append((day, scores_by_day[day], found))
    return LeadIc(lead=k, series=_series(pairs))


def ic_standard_error(
    daily_ics: Sequence[float], *, lags: int | None = None, horizon: int = 1
) -> float:
    """Newey–West (Bartlett) standard error of the mean of a daily IC series.

    ``lags=None`` uses the automatic ``floor(4 (n/100)^{2/9})``, but never
    fewer than ``horizon - 1``: outcomes over ``horizon`` days scored daily
    overlap for that long. An explicit ``lags`` is used as given, and ``lags=0``
    ignores day-to-day correlation. At most ``n - 1`` lags exist, so a series
    not much longer than the horizon gives an error that is too small. More days
    do not fully cure that: with ``horizon - 1`` lags the Bartlett weights shrink the
    correlation that overlapping outcomes cause, so the error can be understated for
    long series too (by about 18% in the limit at a horizon of 21, when the daily ICs
    are as correlated as their outcome windows overlap). Do not read it as an exact
    test at a long horizon. Needs at least two days.
    """
    if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 1:
        raise ValueError("horizon must be a positive whole number of days")
    if lags is None:
        lags = max(newey_west_lags(len(daily_ics)), horizon - 1)
    return mean_standard_error(daily_ics, lags=lags)
