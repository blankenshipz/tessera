"""Binomial, clustered and paired success-rate intervals."""

from __future__ import annotations

import math
import random

import pytest

from tessera_stats import (
    clopper_pearson_interval,
    cluster_bootstrap_interval,
    cluster_counts,
    clustered_wilson_interval,
    paired_success_difference,
    wilson_interval,
)

Z95 = 1.959963984540054


def _pairs(both: int, only_first: int, only_second: int, neither: int):
    first = [1] * (both + only_first) + [0] * (only_second + neither)
    second = [1] * both + [0] * only_first + [1] * only_second + [0] * neither
    return first, second


def _simulated_clusters(rng: random.Random, count: int, size: int, rate: float, icc: float):
    """Each trial copies its cluster's shared draw with probability sqrt(icc)."""
    share = math.sqrt(icc)
    out = []
    for _ in range(count):
        common = rng.random() < rate
        out.append(
            sum(common if rng.random() < share else rng.random() < rate for _ in range(size))
        )
    return out


# --- independent trials ------------------------------------------------------


# The last four rows are the examples tabulated by Newcombe (1998).
@pytest.mark.parametrize(
    ("k", "n", "wilson", "exact"),
    [
        (0, 10, (0.0, 0.2775), (0.0, 0.3085)),
        (5, 10, (0.2366, 0.7634), (0.1871, 0.8129)),
        (81, 263, (0.2553, 0.3662), (0.2527, 0.3676)),
        (15, 148, (0.0624, 0.1605), (0.0578, 0.1617)),
        (0, 20, (0.0, 0.1611), (0.0, 0.1684)),
        (1, 29, (0.0061, 0.1718), (0.0009, 0.1776)),
    ],
)
def test_published_reference_values(k, n, wilson, exact) -> None:
    score = wilson_interval(k, n)
    assert (score.lower, score.upper) == pytest.approx(wilson, abs=1e-4)
    tail = clopper_pearson_interval(k, n)
    assert (tail.lower, tail.upper) == pytest.approx(exact, abs=1e-4)
    assert score.estimate == tail.estimate == k / n
    assert (score.method, tail.method) == ("wilson", "clopper_pearson")


@pytest.mark.parametrize("n", [1, 7, 500])
def test_closed_forms_at_zero_and_full_success(n: int) -> None:
    limit = 0.025 ** (1.0 / n)
    none, every = clopper_pearson_interval(0, n), clopper_pearson_interval(n, n)
    assert (none.lower, every.upper) == (0.0, 1.0)
    assert none.upper == pytest.approx(1.0 - limit, abs=1e-12)
    assert every.lower == pytest.approx(limit, abs=1e-12)
    none, every = wilson_interval(0, n), wilson_interval(n, n)
    assert (none.lower, every.upper) == (0.0, 1.0)
    assert none.upper == pytest.approx(Z95**2 / (n + Z95**2), abs=1e-9)
    assert every.lower == pytest.approx(n / (n + Z95**2), abs=1e-9)


def test_clopper_pearson_limits_leave_the_nominal_binomial_tails() -> None:
    k, n = 7, 23
    result = clopper_pearson_interval(k, n, confidence=0.9)

    def pmf(j: int, p: float) -> float:
        return math.comb(n, j) * p**j * (1.0 - p) ** (n - j)

    assert sum(pmf(j, result.lower) for j in range(k, n + 1)) == pytest.approx(0.05, abs=1e-10)
    assert sum(pmf(j, result.upper) for j in range(k + 1)) == pytest.approx(0.05, abs=1e-10)


@pytest.mark.parametrize("interval", [wilson_interval, clopper_pearson_interval])
def test_intervals_are_symmetric_nested_and_contain_the_estimate(interval) -> None:
    for n in (1, 2, 9, 40):
        for k in range(n + 1):
            narrow, wide = interval(k, n, confidence=0.8), interval(k, n, confidence=0.99)
            assert 0.0 <= wide.lower <= narrow.lower <= k / n <= narrow.upper <= wide.upper <= 1.0
            mirror = interval(n - k, n, confidence=0.8)
            assert narrow.lower == pytest.approx(1.0 - mirror.upper, abs=1e-12)


