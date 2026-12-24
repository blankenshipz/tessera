"""Contestants D-sim and D-rec: B's updater with weighted replay, and weighted conformal ranges.

Both refit B's last linear layer each session on every matured day, one weight per day, with B's
ridge around A's weights and B's daily move cap. They differ only in the weights:

* **D-sim** weights a day by how much its market state looks like the recent window's. When those
  weights cannot be trusted it falls back to B's own recency weights for that session.
* **D-rec**, the control, uses exponential decay. Each session's decay is solved so that its
  effective sample size equals that of the weights D-sim used.

The day weights also drive the risk side: the volatility forecast, the return spread and the
conformal range. Weights are made from market states alone, so no label can leak into them.
Everything here is synthetic. Page numbers cite the design PDF.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from tessera_stats.conformal import weighted_conformal_interval, weighted_conformal_quantile
from tessera_stats.rank_ic import average_ranks
from tessera_stats.scoring import crps_from_quantiles, crps_gaussian

from .contestants_basic import (
    MATURITY_LAG,
    ShiftDay,
    ShiftPanel,
    Track,
    Weights,
    build_shift_panel,
    dot,
    frozen_weights,
    ridge_fit,
    run_updater,
    scored_days,
)
from .prereg import PlantedShift, Prereg, ShiftBenchRefused

# Fixed by the design, pages 19 and 20.
MIXING_SHARE = 0.4  # "a mixing share of 0.3-0.5"
CLIP_PERCENTILE = 0.99
CLIP_MULTIPLE = 10.0  # times the average weight
MIN_ESS_SHARE = 0.20  # below it, fall back
MAX_K_HAT = 0.7  # above it, fall back
BLOCK_SESSIONS = 5  # a week

# Fixed here, where the design leaves the number open.
PURGE_SESSIONS = MATURITY_LAG + 1  # the label horizon plus a one-session embargo
MIN_HISTORY = BLOCK_SESSIONS  # sessions of history the classifier needs before the purge gap
SKIP_AUC = 0.55  # "AUC near 0.5": below it, no weighting
TAIL_SHARE = 0.10  # the largest weights that the Hill estimator reads
CLASSIFIER_RIDGE = 1.0  # L2 on slopes of unit-variance inputs
VOLATILITY_LEVELS = tuple(step / 20 for step in range(1, 20))

SIMILARITY, UNWEIGHTED, RECENCY = "similarity", "unweighted", "recency"


# -- panels ----------------------------------------------------------------------------------


def recurring_shifts(prereg: Prereg, entry: PlantedShift, magnitude: float) -> tuple:
    """``entry`` and the earlier episodes of its type in the grid, all at ``magnitude``.

    An earlier entry that would still be active when the next chosen one starts is left out. With
    no earlier episode the result is ``entry`` alone, and nothing recurs."""
    if entry not in prereg.shift_grid or magnitude not in entry.magnitudes:
        raise ShiftBenchRefused("shift_not_registered", "not an entry and magnitude of the grid")
    chosen = [entry]
    earlier = [s for s in prereg.shift_grid if s.type == entry.type and s.onset < entry.onset]
    for shift in sorted(earlier, key=lambda s: s.onset, reverse=True):
        if shift.duration is not None and shift.onset + shift.duration <= chosen[-1].onset:
            chosen.append(shift)
    return tuple(shift.at(magnitude) for shift in reversed(chosen))


def d_panel(prereg: Prereg, arm: str, entry: PlantedShift, magnitude: float) -> ShiftPanel:
    """The D pair's panel for one grid entry: the shift recurs where the grid lets it.

    For the no-shift case with the same state process, pass :func:`recurring_shifts` to
    ``build_shift_panel(prereg, arm, (), state_shifts=...)``."""
    return build_shift_panel(prereg, arm, recurring_shifts(prereg, entry, magnitude))


# -- weight arithmetic -----------------------------------------------------------------------


def _mean_one(values: Sequence[float]) -> Weights:
    mean = math.fsum(values) / len(values)
    return tuple(value / mean for value in values)


def clip_weights(raw: Sequence[float]) -> Weights:
    """Mean 1, and none above the 99th percentile (interpolated) or 10 times the average.

    The limit is read off the mean-1 weights. What it cuts off is spread over the other weights
    in proportion, so both properties hold together. The limit is never below the mean."""
    weights = _mean_one(raw)
    ordered = sorted(weights)
    place = CLIP_PERCENTILE * (len(ordered) - 1)
    low = math.floor(place)
    high = min(low + 1, len(ordered) - 1)
    percentile = ordered[low] + (place - low) * (ordered[high] - ordered[low])
    limit = max(1.0, min(percentile, CLIP_MULTIPLE))
    clipped: set[int] = set()
    while over := {i for i, w in enumerate(weights) if w > limit and i not in clipped}:
        clipped |= over
        free = math.fsum(w for i, w in enumerate(weights) if i not in clipped)
        scale = (len(weights) - limit * len(clipped)) / free if free else 0.0
        weights = tuple(limit if i in clipped else w * scale for i, w in enumerate(weights))
    return weights


def block_ess_share(weights: Sequence[float]) -> float:
    """The effective sample size over weekly blocks, as a share of the sample.

    Blocks of five sessions are counted back from the newest day (the last weight). With whole
    blocks this is ``(sum W_b)**2 / sum W_b**2`` over the number of blocks. The oldest block may be
    shorter; it counts by its length, so equal weights always give exactly 1."""
    newest_first = list(reversed(weights))
    size = len(newest_first)
    blocks = [newest_first[at : at + BLOCK_SESSIONS] for at in range(0, size, BLOCK_SESSIONS)]
    spread = math.fsum(math.fsum(block) ** 2 / len(block) for block in blocks)
    return math.fsum(newest_first) ** 2 / (size * spread)


def tail_k_hat(weights: Sequence[float]) -> float:
    """The Hill estimate over the largest tenth: their mean log ratio to the next weight down.
    Infinite when that next weight is zero, as odds that underflow are."""
    ordered = sorted(weights, reverse=True)
    count = min(math.ceil(TAIL_SHARE * len(ordered)), len(ordered) - 1)
    if ordered[count] <= 0:
        return math.inf
    return math.fsum(math.log(w / ordered[count]) for w in ordered[:count]) / count


def recency_weights(count: int, decay: float) -> Weights:
    """``decay ** age``, oldest day first, scaled to mean 1."""
    return _mean_one([decay**age for age in range(count - 1, -1, -1)])


def matching_decay(count: int, ess_share: float) -> float:
    """The decay per session whose block effective sample size is ``ess_share``, by bisection."""
    low, high = 0.0, 1.0
    for _ in range(60):
        middle = (low + high) / 2
        if block_ess_share(recency_weights(count, middle)) < ess_share:
            low = middle
        else:
            high = middle
    if abs(block_ess_share(recency_weights(count, high)) - ess_share) > 1e-6:
        raise ShiftBenchRefused("ess_match_failed", f"no decay gives a share of {ess_share:.4f}")
    return high


# -- similarity ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Weighting:
    """One session's day weights: ``weights[i]`` is for day *i*, and they cover the matured days.

    ``ess_share`` is that of ``weights``. ``ess_drop`` is 1 minus the share of the similarity
    weights *before* any fallback, so a fallback day still ranks as a high-shift day; D-rec carries
    D-sim's value, which makes the high-shift days the same for both."""

    kind: str  # SIMILARITY, UNWEIGHTED (the skip rule) or RECENCY
    weights: Weights
    ess_share: float
    ess_drop: float
    fallback: bool = False
    auc: float | None = None
    k_hat: float | None = None
    decay: float | None = None  # per session, for RECENCY; the half-life is log(1/2) / log(decay)


