"""Intervals for success rates: independent, clustered and paired trials.

Independent trials:

- :func:`wilson_interval` inverts the score test (Wilson 1927).
- :func:`clopper_pearson_interval` inverts the two exact binomial tail tests
  (Clopper and Pearson 1934). It never undercovers but is wider.

Trials that share a cluster (a site, a batch, a unit) tend to agree, so treating
them as independent gives intervals that are too narrow:

- :func:`cluster_bootstrap_interval` resamples whole clusters (Field and Welsh,
  *JRSS B* 69(3), 2007).
- :func:`clustered_wilson_interval` shrinks the sample size by the design effect
  of Kish, *Survey Sampling* (1965).

Both assume that the clusters are independent of one another, and both rest on
the number of clusters rather than trials; with few clusters, treat them as rough.

Two candidates scored on the same independent trials:

- :func:`paired_success_difference` is the score interval of Tango, "Equivalence
  test and confidence interval for the difference in proportions for the
  paired-sample design", *Statistics in Medicine* 17(8), 1998.

Newcombe, *Statistics in Medicine* 17(8), 1998, compares the first two and gives
the reference values used in the tests. All intervals are two-sided.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Hashable, Sequence
from dataclasses import dataclass
from typing import Literal

from tessera_stats._normal import norm_ppf, regularized_incomplete_beta


@dataclass(frozen=True)
class BinomialInterval:
    """Success rate ``successes / trials`` with a two-sided interval."""

    estimate: float
    lower: float
    upper: float
    confidence: float
    method: str
    successes: int
    trials: int


@dataclass(frozen=True)
class ClusterBootstrapInterval:
    """Pooled success rate with a cluster-bootstrap percentile interval."""

    estimate: float
    lower: float
    upper: float
    confidence: float
    method: str
    successes: int
    trials: int
    clusters: int
    resamples: int
    seed: int


@dataclass(frozen=True)
class ClusteredWilsonInterval:
    """Pooled success rate with a Wilson interval at ``effective_trials``.

    ``icc_source`` says where ``icc`` came from: ``"estimated"`` from the data,
    ``"supplied"`` by the caller, or ``"assumed"`` to be 1 because the data
    could not identify it.
    """

    estimate: float
    lower: float
    upper: float
    confidence: float
    method: str
    successes: int
    trials: int
    clusters: int
    icc: float
    icc_source: Literal["estimated", "supplied", "assumed"]
    design_effect: float
    effective_trials: float


@dataclass(frozen=True)
class PairedDifferenceInterval:
    """Difference in success rate, first minus second, over paired trials.

    ``only_first`` and ``only_second`` count the discordant trials, on which
    exactly one of the two candidates succeeded.
    """

    estimate: float
    lower: float
    upper: float
    confidence: float
    method: str
    trials: int
    only_first: int
    only_second: int


def wilson_interval(successes: int, trials: int, *, confidence: float = 0.95) -> BinomialInterval:
    """Wilson score interval, without continuity correction.

    With ``p = k/n`` and ``z = Φ⁻¹(1 - α/2)``, the limits are

        ( p + z²/2n ± z √( p(1-p)/n + z²/4n² ) ) / ( 1 + z²/n ).

    The lower limit is exactly 0 at ``k = 0`` and the upper exactly 1 at ``k = n``.
    """
    k, n = _check_counts(successes, trials)
    z = _critical_value(confidence)
    lower, upper = _wilson_limits(k / n, n, z)
    return BinomialInterval(k / n, lower, upper, confidence, "wilson", k, n)


def clopper_pearson_interval(
    successes: int, trials: int, *, confidence: float = 0.95
) -> BinomialInterval:
    """Clopper-Pearson exact interval.

    The lower limit solves ``I_x(k, n-k+1) = α/2`` and the upper solves
    ``I_x(k+1, n-k) = 1 - α/2``, where ``I`` is the regularized incomplete
    beta. By symmetry the upper limit is one minus the lower limit for the
    ``n - k`` failures. The lower limit is 0 at ``k = 0``, the upper 1 at ``k = n``.
    """
    k, n = _check_counts(successes, trials)
    tail = _tail(confidence)
    return BinomialInterval(
        estimate=k / n,
        lower=_exact_lower(k, n, tail),
        upper=1.0 - _exact_lower(n - k, n, tail),
        confidence=confidence,
        method="clopper_pearson",
        successes=k,
        trials=n,
    )


def cluster_counts(
    outcomes: Sequence[bool | int], clusters: Sequence[Hashable]
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Group trial outcomes into per-cluster ``(successes, trials)``.

    ``clusters[i]`` labels the cluster of trial ``i``. Clusters are returned in
    order of first appearance, ready for the clustered intervals.
    """
    values = _check_outcomes(outcomes, "outcomes")
    if len(clusters) != len(values):
        raise ValueError(f"clusters has {len(clusters)} labels, expected {len(values)}")
    totals: dict[Hashable, list[int]] = {}
    for value, label in zip(values, clusters, strict=True):
        if label is None or label != label:
            raise ValueError("cluster labels must not be missing")
        entry = totals.setdefault(label, [0, 0])
        entry[0] += value
        entry[1] += 1
    return tuple(k for k, _ in totals.values()), tuple(n for _, n in totals.values())