@pytest.mark.parametrize("interval", [wilson_interval, clopper_pearson_interval])
def test_bad_binomial_inputs_are_refused(interval) -> None:
    for k, n in ((-1, 5), (6, 5), (0, 0), (0, -1), (1.0, 5), (1, 5.0), (True, 5)):
        with pytest.raises(ValueError):
            interval(k, n)
    for confidence in (0.0, 1.0, -0.5, 95, math.nan):
        with pytest.raises(ValueError, match="confidence"):
            interval(1, 5, confidence=confidence)


# --- grouping ----------------------------------------------------------------


def test_cluster_counts_groups_by_first_appearance() -> None:
    outcomes = [True, False, 1, 0, 1]
    assert cluster_counts(outcomes, ["b", "a", "b", "b", "a"]) == ((2, 1), (3, 2))


def test_cluster_counts_refuses_bad_input() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        cluster_counts([], [])
    with pytest.raises(ValueError, match="labels"):
        cluster_counts([1, 0], ["a"])
    with pytest.raises(ValueError, match="missing"):
        cluster_counts([1, 0], ["a", None])
    with pytest.raises(ValueError, match="missing"):
        cluster_counts([1, 0], ["a", math.nan])
    with pytest.raises(ValueError, match="boolean"):
        cluster_counts([1, 2], ["a", "a"])


# --- cluster bootstrap -------------------------------------------------------

SUCCESSES = [9, 2, 7, 10, 4, 6, 1, 8]
TRIALS = [10, 8, 10, 12, 10, 9, 6, 10]


def test_bootstrap_is_reproducible_and_ignores_cluster_order() -> None:
    base = cluster_bootstrap_interval(SUCCESSES, TRIALS, seed=4)
    assert base == cluster_bootstrap_interval(SUCCESSES, TRIALS, seed=4)
    assert base == cluster_bootstrap_interval(SUCCESSES[::-1], TRIALS[::-1], seed=4)
    other = cluster_bootstrap_interval(SUCCESSES, TRIALS, seed=5)
    assert (other.lower, other.upper) != (base.lower, base.upper)
    assert base.estimate == sum(SUCCESSES) / sum(TRIALS)
    assert base.lower < base.estimate < base.upper
    assert (base.clusters, base.resamples, base.seed) == (8, 2_000, 4)


def test_bootstrap_two_clusters_spans_both_rates() -> None:
    # Resampled rates are 0, 0.5 and 1 with chances 1/4, 1/2, 1/4.
    result = cluster_bootstrap_interval([0, 10], [10, 10], seed=1)
    assert (result.lower, result.upper) == (0.0, 1.0)


def test_bootstrap_uses_the_ratio_of_sums() -> None:
    # The only possible rates are 0, 1/10 and 1; a mean of rates would give 1/2.
    result = cluster_bootstrap_interval([1, 0], [1, 9], seed=2, confidence=0.02)
    assert result.estimate == 0.1
    assert (result.lower, result.upper) == (0.1, 0.1)


def test_bootstrap_single_cluster_is_uninformative() -> None:
    result = cluster_bootstrap_interval([9], [10], seed=1)
    assert (result.estimate, result.lower, result.upper) == (0.9, 0.0, 1.0)


def test_bootstrap_refuses_bad_input() -> None:
    with pytest.raises(ValueError, match="at least one cluster"):
        cluster_bootstrap_interval([], [], seed=1)
    with pytest.raises(ValueError, match="equal length"):
        cluster_bootstrap_interval([1], [1, 2], seed=1)
    with pytest.raises(ValueError, match="between 0 and trials"):
        cluster_bootstrap_interval([1, 3], [1, 2], seed=1)
    with pytest.raises(ValueError, match="seed"):
        cluster_bootstrap_interval([1], [2], seed=None)
    with pytest.raises(ValueError, match="resamples"):
        cluster_bootstrap_interval([1], [2], seed=1, resamples=0)
    with pytest.raises(ValueError, match="confidence"):
        cluster_bootstrap_interval([1], [2], seed=1, confidence=1.0)


