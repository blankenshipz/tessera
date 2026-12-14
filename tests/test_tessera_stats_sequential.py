"""Pocock / O'Brien–Fleming planned tests, power and clipping."""

from __future__ import annotations

import math

import pytest

from tessera_stats._normal import norm_ppf
from tessera_stats._variance import clip_observations
from tessera_stats.sequential import (
    evaluate_planned_test,
    group_sequential_design,
    minimum_detectable_effect,
    power,
)

# Published equal-look, two-sided α = 0.05 critical values (Jennison and
# Turnbull, *Group Sequential Methods*, Tables 2.1 and 2.3; also Pocock 1977
# and O'Brien and Fleming 1979). The value stored is the common Pocock
# constant, or the *final* O'Brien–Fleming bound.
POCOCK_TWO_SIDED_05 = {1: 1.960, 2: 2.178, 3: 2.289, 5: 2.413}
OBF_TWO_SIDED_05_FINAL = {2: 1.977, 3: 2.004, 5: 2.040}


@pytest.mark.parametrize("n_looks, expected", POCOCK_TWO_SIDED_05.items())
def test_pocock_two_sided_constants_match_published_tables(n_looks: int, expected: float) -> None:
    design = group_sequential_design(
        alpha=0.05, n_looks=n_looks, spending="pocock", alternative="two-sided"
    )
    assert design.constant == pytest.approx(expected, abs=0.01)
    assert sum(design.look_alphas) == pytest.approx(0.05, abs=1e-5)
    assert all(b == pytest.approx(design.constant, abs=1e-9) for b in design.bounds)


@pytest.mark.parametrize("n_looks, expected", OBF_TWO_SIDED_05_FINAL.items())
def test_obrien_fleming_final_bounds_match_published_tables(n_looks: int, expected: float) -> None:
    design = group_sequential_design(
        alpha=0.05,
        n_looks=n_looks,
        spending="obrien_fleming",
        alternative="two-sided",
    )
    assert design.bounds[-1] == pytest.approx(expected, abs=0.01)
    # The first look is the strictest: c / sqrt(1/K) = c * sqrt(K).
    assert design.bounds[0] == pytest.approx(design.constant * math.sqrt(n_looks), abs=1e-9)
    assert design.bounds[0] > design.bounds[-1]
    assert sum(design.look_alphas) == pytest.approx(0.05, abs=1e-5)


def test_two_look_one_sided_pocock_is_about_1_88() -> None:
    # The promotional planned test in the research design: one threshold,
    # z ≈ 1.88, for a 5% slice and two equally spaced looks (Pocock 1977).
    design = group_sequential_design(
        alpha=0.05, n_looks=2, spending="pocock", alternative="greater"
    )
    assert design.constant == pytest.approx(1.875, abs=0.01)
    assert design.constant == pytest.approx(1.88, abs=0.01)
    assert design.bounds == (design.constant, design.constant)


def test_one_look_reduces_to_the_usual_normal_quantile() -> None:
    one_sided = group_sequential_design(
        alpha=0.05, n_looks=1, spending="pocock", alternative="greater"
    )
    two_sided = group_sequential_design(
        alpha=0.05, n_looks=1, spending="pocock", alternative="two-sided"
    )
    assert one_sided.constant == pytest.approx(norm_ppf(0.95), abs=1e-8)
    assert two_sided.constant == pytest.approx(norm_ppf(0.975), abs=1e-8)


def test_minimum_detectable_effect_one_look_matches_textbook_formula() -> None:
    # MDE = (z_α + z_power) / sqrt(n). For n=250, 80% power, 5% one-sided
    # this is about 0.16, the figure quoted in the research design.
    design = group_sequential_design(
        alpha=0.05, look_sizes=(250,), spending="pocock", alternative="greater"
    )
    mde = minimum_detectable_effect(design, target_power=0.80)
    textbook = (norm_ppf(0.95) + norm_ppf(0.80)) / math.sqrt(250)
    assert mde == pytest.approx(textbook, rel=1e-4)
    assert mde == pytest.approx(0.1573, abs=0.001)
    overall, first = power(design, effect=mde)
    assert overall == pytest.approx(0.80, abs=0.002)
    assert first == pytest.approx(overall)


def test_second_look_costs_power_at_the_first_analysis() -> None:
    one = group_sequential_design(
        alpha=0.05, look_sizes=(250,), spending="pocock", alternative="greater"
    )
    two = group_sequential_design(
        alpha=0.05, look_sizes=(250, 500), spending="pocock", alternative="greater"
    )
    effect = 0.15
    one_power, _ = power(one, effect=effect)
    overall, first = power(two, effect=effect)
    assert first < one_power
    assert overall > one_power
    assert overall > first


def test_evaluate_planned_test_decisions() -> None:
    # A clearly positive series of length 20 should reject at the first look.
    strong = [1.0] * 20
    rejected = evaluate_planned_test(
        strong,
        look_sizes=(10, 20),
        clip_scale=1.0,
        use_hac=False,
        scale=1.0,
    )
    assert rejected.decision == "reject"
    assert rejected.looks[0].crossed

    weak = [0.0] * 20
    accepted = evaluate_planned_test(
        weak,
        look_sizes=(10, 20),
        clip_scale=1.0,
        use_hac=False,
        scale=1.0,
    )
    assert accepted.decision == "accept_null"
    assert not any(look.crossed for look in accepted.looks)

    pending = evaluate_planned_test(
        [0.0] * 5,
        look_sizes=(10, 20),
        clip_scale=1.0,
        use_hac=False,
        scale=1.0,
    )
    assert pending.decision == "continue"
    assert pending.looks == ()


def test_clipping_caps_an_extreme_day() -> None:
    clipped = clip_observations([10.0, -10.0, 0.5], 2.0, multiple=4.0)
    assert clipped == [8.0, -8.0, 0.5]
    # Without clipping a single huge day can push a short test over the bound;
    # with a pre-fixed 4σ cap the same series stays inside a reasonable z.
    raw = [0.0] * 19 + [100.0]
    uncapped = evaluate_planned_test(raw, look_sizes=(20,), use_hac=False, scale=1.0)
    capped = evaluate_planned_test(raw, look_sizes=(20,), use_hac=False, scale=1.0, clip_scale=1.0)
    assert uncapped.looks[0].z > capped.looks[0].z
    assert capped.looks[0].mean == pytest.approx(4.0 / 20)


def test_look_sizes_must_be_cumulative() -> None:
    with pytest.raises(ValueError, match="strictly increasing"):
        group_sequential_design(look_sizes=(100, 80), alpha=0.05)
