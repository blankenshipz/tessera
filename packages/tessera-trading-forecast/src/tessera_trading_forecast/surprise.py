"""The surprise log: how unexpected each matured stock-day was, against a pre-committed forecast.

**Pre-commitment.** :func:`check_precommitment` runs before anything is computed. A forecast is
usable only when its recomputed fingerprint equals the recorded one, that record was made strictly
before every outcome's ``known_at``, and every outcome is for the forecast's own ``as_of``. A
forecast that could have been written, or edited, after the outcome was known has no surprise. The
recorded time is taken from the caller's ledger; this module cannot tell whether that ledger's
clock was honest.

**The label window.** An outcome over several sessions is partly visible before ``known_at``: a
five-session forecast as of Monday but recorded on Thursday could have used three of its five
returns. ``known_at`` alone does not catch that. Give each outcome ``window_opens_at``, the start
of the period its label measures, and a record made at or after it is refused.
``max_recording_delay_seconds`` bounds the time from ``as_of`` to the record instead, or as well.
Both are optional; without either, only a record made after the whole outcome was known is caught.

**Score.** ``-log(2 min(PIT, 1 - PIT))`` (:func:`tessera_stats.pit.tail_surprise`): the negative
log of the two-sided tail probability, 0 at the forecast median and large in either tail. Inside
the 23-level grid the PIT is linear between quantiles. Beyond the 0.01 and 0.99 levels the grid
says nothing, so an exponential tail is fitted through the two outermost quantiles, and the row is
marked ``extrapolated``: its size depends on that assumption.

**Uses.** The PIT histogram, conformal recalibration, and the stress library, which is always the
top 1% of stock-days. Surprise describes the forecast; it must not become a training weight, and
no function here returns one.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from tessera_stats.conformal import AciState, ConformalPidState
from tessera_stats.pit import PitHistogram, pit_histogram, tail_surprise

from .records import QUANTILE_LEVELS, ForecastFile, parse_utc

SURPRISE_FORMAT = "tessera-trading-surprise-v1"
#: The stress library is the top 1%: one stock-day in this many, rounded up. Not a parameter.
STRESS_ONE_IN = 100


class SurpriseError(ValueError):
    """A surprise that must not be computed, with a stable ``code``."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class FingerprintRecord:
    """A ledger's note that a forecast file with this sha256 existed at ``recorded_at``."""

    fingerprint: str
    recorded_at: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.fingerprint, str)
            or len(self.fingerprint) != 64
            or set(self.fingerprint) - set("0123456789abcdef")
        ):
            raise SurpriseError("fingerprint_invalid", "a fingerprint is 64 lower-case hex digits")
        parse_utc(self.recorded_at, "recorded_at")


@dataclass(frozen=True)
class Outcome:
    """The realized value of one forecast stock-day and when it became known."""

    #: The as-of time of the forecast this outcome resolves.
    as_of: str
    instrument: str
    target: str
    horizon: int
    value: float
    known_at: str
    #: When the period the label measures begins, so when part of the outcome can first be seen.
    window_opens_at: str | None = None

    def __post_init__(self) -> None:
        parse_utc(self.as_of, "as_of")
        known = parse_utc(self.known_at, "known_at")
        if (
            self.window_opens_at is not None
            and parse_utc(self.window_opens_at, "window_opens_at") >= known
        ):
            raise SurpriseError(
                "outcome_invalid", f"{self.instrument}: window_opens_at must be before known_at"
            )
        try:
            finite = not isinstance(self.value, bool) and math.isfinite(self.value)
        except OverflowError:  # a whole number too large for a float
            finite = False
        if not finite:
            raise SurpriseError("outcome_invalid", f"{self.instrument}: the outcome must be finite")


@dataclass(frozen=True)
class SurpriseRow:
    """The PIT and surprise of one stock-day."""

    as_of: str
    instrument: str
    target: str
    horizon: int
    pit: float
    surprise: float
    #: The outcome was beyond the quantile grid, so the PIT rests on the fitted tail.
    extrapolated: bool = False

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "as_of": self.as_of,
            "instrument": self.instrument,
            "target": self.target,
            "horizon": self.horizon,
            "pit": self.pit,
            "surprise": self.surprise,
        }
        if self.extrapolated:
            out["extrapolated"] = True
        return out


