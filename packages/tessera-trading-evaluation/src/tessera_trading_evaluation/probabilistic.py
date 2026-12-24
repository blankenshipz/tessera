"""The probabilistic scorecard: forecast files against matured outcomes, beside both references.

:func:`probabilistic_scorecard` scores a candidate's ``tessera-trading-forecast-v1`` files and those
of the two references fixed for each target family
(:func:`tessera_trading_forecast.scorecard_refs.references_for`). It reports one cell per target,
horizon and size group, plus the group ``"all"``. A **unit** is one instrument at one ``as_of``.

**Metrics**, unweighted means over the units of a cell; lower is better:

* ``crps``: from the 23 quantiles, or from the samples.
* ``tail_crps``: threshold-weighted CRPS that counts only the region ``|x| >= threshold``. The
  caller gives one threshold per (target, horizon), in the target's own units. Fix it before the
  outcomes are seen, for example from a training window; it is reported, never estimated here.
* ``qlike`` and ``normalized_qlike``, for ``variance`` and ``volatility`` targets only. The point
  forecast is the mean of the forecast variance. A ``volatility`` target is squared first, forecast
  and outcome alike, because QLIKE is a score of a variance. Plain QLIKE can be negative, so it has
  deltas and no skill; the normalized form has both.

A skill is ``1 - score / reference``, null when the reference scores 0. A delta is candidate less
reference, so a negative delta favours the candidate. A reference that is perfect except for
rounding also has a null skill; its score and delta stay as computed. That is decided for each unit
against its own rounding error (see :func:`_crps_floor`, :func:`_qlike_floor` and
:func:`_same_variogram`), and one unit with a real error is enough to keep the skill. A mean, delta
or skill too large for a float is refused with ``score_undefined``, naming the cell and metric.

**Diagnostics**, for all three producers side by side: the PIT histogram, its shape and chi-square,
and the coverage of the eleven central bands of the quantile grid. The chi-square is descriptive:
instruments on one day and overlapping horizons are dependent, so it is not a p-value.

**Output type.** Quantiles are used when all three producers give them for every unit of a (target,
horizon), else samples when all three do. Failing both, each producer is scored on the type it has.
``output_types`` shows this, and ``same_output_type`` is then false: the two CRPS estimators have
different discretization errors, so a small skill in such a cell means little.

**Sample counts.** The sample scores are those of the ensemble itself, not corrected for its size,
so a smaller ensemble from the same distribution scores worse on average. ``sample_members`` gives
the fewest and most samples per unit for each producer scored from samples. ``same_sample_count`` is
false when those producers differ on any unit. A scored ``co_movement`` has its own two fields,
because it reads the samples even in a cell scored from quantiles.

**Co-movement.** A forecast file does not say whether sample ``k`` of two instruments is one joint
scenario, and independent draws would make the score meaningless. It is computed only for targets
named in :class:`CoMovement`, whose samples the caller declares joint for all three producers. Its
unit is one ``as_of``: the group's scored instruments at that time, at least two. ``variogram`` is
divided by the number of ordered pairs so that days of different breadth can be averaged;
``random_portfolio_variogram`` uses the same seeded portfolios for all three producers. The draws
restart from the same seed at each ``as_of``, so dates with the same number of instruments use
identical weights by position (instruments in name order); the comparison between producers stays
fair, but such dates are not independent draws of portfolios.

**Point in time.** An outcome's ``known_at`` is its maturity. One that matures after ``scored_at``
is counted as ``excluded_unmatured`` and never scored. Refused outright: an outcome known at or
before its forecast's ``as_of``, a label window that opens before it, and a forecast as of a time
after ``scored_at``. The producers must have forecast exactly the same units, matured or not. This
does not show that a file was written before its outcome; for that, record its fingerprint and use
:func:`tessera_trading_forecast.surprise.check_precommitment`.

**What was scored.** ``scored_on`` holds the number of scored outcomes and two sha256 digests: of
the outcomes, and of their size groups. An unmatured outcome is in neither.
"""

from __future__ import annotations

import math
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from typing import Any

from tessera_trading_forecast.records import QUANTILE_LEVELS, ForecastFile, parse_utc
from tessera_trading_forecast.scorecard_refs import (
    ALL_SIZES,
    REFERENCES,
    normalized_qlike,
    references_for,
)
from tessera_trading_forecast.surprise import Outcome, pit_from_quantiles, pit_from_samples

