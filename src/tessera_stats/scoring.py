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
* QLIKE: Patton, "Volatility forecast comparison using imperfect
  volatility proxies", *Journal of Econometrics* 160(1), 2011. The form
  used here is ``log(h) + y / h`` for a strictly positive variance
  forecast ``h`` and a non-negative realized proxy ``y``.

Scores are computed unweighted over the supplied sample. Training weights
are not an input, so they cannot leak into evaluation.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from tessera_stats._normal import norm_cdf, norm_pdf
from tessera_stats._variance import as_floats, sample_mean

_SQRT_PI = math.sqrt(math.pi)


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
    if not math.isfinite(float(y)):
        raise ValueError("y must be finite")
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


def energy_score(y: Sequence[float], samples: Sequence[Sequence[float]]) -> float:
    """Energy score of a multivariate ensemble for observation ``y``.

    ``ES = (1/m) Σ ||X_i - y|| - (1/(2 m²)) Σ_i Σ_j ||X_i - X_j||``
    with the Euclidean norm (Gneiting and Raftery 2007, §5.1). In one
    dimension this equals :func:`crps_ensemble`.
    """
    target = as_floats(y, name="y")
    dim = len(target)
    if dim < 1:
        raise ValueError("y must have at least one coordinate")
    points: list[list[float]] = []
    for i, row in enumerate(samples):
        vec = as_floats(row, name=f"samples[{i}]")
        if len(vec) != dim:
            raise ValueError("each ensemble member must have the same dimension as y")
        points.append(vec)
    m = len(points)
    if m < 1:
        raise ValueError("samples must be non-empty")

    def dist(a: Sequence[float], b: Sequence[float]) -> float:
        return math.sqrt(math.fsum((x - z) ** 2 for x, z in zip(a, b, strict=True)))

    term1 = math.fsum(dist(p, target) for p in points) / m
    term2 = 0.0
    for i in range(m):
        for j in range(m):
            term2 += dist(points[i], points[j])
    return term1 - 0.5 * term2 / (m * m)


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
    r = float(threshold)
    if not math.isfinite(r):
        raise ValueError("threshold must be finite")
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
    if not math.isfinite(float(y)):
        raise ValueError("y must be finite")
    chain = _chaining(weight, threshold)
    vy = chain(float(y))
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
    if not math.isfinite(float(y)):
        raise ValueError("y must be finite")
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
    acc = 0.0
    for t, q, w in zip(tau, qs, weights, strict=True):
        pinball = (1.0 if y < q else 0.0) - t
        acc += 2.0 * pinball * (q - y) * w
    return acc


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
