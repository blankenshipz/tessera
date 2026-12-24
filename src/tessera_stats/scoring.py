"""Proper scoring rules for probabilistic forecasts.

Implemented scores, with the references used for the formulas:

* Continuous ranked probability score (CRPS) and the energy score:
  Gneiting and Raftery, "Strictly proper scoring rules, prediction, and
  estimation", *JASA* 102(477), 2007. The ensemble formula is their
  equation (21); the Gaussian closed form is their equation (after (21),
  also Gneiting, Raftery, Westveld and Goldman 2005). In one dimension
  the energy score coincides with CRPS.
* Threshold-weighted CRPS: Gneiting and Ranjan, "Comparing density
  forecasts using threshold- and quantile-weighted scoring rules",
  *Journal of Business & Economic Statistics* 29(3), 2011, via the
  chaining function ``v`` with ``v' = w``.
* Weighted interval score (WIS), a discrete CRPS on quantile forecasts:
  Bracher, Ray, Gneiting and Reich, "Evaluating epidemic forecasts in an
  interval format", *PLOS Computational Biology* 17(2), 2021.
* Variogram score: Scheuerer and Hamill, "Variogram-based proper scoring
  rules for probabilistic forecasts of multivariate quantities", *Monthly
  Weather Review* 143(4), 2015.
* QLIKE: Patton, "Volatility forecast comparison using imperfect
  volatility proxies", *Journal of Econometrics* 160(1), 2011. The form
  used here is ``log(h) + y / h`` for a strictly positive variance
  forecast ``h`` and a non-negative realized proxy ``y``.

Scores are computed unweighted over the supplied sample. Training weights
are not an input, so they cannot leak into evaluation.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass

from tessera_stats._normal import norm_cdf, norm_pdf
from tessera_stats._variance import as_floats, sample_mean

_SQRT_PI = math.sqrt(math.pi)


def _finite(value: float, name: str) -> float:
    """``value`` as a finite float, or ``ValueError``, also for an integer beyond any float."""
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _sorted(values: Sequence[float], *, name: str) -> list[float]:
    return sorted(as_floats(values, name=name))


def crps_gaussian(y: float, mu: float, sigma: float) -> float:
    """CRPS of a ``N(mu, sigma²)`` forecast for observation ``y``.

    ``CRPS = σ ( z (2Φ(z) - 1) + 2φ(z) - 1/√π )`` with ``z = (y - μ)/σ``
    (Gneiting et al. 2005; Gneiting and Raftery 2007).
    """
    if not math.isfinite(y) or not math.isfinite(mu):
        raise ValueError("y and mu must be finite")
    if not math.isfinite(sigma) or sigma <= 0.0:
        raise ValueError("sigma must be a positive finite number")
    z = (y - mu) / sigma
    return sigma * (z * (2.0 * norm_cdf(z) - 1.0) + 2.0 * norm_pdf(z) - 1.0 / _SQRT_PI)


def crps_ensemble(y: float, samples: Sequence[float]) -> float:
    """CRPS of an ensemble / empirical forecast, in ``O(m log m)``.

    ``CRPS = (1/m) Σ |x_i - y| - (1/(2 m²)) Σ_i Σ_j |x_i - x_j|``
    (Gneiting and Raftery 2007). The double sum is evaluated from the
    identity ``Σ_i Σ_j |x_i - x_j| = 2 Σ_i (2i - m - 1) x_{(i)}``.
    """
    y = _finite(y, "y")
    xs = _sorted(samples, name="samples")
    m = len(xs)
    mean_abs = math.fsum(abs(x - y) for x in xs) / m
    pairwise = math.fsum((2 * (i + 1) - m - 1) * x for i, x in enumerate(xs))
    return mean_abs - pairwise / (m * m)


def mean_pairwise_abs(samples: Sequence[float]) -> float:
    """``(1/m²) Σ_i Σ_j |x_i - x_j|`` from a sorted-sum identity."""
    xs = _sorted(samples, name="samples")
    m = len(xs)
    pairwise = math.fsum((2 * (i + 1) - m - 1) * x for i, x in enumerate(xs))
    return 2.0 * pairwise / (m * m)


def _joint(
    y: Sequence[float], samples: Sequence[Sequence[float]]
) -> tuple[list[float], list[list[float]]]:
    """An observed vector and its ensemble members, all finite and of one dimension."""
    target = as_floats(y, name="y")
    points: list[list[float]] = []
    for i, row in enumerate(samples):
        vec = as_floats(row, name=f"samples[{i}]")
        if len(vec) != len(target):
            raise ValueError("each ensemble member must have the same dimension as y")
        points.append(vec)
    if not points:
        raise ValueError("samples must be non-empty")
    return target, points


def energy_score(y: Sequence[float], samples: Sequence[Sequence[float]]) -> float:
    """Energy score of a multivariate ensemble for observation ``y``.

    ``ES = (1/m) Σ ||X_i - y|| - (1/(2 m²)) Σ_i Σ_j ||X_i - X_j||``
    with the Euclidean norm (Gneiting and Raftery 2007, §5.1). In one
    dimension this equals :func:`crps_ensemble`.
    """
    target, points = _joint(y, samples)
    m = len(points)

    def dist(a: Sequence[float], b: Sequence[float]) -> float:
        return math.sqrt(math.fsum((x - z) ** 2 for x, z in zip(a, b, strict=True)))

    term1 = math.fsum(dist(p, target) for p in points) / m
    term2 = 0.0
    for i in range(m):
        for j in range(m):
            term2 += dist(points[i], points[j])
    return term1 - 0.5 * term2 / (m * m)


def variogram_score(
    y: Sequence[float],
    samples: Sequence[Sequence[float]],
    *,
    p: float = 0.5,
    weights: Sequence[Sequence[float]] | None = None,
) -> float:
    """Variogram score of order ``p`` of a multivariate ensemble (Scheuerer and Hamill 2015).

    ``VS_p = Σ_i Σ_j w_ij ( |y_i - y_j|^p - (1/m) Σ_k |x_{k,i} - x_{k,j}|^p )²``

    ``samples`` holds ``m`` members, each a joint draw of all coordinates. Smaller is
    better. The score sees only differences between coordinates, so it does not change
    when one constant is added to every coordinate of the members: use it beside a
    marginal score such as CRPS, not in place of one.

    The sum runs over all ordered pairs, so with the default ``w_ij = 1`` each unordered
    pair counts twice. ``weights`` is a ``d x d`` matrix of finite, non-negative numbers.
    It need not be symmetric: the squared term is, so only ``w_ij + w_ji`` matters and a
    matrix scores the same as its transpose. Diagonal weights are checked but have no
    effect, because a coordinate does not differ from itself.
    """
    target, points = _joint(y, samples)
    dim, m = len(target), len(points)
    p = _finite(p, "p")
    if p <= 0.0:
        raise ValueError("p must be positive")
    matrix: list[list[float]] | None = None
    if weights is not None:
        matrix = [as_floats(row, name=f"weights[{i}]") for i, row in enumerate(weights)]
        if len(matrix) != dim or any(len(row) != dim for row in matrix):
            raise ValueError("weights must be a square matrix with the dimension of y")
        if any(w < 0.0 for row in matrix for w in row):
            raise ValueError("weights must be non-negative")
    terms: list[float] = []
    try:
        for i in range(dim):
            for j in range(i + 1, dim):
                pair = 2.0 if matrix is None else matrix[i][j] + matrix[j][i]
                if pair == 0.0:
                    continue
                expected = math.fsum(abs(x[i] - x[j]) ** p for x in points) / m
                terms.append(pair * (abs(target[i] - target[j]) ** p - expected) ** 2)
        score = math.fsum(terms)
    except OverflowError:
        score = math.inf
    if not math.isfinite(score):
        raise ValueError("the variogram score overflows for these inputs")
    return score


def _random_portfolio(rng: random.Random, size: int) -> list[float]:
    """Long-only weights that sum to 1, uniform on the simplex (spacings of sorted uniforms)."""
    cuts = [0.0, *sorted(rng.random() for _ in range(size - 1)), 1.0]
    return [b - a for a, b in zip(cuts, cuts[1:], strict=False)]


def random_portfolio_values(
    rows: Sequence[Sequence[float]], *, seed: int, draws: int
) -> Iterator[list[tuple[float, float]]]:
    """For each draw of :func:`random_portfolio_variogram_score`, both portfolio values per row."""
    rng = random.Random(seed)
    dim = len(rows[0])
    for _ in range(draws):
        a, b = _random_portfolio(rng, dim), _random_portfolio(rng, dim)
        yield [
            (
                math.fsum(w * v for w, v in zip(a, row, strict=True)),
                math.fsum(w * v for w, v in zip(b, row, strict=True)),
            )
            for row in rows
        ]


def random_portfolio_variogram_score(
    y: Sequence[float],
    samples: Sequence[Sequence[float]],
    *,
    seed: int,
    draws: int = 100,
    p: float = 0.5,
) -> float:
    """Mean variogram score over ``draws`` random pairs of portfolios of the coordinates.

    Each draw takes two long-only portfolios ``a`` and ``b``, reduces the observation and
    every member to the two portfolio values ``(a·x, b·x)``, and takes the unweighted
    :func:`variogram_score` of order ``p`` of that two-dimensional forecast. The projection
    is fixed before the outcome is seen, so the mean is still a proper score. It asks
    whether the members move together as the outcomes do at the level of a portfolio, and
    costs ``O(draws * m * d)`` instead of ``O(m * d²)``.

    The draws are deterministic. One ``random.Random(seed)`` (Mersenne Twister) is read
    only through ``random()``; each portfolio takes ``d - 1`` values, sorts them, and uses
    the ``d`` gaps they leave in ``[0, 1]`` as its weights, which is uniform on the
    simplex. ``a`` is drawn before ``b``. The same seed, ``draws`` and dimension therefore
    give the same portfolios for every forecast, which a comparison needs. Weights follow
    position, so give every forecast the coordinates in the same order.
    """
    target, points = _joint(y, samples)
    if len(target) < 2:
        raise ValueError("y must have at least two coordinates")
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a non-negative integer")
    if isinstance(draws, bool) or not isinstance(draws, int) or draws < 1:
        raise ValueError("draws must be a positive integer")
    scores = [
        variogram_score(observed, members, p=p)
        for observed, *members in random_portfolio_values([target, *points], seed=seed, draws=draws)
    ]
    try:
        return sample_mean(scores)
    except OverflowError:
        raise ValueError("the variogram score overflows for these inputs") from None


def _chaining(
    weight: str | Callable[[float], float], threshold: float | None
) -> Callable[[float], float]:
    """Primitive ``v`` with ``v' = w`` for a named or callable weight."""
    if callable(weight):
        return weight
    if weight == "unit":
        return lambda x: x
    if threshold is None:
        raise ValueError("threshold is required for this weight function")
    r = _finite(threshold, "threshold")
    if weight == "above":
        return lambda x, r=r: max(x - r, 0.0)
    if weight == "below":
        return lambda x, r=r: min(x, r)
    if weight == "tails":
        if r < 0.0:
            raise ValueError("threshold must be non-negative for the 'tails' weight")
        # v'(x) = 1{|x| >= r} (centred at 0).
        return lambda x, r=r: math.copysign(max(abs(x) - r, 0.0), x) if x != 0.0 else 0.0
    raise ValueError("weight must be 'unit', 'above', 'below', 'tails', or a callable")


