"""Adaptive conformal ranges: updates, long-run coverage, and conformal quantiles."""

from __future__ import annotations

import math
import random

import pytest

from tessera_stats import conformal
from tessera_stats.conformal import (
    AciState,
    ConformalPidState,
    conformal_quantile,
    interval,
    quantile_nonconformity,
    weighted_conformal_interval,
    weighted_conformal_quantile,
)


def test_aci_update_rule_and_state() -> None:
    state = AciState(target_alpha=0.1, gamma=0.05)
    assert state.alpha_t == 0.1 and state.miss_rate is None and state.miss_rate_bound is None
    assert state.update(True) == pytest.approx(0.1 + 0.05 * (0.1 - 1.0))
    assert state.update(False) == pytest.approx(0.055 + 0.05 * 0.1)
    assert (state.steps, state.missed, state.miss_rate) == (2, 1.0, 0.5)
    assert AciState(target_alpha=0.1, gamma=0.05).update(0.1) == pytest.approx(0.1)


def test_alpha_is_not_clipped() -> None:
    state = AciState(target_alpha=0.1, gamma=0.5)
    assert state.update(True) < 0.0


def _run(state, seed: int = 5, steps: int = 4000) -> list[bool]:
    """Outcomes whose scale jumps tenfold half way, judged on a rolling score window."""
    rng = random.Random(seed)
    scores = [abs(rng.gauss(0, 1)) for _ in range(100)]
    misses = []
    for step in range(steps):
        y = rng.gauss(0, 1 if step < steps // 2 else 10)
        missed = not interval(0.0, scores[-100:], state.alpha_t).covers(y)
        misses.append(missed)
        state.update(missed)
        scores.append(abs(y))
    return misses


@pytest.mark.parametrize(
    "state",
    [
        AciState(target_alpha=0.1, gamma=0.02),
        ConformalPidState(target_alpha=0.1, kp=0.02, ki=0.05, kd=0.01),
    ],
    ids=["aci", "pid"],
)
def test_long_run_average_coverage_holds_through_a_shift(state) -> None:
    misses = _run(state)
    assert state.miss_rate == pytest.approx(0.1, abs=0.015)
    assert abs(state.miss_rate - 0.1) <= state.miss_rate_bound
    # The guarantee is an average only: right after the shift, misses cluster.
    assert sum(misses[2000:2020]) / 20 > 0.3


@pytest.mark.parametrize("pattern", ["always", "never"])
@pytest.mark.parametrize("kind", ["aci", "pid"])
def test_the_bound_holds_against_an_adversary(kind, pattern) -> None:
    state = (
        AciState(target_alpha=0.2, gamma=0.1)
        if kind == "aci"
        else ConformalPidState(target_alpha=0.2, kp=0.1, ki=0.3, kd=0.2)
    )
    for _ in range(500):
        # The only rule: the whole line never misses and the empty set always does.
        missed = state.alpha_t > 0.0 if pattern == "always" else state.alpha_t >= 1.0
        state.update(missed)
        assert abs(state.miss_rate - 0.2) <= state.miss_rate_bound


def test_pid_terms() -> None:
    aci, plain = AciState(gamma=0.03), ConformalPidState(kp=0.03)
    for missed in (True, False, False, True, False):
        assert plain.update(missed) == pytest.approx(aci.update(missed))
    pid = ConformalPidState(target_alpha=0.1, kp=0.01, ki=0.2, kd=0.5, saturation=2.0)
    first = pid.update(True)
    assert first == pytest.approx(0.1 - 0.009 + 0.2 * math.tanh(-0.45) + 0.5 * -0.9)
    second = pid.update(False)
    assert second == pytest.approx(0.1 - 0.008 + 0.2 * math.tanh(-0.4) + 0.5 * 1.0)


@pytest.mark.parametrize(
    "build",
    [
        lambda: AciState(target_alpha=0.0),
        lambda: AciState(target_alpha=1.0),
        lambda: AciState(gamma=0.0),
        lambda: AciState(gamma=math.nan),
        lambda: AciState(alpha_t=1.5),
        lambda: ConformalPidState(kp=0.0),
        lambda: ConformalPidState(ki=-1.0),
        lambda: ConformalPidState(saturation=0.0),
        lambda: AciState().update(1.5),
        lambda: ConformalPidState().update(math.nan),
    ],
)
def test_bad_settings_are_refused(build) -> None:
    with pytest.raises(ValueError):
        build()


def test_conformal_quantile_rank() -> None:
    scores = [float(i) for i in range(1, 10)]  # n = 9
    assert conformal_quantile(scores, 0.1) == 9.0  # ceil(10 * 0.9) = 9
    assert conformal_quantile(scores, 0.5) == 5.0
    assert conformal_quantile(scores, 0.05) == math.inf  # needs the 10th of 9
    assert conformal_quantile(scores, 0.0) == math.inf
    assert conformal_quantile(scores, -0.3) == math.inf
    assert conformal_quantile(scores, 1.0) == -math.inf


def test_interval_forms() -> None:
    scores = [float(i) for i in range(1, 10)]
    ranged = interval(100.0, scores, 0.5)
    assert (ranged.lower, ranged.upper) == (95.0, 105.0)
    assert ranged.covers(95.0) and not ranged.covers(94.9)
    # A quantile pair with negative scores narrows.
    pair = interval((0.0, 10.0), [-2.0, -1.0, -1.0], 0.5)
    assert (pair.lower, pair.upper) == (1.0, 9.0)
    whole, empty = interval(0.0, scores, -0.01), interval(0.0, scores, 1.01)
    assert whole.covers(1e300) and not whole.is_empty
    assert empty.is_empty and not empty.covers(0.0)
    assert quantile_nonconformity(12.0, 0.0, 10.0) == 2.0
    assert quantile_nonconformity(4.0, 0.0, 10.0) == -4.0
    with pytest.raises(ValueError, match="at least its lower"):
        interval((1.0, 0.0), scores, 0.1)
    with pytest.raises(ValueError, match="non-empty"):
        interval(0.0, [], 0.1)


def test_equal_weights_reproduce_the_unweighted_quantile() -> None:
    rng = random.Random(2)
    for n in (1, 5, 19, 40):
        scores = [rng.random() for _ in range(n)]
        for alpha in (-0.1, 0.0, 0.05, 0.1, 0.25, 0.5, 0.9, 1.0):
            expected = conformal_quantile(scores, alpha)
            for weight in (1.0, 0.37, 1e300):
                assert weighted_conformal_quantile(scores, [weight] * n, alpha) == expected


def test_weights_move_the_quantile_toward_similar_days() -> None:
    scores = [1.0] * 10 + [10.0] * 10
    calm = weighted_conformal_quantile(scores, [1.0] * 10 + [0.0] * 10, 0.2)
    rough = weighted_conformal_quantile(scores, [0.0] * 10 + [1.0] * 10, 0.2)
    assert (calm, rough) == (1.0, 10.0)
    # A new point unlike anything seen has no finite range.
    assert weighted_conformal_quantile(scores, [1.0] * 20, 0.2, test_weight=1e6) == math.inf
    assert weighted_conformal_quantile([1.0, 2.0], [1.0, 1.0], 0.5, test_weight=0.0) == 1.0
    ranged = weighted_conformal_interval(0.0, scores, [1.0] * 10 + [0.0] * 10, 0.2)
    assert (ranged.lower, ranged.upper) == (-1.0, 1.0)


@pytest.mark.parametrize(
    ("weights", "test_weight"),
    [([1.0], None), ([1.0, -1.0], None), ([0.0, 0.0], None), ([1.0, math.nan], None)]
    + [([1.0, 1.0], -1.0)],
)
def test_bad_weights_are_refused(weights, test_weight) -> None:
    with pytest.raises(ValueError):
        weighted_conformal_quantile([1.0, 2.0], weights, 0.1, test_weight=test_weight)


def test_docstrings_state_the_limit_of_the_guarantee() -> None:
    for item in (conformal, AciState, ConformalPidState, interval, weighted_conformal_quantile):
        text = " ".join(item.__doc__.split())
        assert "average" in text and "stock" in text and "crisis" in text, item