def check_precommitment(
    forecast: ForecastFile,
    record: FingerprintRecord,
    outcomes: Iterable[Outcome],
    *,
    max_recording_delay_seconds: float | None = None,
) -> None:
    """Refuse unless ``record`` proves this exact forecast predates every outcome.

    With ``recorded_at`` as the time of the record, all of these must hold:

    * ``as_of <= recorded_at``, and every outcome has the forecast's ``as_of``;
    * ``recorded_at < known_at`` for every outcome;
    * ``recorded_at < window_opens_at`` for every outcome that states it. The boundary is strict:
      a record made at the moment the label window opens is refused;
    * ``recorded_at - as_of <= max_recording_delay_seconds``, when that is given.

    Without the last two, a record made inside the label window is not detected.
    """
    limit = max_recording_delay_seconds
    if limit is not None and (isinstance(limit, bool) or not 0 <= limit < math.inf):
        raise ValueError("max_recording_delay_seconds must be a non-negative finite number")
    if forecast.fingerprint != record.fingerprint:
        raise SurpriseError(
            "fingerprint_mismatch", "the forecast is not the file whose fingerprint was recorded"
        )
    recorded = parse_utc(record.recorded_at, "recorded_at")
    delay = (recorded - parse_utc(forecast.as_of, "as_of")).total_seconds()
    if delay < 0:
        raise SurpriseError(
            "fingerprint_before_as_of",
            "the fingerprint is recorded before the as-of time of the data it claims to use",
        )
    if limit is not None and delay > limit:
        raise SurpriseError(
            "recording_delay_exceeded",
            f"recorded {delay:.0f} seconds after the as-of time; at most {limit} are allowed",
        )
    for item in outcomes:
        if item.as_of != forecast.as_of:
            raise SurpriseError(
                "outcome_as_of_mismatch",
                f"{item.instrument}: the outcome is for {item.as_of}, "
                f"the forecast is as of {forecast.as_of}",
            )
        if recorded >= parse_utc(item.known_at, "known_at"):
            raise SurpriseError(
                "fingerprint_not_before_outcome",
                f"recorded at {record.recorded_at}, but an outcome was known at {item.known_at}",
            )
        opens = item.window_opens_at
        if opens is not None and recorded >= parse_utc(opens, "window_opens_at"):
            raise SurpriseError(
                "fingerprint_not_before_window",
                f"recorded at {record.recorded_at}, but a label window opened at {opens}",
            )


def pit_from_quantiles(outcome: float, quantiles: Sequence[float]) -> tuple[float, bool]:
    """``(PIT, extrapolated)`` of ``outcome`` under values on :data:`QUANTILE_LEVELS`.

    An outcome equal to several quantiles (a point mass) gets the middle of the levels they span.
    When the two outermost quantiles are equal the tail has no width, and anything beyond them has
    a PIT of exactly 0 or 1.
    """
    levels = QUANTILE_LEVELS
    values = [float(value) for value in quantiles]
    if len(values) != len(levels):
        raise ValueError(f"{len(levels)} quantile values are required")
    if any(b < a for a, b in zip(values, values[1:], strict=False)):
        raise ValueError("quantile values must not decrease")
    if not math.isfinite(outcome) or not math.isfinite(values[0]) or not math.isfinite(values[-1]):
        raise ValueError("the outcome and quantiles must be finite")
    if outcome < values[0]:
        return _tail(values[0] - outcome, values[1] - values[0], levels[0], levels[1]), True
    if outcome > values[-1]:
        # Same shape on the right, in terms of the upper tail probabilities.
        near, far = 1.0 - levels[-1], 1.0 - levels[-2]
        return 1.0 - _tail(outcome - values[-1], values[-1] - values[-2], near, far), True
    left, right = bisect_left(values, outcome), bisect_right(values, outcome)
    if right > left:
        return (levels[left] + levels[right - 1]) / 2.0, False
    share = (outcome - values[left - 1]) / (values[left] - values[left - 1])
    return levels[left - 1] + share * (levels[left] - levels[left - 1]), False


def _tail(distance: float, gap: float, near: float, far: float) -> float:
    """``near * exp(-distance / s)``, with ``s`` set so the tail passes through ``far``."""
    return near * math.exp(-distance * math.log(far / near) / gap) if gap > 0.0 else 0.0


def pit_from_samples(outcome: float, samples: Sequence[float]) -> float:
    """Mid-rank PIT ``(below + (equal + 1) / 2) / (m + 1)``, strictly inside (0, 1).

    The raw empirical CDF is exactly 0 or 1 whenever the outcome falls outside ``m`` samples, which
    would read as a near-infinite surprise. This form caps it at what ``m`` samples can show.
    """
    if not samples or not math.isfinite(outcome):
        raise ValueError("samples must be non-empty and the outcome finite")
    below = sum(1 for value in samples if value < outcome)
    equal = sum(1 for value in samples if value == outcome)
    return (below + (equal + 1) / 2.0) / (len(samples) + 1)