def _log_odds(rows: Sequence[Weights], recent: Sequence[bool]) -> Weights:
    """Coefficients of the L2-regularised logistic regression, by iteratively reweighted least
    squares. The intercept is penalised too; it only scales the odds, which are normalised."""
    fit = (0.0,) * len(rows[0])
    for _ in range(50):
        working, curvature = [], []
        for x, is_recent in zip(rows, recent, strict=True):
            eta = dot(fit, x)
            p = 1.0 / (1.0 + math.exp(max(-500.0, min(500.0, -eta))))  # cannot overflow
            c = max(p * (1.0 - p), 1e-9)
            working.append((x, eta + (is_recent - p) / c))
            curvature.append(c)
        before = fit
        fit = ridge_fit(working, CLASSIFIER_RIDGE, row_weights=curvature, size=len(before))
        if math.dist(before, fit) < 1e-9:
            return fit
    raise ShiftBenchRefused("similarity_fit_failed", "the classifier did not converge")


def similarity_scores(panel: ShiftPanel, prereg: Prereg, index: int) -> tuple[Weights, float]:
    """The log odds of "recent" for each matured day, and the classifier's in-sample AUC.

    The classifier separates the states of the last ``d_recent_window`` sessions, which end at
    ``index``, from those of the history before them, less ``PURGE_SESSIONS`` sessions. It then
    scores every matured day, the purged and recent ones included: their labels are known, and a
    replay without them would never see the current regime."""
    first_recent = index - prereg.d_recent_window + 1
    history = panel.days[: max(0, first_recent - PURGE_SESSIONS)]
    if len(history) < MIN_HISTORY:
        raise ShiftBenchRefused(
            "similarity_history_short",
            "a_frozen_sessions leaves no history before d_recent_window and the purge gap",
        )
    training = (*history, *panel.days[first_recent : index + 1])
    columns = list(zip(*(day.state for day in training), strict=True))
    centres = [math.fsum(column) / len(column) for column in columns]
    # A constant column carries nothing; dividing by 1 leaves it at zero.
    scales = [
        math.sqrt(math.fsum((v - m) ** 2 for v in column) / len(column)) or 1.0
        for column, m in zip(columns, centres, strict=True)
    ]

    def inputs(day: ShiftDay) -> Weights:
        scaled = ((v - m) / s for v, m, s in zip(day.state, centres, scales, strict=True))
        return (1.0, *scaled)

    rows = [inputs(day) for day in training]
    fit = _log_odds(rows, [day.index >= first_recent for day in training])
    ranks = average_ranks([dot(fit, x) for x in rows])[len(history) :]
    pairs = len(ranks) * len(history)
    auc = (math.fsum(ranks) - len(ranks) * (len(ranks) + 1) / 2) / pairs
    return tuple(dot(fit, inputs(day)) for day in panel.matured(index)), auc