def twcrps_ensemble(
    y: float,
    samples: Sequence[float],
    *,
    weight: str | Callable[[float], float] = "unit",
    threshold: float | None = None,
) -> float:
    """Threshold-weighted CRPS of an ensemble (Gneiting and Ranjan 2011).

    The chaining-function form is ``E|v(X) - v(y)| - ½ E|v(X) - v(X')|``
    with ``v' = w``. Named weights are ``unit`` (ordinary CRPS), ``above``
    and ``below`` a ``threshold``, and ``tails`` (mass outside
    ``± threshold`` around 0, so it must be non-negative). A callable is
    used as ``v`` itself, so pass a primitive of the weight, not the weight.
    """
    y = _finite(y, "y")
    chain = _chaining(weight, threshold)
    vy = chain(y)
    mapped = [chain(x) for x in as_floats(samples, name="samples")]
    return crps_ensemble(vy, mapped)


def qlike(realized: float, forecast: float) -> float:
    """Patton (2011) QLIKE, ``log(forecast) + realized / forecast``.

    ``forecast`` must be strictly positive and ``realized`` must be
    non-negative. The score is minimized at ``forecast = realized`` among
    forecasts of a fixed realized value, and is strictly proper for the
    conditional mean of the proxy.
    """
    if not math.isfinite(forecast) or forecast <= 0.0:
        raise ValueError("forecast must be a positive finite number")
    if not math.isfinite(realized) or realized < 0.0:
        raise ValueError("realized must be a finite, non-negative number")
    return math.log(forecast) + realized / forecast