def cluster_bootstrap_interval(
    successes: Sequence[int],
    trials: Sequence[int],
    *,
    seed: int,
    confidence: float = 0.95,
    resamples: int = 2_000,
) -> ClusterBootstrapInterval:
    """Percentile interval from resampling whole clusters with replacement.

    ``successes[c]`` and ``trials[c]`` are the counts of cluster ``c``. Each
    resample draws as many clusters as were observed and computes the ratio of
    sums ``Σ k_c / Σ n_c``. The limits are the ``α/2`` and ``1 - α/2`` sample
    quantiles, linearly interpolated. The result depends on ``seed`` but not on
    the order of the clusters.

    One cluster carries no information about variation between clusters, so its
    interval is the uninformative ``[0, 1]``, not one of zero width. If several
    clusters all have the same rate, the interval does collapse to a point.
    That is a limit of the bootstrap, not evidence of certainty; prefer
    :func:`clustered_wilson_interval` there.
    """
    pairs = _check_clusters(successes, trials)
    tail = _tail(confidence)
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")
    if isinstance(resamples, bool) or not isinstance(resamples, int) or resamples < 1:
        raise ValueError("resamples must be an integer of at least 1")
    total_k = sum(k for k, _ in pairs)
    total_n = sum(n for _, n in pairs)
    count = len(pairs)
    lower, upper = 0.0, 1.0
    if count > 1:
        pairs.sort()
        rng = random.Random(seed)
        rates: list[float] = []
        for _ in range(resamples):
            k_sum = n_sum = 0
            for _ in range(count):
                k, n = pairs[int(rng.random() * count)]
                k_sum += k
                n_sum += n
            rates.append(k_sum / n_sum)
        rates.sort()
        lower, upper = _quantile(rates, tail), _quantile(rates, 1.0 - tail)
    return ClusterBootstrapInterval(
        estimate=total_k / total_n,
        lower=lower,
        upper=upper,
        confidence=confidence,
        method="cluster_bootstrap_percentile",
        successes=total_k,
        trials=total_n,
        clusters=count,
        resamples=resamples,
        seed=seed,
    )