def relative_ratios(log_odds: Sequence[float]) -> Weights:
    """The relative density ratio ``r / (share * r + 1 - share)`` of each day.

    ``r`` is the odds ``p / (1 - p)`` scaled to mean 1, which estimates the density of recent
    states over that of past ones. The result is the density of recent states over a
    mixture of the two, so it always lies in ``[0, 1 / MIXING_SHARE]``."""
    top = max(log_odds)  # taken out first, so that the exponential cannot overflow
    odds = _mean_one([math.exp(value - top) for value in log_odds])
    return tuple(r / (MIXING_SHARE * r + (1.0 - MIXING_SHARE)) for r in odds)


def choose_weighting(log_odds: Sequence[float], auc: float, recency_decay: float) -> Weighting:
    """The skip rule, the stabilised weights, and the fallback, in that order.

    The weights are the relative density ratios scaled to mean 1. The tail diagnostic reads them
    before clipping, which would hide the tail; the effective sample size reads the clipped ones,
    which are the ones used."""
    count = len(log_odds)
    if auc < SKIP_AUC:
        return Weighting(UNWEIGHTED, (1.0,) * count, 1.0, 0.0, auc=auc)
    scaled = _mean_one(relative_ratios(log_odds))
    k_hat = tail_k_hat(scaled)
    weights = clip_weights(scaled)
    share = block_ess_share(weights)
    if share < MIN_ESS_SHARE or k_hat > MAX_K_HAT:
        recency = recency_weights(count, recency_decay)
        used = block_ess_share(recency)
        return Weighting(
            RECENCY, recency, used, 1 - share, True, auc=auc, k_hat=k_hat, decay=recency_decay
        )
    return Weighting(SIMILARITY, weights, share, 1 - share, auc=auc, k_hat=k_hat)


# -- contestants -----------------------------------------------------------------------------


@dataclass(frozen=True)
class DRun:
    """One D contestant on one panel. Mappings are keyed by session index, as in ``Track``.

    ``crps_returns`` is the mean over a session's names. ``crps_volatility`` scores the session's
    realised volatility proxy, the mean absolute label over its names. ``covered`` says per name
    whether its label fell within ``half_width`` of the forecast. A session without labels is
    absent from these three."""

    track: Track
    weightings: Mapping[int, Weighting]
    crps_returns: Mapping[int, float]
    crps_volatility: Mapping[int, float]
    half_width: Mapping[int, float]
    covered: Mapping[int, Mapping[str, bool]]

    @property
    def fallback(self) -> dict[int, bool]:
        return {index: item.fallback for index, item in self.weightings.items()}

    @property
    def ess_drop(self) -> dict[int, float]:
        return {index: item.ess_drop for index, item in self.weightings.items()}