@dataclass(frozen=True)
class SurpriseLog:
    """Rows of one forecast file, and what could not be scored."""

    fingerprint: str
    producer: str
    as_of: str
    rows: tuple[SurpriseRow, ...]
    #: Forecast stock-days with no outcome supplied, as (instrument, target, horizon).
    pending: tuple[tuple[str, str, int], ...]
    synthetic: bool = False

    def as_dict(self) -> dict[str, Any]:
        """JSON form: empty and unset parts are left out."""
        out: dict[str, Any] = {
            "format": SURPRISE_FORMAT,
            "forecast_fingerprint": self.fingerprint,
            "producer": self.producer,
            "as_of": self.as_of,
            "daily_mean_surprise": [
                {
                    "target": target,
                    "horizon": horizon,
                    "mean": daily_mean_surprise(rows)[self.as_of],
                    "names": len(rows),
                }
                for (target, horizon), rows in by_head(self.rows).items()
            ],
            "rows": [row.as_dict() for row in self.rows],
        }
        if self.pending:
            out["pending"] = [
                {"instrument": name, "target": target, "horizon": horizon}
                for name, target, horizon in self.pending
            ]
        if self.synthetic:
            out["synthetic"] = True
        return out


def surprise_log(
    forecast: ForecastFile,
    record: FingerprintRecord,
    outcomes: Sequence[Outcome],
    *,
    evaluated_at: str,
    max_recording_delay_seconds: float | None = None,
) -> SurpriseLog:
    """Score every matured stock-day of ``forecast``.

    Refuses when the forecast was not committed beforehand (:func:`check_precommitment`, which
    also takes ``max_recording_delay_seconds``), an outcome is not yet known at
    ``evaluated_at``, an outcome is given twice or was never forecast, or the file states no
    distribution for it (a rank score alone has no PIT). Quantiles are used before samples when
    both exist. Forecasts without an outcome are listed in ``pending``.
    """
    if not outcomes:
        raise SurpriseError("no_outcomes", "at least one outcome is required")
    check_precommitment(
        forecast, record, outcomes, max_recording_delay_seconds=max_recording_delay_seconds
    )
    now = parse_utc(evaluated_at, "evaluated_at")
    heads = forecast.heads()
    quantiles = {head: forecast.quantiles(*head) for head in heads}
    samples = {head: forecast.samples(*head) for head in heads}
    stated = {(name, *head) for by in (quantiles, samples) for head in heads for name in by[head]}
    seen: set[tuple[str, str, int]] = set()
    rows = []
    for item in outcomes:
        head = (item.target, item.horizon)
        key = (item.instrument, *head)
        where = f"{item.instrument}/{item.target}/h{item.horizon}"
        if parse_utc(item.known_at, "known_at") > now:
            raise SurpriseError("outcome_not_mature", f"{where} is known only at {item.known_at}")
        if key in seen:
            raise SurpriseError("duplicate_outcome", f"{where} has two outcomes")
        seen.add(key)
        if key not in stated:
            raise SurpriseError("no_distribution", f"{where} has no quantile or sample forecast")
        extrapolated = False
        if item.instrument in quantiles[head]:
            pit, extrapolated = pit_from_quantiles(item.value, quantiles[head][item.instrument])
        else:
            pit = pit_from_samples(item.value, samples[head][item.instrument])
        rows.append(
            SurpriseRow(
                as_of=forecast.as_of,
                instrument=item.instrument,
                target=item.target,
                horizon=item.horizon,
                pit=pit,
                surprise=tail_surprise(pit) + 0.0,
                extrapolated=extrapolated,
            )
        )
    return SurpriseLog(
        fingerprint=record.fingerprint,
        producer=forecast.producer,
        as_of=forecast.as_of,
        rows=tuple(sorted(rows, key=lambda row: (row.target, row.horizon, row.instrument))),
        pending=tuple(sorted(stated - seen)),
        synthetic=forecast.synthetic,
    )


# -- consumers ------------------------------------------------------------------------------


def by_head(rows: Iterable[SurpriseRow]) -> dict[tuple[str, int], list[SurpriseRow]]:
    """Rows grouped by (target, horizon). The consumers below take one group at a time."""
    groups: dict[tuple[str, int], list[SurpriseRow]] = {}
    for row in rows:
        groups.setdefault((row.target, row.horizon), []).append(row)
    return dict(sorted(groups.items()))