def clustered_wilson_interval(
    successes: Sequence[int],
    trials: Sequence[int],
    *,
    confidence: float = 0.95,
    icc: float | None = None,
) -> ClusteredWilsonInterval:
    """Wilson interval at a sample size deflated by the design effect.

    For ``K`` clusters with sizes ``n_c``, rates ``p_c``, ``N = Σ n_c`` and
    pooled rate ``p``, the intraclass correlation is the ANOVA estimate

        MSB = Σ n_c (p_c - p)² / (K - 1)
        MSW = Σ n_c p_c (1 - p_c) / (N - K)
        n₀  = (N - Σ n_c² / N) / (K - 1)
        ρ   = (MSB - MSW) / (MSB + (n₀ - 1) MSW),  clamped to [0, 1].

    The design effect, allowing for unequal sizes, and effective size are

        D = 1 + (Σ n_c² / N - 1) ρ,    n_eff = N / D,

    so ``1 <= n_eff <= N``. The Wilson formula is then used with ``n_eff``.

    The data cannot identify ``ρ`` when there is one cluster, when every
    outcome is the same, or when every cluster has one trial. ``ρ`` is then
    assumed to be 1, the conservative end; for clusters of one trial, ``D`` is
    1 regardless. One consequence is that a perfect record can have a lower
    limit below that of a near-perfect one. Pass a value of ``icc`` fixed in
    advance to avoid the switch.
    """
    pairs = _check_clusters(successes, trials)
    z = _critical_value(confidence)
    total_k = sum(k for k, _ in pairs)
    total_n = sum(n for _, n in pairs)
    source: Literal["estimated", "supplied", "assumed"]
    if icc is not None:
        if isinstance(icc, bool) or not isinstance(icc, int | float) or not 0.0 <= icc <= 1.0:
            raise ValueError("icc must be in [0, 1]")
        rho, source = float(icc), "supplied"
    else:
        estimated = _anova_icc(pairs, total_k, total_n)
        rho, source = (1.0, "assumed") if estimated is None else (estimated, "estimated")
    weighted_size = sum(n * n for _, n in pairs) / total_n
    design_effect = 1.0 + (weighted_size - 1.0) * rho
    effective = total_n / design_effect
    rate = total_k / total_n
    lower, upper = _wilson_limits(rate, effective, z)
    return ClusteredWilsonInterval(
        estimate=rate,
        lower=lower,
        upper=upper,
        confidence=confidence,
        method="clustered_wilson",
        successes=total_k,
        trials=total_n,
        clusters=len(pairs),
        icc=rho,
        icc_source=source,
        design_effect=design_effect,
        effective_trials=effective,
    )


def paired_success_difference(
    first: Sequence[bool | int],
    second: Sequence[bool | int],
    *,
    confidence: float = 0.95,
) -> PairedDifferenceInterval:
    """Difference in success rate of two candidates on the same trials.

    ``first[i]`` and ``second[i]`` are the outcomes on trial ``i``. With ``b``
    trials won only by the first and ``c`` only by the second, the estimate is
    ``(b - c) / n``. The interval holds every ``Δ`` with ``|T(Δ)| <= z``, where

        T(Δ) = (b - c - nΔ) / √( n (2q + Δ(1 - Δ)) )

    and ``q`` is the maximum-likelihood probability of a ``c`` trial given
    ``Δ``: the larger root of ``2n q² + B q - cΔ(1 - Δ) = 0`` with
    ``B = (2n - b + c)Δ - b - c``.

    At ``Δ = 0`` this is McNemar's statistic ``(b - c) / √(b + c)``, so the
    interval excludes 0 exactly when that test (without continuity correction)
    rejects. Unlike the Wald interval it stays within ``[-1, 1]`` and has a
    positive width when no trial is discordant. Pairs must be independent; the
    interval is too narrow if they are clustered.
    """
    a = _check_outcomes(first, "first")
    b = _check_outcomes(second, "second")
    if len(a) != len(b):
        raise ValueError(f"first and second must have equal length, got {len(a)} and {len(b)}")
    z = _critical_value(confidence)
    n = len(a)
    only_first = sum(x > y for x, y in zip(a, b, strict=True))
    only_second = sum(y > x for x, y in zip(a, b, strict=True))
    estimate = (only_first - only_second) / n

    def score(delta: float) -> float:
        return _tango_score(only_first, only_second, n, delta)

    # The score falls as delta rises, and is 0 at the estimate.
    return PairedDifferenceInterval(
        estimate=estimate,
        lower=_bisect(lambda d: score(d) <= z, -1.0, estimate),
        upper=_bisect(lambda d: score(d) <= -z, estimate, 1.0),
        confidence=confidence,
        method="tango_score",
        trials=n,
        only_first=only_first,
        only_second=only_second,
    )


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_counts(successes: int, trials: int) -> tuple[int, int]:
    if not _is_count(successes) or not _is_count(trials):
        raise ValueError("successes and trials must be integers")
    if trials < 1:
        raise ValueError("trials must be at least 1")
    if not 0 <= successes <= trials:
        raise ValueError(f"successes must be between 0 and trials, got {successes} of {trials}")
    return successes, trials