def test_clustered_intervals_cover_where_the_naive_one_does_not() -> None:
    rng = random.Random(2024)
    rate, runs, size = 0.6, 300, 10
    hits = {"naive": 0, "wilson": 0, "bootstrap": 0}
    for seed in range(runs):
        counts = _simulated_clusters(rng, count=30, size=size, rate=rate, icc=0.4)
        sizes = [size] * len(counts)
        results = {
            "naive": wilson_interval(sum(counts), sum(sizes)),
            "wilson": clustered_wilson_interval(counts, sizes),
            "bootstrap": cluster_bootstrap_interval(counts, sizes, seed=seed, resamples=300),
        }
        for name, result in results.items():
            hits[name] += result.lower <= rate <= result.upper
    coverage = {name: count / runs for name, count in hits.items()}
    assert coverage["naive"] < 0.80
    assert 0.90 <= coverage["wilson"] <= 0.99
    assert 0.88 <= coverage["bootstrap"] <= 0.99


# --- clustered Wilson --------------------------------------------------------


def test_clustered_wilson_hand_computed_design_effect() -> None:
    # MSB = 0.5, MSW = 0.25, n0 = 4, so rho = 0.25 / 1.25 and D = 1 + 3 * 0.2.
    result = clustered_wilson_interval([1, 3], [4, 4])
    assert result.icc == pytest.approx(0.2)
    assert result.icc_source == "estimated"
    assert result.design_effect == pytest.approx(1.6)
    assert result.effective_trials == pytest.approx(5.0)
    centre, z2 = 0.5, Z95**2
    half = Z95 * math.sqrt(0.25 / 5 + z2 / 100) / (1 + z2 / 5)
    assert (result.lower, result.upper) == pytest.approx((centre - half, centre + half))


def test_clustered_wilson_total_agreement_counts_clusters() -> None:
    result = clustered_wilson_interval([0, 5, 5, 0], [5, 5, 5, 5])
    assert (result.icc, result.effective_trials) == (1.0, 4.0)
    plain = wilson_interval(2, 4)
    assert (result.lower, result.upper) == pytest.approx((plain.lower, plain.upper))


def test_clustered_wilson_negative_icc_is_clamped_to_independence() -> None:
    result = clustered_wilson_interval([5, 5, 5], [10, 10, 10])
    assert (result.icc, result.icc_source, result.effective_trials) == (0.0, "estimated", 30.0)
    plain = wilson_interval(15, 30)
    assert (result.lower, result.upper) == (plain.lower, plain.upper)


def test_clustered_wilson_unidentified_icc_is_conservative() -> None:
    single = clustered_wilson_interval([9], [10])
    assert (single.icc_source, single.effective_trials) == ("assumed", 1.0)
    perfect = clustered_wilson_interval([10] * 6, [10] * 6)
    assert (perfect.icc_source, perfect.effective_trials) == ("assumed", 6.0)
    assert perfect.lower == pytest.approx(wilson_interval(6, 6).lower)
    assert perfect.upper == 1.0
    ones = clustered_wilson_interval([1, 0, 1], [1, 1, 1])
    assert (ones.design_effect, ones.effective_trials) == (1.0, 3.0)


def test_clustered_wilson_supplied_icc() -> None:
    result = clustered_wilson_interval([10] * 6, [10] * 6, icc=0.0)
    assert (result.icc_source, result.effective_trials) == ("supplied", 60.0)
    for icc in (-0.1, 1.1, math.nan, True, "0.5"):
        with pytest.raises(ValueError, match="icc"):
            clustered_wilson_interval([1, 2], [3, 3], icc=icc)