@contextmanager
def _coded(code: str) -> Iterator[None]:
    """A ``ValueError`` of ``tessera_stats`` as a coded refusal."""
    try:
        yield
    except ValueError as error:
        raise ShiftBenchRefused(code, str(error)) from None


def _volatility(day: ShiftDay) -> float:
    return math.fsum(abs(value) for value in day.labels.values()) / len(day.labels)


def _run(
    contestant: str, panel: ShiftPanel, prereg: Prereg, weigh: Callable[[int], Weighting]
) -> DRun:
    weightings = {day.index: weigh(day.index) for day in scored_days(panel, prereg)}
    centre = frozen_weights(panel, prereg)

    def refit(index: int) -> Weights:
        """What B's recursion gives with these day weights in place of its forgetting."""
        pairs = zip(panel.matured(index), weightings[index].weights, strict=True)
        rows = [(row, weight) for day, weight in pairs for row in day.rows]
        return ridge_fit(
            [row for row, _ in rows],
            prereg.b_rls_ridge,
            centre=centre,
            row_weights=[weight for _, weight in rows],
        )

    track = run_updater(contestant, panel, prereg, refit)
    crps_returns, crps_volatility, half_width, covered = {}, {}, {}, {}
    for index, weighting in weightings.items():
        past = [
            (day, weight)
            for day, weight in zip(panel.matured(index), weighting.weights, strict=True)
            if day.labels
        ]
        levels = [_volatility(day) for day, _ in past]
        weights = [weight for _, weight in past]
        mean = math.fsum(v * w for v, w in zip(levels, weights, strict=True)) / math.fsum(weights)
        # The standard deviation of a normal with this mean absolute value. One planted delisting
        # moves it far less than it would a root mean square. Scores are in units of it.
        spread = mean * math.sqrt(math.pi / 2)
        layer = track.weights[index]
        residuals = [
            (abs(value - spread * dot(layer, day.features[name])), weight)
            for day, weight in past
            for name, value in day.labels.items()
        ]
        with _coded("conformal_invalid"):
            band = weighted_conformal_interval(
                0.0,
                [score for score, _ in residuals],
                [weight for _, weight in residuals],
                1 - prereg.nominal_coverage,
            )
        half_width[index] = band.upper
        today = panel.days[index]
        if not today.labels:
            continue
        errors = {
            name: value - spread * track.predictions[index][name]
            for name, value in today.labels.items()
        }
        covered[index] = {name: band.covers(error) for name, error in errors.items()}
        with _coded("scoring_invalid"):
            scores = [crps_gaussian(error, 0.0, spread) for error in errors.values()]
        crps_returns[index] = math.fsum(scores) / len(scores)
        with _coded("conformal_invalid"):
            quantiles = [
                weighted_conformal_quantile(levels, weights, 1 - level, test_weight=0.0)
                for level in VOLATILITY_LEVELS
            ]
        with _coded("scoring_invalid"):
            crps_volatility[index] = crps_from_quantiles(
                _volatility(today), VOLATILITY_LEVELS, quantiles
            )
    return DRun(track, weightings, crps_returns, crps_volatility, half_width, covered)


def run_d_sim(panel: ShiftPanel, prereg: Prereg) -> DRun:
    """D-sim. Its fallback decay is B's own forgetting factor."""
    return _run(
        "D-sim",
        panel,
        prereg,
        lambda index: choose_weighting(
            *similarity_scores(panel, prereg, index), prereg.b_rls_forgetting
        ),
    )


def run_d_rec(panel: ShiftPanel, prereg: Prereg, sim: DRun) -> DRun:
    """D-rec, matched session by session to ``sim``, which must be D-sim on the same panel."""

    def weigh(index: int) -> Weighting:
        count, matched = len(panel.matured(index)), sim.weightings[index]
        decay = matching_decay(count, matched.ess_share)
        weights = recency_weights(count, decay)
        return Weighting(RECENCY, weights, block_ess_share(weights), matched.ess_drop, decay=decay)

    return _run("D-rec", panel, prereg, weigh)


def run_d_pair(panel: ShiftPanel, prereg: Prereg) -> tuple[DRun, DRun]:
    """``(D-sim, D-rec)``."""
    sim = run_d_sim(panel, prereg)
    return sim, run_d_rec(panel, prereg, sim)
