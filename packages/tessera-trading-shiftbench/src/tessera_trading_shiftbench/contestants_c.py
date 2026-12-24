"""Contestant C (surprise-prioritised risk head) and the rollback detector.

**The risk head** forecasts each name's label variance: ``variance = exp(w . (1, features))``,
with the label's mean taken as zero. It is trained on QLIKE of the squared label. A fits it once,
on the sessions its rank layer is fitted on. C starts from A's head and fine-tunes it every
``FOLD_SESSIONS`` sessions on examples drawn by priority. C's rank layer is A's, unchanged.

**Priority** is reducible surprise: an example's loss under C's current head minus its loss under
a reference head. At a fold boundary the matured sessions are cut in half. The earlier half
trains the reference; the later half is the pool that is ranked and drawn from. Label windows are
one session long and do not overlap, so the cut needs no purge.

**A and C differ in two ways here**, because A is frozen: the sampler, and refitting at all.
:func:`run_uniform_risk` is C with uniform sampling, a diagnostic that separates the two.

**Rollback detector.** A lower CUSUM on B's daily IC minus A's. Every session's IC enters when it
matures, so an alarm is dated ``MATURITY_LAG`` sessions after the last session it has read.
"""

from __future__ import annotations

import hashlib
import math
import random
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cached_property
from itertools import accumulate
from statistics import NormalDist

from tessera_stats.cusum import CusumDetector
from tessera_stats.scoring import crps_gaussian, qlike, twcrps_ensemble

from .contestants_basic import (
    FEATURES,
    FROZEN_RIDGE,
    MATURITY_LAG,
    ShiftDay,
    ShiftPanel,
    Track,
    Weights,
    dot,
    ridge_fit,
    run_frozen,
    scored_days,
    session_ics,
)
from .prereg import Prereg, ShiftBenchRefused

# Fixed by the design, page 18 of the PDF ("Contestant C", change 29).
RANK_POWER = 0.5  # "a power of about 0.4-0.6"
MAX_SAMPLING_RATIO = 5.0  # no example more than 5 times as often as under uniform sampling
MIN_ESS_SHARE = 0.5  # effective sample size, as a share of the pool
# Page 66 suggests a tail score "beyond two standard deviations".
TAIL_DEVIATIONS = 2.0

# Choices the design leaves open. They are fixed here, not tuned, and are not thresholds.
FOLD_SESSIONS = 20  # the brief's example; priorities and weights change only at these boundaries
UNIFORM_FLOOR = 0.1  # the least share of draws made uniformly
CORRECTION_START = 0.4  # the correction's exponent at the first step; it is 1 at the last
STEPS, BATCH, RATE = 100, 64, 0.1  # fine-tuning; the rate falls linearly to zero
RATIO_CAP = 25.0  # five standard deviations: one planted delisting must not dominate training
TAIL_DAY_SHARE = 0.1  # the share of scored sessions that are tail days
PIT_BINS = 10
PIT_TAIL = 0.05  # each tail of the PIT, so 0.1 is the nominal mass of both

_ENSEMBLE = tuple(NormalDist().inv_cdf((i + 0.5) / 100) for i in range(100))
_START = (0.0,) * (1 + len(FEATURES))

Examples = Sequence[tuple[Weights, float]]  # risk inputs and the squared label


# -- sampling --------------------------------------------------------------------------------


@dataclass(frozen=True)
class SamplingPlan:
    """The probability of drawing each pool example. ``uniform_share`` is the share of the draws
    that is uniform, after any flattening the caps needed."""

    probabilities: tuple[float, ...]
    uniform_share: float

    @property
    def largest_ratio(self) -> float:
        """The most-drawn example's probability relative to uniform sampling."""
        return max(self.probabilities) * len(self.probabilities)

    @property
    def ess_share(self) -> float:
        return 1.0 / (math.fsum(p * p for p in self.probabilities) * len(self.probabilities))

    def corrections(self, exponent: float) -> list[float]:
        """Inverse-probability weights to ``exponent``, scaled so the pool's largest is 1."""
        least = min(self.probabilities)
        return [(least / p) ** exponent for p in self.probabilities]