def mean_qlike(realized: Sequence[float], forecasts: Sequence[float]) -> float:
    """Mean QLIKE over paired realized proxies and variance forecasts."""
    y = as_floats(realized, name="realized")
    h = as_floats(forecasts, name="forecasts")
    if len(y) != len(h):
        raise ValueError("realized and forecasts must have the same length")
    return sample_mean([qlike(a, b) for a, b in zip(y, h, strict=True)])


def interval_score(y: float, lower: float, upper: float, *, alpha: float) -> float:
    """Central interval score at nominal level ``1 - alpha``.

    ``IS_α = (u - l) + (2/α) (l - y)_+ + (2/α) (y - u)_+``
    (Gneiting and Raftery 2007, §6.2; Bracher et al. 2021).
    """
    if not 0.0 < alpha < 1.0:
        raise ValueError("alpha must be in (0, 1)")
    if not math.isfinite(y) or not math.isfinite(lower) or not math.isfinite(upper):
        raise ValueError("y, lower and upper must be finite")
    if upper < lower:
        raise ValueError("upper must be at least lower")
    score = upper - lower
    if y < lower:
        score += (2.0 / alpha) * (lower - y)
    elif y > upper:
        score += (2.0 / alpha) * (y - upper)
    return score


def weighted_interval_score(
    y: float,
    *,
    median: float,
    intervals: Sequence[tuple[float, float, float]],
) -> float:
    """WIS of Bracher et al. (2021).

    ``intervals`` is a sequence of ``(alpha, lower, upper)`` central
    intervals, where ``alpha`` is the tail mass (a 90% interval has
    ``alpha=0.1``). The normalization is chosen so that a dense, symmetric
    quantile grid approximates the CRPS:

        WIS = 1/(K + 1/2) * ( ½ |y - median| + Σ_k (α_k / 2) IS_{α_k} )

    equivalently written with the usual pinball / interval weights.

    Each ``alpha`` may appear once, and the intervals must be nested: a
    smaller ``alpha`` may not have a higher lower or a lower upper bound.
    """
    if not math.isfinite(float(y)) or not math.isfinite(float(median)):
        raise ValueError("y and median must be finite")
    if not intervals:
        raise ValueError("intervals must be non-empty")
    k = len(intervals)
    acc = 0.5 * abs(float(y) - float(median))
    rows: list[tuple[float, float, float]] = []
    for alpha, lower, upper in intervals:
        a, lo, hi = float(alpha), float(lower), float(upper)
        acc += (a / 2.0) * interval_score(float(y), lo, hi, alpha=a)
        rows.append((a, lo, hi))
    # Widest nominal interval (smallest alpha) first.
    rows.sort()
    for (a_wide, lo_wide, hi_wide), (a, lo, hi) in zip(rows, rows[1:], strict=False):
        if a_wide == a:
            raise ValueError(f"intervals must have distinct alphas, got {a} more than once")
        if lo_wide > lo or hi_wide < hi:
            raise ValueError(
                f"intervals must be nested: the alpha={a_wide} interval does not contain "
                f"the alpha={a} interval"
            )
    return acc / (k + 0.5)


