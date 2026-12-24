"""Planned group-sequential tests, power and minimum detectable edge.

Pocock (1977) and O'Brien and Fleming (1979) boundaries are computed by the
recursive integration of Armitage, McPherson and Rowe (1969) and Jennison and
Turnbull, *Group Sequential Methods with Applications to Clinical Trials*
(2000), Chapter 19. A two-look one-sided Pocock test at 5% has a common
threshold near z = 1.88, which is the planned promotional test in the Tessera
research design.

Daily observations may be clipped at a pre-fixed number of standard deviations
(default 4) so a single extreme day cannot decide the result. Evaluation can
use a Newey–West standard error so day-to-day correlation is not ignored.

This is the test that is allowed to promote. The e-process stop monitor in
:mod:`tessera_stats.eprocess` must never be used to promote.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache

from tessera_stats._normal import norm_cdf, norm_pdf, norm_ppf, norm_sf
from tessera_stats._variance import as_floats, clip_observations, mean_standard_error, sample_mean

# Grid half-width and spacing for the recursive density. ±8 with 0.05 is
# enough to reproduce published Pocock / O'Brien–Fleming constants to ~0.005.
_Z_MAX = 8.0
_DZ = 0.05


def _grid() -> tuple[float, ...]:
    n = int(round(2 * _Z_MAX / _DZ)) + 1
    return tuple(-_Z_MAX + i * _DZ for i in range(n))


_GRID = _grid()


def _validate_looks(information: Sequence[float]) -> tuple[float, ...]:
    info = tuple(float(x) for x in information)
    if len(info) < 1:
        raise ValueError("at least one look is required")
    if any(x <= 0.0 or not math.isfinite(x) for x in info):
        raise ValueError("information at each look must be positive and finite")
    if any(info[i] <= info[i - 1] for i in range(1, len(info))):
        raise ValueError("information must be strictly increasing across looks")
    return info


def information_from_sizes(look_sizes: Sequence[int]) -> tuple[float, ...]:
    """Treat cumulative sample sizes as information (unit-variance observations)."""
    sizes = [int(n) for n in look_sizes]
    if any(n <= 0 for n in sizes):
        raise ValueError("look sizes must be positive")
    if any(sizes[i] <= sizes[i - 1] for i in range(1, len(sizes))):
        raise ValueError("look sizes must be strictly increasing cumulative counts")
    return tuple(float(n) for n in sizes)


def _bounds_from_constant(
    constant: float, fractions: Sequence[float], spending: str
) -> tuple[float, ...]:
    if spending == "pocock":
        return tuple(constant for _ in fractions)
    if spending == "obrien_fleming":
        return tuple(constant / math.sqrt(t) for t in fractions)
    raise ValueError("spending must be 'pocock' or 'obrien_fleming'")


def _transition_moments(info_prev: float, info: float, theta: float) -> tuple[float, float, float]:
    """Return ``(slope, sd, drift)`` for ``Z = slope * Z_prev + drift + sd * W``.

    ``W`` is standard normal. The drift is ``theta * (info - info_prev) / sqrt(info)``.
    """
    slope = math.sqrt(info_prev / info)
    sd = math.sqrt((info - info_prev) / info)
    drift = theta * (info - info_prev) / math.sqrt(info)
    return slope, sd, drift


def crossing_probabilities(
    bounds: Sequence[float],
    information: Sequence[float],
    *,
    theta: float = 0.0,
    alternative: str = "greater",
) -> tuple[float, ...]:
    """Probability of first crossing at each look under a constant drift ``theta``.

    ``theta`` is the mean of a unit-variance observation, so the z-statistic
    at information ``I`` is ``N(theta * sqrt(I), 1)``. ``alternative`` is
    ``"greater"`` (reject for large z) or ``"two-sided"``.
    """
    info = _validate_looks(information)
    if len(bounds) != len(info):
        raise ValueError("bounds and information must have the same length")
    if alternative not in {"greater", "two-sided"}:
        raise ValueError("alternative must be 'greater' or 'two-sided'")
    bounds_t = tuple(float(b) for b in bounds)
    if any(not math.isfinite(b) or b <= 0.0 for b in bounds_t):
        raise ValueError("bounds must be positive and finite")

    grid = _GRID
    dz = _DZ
    n_grid = len(grid)
    # density[i] is the sub-density of Z on the continuation region, per unit z.
    density = [0.0] * n_grid
    rejects: list[float] = []

    # Look 1 is exactly normal.
    mean1 = theta * math.sqrt(info[0])
    if alternative == "greater":
        rejects.append(norm_sf(bounds_t[0] - mean1))
    else:
        rejects.append(norm_cdf(-bounds_t[0] - mean1) + norm_sf(bounds_t[0] - mean1))

    def in_continuation(z: float, bound: float) -> bool:
        if alternative == "greater":
            return z < bound
        return -bound < z < bound

    for i, z in enumerate(grid):
        if in_continuation(z, bounds_t[0]):
            density[i] = norm_pdf(z - mean1)

    for k in range(1, len(info)):
        slope, sd, drift = _transition_moments(info[k - 1], info[k], theta)
        if sd <= 0.0:
            raise ValueError("information increment must be positive")
        inv_var = 1.0 / (sd * sd)
        log_norm = math.log(sd) + 0.5 * math.log(2.0 * math.pi)
        next_density = [0.0] * n_grid
        # For each previous grid point with mass, add a truncated Gaussian.
        # The kernel is negligible beyond 7 sd.
        half = int(math.ceil(7.0 * sd / dz))
        for i, z_prev in enumerate(grid):
            mass = density[i]
            if mass <= 0.0:
                continue
            cond_mean = slope * z_prev + drift
            center = int(round((cond_mean + _Z_MAX) / dz))
            lo = max(0, center - half)
            hi = min(n_grid - 1, center + half)
            for j in range(lo, hi + 1):
                w = grid[j]
                d = w - cond_mean
                next_density[j] += mass * dz * math.exp(-0.5 * d * d * inv_var - log_norm)

        # Crossing probability: integrate the transition beyond the bound(s).
        # Use the previous density and the exact Normal tail given Z_{k-1}.
        reject = 0.0
        for i, z_prev in enumerate(grid):
            mass = density[i]
            if mass <= 0.0:
                continue
            cond_mean = slope * z_prev + drift
            if alternative == "greater":
                p = norm_sf((bounds_t[k] - cond_mean) / sd)
            else:
                p = norm_cdf((-bounds_t[k] - cond_mean) / sd) + norm_sf(
                    (bounds_t[k] - cond_mean) / sd
                )
            reject += mass * dz * p
        rejects.append(reject)

        for j, w in enumerate(grid):
            if not in_continuation(w, bounds_t[k]):
                next_density[j] = 0.0
        density = next_density

    return tuple(rejects)


def _total_alpha(
    constant: float,
    fractions: tuple[float, ...],
    information: tuple[float, ...],
    spending: str,
    alternative: str,
) -> float:
    bounds = _bounds_from_constant(constant, fractions, spending)
    return float(
        sum(crossing_probabilities(bounds, information, theta=0.0, alternative=alternative))
    )


def _solve_constant(
    information: tuple[float, ...],
    *,
    alpha: float,
    spending: str,
    alternative: str,
) -> float:
    total_i = information[-1]
    fractions = tuple(i / total_i for i in information)
    # One-look bound is the usual normal quantile; multi-look constants are larger.
    if alternative == "two-sided":
        lo = norm_ppf(1.0 - alpha / 2.0)
    else:
        lo = norm_ppf(1.0 - alpha)
    if len(information) == 1:
        return lo
    hi = lo + 2.0
    # Ensure the bracket is wide enough.
    while _total_alpha(hi, fractions, information, spending, alternative) > alpha:
        hi += 1.0
        if hi > 20.0:
            raise RuntimeError("failed to bracket the group-sequential constant")
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        val = _total_alpha(mid, fractions, information, spending, alternative)
        if val > alpha:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-6:
            break
    return 0.5 * (lo + hi)


@dataclass(frozen=True)
class GroupSequentialDesign:
    """A pre-declared group-sequential plan and its computed boundaries."""

    alpha: float
    alternative: str
    spending: str
    information: tuple[float, ...]
    fractions: tuple[float, ...]
    bounds: tuple[float, ...]
    constant: float
    look_alphas: tuple[float, ...]

    @property
    def n_looks(self) -> int:
        return len(self.information)


def group_sequential_design(
    *,
    alpha: float = 0.05,
    n_looks: int | None = None,
    information: Sequence[float] | None = None,
    look_sizes: Sequence[int] | None = None,
    spending: str = "pocock",
    alternative: str = "greater",
) -> GroupSequentialDesign:
    """Compute Pocock or O'Brien–Fleming bounds for a planned test.

    Information may be given directly, as cumulative ``look_sizes``, or as
    ``n_looks`` equally spaced looks (fractions ``1/k, 2/k, …, 1``). The
    default ``alternative='greater'`` and ``spending='pocock'`` reproduce the
    two-look promotional threshold of about 1.88 at 5%.
    """
    if not 0.0 < alpha < 1.0:
        raise ValueError("alpha must be in (0, 1)")
    if spending not in {"pocock", "obrien_fleming"}:
        raise ValueError("spending must be 'pocock' or 'obrien_fleming'")
    if alternative not in {"greater", "two-sided"}:
        raise ValueError("alternative must be 'greater' or 'two-sided'")
    specified = sum(x is not None for x in (n_looks, information, look_sizes))
    if specified != 1:
        raise ValueError("provide exactly one of n_looks, information, or look_sizes")
    if look_sizes is not None:
        info = information_from_sizes(look_sizes)
    elif information is not None:
        info = _validate_looks(information)
    else:
        if n_looks is None or n_looks < 1:
            raise ValueError("n_looks must be at least 1")
        info = tuple(float(k) for k in range(1, n_looks + 1))
    constant = _cached_constant(info, alpha, spending, alternative)
    fractions = tuple(i / info[-1] for i in info)
    bounds = _bounds_from_constant(constant, fractions, spending)
    look_alphas = crossing_probabilities(bounds, info, theta=0.0, alternative=alternative)
    return GroupSequentialDesign(
        alpha=alpha,
        alternative=alternative,
        spending=spending,
        information=info,
        fractions=fractions,
        bounds=bounds,
        constant=constant,
        look_alphas=look_alphas,
    )


@lru_cache(maxsize=256)
def _cached_constant(
    information: tuple[float, ...],
    alpha: float,
    spending: str,
    alternative: str,
) -> float:
    # Quantize information to reduce cache misses from equivalent sizes.
    return _solve_constant(information, alpha=alpha, spending=spending, alternative=alternative)


def power(
    design: GroupSequentialDesign,
    *,
    effect: float,
) -> tuple[float, float]:
    """Power at a unit-variance per-observation effect (mean / scale).

    Returns ``(overall_power, first_look_power)``. ``effect`` is the mean of
    each observation in units of the pre-fixed scale, so a one-look test at
    sample size ``n`` has non-centrality ``effect * sqrt(n)``.
    """
    if not math.isfinite(effect):
        raise ValueError("effect must be finite")
    probs = crossing_probabilities(
        design.bounds,
        design.information,
        theta=effect,
        alternative=design.alternative,
    )
    overall = float(sum(probs))
    first = float(probs[0]) if probs else 0.0
    return overall, first


def minimum_detectable_effect(
    design: GroupSequentialDesign,
    *,
    target_power: float = 0.80,
    at: str = "overall",
) -> float:
    """Smallest non-negative effect that attains ``target_power``.

    ``at='overall'`` uses every look; ``at='first'`` uses only the first look's
    rejection probability. A one-look 5% test of 250 unit-variance days at
    80% power has an MDE of about 0.16, matching the design note.
    """
    if not 0.0 < target_power < 1.0:
        raise ValueError("target_power must be in (0, 1)")
    if at not in {"overall", "first"}:
        raise ValueError("at must be 'overall' or 'first'")

    def achieved(effect: float) -> float:
        overall, first = power(design, effect=effect)
        return first if at == "first" else overall

    if achieved(0.0) >= target_power:
        return 0.0
    lo = 0.0
    hi = 1.0
    while achieved(hi) < target_power:
        hi *= 2.0
        if hi > 50.0:
            raise RuntimeError("failed to bracket the minimum detectable effect")
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if achieved(mid) < target_power:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


@dataclass(frozen=True)
class PlannedTestLook:
    """The planned test evaluated at one pre-declared look."""

    look: int
    n: int
    mean: float
    standard_error: float
    z: float
    bound: float
    crossed: bool


@dataclass(frozen=True)
class PlannedTestResult:
    """Outcome of a planned group-sequential test.

    ``decision`` is ``"reject"`` (the promotional crossing), ``"continue"``
    (a later look is still pending), or ``"accept_null"`` (the last look did
    not cross). Looks after a crossing are not evaluated.
    """

    design: GroupSequentialDesign
    looks: tuple[PlannedTestLook, ...]
    decision: str
    clip_scale: float | None
    clip_multiple: float


def evaluate_planned_test(
    observations: Sequence[float],
    *,
    look_sizes: Sequence[int],
    alpha: float = 0.05,
    spending: str = "pocock",
    alternative: str = "greater",
    clip_scale: float | None = None,
    clip_multiple: float = 4.0,
    scale: float | None = None,
    use_hac: bool = True,
    hac_lags: int | None = None,
) -> PlannedTestResult:
    """Evaluate a planned test on a (possibly still-running) series.

    ``look_sizes`` are cumulative counts, for example ``(250, 500)``. Values
    are clipped at ``clip_multiple * clip_scale`` when a scale is given.
    The z-statistic uses a Newey–West standard error unless ``use_hac`` is
    false, in which case a pre-fixed ``scale`` (or the sample standard
    deviation) yields ``z = sqrt(n) * mean / scale``.

    An argument the chosen standard error would ignore is refused: ``scale``
    with ``use_hac=True``, and ``hac_lags`` with ``use_hac=False``. A look of
    size 1 needs a pre-fixed ``scale``, because one observation cannot
    estimate a standard error.
    """
    if use_hac and scale is not None:
        raise ValueError("scale is only used when use_hac is false")
    if not use_hac and hac_lags is not None:
        raise ValueError("hac_lags is only used when use_hac is true")
    if scale is not None and (not math.isfinite(scale) or scale <= 0.0):
        raise ValueError("scale must be a positive finite number")
    sizes = [int(n) for n in look_sizes]
    if any(n <= 0 for n in sizes) or any(sizes[i] <= sizes[i - 1] for i in range(1, len(sizes))):
        raise ValueError("look_sizes must be strictly increasing positive cumulative counts")
    if scale is None and 1 in sizes:
        raise ValueError("a look of size 1 needs use_hac=False and a pre-fixed scale")
    raw = as_floats(observations, name="observations")
    if clip_scale is not None:
        series = clip_observations(raw, clip_scale, multiple=clip_multiple)
    else:
        series = raw
        if clip_multiple != 4.0:
            raise ValueError("clip_multiple is only used when clip_scale is provided")

    design = group_sequential_design(
        alpha=alpha,
        look_sizes=sizes,
        spending=spending,
        alternative=alternative,
    )
    looks: list[PlannedTestLook] = []
    decision = "continue"
    for index, (n, bound) in enumerate(zip(sizes, design.bounds, strict=True)):
        if len(series) < n:
            break
        window = series[:n]
        mean = sample_mean(window)
        if use_hac:
            se = mean_standard_error(window, lags=hac_lags)
        else:
            used_scale = scale
            if used_scale is None:
                used_scale = math.sqrt(math.fsum((x - mean) ** 2 for x in window) / (n - 1))
            if used_scale <= 0.0:
                raise ValueError("scale must be positive")
            se = used_scale / math.sqrt(n)
        if se == 0.0:
            raise ValueError("standard error is zero; the series is constant")
        z = mean / se
        if alternative == "greater":
            crossed = z >= bound
        else:
            crossed = abs(z) >= bound
        looks.append(
            PlannedTestLook(
                look=index + 1,
                n=n,
                mean=mean,
                standard_error=se,
                z=z,
                bound=bound,
                crossed=crossed,
            )
        )
        if crossed:
            decision = "reject"
            break
    else:
        if looks and looks[-1].n == sizes[-1] and not looks[-1].crossed:
            decision = "accept_null"

    return PlannedTestResult(
        design=design,
        looks=tuple(looks),
        decision=decision,
        clip_scale=clip_scale,
        clip_multiple=clip_multiple,
    )