def sampling_plan(priorities: Sequence[float], power: float = RANK_POWER) -> SamplingPlan:
    """``P(i) = (1 - u) * rank(i)**-power / Z + u / n``; ties rank in pool order.

    ``u`` is the smallest share, at least ``UNIFORM_FLOOR``, that keeps both caps. The power is
    never lowered, so it stays in the design's range. In a large pool the top rank alone would
    exceed the 5x cap, so ``u`` is then well above the floor."""
    count = len(priorities)
    if not count or not all(math.isfinite(value) for value in priorities):
        raise ShiftBenchRefused("priorities_invalid", "needs at least one, and all finite")
    raw = [0.0] * count
    order = sorted(range(count), key=lambda i: (-priorities[i], i))
    for rank, index in enumerate(order, start=1):
        raw[index] = rank**-power
    total = math.fsum(raw)
    ranked = [value / total for value in raw]
    share = UNIFORM_FLOOR
    # largest ratio: (1 - u) * peak + u <= 5
    peak = max(ranked) * count
    if peak > MAX_SAMPLING_RATIO:
        share = max(share, (peak - MAX_SAMPLING_RATIO) / (peak - 1))
    # n * sum(P**2) = 1 + (1 - u)**2 * excess <= 1 / 0.5
    excess = count * math.fsum(p * p for p in ranked) - 1
    allowed = 1 / MIN_ESS_SHARE - 1
    if excess > allowed:
        share = max(share, 1 - math.sqrt(allowed / excess))
    return SamplingPlan(tuple((1 - share) * p + share / count for p in ranked), share)


# -- risk head -------------------------------------------------------------------------------


@dataclass(frozen=True)
class RiskTrack:
    """One contestant's risk head. Mappings are keyed by session index and start at
    ``a_frozen_sessions``. ``plans`` has the sampling of each fold boundary."""

    contestant: str
    deviations: Mapping[int, Mapping[str, float]]  # forecast standard deviation of the label
    weights: Mapping[int, Weights]
    plans: Mapping[int, SamplingPlan]
    diagnostic: bool = False  # True: reported only, and never given a verdict


def _inputs(features: Weights) -> Weights:
    return (1.0, *features)


def _examples(days: Iterable[ShiftDay]) -> list[tuple[Weights, float]]:
    return [
        (_inputs(day.features[name]), day.labels[name] ** 2)
        for day in days
        for name in sorted(day.labels)
    ]


def _ratio(weights: Weights, example: tuple[Weights, float]) -> float:
    """Squared label over forecast variance, capped. One less than this is the slope of QLIKE."""
    inputs, squared = example
    return min(RATIO_CAP, squared * math.exp(-dot(weights, inputs)))


def _variance(weights: Weights, inputs: Weights) -> float:
    try:
        variance = math.exp(dot(weights, inputs))
    except OverflowError:
        variance = math.inf
    if not 0 < variance < math.inf:
        raise ShiftBenchRefused("risk_forecast_invalid", "a variance forecast left the range")
    return variance


def _fit(examples: Examples) -> Weights:
    """The full-batch fit used for A and for the reference: Fisher scoring on QLIKE, which is a
    ridge fit to ``current + ratio - 1`` repeated until it stops moving."""
    if not examples or not any(squared for _, squared in examples):
        raise ShiftBenchRefused("risk_fit_empty", "no matured label that varies")
    level = math.log(math.fsum(squared for _, squared in examples) / len(examples))
    centre = weights = (level, *_START[1:])
    for _ in range(100):
        rows = [(e[0], dot(weights, e[0]) + _ratio(weights, e) - 1) for e in examples]
        before, weights = weights, ridge_fit(rows, FROZEN_RIDGE, centre=centre, size=len(centre))
        if math.dist(before, weights) < 1e-9:
            return weights
    raise ShiftBenchRefused("risk_fit_unstable", "the risk head did not converge")


def _priorities(current: Weights, reference: Weights, pool: Examples) -> list[float]:
    return [
        qlike(squared, _variance(current, inputs)) - qlike(squared, _variance(reference, inputs))
        for inputs, squared in pool
    ]


def _fine_tune(start: Weights, pool: Examples, plan: SamplingPlan, seed: str) -> Weights:
    """Gradient steps on drawn batches. The correction reaches full strength at the last step.
    Batches are averaged by their size, so a correction only ever shrinks an update."""
    rng = random.Random(int.from_bytes(hashlib.sha256(seed.encode()).digest(), "big"))
    cumulative = list(accumulate(plan.probabilities))
    weights = start
    for step in range(STEPS):
        done = step / (STEPS - 1)
        corrections = plan.corrections(CORRECTION_START + (1 - CORRECTION_START) * done)
        drawn = rng.choices(range(len(pool)), cum_weights=cumulative, k=BATCH)
        slopes = [(corrections[i] * (_ratio(weights, pool[i]) - 1), pool[i][0]) for i in drawn]
        rate = RATE * (1 - step / STEPS) / BATCH
        weights = tuple(
            w + rate * math.fsum(slope * inputs[j] for slope, inputs in slopes)
            for j, w in enumerate(weights)
        )
    return weights