def _quantile_cells(
    levels: Sequence[float], quantiles: Sequence[float]
) -> tuple[list[float], list[float], list[float]]:
    """Checked levels and quantiles, with the probability each quantile stands for."""
    tau = as_floats(levels, name="levels")
    qs = as_floats(quantiles, name="quantiles")
    if len(tau) != len(qs):
        raise ValueError("levels and quantiles must have the same length")
    if len(tau) < 1:
        raise ValueError("at least one quantile is required")
    if any(not 0.0 < t < 1.0 for t in tau):
        raise ValueError("each level must be in (0, 1)")
    if any(tau[i] <= tau[i - 1] for i in range(1, len(tau))):
        raise ValueError("levels must be strictly increasing")
    if any(qs[i] < qs[i - 1] for i in range(1, len(qs))):
        raise ValueError("quantiles must not cross: they must be non-decreasing in the level")
    # Uneven spacing: weight each pinball term by the adjacent Δτ.
    # The first and last intervals use half the neighbouring gap plus the
    # leftover to 0 or 1, so the weights sum to 1.
    weights: list[float] = []
    for i, t in enumerate(tau):
        left = 0.0 if i == 0 else tau[i - 1]
        right = 1.0 if i == len(tau) - 1 else tau[i + 1]
        # Midpoint rule: the cell around tau[i] runs from (t+left)/2 to (t+right)/2,
        # except the ends, which extend to 0 and 1.
        lo = 0.0 if i == 0 else 0.5 * (left + t)
        hi = 1.0 if i == len(tau) - 1 else 0.5 * (t + right)
        weights.append(hi - lo)
    return tau, qs, weights