def _one_head(rows: Sequence[SurpriseRow]) -> None:
    if not rows:
        raise ValueError("at least one surprise row is required")
    if len({(row.target, row.horizon) for row in rows}) > 1:
        raise ValueError("rows must share one target and horizon (see by_head)")
    if len({(row.as_of, row.instrument) for row in rows}) != len(rows):
        raise ValueError("a stock-day appears twice")


def _by_day(rows: Sequence[SurpriseRow]) -> dict[str, list[SurpriseRow]]:
    _one_head(rows)
    days: dict[str, list[SurpriseRow]] = {}
    for row in sorted(rows, key=lambda item: item.as_of):
        days.setdefault(row.as_of, []).append(row)
    return days


def daily_mean_surprise(rows: Sequence[SurpriseRow]) -> dict[str, float]:
    """The unweighted cross-sectional mean surprise of each as-of time, in time order.

    A calibrated forecast averages 1 (the surprise is then a unit exponential).
    """
    return {
        day: math.fsum(row.surprise for row in members) / len(members)
        for day, members in _by_day(rows).items()
    }


def pit_shape(rows: Sequence[SurpriseRow], *, bins: int = 10) -> PitHistogram:
    """PIT histogram: ``u_shape`` reads as too narrow, ``hump`` as too wide.

    Names on one day move together, so the chi-square statistic overstates the evidence.
    """
    _one_head(rows)
    return pit_histogram([row.pit for row in rows], bins=bins)


@dataclass(frozen=True)
class Recalibration:
    """What one pass over new days did to a conformal state."""

    days: int
    alpha_before: float
    alpha_after: float
    #: Mean over days of the day's miss fraction, against the state's target.
    miss_rate: float
    #: True when that rate is further from the target than the tolerance.
    triggered: bool


def recalibrate(
    state: AciState | ConformalPidState, rows: Sequence[SurpriseRow], *, tolerance: float
) -> Recalibration:
    """Feed each day's miss fraction to ``state``, oldest day first, one step per day.

    A stock-day misses when its outcome is outside the forecast's own central ``1 - alpha_t``
    range, that is when ``2 min(PIT, 1 - PIT) < alpha_t``. All names of a day are judged at the
    same ``alpha_t``. ``state`` is updated in place; pass each day once. The result is long-run
    average coverage only, not per stock and not in a crisis. For horizons above one session the
    outcomes arrive late: pass a day only when it has matured.
    """
    if not math.isfinite(tolerance) or tolerance < 0.0:
        raise ValueError("tolerance must be a non-negative finite number")
    before = float(state.alpha_t)
    fractions = []
    for members in _by_day(rows).values():
        level = float(state.alpha_t)
        misses = sum(
            1 for row in members if level >= 1.0 or 2.0 * min(row.pit, 1.0 - row.pit) < level
        )
        fractions.append(misses / len(members))
        state.update(fractions[-1])
    rate = math.fsum(fractions) / len(fractions)
    return Recalibration(
        days=len(fractions),
        alpha_before=before,
        alpha_after=float(state.alpha_t),
        miss_rate=rate,
        triggered=abs(rate - state.target_alpha) > tolerance,
    )


def stress_library(rows: Sequence[SurpriseRow]) -> tuple[SurpriseRow, ...]:
    """The 1% of stock-days with the highest surprise, rounded up, highest first.

    The share is fixed. Ties are broken by as-of time, then instrument, so the choice does not
    depend on input order.
    """
    _one_head(rows)
    count = -(-len(rows) // STRESS_ONE_IN)
    ordered = sorted(rows, key=lambda row: (-row.surprise, row.as_of, row.instrument))
    return tuple(ordered[:count])


def outcome_from_mapping(payload: Mapping[str, Any]) -> Outcome:
    """An :class:`Outcome` from an object with its six fields and maybe ``window_opens_at``."""
    names = ("as_of", "instrument", "target", "horizon", "value", "known_at")
    optional = "window_opens_at"
    if not isinstance(payload, Mapping) or set(payload) - {optional} != set(names):
        raise SurpriseError(
            "outcome_invalid", f"an outcome has the fields {list(names)} and optionally {optional}"
        )
    if optional in payload and payload[optional] is None:
        raise SurpriseError("outcome_invalid", f"{optional} must be a time or omitted")
    value = payload["value"]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SurpriseError("outcome_invalid", f"{value!r} is not a number")
    if isinstance(payload["horizon"], bool) or not isinstance(payload["horizon"], int):
        raise SurpriseError("outcome_invalid", "horizon must be a whole number")
    if not isinstance(payload["instrument"], str) or not isinstance(payload["target"], str):
        raise SurpriseError("outcome_invalid", "instrument and target must be text")
    return Outcome(**payload)