def _risk_track(
    contestant: str, panel: ShiftPanel, prereg: Prereg, power: float | None, diagnostic: bool
) -> RiskTrack:
    """``power`` None never fine-tunes; 0 samples uniformly."""
    first = prereg.a_frozen_sessions
    weights = _fit(_examples(panel.matured(first)))
    deviations, used, plans = {}, {}, {}
    for day in scored_days(panel, prereg):
        age = day.index - first
        if power is not None and age and age % FOLD_SESSIONS == 0:
            matured = panel.matured(day.index)
            half = len(matured) // 2
            reference, pool = _fit(_examples(matured[:half])), _examples(matured[half:])
            plan = sampling_plan(_priorities(weights, reference, pool), power)
            plans[day.index] = plan
            seed = f"tessera-trading-shiftbench|C|{prereg.seed}|{day.index}"
            weights = _fine_tune(weights, pool, plan, seed)
        used[day.index] = weights
        deviations[day.index] = {
            name: math.sqrt(_variance(weights, _inputs(x))) for name, x in day.features.items()
        }
    return RiskTrack(contestant, deviations, used, plans, diagnostic)


def run_frozen_risk(panel: ShiftPanel, prereg: Prereg) -> RiskTrack:
    """A's risk head: fitted once, never changed."""
    return _risk_track("A", panel, prereg, None, False)


def run_prioritised_risk(panel: ShiftPanel, prereg: Prereg) -> RiskTrack:
    """C's risk head."""
    return _risk_track("C", panel, prereg, RANK_POWER, False)


def run_uniform_risk(panel: ShiftPanel, prereg: Prereg) -> RiskTrack:
    """C's schedule and seeds with uniform sampling: a diagnostic, never a contestant."""
    return _risk_track("C-uniform", panel, prereg, 0.0, True)


def run_prioritised_rank(panel: ShiftPanel, prereg: Prereg) -> Track:
    """C's rank layer, which is A's."""
    return replace(run_frozen(panel, prereg), contestant="C")


# -- scoring ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class RiskScore:
    """One session's unweighted means over labelled names. Lower is better in all three."""

    crps: float
    qlike: float
    tail_crps: float  # threshold-weighted, on both tails beyond the panel's tail threshold
    pits: tuple[float, ...]


def tail_threshold(panel: ShiftPanel, prereg: Prereg) -> float:
    """``TAIL_DEVIATIONS`` root mean squares of the labels A was fitted on. It is known before
    the first scored session and is the same for every contestant."""
    squares = [squared for _, squared in _examples(panel.matured(prereg.a_frozen_sessions))]
    if not squares:
        raise ShiftBenchRefused("risk_fit_empty", "no label matured in a_frozen_sessions")
    return TAIL_DEVIATIONS * math.sqrt(math.fsum(squares) / len(squares))


def score_risk(panel: ShiftPanel, prereg: Prereg, track: RiskTrack) -> dict[int, RiskScore]:
    """Scores per session index. A session without labels has none."""
    threshold = tail_threshold(panel, prereg)
    normal = NormalDist()
    scores = {}
    for index, forecast in track.deviations.items():
        pairs = [(y, forecast[name]) for name, y in sorted(panel.days[index].labels.items())]
        if not pairs:
            continue
        count = len(pairs)
        scores[index] = RiskScore(
            crps=math.fsum(crps_gaussian(y, 0.0, s) for y, s in pairs) / count,
            qlike=math.fsum(qlike(y * y, s * s) for y, s in pairs) / count,
            tail_crps=math.fsum(
                twcrps_ensemble(y, [s * z for z in _ENSEMBLE], weight="tails", threshold=threshold)
                for y, s in pairs
            )
            / count,
            pits=tuple(normal.cdf(y / s) for y, s in pairs),
        )
    return scores