def mean_from_quantiles(levels: Sequence[float], quantiles: Sequence[float]) -> float:
    """Approximate mean ``∫_0^1 q_τ dτ``, on the same cells as :func:`crps_from_quantiles`.

    Mass beyond the outermost levels is placed on the outermost quantiles, so the mean of
    a distribution with a long right tail is understated.
    """
    _, qs, weights = _quantile_cells(levels, quantiles)
    return math.fsum(w * q for w, q in zip(weights, qs, strict=True))


def crps_from_quantiles(
    y: float,
    levels: Sequence[float],
    quantiles: Sequence[float],
) -> float:
    """Quantile-representation approximation to CRPS.

    ``CRPS(F, y) = 2 ∫_0^1 (1{y < q_τ} - τ)(q_τ - y) dτ``
    (Gneiting and Ranjan 2011, Laio and Tamea 2007). The integral is a
    Riemann sum over the supplied increasing ``levels`` in ``(0, 1)``.
    ``quantiles`` must not decrease as the level rises; ties are allowed.
    """
    y = _finite(y, "y")
    tau, qs, weights = _quantile_cells(levels, quantiles)
    acc = 0.0
    for t, q, w in zip(tau, qs, weights, strict=True):
        pinball = (1.0 if y < q else 0.0) - t
        acc += 2.0 * pinball * (q - y) * w
    return acc


def twcrps_from_quantiles(
    y: float,
    levels: Sequence[float],
    quantiles: Sequence[float],
    *,
    weight: str | Callable[[float], float] = "unit",
    threshold: float | None = None,
) -> float:
    """Threshold-weighted CRPS of a quantile forecast, with the weights of :func:`twcrps_ensemble`.

    The chaining function ``v`` does not decrease, so the quantiles of ``v(X)`` are
    ``v(q_τ)`` and the score is :func:`crps_from_quantiles` of the mapped quantiles at
    ``v(y)``. A callable that decreases is refused there when it makes the quantiles cross.
    """
    y = _finite(y, "y")
    chain = _chaining(weight, threshold)
    mapped = [chain(q) for q in as_floats(quantiles, name="quantiles")]
    return crps_from_quantiles(chain(y), levels, mapped)


def mean_score(
    values: Sequence[float],
    score: Callable[[float], float],
) -> float:
    """Mean of a per-observation score, unweighted."""
    xs = as_floats(values, name="values")
    return sample_mean([score(x) for x in xs])


@dataclass(frozen=True)
class ScorecardReferences:
    """A pre-fixed no-skill reference and a strong simple baseline score.

    Both are just numbers already computed from those two fixed forecasts;
    this package does not invent the forecasts themselves. Skill is
    ``1 - score / reference``, the usual mean-skill score, and is ``None``
    when the reference is 0.
    """

    no_skill: float
    baseline: float
    candidate: float

    @property
    def skill_vs_no_skill(self) -> float | None:
        if self.no_skill == 0.0:
            return None
        return 1.0 - self.candidate / self.no_skill

    @property
    def skill_vs_baseline(self) -> float | None:
        if self.baseline == 0.0:
            return None
        return 1.0 - self.candidate / self.baseline