def _check_clusters(successes: Sequence[int], trials: Sequence[int]) -> list[tuple[int, int]]:
    if len(successes) != len(trials):
        raise ValueError(
            f"successes and trials must have equal length, got {len(successes)} and {len(trials)}"
        )
    if len(trials) == 0:
        raise ValueError("at least one cluster is required")
    return [_check_counts(k, n) for k, n in zip(successes, trials, strict=True)]


def _check_outcomes(outcomes: Sequence[bool | int], name: str) -> list[int]:
    if len(outcomes) == 0:
        raise ValueError(f"{name} must be a non-empty sequence")
    for i, value in enumerate(outcomes):
        if not isinstance(value, int) or value not in (0, 1):
            raise ValueError(f"{name}[{i}] must be a boolean, 0 or 1, got {value!r}")
    return [int(value) for value in outcomes]


def _tail(confidence: float) -> float:
    """Probability ``α/2`` left in each tail."""
    if not 0.0 < confidence < 1.0:
        raise ValueError("confidence must be in (0, 1)")
    return (1.0 - confidence) / 2.0


def _critical_value(confidence: float) -> float:
    return -norm_ppf(_tail(confidence))


def _wilson_limits(rate: float, n: float, z: float) -> tuple[float, float]:
    z2 = z * z
    centre = rate + z2 / (2.0 * n)
    half = z * math.sqrt(rate * (1.0 - rate) / n + z2 / (4.0 * n * n))
    scale = 1.0 + z2 / n
    # The exact limits at the ends, which rounding would otherwise miss.
    lower = 0.0 if rate == 0.0 else max(0.0, (centre - half) / scale)
    upper = 1.0 if rate == 1.0 else min(1.0, (centre + half) / scale)
    return lower, upper


def _exact_lower(k: int, n: int, tail: float) -> float:
    if k == 0:
        return 0.0
    return _bisect(lambda x: regularized_incomplete_beta(x, k, n - k + 1) >= tail, 0.0, k / n)


def _bisect(reached: Callable[[float], bool], low: float, high: float) -> float:
    """Smallest ``x`` in ``[low, high]`` with ``reached(x)``, to float precision.

    ``reached`` must switch from false to true once; ``high`` is returned if it
    never does.
    """
    while True:
        mid = low + (high - low) / 2.0
        if not low < mid < high:
            return high
        if reached(mid):
            high = mid
        else:
            low = mid


def _quantile(ordered: Sequence[float], q: float) -> float:
    """Linearly interpolated quantile of sorted values (Hyndman and Fan type 7)."""
    at = q * (len(ordered) - 1)
    i = min(int(at), len(ordered) - 1)
    j = min(i + 1, len(ordered) - 1)
    return ordered[i] + (at - i) * (ordered[j] - ordered[i])


def _anova_icc(pairs: Sequence[tuple[int, int]], total_k: int, total_n: int) -> float | None:
    """ANOVA intraclass correlation clamped to [0, 1], or None if not identified."""
    count = len(pairs)
    if count < 2 or total_n == count or total_k in (0, total_n):
        return None
    rate = total_k / total_n
    between = math.fsum(n * (k / n - rate) ** 2 for k, n in pairs) / (count - 1)
    within = math.fsum(k * (n - k) / n for k, n in pairs) / (total_n - count)
    size = (total_n - sum(n * n for _, n in pairs) / total_n) / (count - 1)
    rho = (between - within) / (between + (size - 1.0) * within)
    return min(1.0, max(0.0, rho))


def _tango_score(b: int, c: int, n: int, delta: float) -> float:
    if delta < 0.0:
        # Swapping the candidates flips the sign, and keeps the root well conditioned.
        return -_tango_score(c, b, n, -delta)
    linear = (2 * n - b + c) * delta - b - c
    constant = c * delta * (1.0 - delta)
    root = math.sqrt(linear * linear + 8.0 * n * constant)
    if linear > 0.0:
        q = 2.0 * constant / (linear + root)
    else:
        q = (root - linear) / (4.0 * n)
    gap = b - c - n * delta
    variance = n * (2.0 * q + delta * (1.0 - delta))
    if variance <= 0.0:
        return 0.0 if gap == 0.0 else math.copysign(math.inf, gap)
    return gap / math.sqrt(variance)