def tail_days(frozen_scores: Mapping[int, RiskScore]) -> tuple[int, ...]:
    """The most surprising ``TAIL_DAY_SHARE`` of the scored sessions, in session order.

    Pass A's scores and use the result for every contestant. A day's surprise is the mean
    negative log density of its labels under A's frozen forecast, which orders days exactly as
    mean QLIKE does."""
    count = math.ceil(TAIL_DAY_SHARE * len(frozen_scores))
    ranked = sorted(frozen_scores, key=lambda index: (-frozen_scores[index].qlike, index))
    return tuple(sorted(ranked[:count]))


@dataclass(frozen=True)
class PitShape:
    histogram: tuple[float, ...]  # share of the PIT values in each of PIT_BINS equal bins
    tail_mass: float  # share below PIT_TAIL or above 1 - PIT_TAIL
    tolerance: float  # allowed distance of the tail mass from nominal

    @property
    def overstated_tails(self) -> bool:
        """Forecast tails too heavy: the outcomes land in them too rarely (page 30, "a hump")."""
        return self.tail_mass < 2 * PIT_TAIL - self.tolerance

    @property
    def understated_tails(self) -> bool:
        """Forecast tails too light: the outcomes land in them too often (a U shape)."""
        return self.tail_mass > 2 * PIT_TAIL + self.tolerance


def pit_shape(scores: Mapping[int, RiskScore], *, tolerance: float) -> PitShape:
    """``tolerance`` is the pre-registered ``c_pit_tail_tolerance``."""
    pits = [value for score in scores.values() for value in score.pits]
    if not pits:
        raise ShiftBenchRefused("no_scored_labels", "the PIT needs at least one label")
    counts = [0] * PIT_BINS
    for value in pits:
        counts[min(PIT_BINS - 1, int(value * PIT_BINS))] += 1
    outside = sum(value < PIT_TAIL or value > 1 - PIT_TAIL for value in pits)
    histogram = tuple(count / len(pits) for count in counts)
    return PitShape(histogram, outside / len(pits), tolerance)


# -- rollback detector -----------------------------------------------------------------------


@dataclass(frozen=True)
class RollbackResult:
    """The first alarm, if any. ``read_session`` is the last session whose IC had entered;
    ``alarm_session`` is when that IC matured. The detector is not restarted after an alarm."""

    alarm_session: int | None
    read_session: int | None
    onsets: tuple[int, ...]  # planted, one per shift of the panel

    @cached_property
    def delays(self) -> tuple[int | None, ...]:
        """Sessions from each onset to the alarm. An alarm counts for the latest onset it had
        read outcomes from; every other shift has None."""
        begun = [onset for onset in self.onsets if self.alarmed and onset <= self.read_session]
        return tuple(
            self.alarm_session - onset if begun and onset == max(begun) else None
            for onset in self.onsets
        )

    @property
    def alarmed(self) -> bool:
        return self.alarm_session is not None

    @property
    def false_alarm(self) -> bool:
        """An alarm raised without any outcome from after an onset."""
        return self.alarmed and all(delay is None for delay in self.delays)


def first_drop(
    differences: Iterable[float], *, threshold: float, scale: float, allowance: float
) -> int | None:
    """The position of the difference at which the lower CUSUM first alarms."""
    try:
        detector = CusumDetector(
            threshold=threshold, scale=scale, allowance=allowance, side="lower"
        )
        for position, value in enumerate(differences):
            if detector.update(value).alarmed:
                return position
    except ValueError as error:
        raise ShiftBenchRefused("cusum_invalid", str(error)) from None
    return None


def detect_rollback(
    panel: ShiftPanel, prereg: Prereg, updated: Track, frozen: Track
) -> RollbackResult:
    """Watch ``updated`` (B) against ``frozen`` (A). A session without an IC in both is skipped."""
    ours, theirs = (
        {item.day: item.ic for item in session_ics(panel, track).days}
        for track in (updated, frozen)
    )
    read = [
        index
        for index in sorted(updated.predictions)
        if panel.days[index].session in ours and panel.days[index].session in theirs
    ]
    days = [panel.days[index].session for index in read]
    found = first_drop(
        (ours[day] - theirs[day] for day in days),
        threshold=prereg.rollback_cusum_threshold,
        scale=prereg.rollback_cusum_scale,
        allowance=prereg.rollback_cusum_allowance,
    )
    return RollbackResult(
        alarm_session=None if found is None else read[found] + MATURITY_LAG,
        read_session=None if found is None else read[found],
        onsets=tuple(shift.onset for shift in panel.shifts),
    )