def test_effective_trials_stay_between_one_and_the_total() -> None:
    rng = random.Random(3)
    for _ in range(300):
        trials = [rng.randrange(1, 15) for _ in range(rng.randrange(1, 9))]
        successes = [rng.randrange(n + 1) for n in trials]
        result = clustered_wilson_interval(successes, trials)
        assert 1.0 <= result.effective_trials <= sum(trials)
        assert 0.0 <= result.icc <= 1.0
        plain = wilson_interval(sum(successes), sum(trials))
        assert 0.0 <= result.lower <= plain.lower + 1e-12
        assert plain.upper - 1e-12 <= result.upper <= 1.0


# --- paired difference -------------------------------------------------------


def test_paired_counts_and_estimate() -> None:
    result = paired_success_difference(*_pairs(20, 9, 3, 8))
    assert (result.trials, result.only_first, result.only_second) == (40, 9, 3)
    assert result.estimate == pytest.approx(0.15)
    assert result.lower < 0.15 < result.upper


def test_paired_closed_form_without_discordant_trials() -> None:
    result = paired_success_difference(*_pairs(12, 0, 0, 8))
    limit = Z95**2 / (20 + Z95**2)
    assert (result.estimate, result.lower, result.upper) == pytest.approx((0.0, -limit, limit))


@pytest.mark.parametrize("cells", [(20, 9, 3, 8), (5, 0, 4, 11), (0, 30, 1, 2), (3, 6, 0, 1)])
def test_paired_limits_solve_the_score_equation(cells) -> None:
    _, b, c, _ = cells
    n = sum(cells)
    result = paired_success_difference(*_pairs(*cells))

    def fitted(delta: float) -> float:
        """Maximise the constrained likelihood by ternary search."""

        def loglik(q: float) -> float:
            total = 0.0
            for count, p in ((b, q + delta), (c, q), (n - b - c, 1.0 - 2.0 * q - delta)):
                if count:
                    total += count * math.log(p) if p > 0.0 else -math.inf
            return total

        low, high = max(0.0, -delta), (1.0 - delta) / 2.0
        for _ in range(200):
            left, right = low + (high - low) / 3.0, high - (high - low) / 3.0
            if loglik(left) < loglik(right):
                low = left
            else:
                high = right
        return (low + high) / 2.0

    for delta, target in ((result.lower, Z95), (result.upper, -Z95)):
        variance = 2.0 * fitted(delta) + delta - delta * delta
        assert (b - c - n * delta) / math.sqrt(n * variance) == pytest.approx(target, abs=1e-5)


def test_paired_interval_agrees_with_the_mcnemar_test() -> None:
    for b in range(13):
        for c in range(13):
            result = paired_success_difference(*_pairs(10, b, c, 10))
            rejects = (b - c) ** 2 > Z95**2 * (b + c)
            assert (result.lower > 0.0 or result.upper < 0.0) is rejects


def test_paired_interval_is_antisymmetric_and_bounded() -> None:
    first, second = _pairs(7, 5, 1, 4)
    forward = paired_success_difference(first, second)
    backward = paired_success_difference(second, first)
    assert forward.lower == pytest.approx(-backward.upper, abs=1e-12)
    assert forward.upper == pytest.approx(-backward.lower, abs=1e-12)
    sweep = paired_success_difference([1] * 5, [0] * 5)
    assert (sweep.estimate, sweep.upper) == (1.0, 1.0)
    assert 0.0 < sweep.lower < 1.0


def test_paired_refuses_bad_input() -> None:
    with pytest.raises(ValueError, match="equal length"):
        paired_success_difference([1, 0], [1])
    with pytest.raises(ValueError, match="non-empty"):
        paired_success_difference([], [])
    for bad in (2, -1, 0.5, None, math.nan):
        with pytest.raises(ValueError, match="boolean"):
            paired_success_difference([1, bad], [1, 0])
    with pytest.raises(ValueError, match="confidence"):
        paired_success_difference([1], [0], confidence=0.0)
