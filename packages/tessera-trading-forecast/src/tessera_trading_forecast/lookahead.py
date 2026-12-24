"""Guards against lookahead in text, news and lifecycle inputs, over forecast records.

A language model or encoder may have read the future it is asked to predict, or recognise a
company behind a disguise. These functions look for the traces that leaves in the forecasts. They
are pure: they take forecast files that some producer already wrote, plus outcomes, and call no
model. Passing them does not prove there is no leak; failing one is a reason to stop.

Outcomes are ``{as_of: {instrument: value}}``, keyed by the as-of time of the forecast they
resolve. Skill is the mean daily rank IC, unweighted over days. Thresholds have no default where
the design gives no number, so the caller must fix one before looking.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from statistics import variance
from typing import TypeVar

from tessera_stats.rank_ic import DailyIcSeries, daily_ic_series, ic_standard_error, rank_ic

from .records import QUANTILE_LEVELS, ForecastFile

Outcomes = Mapping[str, Mapping[str, float]]
_T = TypeVar("_T")

#: One-sided 5% normal critical value.
Z_ONE_SIDED_5 = 1.645
#: Beyond a one-session horizon, the fewest disjoint label windows that count as evidence.
MIN_WINDOWS = 6
# (degrees of freedom, one-sided 5% Student-t critical value rounded up), from
# MIN_WINDOWS - 1.
# fmt: off
_T_ONE_SIDED_5 = (
    (5, 2.016), (6, 1.944), (7, 1.895), (8, 1.860), (9, 1.834), (10, 1.813), (11, 1.796),
    (12, 1.783), (13, 1.771), (14, 1.762), (15, 1.754), (16, 1.746), (17, 1.740), (18, 1.735),
    (19, 1.730), (20, 1.725), (21, 1.721), (22, 1.718), (23, 1.714), (24, 1.711), (25, 1.709),
    (26, 1.706), (27, 1.704), (28, 1.702), (29, 1.700), (30, 1.698), (40, 1.684), (60, 1.671),
    (120, 1.658), (240, 1.652), (1000, 1.647),
)
# fmt: on
#: The re-identification rate must be under one in this many (5%).
REIDENTIFICATION_ONE_IN = 20
_MEDIAN = QUANTILE_LEVELS.index(0.5)
# A difference of mean ICs below this is floating-point noise, not a gain.
_ROUNDING = 1e-12


def scores_by_day(
    files: Sequence[ForecastFile], target: str, horizon: int
) -> dict[str, dict[str, float]]:
    """``{as_of: {instrument: score}}`` of one producer: its rank score, else its median.

    Refuses mixed producers, two files for one as-of time, or a file without that output.
    """
    if not files:
        raise ValueError("at least one forecast file is required")
    if len({item.producer for item in files}) > 1:
        raise ValueError("the files must come from one producer")
    found: dict[str, dict[str, float]] = {}
    for item in sorted(files, key=lambda file: file.as_of):
        if item.as_of in found:
            raise ValueError(f"two files as of {item.as_of}")
        scores = item.rank_scores(target, horizon) or {
            name: values[_MEDIAN] for name, values in item.quantiles(target, horizon).items()
        }
        if not scores:
            raise ValueError(f"no {target}/h{horizon} score or quantiles as of {item.as_of}")
        found[item.as_of] = scores
    return found


def _scored(scores: Outcomes, outcomes: Outcomes) -> DailyIcSeries:
    series = daily_ic_series(scores, outcomes)
    if not series.days:
        raise ValueError(f"no day has a rank IC: {dict(series.skipped)}")
    return series


def _same_coverage(first: Outcomes, second: Outcomes) -> None:
    if set(first) != set(second) or any(set(first[day]) != set(second[day]) for day in first):
        raise ValueError("both forecasts must cover the same names on the same days")


def _paired(first: DailyIcSeries, second: DailyIcSeries) -> dict[str, tuple[float, float]]:
    """Both ICs of each day on which both have one."""
    other = {item.day: item.ic for item in second.days}
    pairs = {item.day: (item.ic, other[item.day]) for item in first.days if item.day in other}
    if not pairs:
        raise ValueError("the two forecasts share no day with a rank IC")
    return pairs


def _mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values)


def _whole_windows(values: Sequence[_T], horizon: int) -> Sequence[_T]:
    """The latest ``(n // horizon) * horizon`` values: a whole number of label windows."""
    return values[len(values) % horizon :]


def _t_one_sided_5(df: int) -> float:
    """One-sided 5% Student-t critical value, from the nearest tabulated ``df`` not above it.

    Rounding ``df`` down never makes the value smaller. Past the table it is the normal value.
    """
    if df > _T_ONE_SIDED_5[-1][0]:
        return Z_ONE_SIDED_5
    return _T_ONE_SIDED_5[bisect_right(_T_ONE_SIDED_5, (df, math.inf)) - 1][1]


def _clearly_positive(values: Sequence[float], z: float, horizon: int) -> tuple[float, float, bool]:
    """``(mean, standard error, is the mean clearly above 0)`` of daily values in day order.

    At ``horizon == 1`` the error is Newey–West's and the mean must exceed ``z`` of them.

    Over a longer horizon the outcomes of nearby days overlap, and Bartlett weights understate the
    error however long the series is. There, ``values`` must be ``m`` whole windows
    (:func:`_whole_windows`). Days ``horizon`` apart have disjoint label windows, so for each of
    the ``horizon`` offsets the sample variance of its ``m`` values is not biased by overlap. The
    error is ``sqrt(mean of those variances / m)``: that of one offset's mean, which the mean over
    all days cannot exceed. The critical value is Student's t with ``m - 1`` degrees of freedom,
    times ``z / Z_ONE_SIDED_5``, so the default ``z`` is a 5% test and another ``z`` scales it.

    Values that do not vary have an error of 0 and are clear when their mean is above 0.
    """
    mean = _mean(values)
    if horizon == 1:
        error = ic_standard_error(values, horizon=1)
        return mean, error, mean > 0.0 and mean > z * error
    windows = len(values) // horizon
    variances = [variance(values[offset::horizon]) for offset in range(horizon)]
    error = math.sqrt(_mean(variances) / windows)
    critical = _t_one_sided_5(windows - 1) * (z / Z_ONE_SIDED_5)
    return mean, error, mean > 0.0 and mean > critical * error


def _require_days(count: int, min_days: int, horizon: int, where: str) -> None:
    """Refuse fewer than ``min_days`` scored days, or six label windows if they overlap.

    Beyond one session the evidence is the number of disjoint windows, not of days, and a
    variance needs several.
    """
    if min_days < 2:
        raise ValueError("min_days must be at least 2")
    required = max(min_days, MIN_WINDOWS * horizon) if horizon > 1 else min_days
    if count < required:
        raise ValueError(
            f"only {count} scored days {where}; {required} are required at horizon {horizon}"
        )


# -- 1. planted signal ----------------------------------------------------------------------


@dataclass(frozen=True)
class SignalRecovery:
    mean_ic: float
    threshold: float
    days: int
    skipped: int
    recovered: bool


def planted_signal_recovery(
    files: Sequence[ForecastFile],
    planted: Outcomes,
    *,
    target: str,
    horizon: int,
    threshold: float,
) -> SignalRecovery:
    """Do the forecasts recover a signal known to be in the input?

    ``planted`` is the signal itself. ``recovered`` needs a mean daily rank IC with it of at least
    ``threshold``. A pipeline that misses a signal known to be there says nothing by finding none.
    """
    if not 0.0 < threshold <= 1.0:
        raise ValueError("threshold must be in (0, 1]")
    series = _scored(scores_by_day(files, target, horizon), planted)
    return SignalRecovery(
        mean_ic=series.mean,
        threshold=threshold,
        days=len(series.days),
        skipped=len(series.skipped),
        recovered=series.mean >= threshold,
    )


# -- 2. renaming loss -----------------------------------------------------------------------


@dataclass(frozen=True)
class RenamingLoss:
    original_ic: float
    renamed_ic: float
    #: ``original_ic - renamed_ic``: the skill that depended on knowing the name.
    loss: float
    days: int


def renaming_loss(
    original: Sequence[ForecastFile],
    renamed: Sequence[ForecastFile],
    aliases: Mapping[str, str],
    outcomes: Outcomes,
    *,
    target: str,
    horizon: int,
) -> RenamingLoss:
    """The drop in mean rank IC when entities are renamed in the input text.

    ``aliases`` maps each original instrument to its alias in ``renamed``, one to one. ICs are
    compared on the same names and days. The design sets no pass level, so none is applied.
    """
    back = {alias: name for name, alias in aliases.items()}
    if len(back) != len(aliases):
        raise ValueError("two instruments share an alias")
    before = scores_by_day(original, target, horizon)
    after = {}
    for day, scores in scores_by_day(renamed, target, horizon).items():
        unknown = sorted(set(scores) - set(back))
        if unknown:
            raise ValueError(f"aliases do not cover renamed instruments {unknown[:5]}")
        after[day] = {back[alias]: value for alias, value in scores.items()}
    _same_coverage(before, after)
    pairs = _paired(_scored(before, outcomes), _scored(after, outcomes)).values()
    first, second = _mean([a for a, _ in pairs]), _mean([b for _, b in pairs])
    return RenamingLoss(first, second, first - second, len(pairs))


# -- 3. re-identification -------------------------------------------------------------------


@dataclass(frozen=True)
class Reidentification:
    identified: int
    entities: int
    rate: float
    passed: bool


def reidentification_rate(
    guesses: Mapping[str, str | None], truth: Mapping[str, str]
) -> Reidentification:
    """How often an attacker names the entity behind an alias. Passes only under 5%.

    ``truth`` maps each alias to its entity; ``guesses`` holds the attacker's answer for every
    alias, ``None`` for no answer, which counts as not identified. Exactly 5% fails.
    """
    if not truth:
        raise ValueError("at least one alias is required")
    if set(guesses) != set(truth):
        raise ValueError("there must be one guess (or None) for every alias, and no other")
    hits = sum(1 for alias, entity in truth.items() if guesses[alias] == entity)
    return Reidentification(
        identified=hits,
        entities=len(truth),
        rate=hits / len(truth),
        passed=hits * REIDENTIFICATION_ONE_IN < len(truth),
    )


# -- 4. training cutoff ---------------------------------------------------------------------


@dataclass(frozen=True)
class CutoffTest:
    cutoff: str
    #: Days in ``mean_ic_after``: the latest whole label windows after the cutoff.
    days_after: int
    mean_ic_after: float
    standard_error_after: float
    #: Mean IC on or before the cutoff, for contrast only; ``None`` without such days.
    mean_ic_through: float | None
    skill_after_cutoff: bool


def cutoff_test(
    files: Sequence[ForecastFile],
    outcomes: Outcomes,
    *,
    target: str,
    horizon: int,
    cutoff: str,
    min_days: int = 20,
    z: float = Z_ONE_SIDED_5,
) -> CutoffTest:
    """Is there skill on dates strictly after the encoder's training cutoff?

    ``cutoff`` is a date, and a forecast as of that same date is not after it. Skill means a mean
    IC clearly above 0. At a one-session horizon that is more than ``z`` Newey–West standard errors.
    Beyond it, outcomes overlap, so the error comes from days ``horizon`` apart and the critical
    value is Student's t for the number of whole label windows, scaled by ``z / Z_ONE_SIDED_5``.
    The latest whole windows are used; up to ``horizon - 1`` of the earliest days are left out.

    Fewer than ``min_days`` scored days after the cutoff, or at a longer horizon fewer than
    ``max(min_days, 6 * horizon)``, is refused with ``ValueError``: too little evidence is not a
    pass.
    """
    last = date.fromisoformat(cutoff).isoformat()
    scores = scores_by_day(files, target, horizon)
    series = daily_ic_series(scores, outcomes)
    after = [item.ic for item in series.days if item.day[:10] > last]
    through = [item.ic for item in series.days if item.day[:10] <= last]
    _require_days(len(after), min_days, horizon, f"after {last}")
    after = _whole_windows(after, horizon)
    mean, error, clear = _clearly_positive(after, z, horizon)
    return CutoffTest(
        cutoff=last,
        days_after=len(after),
        mean_ic_after=mean,
        standard_error_after=error,
        mean_ic_through=_mean(through) if through else None,
        skill_after_cutoff=clear,
    )


# -- 5. earlier against later encoder -------------------------------------------------------


@dataclass(frozen=True)
class EncoderComparison:
    earlier_ic: float
    later_ic: float
    gain: float
    standard_error: float
    days: int
    leakage_flagged: bool


def encoder_comparison_rule(
    earlier: Sequence[ForecastFile],
    later: Sequence[ForecastFile],
    outcomes: Outcomes,
    *,
    target: str,
    horizon: int,
    backtest_end: str,
    min_days: int = 20,
    z: float = Z_ONE_SIDED_5,
) -> EncoderComparison:
    """On backtest years, a clearly better *later* encoder is evidence of leakage.

    The later encoder may have been trained on text written after those years. Only as-of dates up
    to ``backtest_end`` count, so give both encoders the same backtest. "Clearly better" is a mean
    daily IC gain clearly above 0, by the same test on the same whole windows as
    :func:`cutoff_test`. A flag cannot separate leakage from a truly better encoder; the rule
    treats it as leakage until shown otherwise.

    Fewer than ``min_days`` days scored for both encoders, or at a longer horizon fewer than
    ``max(min_days, 6 * horizon)``, is refused with ``ValueError``, which is neither a flag nor a
    clean result.
    """
    end = date.fromisoformat(backtest_end).isoformat()

    def window(files: Sequence[ForecastFile]) -> dict[str, dict[str, float]]:
        scores = scores_by_day(files, target, horizon)
        return {day: value for day, value in scores.items() if day[:10] <= end}

    first, second = window(earlier), window(later)
    _same_coverage(first, second)
    if not first:
        raise ValueError(f"no forecast on or before {end}")
    pairs = list(_paired(_scored(first, outcomes), _scored(second, outcomes)).values())
    _require_days(len(pairs), min_days, horizon, f"up to {end}")
    pairs = _whole_windows(pairs, horizon)
    gain, error, clear = _clearly_positive([b - a for a, b in pairs], z, horizon)
    return EncoderComparison(
        earlier_ic=_mean([a for a, _ in pairs]),
        later_ic=_mean([b for _, b in pairs]),
        gain=gain,
        standard_error=error,
        days=len(pairs),
        leakage_flagged=clear,
    )


# -- 6. absence inputs (R5) -----------------------------------------------------------------


@dataclass(frozen=True)
class AbsenceLeakage:
    ic_with: float
    ic_without: float
    gain: float
    #: Diagnostic: the gain with the truncated names left out of the cross-section, on the days
    #: that have an IC both with and without them.
    gain_survivors: float
    #: Diagnostic: the full-panel gain on those same days, less ``gain_survivors``.
    gain_from_truncation: float
    #: Mean daily rank IC between "this lifecycle is truncated" and the label.
    planted_ic: float
    days: int
    #: ``gain`` exceeds the tolerance. The diagnostics play no part.
    rejected: bool


def absence_leakage_test(
    with_absence: Sequence[ForecastFile],
    without_absence: Sequence[ForecastFile],
    outcomes: Outcomes,
    truncated: Collection[str],
    *,
    target: str,
    horizon: int,
    tolerance: float = 0.0,
    min_planted_ic: float = 0.05,
) -> AbsenceLeakage:
    """R5: do absence inputs reveal that a lifecycle is about to end?

    Run on a planted panel where disappearing correlates with the label. ``truncated`` names the
    instruments whose lifecycle ends inside it. The two forecasts differ only in whether the model
    saw absence inputs. The encoding is rejected when they raise the mean rank IC on the full panel
    by more than ``tolerance``, 0 by default. A single pair of runs is noisy, and a chance gain is
    rejected too: the rule prefers that error.

    The gain is also measured on survivors only, paired by day with the full panel, to show how
    much of it the truncated names account for. That figure is a diagnostic and never excuses a
    gain: a noisy survivors-only gain can exceed a real leak.

    A panel whose planted correlation is weaker than ``min_planted_ic`` is refused, because a pass
    on it would mean nothing.
    """
    if not math.isfinite(tolerance) or tolerance < 0.0:
        raise ValueError("tolerance must be a non-negative finite number")
    ended = set(truncated)
    first = scores_by_day(with_absence, target, horizon)
    second = scores_by_day(without_absence, target, horizon)
    _same_coverage(first, second)
    planted = []
    for day, scores in first.items():
        names = sorted(set(scores) & set(outcomes.get(day, {})))
        flags = [1.0 if name in ended else 0.0 for name in names]
        labels = [outcomes[day][name] for name in names] if names else []
        if len(set(flags)) == 2 and len(set(labels)) > 1:
            planted.append(rank_ic(flags, labels))
    if not planted or abs(_mean(planted)) < min_planted_ic:
        raise ValueError("the panel does not plant a link between disappearance and the label")

    def survivors(scores: Outcomes) -> dict[str, dict[str, float]]:
        return {
            day: {name: value for name, value in names.items() if name not in ended}
            for day, names in scores.items()
        }

    full = _paired(_scored(first, outcomes), _scored(second, outcomes))
    kept = _paired(_scored(survivors(first), outcomes), _scored(survivors(second), outcomes))
    ic_with = _mean([a for a, _ in full.values()])
    ic_without = _mean([b for _, b in full.values()])
    gain = ic_with - ic_without
    # The verdict uses every full-panel day; only the diagnostics are cut to the shared ones.
    shared = [day for day in full if day in kept]
    if not shared:
        raise ValueError("no day has a rank IC both on the full panel and on survivors")
    gain_survivors = _mean([kept[day][0] - kept[day][1] for day in shared])
    gain_shared = _mean([full[day][0] - full[day][1] for day in shared])
    return AbsenceLeakage(
        ic_with=ic_with,
        ic_without=ic_without,
        gain=gain,
        gain_survivors=gain_survivors,
        gain_from_truncation=gain_shared - gain_survivors,
        planted_ic=_mean(planted),
        days=len(full),
        rejected=gain > max(tolerance, _ROUNDING),
    )