from tessera_stats.calibration import interval_coverage
from tessera_stats.pit import pit_histogram
from tessera_stats.scoring import (
    ScorecardReferences,
    crps_ensemble,
    crps_from_quantiles,
    mean_from_quantiles,
    qlike,
    random_portfolio_values,
    random_portfolio_variogram_score,
    twcrps_ensemble,
    twcrps_from_quantiles,
    variogram_score,
)

from ._common import (
    EvaluationRefused,
    check_evidence_class,
    check_text,
    finite,
    mean,
    parse_time,
    positive_int,
    utc_text,
)
from .report import NOTICE, canonical_bytes, digest

SCORECARD_SCHEMA = "tessera.trading.probabilistic-scorecard/1"
REFERENCE_ROLES = ("no_skill", "baseline")
ROLES = ("candidate", *REFERENCE_ROLES)
#: Families whose targets are variances, or volatilities that are squared into variances.
VARIANCE_FAMILIES = ("variance", "volatility")
#: (nominal coverage, lower level index, upper level index), widest band first.
CENTRAL_BANDS: tuple[tuple[float, int, int], ...] = tuple(
    (round(QUANTILE_LEVELS[-1 - i] - QUANTILE_LEVELS[i], 3), i, len(QUANTILE_LEVELS) - 1 - i)
    for i in range(len(QUANTILE_LEVELS) // 2)
)
#: Rounding allowed in a score, in machine epsilons of the largest number involved.
_ROUNDING_STEPS = 64
_EXACT_LEVELS = tuple(Fraction(str(level)) for level in QUANTILE_LEVELS)

Head = tuple[str, int]  # target, horizon
Unit = tuple[str, str]  # as_of, instrument
Values = Mapping[Unit, tuple[float, ...]]


@dataclass(frozen=True)
class CoMovement:
    """Which targets have joint samples, and how to score them (see the module docstring).

    ``pairwise=False`` leaves out the full variogram score, whose cost grows with the square of
    the number of instruments.
    """

    joint_targets: tuple[str, ...]
    seed: int
    draws: int = 100
    p: float = 0.5
    pairwise: bool = True

    def __post_init__(self) -> None:
        given: Any = self.joint_targets
        if isinstance(given, str) or not isinstance(given, Iterable):
            raise EvaluationRefused("parameter_invalid", "joint_targets must be a list of targets")
        targets = {check_text(item, "each joint target", "parameter_invalid") for item in given}
        if not targets:
            raise EvaluationRefused("parameter_invalid", "joint_targets must name a target")
        object.__setattr__(self, "joint_targets", tuple(sorted(targets)))
        if isinstance(self.seed, bool) or not isinstance(self.seed, int) or self.seed < 0:
            raise EvaluationRefused("parameter_invalid", "seed must be a non-negative integer")
        positive_int(self.draws, "draws")
        if finite(self.p, "p", "parameter_invalid") <= 0.0:
            raise EvaluationRefused("parameter_invalid", "p must be positive")
        if not isinstance(self.pairwise, bool):
            raise EvaluationRefused("parameter_invalid", "pairwise must be true or false")

    def as_dict(self) -> dict[str, Any]:
        return {
            "joint_targets": list(self.joint_targets),
            "seed": self.seed,
            "draws": self.draws,
            "p": float(self.p),
            "pairwise": self.pairwise,
        }


def _where(head: Head) -> str:
    return f"{head[0]}/h{head[1]}"


# -- inputs ---------------------------------------------------------------------------------


def _files(files: Any, name: str, scored_at: datetime) -> list[ForecastFile]:
    found = [files] if isinstance(files, ForecastFile) else list(files)
    if not found or not all(isinstance(item, ForecastFile) for item in found):
        raise EvaluationRefused("forecast_invalid", f"{name} must be one or more ForecastFile")
    seen = set()
    for item in found:
        key = (item.producer, item.as_of)
        if key in seen:
            raise EvaluationRefused(
                "forecast_duplicate", f"{item.producer} has two files as of {item.as_of}"
            )
        seen.add(key)
        if parse_utc(item.as_of, "as_of") > scored_at:
            raise EvaluationRefused(
                "forecast_after_evaluation",
                f"{item.producer} is as of {item.as_of}, after the evaluation time",
            )
    return sorted(found, key=lambda item: (item.producer, item.as_of))


def _outcomes(outcomes: Iterable[Outcome]) -> dict[Head, dict[Unit, Outcome]]:
    """Every outcome by head and unit. A leaky or repeated one is refused, matured or not."""
    found: dict[Head, dict[Unit, Outcome]] = {}
    for item in outcomes:
        if not isinstance(item, Outcome):
            raise EvaluationRefused("outcome_invalid", "each outcome must be an Outcome")
        where = f"{item.instrument} as of {item.as_of}"
        as_of = parse_utc(item.as_of, "as_of")
        if parse_utc(item.known_at, "known_at") <= as_of:
            raise EvaluationRefused(
                "outcome_not_after_forecast", f"{where}: the outcome was known at {item.known_at}"
            )
        opens = item.window_opens_at
        if opens is not None and parse_utc(opens, "window_opens_at") < as_of:
            raise EvaluationRefused(
                "outcome_window_before_forecast", f"{where}: the label window opened at {opens}"
            )
        units = found.setdefault((item.target, item.horizon), {})
        if (item.as_of, item.instrument) in units:
            raise EvaluationRefused("outcome_duplicate", f"{where} has two outcomes")
        units[item.as_of, item.instrument] = item
    return found


class _Outputs:
    """One producer's outputs for one head."""

    def __init__(self) -> None:
        self.quantile: dict[Unit, tuple[float, ...]] = {}
        self.sample: dict[Unit, tuple[float, ...]] = {}
        self.ranked: set[Unit] = set()

    @property
    def units(self) -> set[Unit]:
        """Units with a distribution."""
        return set(self.quantile) | set(self.sample)

    def covers(self, kind: str) -> bool:
        return set(getattr(self, kind)) == self.units


def _index(files: Iterable[ForecastFile]) -> dict[Head, _Outputs]:
    found: dict[Head, _Outputs] = {}
    for item in files:
        for head in item.heads():
            out = found.setdefault(head, _Outputs())
            for name, values in item.quantiles(*head).items():
                out.quantile[item.as_of, name] = values
            for name, values in item.samples(*head).items():
                out.sample[item.as_of, name] = values
            out.ranked |= {(item.as_of, name) for name in item.rank_scores(*head)}
    return found


def _check_same_units(head: Head, roles: Mapping[str, _Outputs], names: Mapping[str, str]) -> None:
    expected = roles["candidate"].units
    for role, out in roles.items():
        if not out.units:
            raise EvaluationRefused(
                "no_distribution",
                f"{_where(head)}: {names[role]} has no quantile or sample forecast",
            )
        if out.units != expected:
            count = len(out.units ^ expected)
            raise EvaluationRefused(
                "forecast_units_differ",
                f"{_where(head)}: {names[role]} and the candidate differ on {count} units",
            )


def _output_types(
    head: Head, roles: Mapping[str, _Outputs], names: Mapping[str, str]
) -> dict[str, str]:
    kinds = ("quantile", "sample")
    for kind in kinds:
        if all(out.covers(kind) for out in roles.values()):
            return dict.fromkeys(roles, kind)
    chosen = {}
    for role, out in roles.items():
        own = next((kind for kind in kinds if out.covers(kind)), None)
        if own is None:
            raise EvaluationRefused(
                "output_types_mixed",
                f"{_where(head)}: {names[role]} gives quantiles for some units, samples for others",
            )
        chosen[role] = own
    return chosen


def _size_group(size_groups: Mapping[str, Any], unit: Unit) -> str:
    dated = size_groups.get(unit[0])
    group = (dated if isinstance(dated, Mapping) else size_groups).get(unit[1])
    if group is None:
        raise EvaluationRefused("size_group_missing", f"{unit[1]} as of {unit[0]} has no group")
    if check_text(group, "size group") == ALL_SIZES:
        raise EvaluationRefused(
            "size_group_reserved", f"{ALL_SIZES!r} is reserved for the full sample"
        )
    return group


def _threshold(thresholds: Mapping[Head, float], head: Head) -> float:
    if head not in thresholds:
        raise EvaluationRefused("tail_threshold_missing", f"no tail threshold for {_where(head)}")
    value = finite(thresholds[head], f"the threshold of {_where(head)}", "tail_threshold_invalid")
    if value < 0.0:
        raise EvaluationRefused("tail_threshold_invalid", f"{_where(head)}: must not be negative")
    return value + 0.0  # -0.0 and 0.0 are one threshold, so give them the same bytes


# -- one unit -------------------------------------------------------------------------------


def _defined(where: str, score: Callable[..., float], *args: Any, **kwargs: Any) -> float:
    """A finite score, or a coded refusal when the numbers are too large to score."""
    try:
        value = score(*args, **kwargs)
    except (ValueError, OverflowError) as error:
        raise EvaluationRefused("score_undefined", f"{where}: {error}") from None
    return finite(value, f"{where}: the score", "score_undefined")


def _crps_floor(y: float, values: Sequence[float]) -> float:
    """The CRPS, plain or tail, that rounding alone can give a perfect forecast of ``y``.

    Both are averages of differences between the outcome and the forecast values, so their rounding
    error scales with the largest of these numbers. The tail score subtracts the threshold first,
    which does not reduce the error already in them.
    """
    return _ROUNDING_STEPS * sys.float_info.epsilon * max(abs(y), *map(abs, values))


def _qlike_floor(y: float, forecast: float) -> float:
    """The normalized QLIKE that rounding alone can give a perfect forecast of the variance ``y``.

    The score is a difference of two QLIKEs, so its rounding error scales with their logarithms.
    """
    largest = max(1.0, abs(math.log(y)), abs(math.log(forecast)))
    return _ROUNDING_STEPS * sys.float_info.epsilon * largest


def _unit_scores(
    where: str, kind: str, values: tuple[float, ...], y: float, family: str, threshold: float
) -> tuple[dict[str, float], dict[str, float]]:
    """The scores of one unit, and the rounding floors of those that have a skill."""
    tails: dict[str, Any] = {"weight": "tails", "threshold": threshold}
    if kind == "quantile":
        crps = _defined(where, crps_from_quantiles, y, QUANTILE_LEVELS, values)
        tail = _defined(where, twcrps_from_quantiles, y, QUANTILE_LEVELS, values, **tails)
    else:
        crps = _defined(where, crps_ensemble, y, values)
        tail = _defined(where, twcrps_ensemble, y, values, **tails)
    # Neither score can be negative; rounding can leave an exact 0 a hair below it.
    scores = {"crps": max(0.0, crps), "tail_crps": max(0.0, tail)}
    floors = dict.fromkeys(scores, _crps_floor(y, values))
    if family not in VARIANCE_FAMILIES:
        return scores, floors
    if y <= 0.0:
        raise EvaluationRefused("realized_variance_invalid", f"{where}: {y} is not positive")
    if min(values) < 0.0:
        raise EvaluationRefused("variance_forecast_invalid", f"{where}: a value is negative")
    if family == "volatility":
        y, values = y * y, tuple(value * value for value in values)
    if kind == "quantile":
        forecast = _defined(where, mean_from_quantiles, QUANTILE_LEVELS, values)
    else:
        forecast = _defined(where, mean, values)
    if forecast <= 0.0:
        raise EvaluationRefused("variance_forecast_invalid", f"{where}: the mean is not positive")
    scores["qlike"] = _defined(where, qlike, y, forecast)
    scores["normalized_qlike"] = _defined(where, normalized_qlike, y, forecast)
    floors["normalized_qlike"] = _qlike_floor(y, forecast)
    return scores, floors


# -- one cell -------------------------------------------------------------------------------


def _compare(
    where: str,
    scores: Mapping[str, Sequence[float]],
    *,
    skill: bool = True,
    rounding: Mapping[str, Sequence[bool]] | None = None,
) -> dict[str, Any]:
    """The mean scores, deltas and skills. ``where`` names the cell and metric in a refusal.

    ``rounding`` says, for each score of a reference, whether it is no more than rounding error. The
    skill is null only when all of them are: a mean can hide one unit's real error behind the
    rounding error of a much larger one.
    """
    means = {role: _defined(f"{where} of {role}", mean, found) for role, found in scores.items()}
    found = ScorecardReferences(**means)
    out: dict[str, Any] = {
        **means,
        "delta_vs_no_skill": found.candidate - found.no_skill,
        "delta_vs_baseline": found.candidate - found.baseline,
    }
    if skill:
        out["skill_vs_no_skill"] = found.skill_vs_no_skill
        out["skill_vs_baseline"] = found.skill_vs_baseline
        for role, flags in (rounding or {}).items():
            if all(flags):
                out[f"skill_vs_{role}"] = None
    for key, value in out.items():
        if value is not None:
            finite(value, f"{where}: {key}", "score_undefined")
    return out


def _sample_members(
    outputs: Mapping[str, Values], realized: Iterable[Unit]
) -> dict[str, dict[str, Any]]:
    """The ensemble sizes of the producers in ``outputs``, which are those scored from samples."""
    sizes = {role: [len(values[unit]) for unit in realized] for role, values in outputs.items()}
    return {role: {"min": min(found), "max": max(found)} for role, found in sizes.items()}


def _same_sample_count(outputs: Mapping[str, Values], realized: Iterable[Unit]) -> bool | None:
    """Whether they agree on every unit; ``None`` when fewer than two are scored from samples."""
    if len(outputs) < 2:
        return None
    return all(len({len(values[unit]) for values in outputs.values()}) == 1 for unit in realized)


def _pit(kind: str, values: Values, realized: Mapping[Unit, float], bins: int) -> dict[str, Any]:
    pits, extrapolated = [], 0
    for unit, y in realized.items():
        if kind == "quantile":
            pit, beyond = pit_from_quantiles(y, values[unit])
            extrapolated += beyond
        else:
            pit = pit_from_samples(y, values[unit])
        pits.append(pit)
    found = pit_histogram(pits, bins=bins)
    out: dict[str, Any] = {
        "units": found.n,
        "counts": list(found.counts),
        "expected": found.expected,
        "chi_square": found.chi_square,
        "shape": found.shape,
    }
    if kind == "quantile":
        out["extrapolated"] = extrapolated
    else:
        out["sample_members"] = _sample_members({kind: values}, realized)[kind]
    return out


def _on_grid(kind: str, values: tuple[float, ...]) -> tuple[float, ...]:
    """The 23 quantiles. Of ``m`` samples, the ``ceil(m * level)``-th smallest (inverse CDF)."""
    if kind == "quantile":
        return values
    ranked = sorted(values)
    return tuple(ranked[math.ceil(level * len(ranked)) - 1] for level in _EXACT_LEVELS)


def _coverage(
    where: str, kind: str, values: Values, realized: Mapping[Unit, float]
) -> list[dict[str, Any]]:
    grids = [_on_grid(kind, values[unit]) for unit in realized]
    outcomes = list(realized.values())
    bands = []
    for nominal, low, high in CENTRAL_BANDS:
        lower, upper = [grid[low] for grid in grids], [grid[high] for grid in grids]
        try:
            found = interval_coverage(lower, upper, outcomes, nominal=nominal)
        except (ValueError, OverflowError) as error:  # a width beyond the largest float
            raise EvaluationRefused(
                "score_undefined", f"{where}: the {nominal} band: {error}"
            ) from None
        bands.append(
            {
                "nominal": nominal,
                "empirical": found.coverage,
                "below": found.below,
                "above": found.above,
                "mean_width": found.mean_width,
            }
        )
    return bands


def _power_range(gap: float, step: float, p: float) -> tuple[float, float]:
    """The least and greatest ``gap ** p`` when rounding may have changed ``gap`` by ``step``.

    For ``p < 1`` a power of a tiny gap is not tiny: ``(1e-14) ** 0.05`` is 0.2. So the change is
    taken on the gap, before the power. Two equal numbers have a gap of exactly 0, which is kept.
    """
    if gap == 0.0:
        return 0.0, 0.0
    low = max(0.0, gap - step) ** p
    try:
        return low, (gap + step) ** p
    except OverflowError:
        return low, math.inf


def _same_variogram(rows: Sequence[tuple[float, float]], scales: Sequence[float], p: float) -> bool:
    """Whether the members' mean ``|a - b| ** p`` equals that of the outcome, up to rounding.

    ``rows`` holds the outcome's ``(a, b)`` and then each member's. Each of these numbers may be off
    by ``_ROUNDING_STEPS`` machine epsilons of its row's entry in ``scales``. The two sides are the
    same when the ranges this gives them overlap.
    """
    epsilon = sys.float_info.epsilon
    ranges = [
        _power_range(abs(a - b), 2 * _ROUNDING_STEPS * epsilon * scale, p)
        for (a, b), scale in zip(rows, scales, strict=True)
    ]
    (low, high), members = ranges[0], ranges[1:]
    mean_low = math.fsum(item[0] for item in members) / len(members)
    mean_high = math.fsum(item[1] for item in members) / len(members)
    slack = 1.0 + 4 * epsilon  # the powers and the mean are themselves rounded
    return low <= mean_high * slack and mean_low <= high * slack


def _variogram_is_rounding(
    y: Sequence[float], draws: Sequence[Sequence[float]], *, p: float
) -> bool:
    """Whether the variogram score of ``draws`` is rounding only: so for every pair."""
    for i in range(len(y)):
        for j in range(i + 1, len(y)):
            rows = [(row[i], row[j]) for row in (y, *draws)]
            outcome = max(map(abs, rows[0]))
            scales = [max(outcome, abs(a), abs(b)) for a, b in rows]
            if not _same_variogram(rows, scales, p):
                return False
    return True


def _portfolio_variogram_is_rounding(
    y: Sequence[float], draws: Sequence[Sequence[float]], *, seed: int, portfolios: int, p: float
) -> bool:
    """The same for the random-portfolio score: so for every pair of portfolios.

    A portfolio value mixes all instruments, so its rounding scales with the largest of them.
    """
    rows = [y, *draws]
    outcome = max(map(abs, y))
    scales = [max(outcome, *map(abs, row)) for row in rows]
    return all(
        _same_variogram(values, scales, p)
        for values in random_portfolio_values(rows, seed=seed, draws=portfolios)
    )


def _co_movement(
    cell: str,
    head: Head,
    roles: Mapping[str, _Outputs],
    names: Mapping[str, str],
    realized: Mapping[Unit, float],
    settings: CoMovement,
) -> dict[str, Any]:
    days: dict[str, list[str]] = {}
    for as_of, name in realized:  # already in (as_of, instrument) order
        days.setdefault(as_of, []).append(name)
    full: dict[str, list[float]] = {role: [] for role in roles}
    portfolio: dict[str, list[float]] = {role: [] for role in roles}
    full_rounding: dict[str, list[bool]] = {role: [] for role in REFERENCE_ROLES}
    portfolio_rounding: dict[str, list[bool]] = {role: [] for role in REFERENCE_ROLES}
    used: list[Unit] = []
    scored = 0
    for as_of, members in days.items():
        if len(members) < 2:
            continue
        scored += 1
        used += [(as_of, name) for name in members]
        y = [realized[as_of, name] for name in members]
        pairs = len(members) * (len(members) - 1)
        for role, out in roles.items():
            where = f"{_where(head)}: {names[role]} as of {as_of}"
            columns = [out.sample.get((as_of, name)) for name in members]
            if any(column is None for column in columns):
                raise EvaluationRefused("joint_samples_missing", f"{where} has no joint samples")
            if len({len(column) for column in columns}) > 1:
                raise EvaluationRefused(
                    "joint_samples_invalid", f"{where} has unequal sample counts across instruments"
                )
            draws = list(zip(*columns, strict=True))
            if settings.pairwise:
                total = _defined(where, variogram_score, y, draws, p=settings.p)
                full[role].append(total / pairs)
                if role in REFERENCE_ROLES:
                    full_rounding[role].append(_variogram_is_rounding(y, draws, p=settings.p))
            # ``draws`` names the scenarios here and the number of portfolios in the score.
            portfolio[role].append(
                _defined(
                    where,
                    random_portfolio_variogram_score,
                    y,
                    draws,
                    seed=settings.seed,
                    draws=settings.draws,
                    p=settings.p,
                )
            )
            if role in REFERENCE_ROLES:
                portfolio_rounding[role].append(
                    _portfolio_variogram_is_rounding(
                        y, draws, seed=settings.seed, portfolios=settings.draws, p=settings.p
                    )
                )
    result: dict[str, Any] = {
        "status": "scored" if scored else "too_few_instruments",
        "cross_sections": scored,
        "excluded_single_instrument": len(days) - scored,
    }
    if scored:
        samples = {role: out.sample for role, out in roles.items()}
        result["sample_members"] = _sample_members(samples, used)
        result["same_sample_count"] = _same_sample_count(samples, used)
        if settings.pairwise:
            result["variogram"] = _compare(f"{cell}: variogram", full, rounding=full_rounding)
        result["random_portfolio_variogram"] = _compare(
            f"{cell}: random_portfolio_variogram", portfolio, rounding=portfolio_rounding
        )
    return result


# -- the scorecard --------------------------------------------------------------------------


def probabilistic_scorecard(
    candidate: ForecastFile | Iterable[ForecastFile],
    references: Iterable[ForecastFile],
    outcomes: Iterable[Outcome],
    *,
    scored_at: str | datetime,
    families: Mapping[str, str],
    size_groups: Mapping[str, Any],
    tail_thresholds: Mapping[Head, float],
    evidence_class: str,
    co_movement: CoMovement | None = None,
    pit_bins: int = 10,
) -> dict[str, Any]:
    """The scorecard as a JSON-ready record; ``canonical_bytes`` and ``seal`` apply to it.

    ``references`` holds the files of both reference producers of every target. ``families`` maps a
    target to a key of ``scorecard_refs.REFERENCES``. ``size_groups`` is
    ``{as_of: {instrument: group}}``, the group known at that time. A flat ``{instrument: group}``
    applies to every ``as_of``, so use it only when the groups do not rest on later information.
    ``tail_thresholds`` is ``{(target, horizon): threshold}``; an entry that no file forecasts is
    refused.

    The record does not depend on the order of the inputs. Units that are not scored are counted in
    ``coverage_of_units``, per target and horizon. Its ``outcomes_without_distribution`` counts the
    outcomes, matured or not, with no quantile or sample forecast. ``parameters`` holds the family
    of every forecast target and every tail threshold given, whether or not anything has matured.
    """
    now = parse_time(scored_at, "scored_at")
    declared = check_evidence_class(evidence_class)
    if positive_int(pit_bins, "pit_bins") < 2:
        raise EvaluationRefused("parameter_invalid", "pit_bins must be at least 2")
    mine = _files(candidate, "candidate", now)
    others = _files(references, "references", now)
    known = _outcomes(outcomes)
    if len({item.producer for item in mine}) > 1:
        raise EvaluationRefused("candidate_invalid", "the candidate files have several producers")
    name = mine[0].producer
    by_producer = {
        producer: _index(item for item in others if item.producer == producer)
        for producer in sorted({item.producer for item in others})
    }
    own = _index(mine)
    heads = sorted(set(own).union(*by_producer.values()))
    producers: dict[str, dict[str, str]] = {}
    for target in sorted({target for target, _ in heads}):
        if target not in families:
            raise EvaluationRefused("target_family_missing", f"no target family for {target!r}")
        if families[target] not in REFERENCES:
            raise EvaluationRefused(
                "target_family_unknown", f"{families[target]!r} is not one of {sorted(REFERENCES)}"
            )
        pair = references_for(families[target])
        if name in (pair.no_skill, pair.baseline):
            raise EvaluationRefused("candidate_is_reference", f"{name} is a reference of {target}")
        producers[target] = {
            "candidate": name,
            "no_skill": pair.no_skill,
            "baseline": pair.baseline,
        }
    for producer, index in by_producer.items():
        for target, _ in index:
            if producer not in (producers[target]["no_skill"], producers[target]["baseline"]):
                raise EvaluationRefused(
                    "reference_unexpected", f"{producer} is not a reference of {target}"
                )

    unexpected = sorted(repr(key) for key in tail_thresholds if key not in heads)
    if unexpected:
        raise EvaluationRefused(
            "tail_threshold_unexpected", f"thresholds for nothing forecast: {', '.join(unexpected)}"
        )

    thresholds = {
        head: _threshold(tail_thresholds, head) for head in heads if head in tail_thresholds
    }

    cells: list[dict[str, Any]] = []
    scored_outcomes: list[list[Any]] = []
    scored_groups: set[tuple[str, str, str]] = set()
    counts: list[dict[str, Any]] = []
    for head in heads:
        names = producers[head[0]]
        roles = {
            role: (own if role == "candidate" else by_producer.get(names[role], {})).get(
                head, _Outputs()
            )
            for role in ROLES
        }
        realized = known.get(head, {})
        units = roles["candidate"].units
        matured = [
            unit
            for unit in sorted(units & set(realized))
            if parse_utc(realized[unit].known_at, "known_at") <= now
        ]
        counts.append(
            {
                "target": head[0],
                "horizon": head[1],
                "forecast_units": len(units),
                "scored": len(matured),
                "excluded_unmatured": len(units & set(realized)) - len(matured),
                "excluded_without_outcome": len(units - set(realized)),
                "outcomes_without_distribution": len(set(realized) - units),
                "rank_score_only": {role: len(o.ranked - o.units) for role, o in roles.items()},
            }
        )
        if not any(out.units for out in roles.values()):
            continue  # rank scores only: no distribution to score, and counted above
        _check_same_units(head, roles, names)
        threshold = _threshold(thresholds, head)
        cells += _head_cells(
            head,
            roles,
            names,
            {unit: float(realized[unit].value) for unit in matured},
            family=families[head[0]],
            threshold=threshold,
            size_groups=size_groups,
            co_movement=co_movement,
            pit_bins=pit_bins,
        )
        for unit in matured:
            item = realized[unit]
            scored_outcomes.append(
                [*head, *unit, float(item.value) + 0.0, item.known_at, item.window_opens_at]
            )
            scored_groups.add((*unit, _size_group(size_groups, unit)))
    for head in sorted(set(known) - set(heads)):
        counts.append(
            {
                "target": head[0],
                "horizon": head[1],
                "forecast_units": 0,
                "scored": 0,
                "excluded_unmatured": 0,
                "excluded_without_outcome": 0,
                "outcomes_without_distribution": len(known[head]),
                "rank_score_only": dict.fromkeys(ROLES, 0),
            }
        )
    if co_movement is not None:
        unknown = sorted(set(co_movement.joint_targets) - set(producers))
        if unknown:
            raise EvaluationRefused("parameter_invalid", f"joint_targets not forecast: {unknown}")
    synthetic = any(item.synthetic for item in [*mine, *others])
    record: dict[str, Any] = {
        "schema": SCORECARD_SCHEMA,
        "kind": "probabilistic_scorecard",
        "descriptive": True,
        "notice": NOTICE,
        "evidence_class": declared,
        "synthetic": synthetic,
        "scored_at": utc_text(now),
        "candidate": name,
        "forecasts": [
            {"producer": item.producer, "as_of": item.as_of, "fingerprint": item.fingerprint}
            for item in [*mine, *others]
        ],
        "parameters": {
            "pit_bins": pit_bins,
            "families": {target: families[target] for target in producers},
            "tail_thresholds": [
                {"target": target, "horizon": horizon, "threshold": value}
                for (target, horizon), value in thresholds.items()  # in the order of ``heads``
            ],
            "co_movement": None if co_movement is None else co_movement.as_dict(),
        },
        "scored_on": {
            "outcomes": len(scored_outcomes),
            "outcomes_sha256": digest(scored_outcomes),
            "size_groups_sha256": digest(sorted(scored_groups)),
        },
        "coverage_of_units": sorted(counts, key=lambda row: (row["target"], row["horizon"])),
        "cells": cells,
    }
    if synthetic:
        record["label"] = "synthetic"
    canonical_bytes(record)
    return record


def _head_cells(
    head: Head,
    roles: Mapping[str, _Outputs],
    names: Mapping[str, str],
    realized: Mapping[Unit, float],
    *,
    family: str,
    threshold: float,
    size_groups: Mapping[str, Any],
    co_movement: CoMovement | None,
    pit_bins: int,
) -> list[dict[str, Any]]:
    """The cells of one target and horizon. ``realized`` holds matured outcomes only."""
    kinds = _output_types(head, roles, names)
    values: dict[str, Values] = {role: getattr(out, kinds[role]) for role, out in roles.items()}
    scored = {
        role: {
            unit: _unit_scores(
                f"{_where(head)}: {names[role]} on {unit[1]} as of {unit[0]}",
                kinds[role],
                values[role][unit],
                y,
                family,
                threshold,
            )
            for unit, y in realized.items()
        }
        for role in roles
    }
    groups: dict[str, dict[Unit, float]] = {}
    for unit, y in realized.items():
        for group in (_size_group(size_groups, unit), ALL_SIZES):
            groups.setdefault(group, {})[unit] = y
    sampled = {role: found for role, found in values.items() if kinds[role] == "sample"}
    cells = []
    for group in sorted(groups):
        chosen: Sequence[Unit] = list(groups[group])
        cell = f"{_where(head)}, size group {group}"
        scores, floors = scored["candidate"][chosen[0]]
        metrics = {
            metric: _compare(
                f"{cell}: {metric}",
                {role: [scored[role][unit][0][metric] for unit in chosen] for role in roles},
                skill=metric != "qlike",
                rounding={
                    role: [
                        scored[role][unit][0][metric] <= scored[role][unit][1][metric]
                        for unit in chosen
                    ]
                    for role in REFERENCE_ROLES
                }
                if metric in floors
                else None,
            )
            for metric in scores
        }
        metrics["tail_crps"]["threshold"] = threshold
        if co_movement is None or head[0] not in co_movement.joint_targets:
            together: dict[str, Any] = {"status": "samples_not_declared_joint"}
        else:
            together = _co_movement(cell, head, roles, names, groups[group], co_movement)
        cells.append(
            {
                "target": head[0],
                "horizon": head[1],
                "size_group": group,
                "family": family,
                "units": len(chosen),
                "producers": dict(names),
                "output_types": dict(kinds),
                "same_output_type": len(set(kinds.values())) == 1,
                "sample_members": _sample_members(sampled, chosen),
                "same_sample_count": _same_sample_count(sampled, chosen),
                "metrics": metrics,
                "co_movement": together,
                "pit": {
                    role: _pit(kinds[role], values[role], groups[group], pit_bins) for role in roles
                },
                "interval_coverage": {
                    role: _coverage(
                        f"{cell}: {names[role]}", kinds[role], values[role], groups[group]
                    )
                    for role in roles
                },
            }
        )
    return cells
