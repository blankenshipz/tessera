"""Trading shift benchmark: the synthetic dataset and the contestants that run on it."""

from __future__ import annotations

import dataclasses
import math
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _name in (
    "tessera-trading-shiftbench",
    "tessera-trading-panel",
    "tessera-trading-historicaldata",
):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_panel import build_labels, planted_final_returns, synthesize  # noqa: E402
from tessera_trading_shiftbench import (  # noqa: E402
    PREREG_FORMAT,
    Prereg,
    ShiftBenchRefused,
    contestants_basic,
)
from tessera_trading_shiftbench.contestants_basic import (  # noqa: E402
    BETA_RULE,
    FAVOURABLE,
    UNINFORMATIVE,
    RecursiveLeastSquares,
    build_shift_panel,
    capped_step,
    ridge_fit,
    run_frozen,
    run_long_window_frozen,
    run_rls,
    session_ics,
)

# Test values only: none is a proposal for the real pre-registration.
PREREG = Prereg.from_mapping(
    {
        "format": PREREG_FORMAT,
        "seed": 11,
        "sessions": 110,
        "names": 24,
        "panel_ic": 0.4,
        "panel_half_life": 6.0,
        "panel_phi": 0.8,
        "panel_reducible_share": 0.7,
        "panel_log_vol_sd": 0.3,
        "panel_universe_size": 20,
        "shift_grid": [
            {"type": "signal_loading", "onset": 55, "magnitudes": [2.0], "duration": None},
            {"type": "volatility", "onset": 55, "magnitudes": [1.0], "duration": 20},
            {"type": "volatility", "onset": 15, "magnitudes": [1.0], "duration": 15},
        ],
        "b_minimum_detectable_difference": 0.01,
        "b_no_shift_margin": 0.02,
        "c_crps_margin": 0.03,
        "c_qlike_margin": 0.04,
        "c_tail_threshold": 0.05,
        "c_pit_tail_tolerance": 0.02,
        "d_crps_threshold": 0.06,
        "d_coverage_tolerance": 0.07,
        "d_no_shift_margin": 0.08,
        "d_state_shift_tie_strength": 0.6,
        "d_fallback_day_share": 0.4,
        "d_shift_type_rule": "all_types_must_pass",
        "nominal_coverage": 0.9,
        "d_pair_when_b_cut_no_shift": "replay_regardless",
        "rollback_cusum_threshold": 5.0,
        "rollback_cusum_scale": 1.5,
        "rollback_cusum_allowance": 0.25,
        "b_rls_forgetting": 0.9,
        "b_rls_ridge": 5.0,
        "b_daily_move_cap": 0.05,
        "a_frozen_sessions": 40,
        "long_window_sessions": 50,
        "d_recent_window": 10,
    }
)
FLIP = (PREREG.shift_grid[0].at(2.0),)
START = PREREG.a_frozen_sessions


def with_prereg(**values) -> Prereg:
    return dataclasses.replace(PREREG, **values)


@pytest.fixture(scope="module")
def flipped():
    return build_shift_panel(PREREG, FAVOURABLE, FLIP)


@pytest.fixture(scope="module")
def unshifted():
    return build_shift_panel(PREREG, FAVOURABLE, ())


def with_labels_reversed(panel, first):
    """The panel with every label from session ``first`` on changed in sign."""
    days = tuple(
        dataclasses.replace(day, labels={name: -v for name, v in day.labels.items()})
        if day.index >= first
        else day
        for day in panel.days
    )
    return dataclasses.replace(panel, days=days)


def late_mean_ic(panel, track, first=75):
    ics = {item.day: item.ic for item in session_ics(panel, track).days}
    late = [ics[day.session] for day in panel.days[first:]]
    return math.fsum(late) / len(late)


# -- dataset (named for the contestants that read it) ----------------------------------------


def test_frozen_dataset_matches_the_panel_labels_and_rows(flipped):
    source = synthesize(PREREG.synth_spec(FAVOURABLE, FLIP))
    assert flipped.label == "synthetic"
    assert [day.session for day in flipped.days] == list(source.sessions[:-2])
    assert [day.index for day in flipped.days] == list(range(PREREG.sessions - 2))
    day = flipped.days[60]
    found = build_labels(
        source,
        day.session,
        beta_rule=BETA_RULE,
        final_returns=planted_final_returns(source),
    )
    assert day.labels == {label.entity: label.value for label in found.labels}
    view = source.view(day.session)
    for name, values in day.features.items():
        assert values == tuple(view.number(name, f, day.session) for f in ("signal", "risk_cue"))
    assert math.fsum(day.targets.values()) == pytest.approx(0, abs=1e-9)
    assert math.fsum(v * v for v in day.targets.values()) == pytest.approx(len(day.targets))


def test_frozen_dataset_matures_a_label_two_sessions_later(flipped):
    assert [len(flipped.matured(index)) for index in (0, 1, 2, 60)] == [0, 0, 1, 59]
    assert flipped.matured(60)[-1].index == 58


def test_frozen_dataset_arms_differ_only_in_state_and_the_tie_mixes_them():
    def state(arm, tie):
        panel = build_shift_panel(with_prereg(d_state_shift_tie_strength=tie), arm, FLIP)
        return panel, [value for day in panel.days for value in day.state]

    tied, full = state(FAVOURABLE, 1.0)
    untied, none = state(FAVOURABLE, 0.0)
    other, uninformative = state(UNINFORMATIVE, 1.0)
    _, part = state(FAVOURABLE, 0.6)
    assert full != uninformative
    assert none == uninformative
    assert part == pytest.approx([0.6 * a + 0.4 * b for a, b in zip(full, none, strict=True)])
    for a, b in zip(tied.days, other.days, strict=True):
        assert (a.features, a.labels) == (b.features, b.labels)
    source = synthesize(PREREG.synth_spec(FAVOURABLE, FLIP)).view(tied.days[70].session)
    assert tied.days[70].state == tuple(
        source.number("synthetic:market", f"market_state.{kind}", source.session)
        for kind in ("volatility", "signal_loading")
    )


def test_frozen_dataset_no_shift_can_keep_the_shifted_state_process(flipped, unshifted):
    same = build_shift_panel(PREREG, FAVOURABLE, (), state_shifts=FLIP)
    assert [day.state for day in same.days] == [day.state for day in flipped.days]
    assert [day.labels for day in same.days] == [day.labels for day in unshifted.days]
    assert (same.shifts, set(same.schedule)) == ((), {(1.0, 1.0)})
    assert flipped.schedule[54:56] == ((1.0, 1.0), (1.0, -1.0))


def test_frozen_dataset_refuses_an_unknown_arm_and_a_missing_shift_list():
    with pytest.raises(ShiftBenchRefused, match="arm_unknown"):
        build_shift_panel(PREREG, "neutral", ())
    with pytest.raises(ShiftBenchRefused, match="shifts_missing"):
        build_shift_panel(PREREG, FAVOURABLE, None)


# -- A ---------------------------------------------------------------------------------------


def test_frozen_a_never_changes_after_its_fit(flipped):
    track = run_frozen(flipped, PREREG)
    assert list(track.predictions) == list(range(START, len(flipped.days)))
    assert len(set(track.weights.values())) == 1
    assert set(track.moves.values()) == {0.0}
    # Labels it could not have seen at the first scored session change nothing at all.
    assert run_frozen(with_labels_reversed(flipped, START - 1), PREREG) == track
    assert run_frozen(with_labels_reversed(flipped, START - 2), PREREG) != track


def test_frozen_a_refuses_to_fit_without_a_matured_label(flipped):
    days = tuple(
        dataclasses.replace(day, labels={}) if day.index < START else day for day in flipped.days
    )
    with pytest.raises(ShiftBenchRefused, match="frozen_fit_empty"):
        run_frozen(dataclasses.replace(flipped, days=days), PREREG)


# -- B ---------------------------------------------------------------------------------------


def test_rls_uses_matured_labels_only(flipped):
    track = run_rls(flipped, PREREG)
    for session in (START, START + 1, 70, 90):
        changed = run_rls(with_labels_reversed(flipped, session - 1), PREREG)
        for index in range(START, session + 1):
            assert changed.weights[index] == track.weights[index]
            assert changed.predictions[index] == track.predictions[index]
        # The label of session - 1 matures one session later, and is used then.
        assert changed.weights[session + 1] != track.weights[session + 1]


@pytest.mark.parametrize("cap", [0.002, 0.05])
def test_rls_respects_the_daily_move_cap_and_records_each_move(flipped, cap):
    track = run_rls(flipped, with_prereg(b_daily_move_cap=cap))
    assert track.moves[START] == 0.0
    assert max(track.moves.values()) == pytest.approx(cap)
    for index in range(START + 1, len(flipped.days)):
        moved = math.dist(track.weights[index - 1], track.weights[index])
        assert track.moves[index] == moved <= cap * (1 + 1e-9)


def test_rls_starts_as_frozen_a_and_stays_near_it_under_a_tiny_cap(flipped):
    frozen = run_frozen(flipped, PREREG)
    track = run_rls(flipped, with_prereg(b_daily_move_cap=1e-12))
    assert track.predictions[START] == frozen.predictions[START]
    last = len(flipped.days) - 1
    assert track.weights[last] == pytest.approx(frozen.weights[last], abs=1e-9)


def test_rls_recursion_equals_the_weighted_batch_fit(flipped):
    start, forgetting, ridge = (0.3, -0.1), 0.9, 5.0
    solver = RecursiveLeastSquares(start, forgetting, ridge)
    days = flipped.days[40:60]
    for day in days:
        solver.absorb(day.rows)
    rows = [row for day in days for row in day.rows]
    ages = [len(days) - 1 - i for i, day in enumerate(days) for _ in day.rows]
    batch = ridge_fit(
        rows,
        ridge * forgetting ** len(days),
        centre=start,
        row_weights=[forgetting**age for age in ages],
    )
    assert solver.weights == pytest.approx(batch, rel=1e-9)
    assert solver.absorb([]) == solver.weights


def test_rls_capped_step_goes_to_the_target_or_exactly_the_cap():
    assert capped_step((0.0, 0.0), (0.3, 0.4), 0.5) == (0.3, 0.4)
    assert capped_step((0.0, 0.0), (3.0, 4.0), 0.5) == pytest.approx((0.3, 0.4))


def test_rls_recovers_from_a_large_planted_sign_flip_and_frozen_a_does_not(flipped):
    frozen, updated = run_frozen(flipped, PREREG), run_rls(flipped, PREREG)
    assert frozen.weights[START][0] > 0 > updated.weights[len(flipped.days) - 1][0]
    assert late_mean_ic(flipped, frozen) < 0 < late_mean_ic(flipped, updated)


# -- long-window diagnostic ------------------------------------------------------------------


def test_long_window_frozen_is_a_diagnostic_with_fixed_weights(flipped):
    track = run_long_window_frozen(flipped, PREREG)
    assert track.diagnostic and not run_rls(flipped, PREREG).diagnostic
    assert len(set(track.weights.values())) == 1
    assert list(track.predictions) == list(run_frozen(flipped, PREREG).predictions)
    assert len(session_ics(flipped, track).days) == len(track.predictions)


def test_long_window_frozen_reads_matured_labels_only(flipped):
    track = run_long_window_frozen(flipped, PREREG)
    changed = run_long_window_frozen(with_labels_reversed(flipped, 69), PREREG)
    assert all(changed.predictions[i] == track.predictions[i] for i in range(START, 71))
    assert changed.predictions[71] != track.predictions[71]


def test_frozen_and_rls_runs_are_deterministic(flipped):
    contestants_basic._outcomes.cache_clear()
    contestants_basic._observed_state.cache_clear()
    again = build_shift_panel(PREREG, FAVOURABLE, FLIP)
    assert again == flipped
    for run in (run_frozen, run_rls, run_long_window_frozen):
        assert run(again, PREREG) == run(flipped, PREREG)


# -- C: prioritised risk head ----------------------------------------------------------------

from tessera_trading_panel import Shift  # noqa: E402
from tessera_trading_shiftbench import contestants_c  # noqa: E402


@pytest.mark.parametrize("count", [1, 2, 7, 60, 700, 5000])
def test_prioritised_sampling_keeps_the_floor_and_both_caps(count):
    plan = contestants_c.sampling_plan([math.sin(i) for i in range(count)])
    assert math.fsum(plan.probabilities) == pytest.approx(1)
    assert plan.uniform_share >= contestants_c.UNIFORM_FLOOR
    assert min(plan.probabilities) >= contestants_c.UNIFORM_FLOOR / count
    assert plan.largest_ratio <= 5 + 1e-9
    assert plan.ess_share >= 0.5 - 1e-9


def test_prioritised_sampling_flattens_for_each_cap_only_as_far_as_needed():
    small = contestants_c.sampling_plan(range(20))
    assert small.uniform_share == contestants_c.UNIFORM_FLOOR
    large = contestants_c.sampling_plan(range(700))
    assert large.uniform_share > contestants_c.UNIFORM_FLOOR
    assert large.largest_ratio == pytest.approx(5)
    steep = contestants_c.sampling_plan(range(12), power=1.5)
    assert steep.uniform_share > contestants_c.UNIFORM_FLOOR
    assert steep.ess_share == pytest.approx(0.5)


def test_prioritised_sampling_draws_higher_priorities_more_often():
    plan = contestants_c.sampling_plan([0.1, 3.0, -2.0, 0.5])
    third, first, last, second = plan.probabilities
    assert first > second > third > last > 0
    with pytest.raises(ShiftBenchRefused, match="priorities_invalid"):
        contestants_c.sampling_plan([0.0, math.nan])


def test_prioritised_corrections_never_exceed_one_and_undo_the_sampling_at_full_strength():
    plan = contestants_c.sampling_plan(range(50))
    for exponent in (0.4, 0.7, 1.0):
        weights = plan.corrections(exponent)
        assert max(weights) == 1.0 and min(weights) > 0
    products = [w * p for w, p in zip(plan.corrections(1.0), plan.probabilities, strict=True)]
    assert products == pytest.approx([products[0]] * 50)


def test_prioritised_priority_is_the_loss_the_reference_does_not_share():
    current, reference = (0.0, 0.0, 0.0), (0.0, 0.0, 2.0)
    pool = [
        ((1.0, 0.0, 1.0), math.exp(2.0)),  # the reference explains this size
        ((1.0, 0.0, 0.0), math.exp(2.0)),  # as large, and neither head explains it
    ]
    reducible, noise = contestants_c._priorities(current, reference, pool)
    assert reducible > 0 == noise


def test_prioritised_c_keeps_the_rank_head_of_frozen_a(flipped):
    ours, frozen = contestants_c.run_prioritised_rank(flipped, PREREG), run_frozen(flipped, PREREG)
    assert ours.contestant == "C"
    assert (ours.predictions, ours.weights) == (frozen.predictions, frozen.weights)


def test_prioritised_c_changes_only_at_fold_boundaries_and_keeps_the_caps(flipped):
    track = contestants_c.run_prioritised_risk(flipped, PREREG)
    frozen = contestants_c.run_frozen_risk(flipped, PREREG)
    boundaries = [START + 20, START + 40, START + 60]
    changed = [i for i in list(track.weights)[1:] if track.weights[i] != track.weights[i - 1]]
    assert changed == list(track.plans) == boundaries
    assert track.weights[START] == frozen.weights[START]
    assert len(set(frozen.weights.values())) == 1 and not frozen.plans
    for plan in track.plans.values():
        assert plan.largest_ratio <= 5 + 1e-9 and plan.ess_share >= 0.5 - 1e-9
    uniform = contestants_c.run_uniform_risk(flipped, PREREG)
    assert uniform.diagnostic and not track.diagnostic
    assert {round(plan.largest_ratio, 9) for plan in uniform.plans.values()} == {1.0}


def test_prioritised_c_uses_matured_labels_only(flipped):
    def with_larger_labels(first):
        days = tuple(
            dataclasses.replace(day, labels={n: 3 * v for n, v in day.labels.items()})
            if day.index >= first
            else day
            for day in flipped.days
        )
        return dataclasses.replace(flipped, days=days)

    track = contestants_c.run_prioritised_risk(flipped, PREREG)
    boundary = START + 20
    late = contestants_c.run_prioritised_risk(with_larger_labels(boundary - 1), PREREG)
    assert late.weights[boundary] == track.weights[boundary]
    assert late.plans[boundary] == track.plans[boundary]
    assert late.weights[boundary + 20] != track.weights[boundary + 20]
    known = contestants_c.run_prioritised_risk(with_larger_labels(boundary - 2), PREREG)
    assert known.weights[boundary - 1] == track.weights[boundary - 1]
    assert known.weights[boundary] != track.weights[boundary]


def test_prioritised_c_follows_a_lasting_volatility_shift_that_frozen_a_misses():
    shift = Shift("volatility", 55, 1.0, None)
    panel = build_shift_panel(PREREG, FAVOURABLE, (shift,))
    ours, frozen = (
        contestants_c.score_risk(panel, PREREG, run(panel, PREREG))
        for run in (contestants_c.run_prioritised_risk, contestants_c.run_frozen_risk)
    )
    assert list(ours) == list(frozen) == list(range(START, len(panel.days)))
    for name in ("crps", "qlike", "tail_crps"):
        late = [getattr(ours[i], name) - getattr(frozen[i], name) for i in range(80, 108)]
        assert math.fsum(late) < 0, name
    days = contestants_c.tail_days(frozen)
    assert len(days) == 7 and min(days) >= 55
    shape = contestants_c.pit_shape(frozen, tolerance=PREREG.c_pit_tail_tolerance)
    assert math.fsum(shape.histogram) == pytest.approx(1)
    assert shape.understated_tails and not shape.overstated_tails


def test_prioritised_pit_shape_calls_a_hump_overstated_tails():
    def shape(pits, tolerance=0.02):
        scores = {0: contestants_c.RiskScore(0.0, 0.0, 0.0, tuple(pits))}
        return contestants_c.pit_shape(scores, tolerance=tolerance)

    flat = shape((i + 0.5) / 200 for i in range(200))
    assert flat.tail_mass == pytest.approx(0.1)
    assert not flat.overstated_tails and not flat.understated_tails
    hump = shape(0.3 + 0.4 * i / 200 for i in range(200))
    assert hump.overstated_tails and not hump.understated_tails
    slight = [0.01] * 17 + [0.5] * 183  # a tail mass of 0.085
    assert not shape(slight).overstated_tails
    assert shape(slight, tolerance=0.01).overstated_tails


def test_prioritised_c_is_deterministic_and_follows_the_seed(flipped):
    track = contestants_c.run_prioritised_risk(flipped, PREREG)
    assert contestants_c.run_prioritised_risk(flipped, PREREG) == track
    other = contestants_c.run_prioritised_risk(flipped, with_prereg(seed=12))
    assert other.weights[START] == track.weights[START]
    assert other.weights[START + 20] != track.weights[START + 20]


# -- rollback detector -----------------------------------------------------------------------

ROLLBACK = with_prereg(rollback_cusum_scale=0.2)


def worse_from(track, first):
    """The track with its scores changed in sign from session ``first`` on."""
    return dataclasses.replace(
        track,
        contestant="B",
        predictions={
            index: {n: -v for n, v in scores.items()} if index >= first else scores
            for index, scores in track.predictions.items()
        },
    )


def test_rollback_alarms_on_a_sustained_ic_drop_and_reports_the_delay():
    panel = build_shift_panel(PREREG, FAVOURABLE, (PREREG.shift_grid[1].at(1.0),))
    frozen = run_frozen(panel, PREREG)
    found = contestants_c.detect_rollback(panel, ROLLBACK, worse_from(frozen, 55), frozen)
    assert found.alarmed and not found.false_alarm
    assert found.alarm_session == found.read_session + 2
    assert found.delays == (found.alarm_session - 55,)
    assert 2 <= found.delays[0] <= 15
    # Outcomes that had not matured at the alarm cannot have mattered.
    later = with_labels_reversed(panel, found.alarm_session - 1)
    again = contestants_c.detect_rollback(later, ROLLBACK, worse_from(frozen, 55), frozen)
    assert again == found


def test_rollback_reports_a_false_alarm_without_a_shift_and_none_for_equal_tracks(unshifted):
    frozen = run_frozen(unshifted, PREREG)
    quiet = contestants_c.detect_rollback(unshifted, ROLLBACK, frozen, frozen)
    assert (quiet.alarm_session, quiet.delays, quiet.false_alarm) == (None, (), False)
    loud = contestants_c.detect_rollback(unshifted, ROLLBACK, worse_from(frozen, 55), frozen)
    assert loud.alarmed and loud.false_alarm


def test_rollback_credits_an_alarm_to_the_latest_shift_it_has_read():
    result = contestants_c.RollbackResult
    assert result(63, 61, (40, 55, 80)).delays == (None, 8, None)
    # The alarm falls after the onset, but every outcome in it is from before.
    early = result(56, 54, (55,))
    assert early.delays == (None,) and early.false_alarm


def test_rollback_refuses_an_invalid_cusum_with_a_code(flipped):
    good = {"threshold": 5.0, "scale": 1.0, "allowance": 0.5}
    for bad in ({"threshold": 0.0}, {"scale": -1.0}, {"allowance": math.nan}):
        with pytest.raises(ShiftBenchRefused, match="cusum_invalid"):
            contestants_c.first_drop([0.1], **{**good, **bad})
    with pytest.raises(ShiftBenchRefused, match="cusum_invalid"):
        contestants_c.first_drop([math.nan], **good)
    # A scale the pre-registration accepts can still overflow the statistic.
    frozen = run_frozen(flipped, PREREG)
    with pytest.raises(ShiftBenchRefused, match="cusum_invalid"):
        contestants_c.detect_rollback(
            flipped, with_prereg(rollback_cusum_scale=5e-324), worse_from(frozen, START), frozen
        )


# -- D-sim and D-rec -------------------------------------------------------------------------

from tessera_trading_shiftbench import PlantedShift, contestants_d  # noqa: E402
from tessera_trading_shiftbench.contestants_d import (  # noqa: E402
    RECENCY,
    SIMILARITY,
    UNWEIGHTED,
    block_ess_share,
    choose_weighting,
    clip_weights,
    d_panel,
    matching_decay,
    recency_weights,
    recurring_shifts,
    relative_ratios,
    run_d_pair,
    similarity_scores,
    tail_k_hat,
)

D_PREREG = with_prereg(
    shift_grid=(
        PlantedShift("volatility", 15, (1.0, 2.0), 15),
        PlantedShift("signal_loading", 55, (2.0,), None),
        PlantedShift("volatility", 70, (1.0, 2.0), 20),
    ),
    d_state_shift_tie_strength=1.0,
)
D_ENTRY = D_PREREG.shift_grid[2]


@pytest.fixture(scope="module")
def d_recurring():
    return d_panel(D_PREREG, FAVOURABLE, D_ENTRY, 2.0)


@pytest.fixture(scope="module")
def d_pair(d_recurring):
    return run_d_pair(d_recurring, D_PREREG)


HIGH_ESS_FLOOR = 0.5


@pytest.fixture(scope="module")
def d_fallback_pair(d_recurring):
    """The bounded weights never fall back on this small panel, so the floor is raised here."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(contestants_d, "MIN_ESS_SHARE", HIGH_ESS_FLOOR)
        return run_d_pair(d_recurring, D_PREREG)


def test_d_panel_plants_the_earlier_episodes_of_the_same_type(d_recurring):
    first, loading, last = D_PREREG.shift_grid
    assert d_recurring.shifts == (first.at(2.0), last.at(2.0))
    assert recurring_shifts(D_PREREG, loading, 2.0) == (loading.at(2.0),)
    assert recurring_shifts(D_PREREG, first, 1.0) == (first.at(1.0),)
    assert [i for i, (vol, _) in enumerate(d_recurring.schedule) if vol == 3.0] == [
        *range(15, 30),
        *range(70, 90),
    ]


@pytest.mark.parametrize("duration", [None, 56])
def test_d_panel_leaves_out_an_earlier_episode_that_overlaps(duration):
    overlapping = PlantedShift("volatility", 15, (2.0,), duration)
    # A pre-registration needs one shift that recurs; here it is the other type.
    others = (
        PlantedShift("signal_loading", 15, (2.0,), 15),
        PlantedShift("signal_loading", 55, (2.0,), None),
    )
    prereg = dataclasses.replace(D_PREREG, shift_grid=(overlapping, D_ENTRY, *others))
    assert recurring_shifts(prereg, D_ENTRY, 2.0) == (D_ENTRY.at(2.0),)


def test_d_panel_refuses_a_shift_that_was_not_registered():
    with pytest.raises(ShiftBenchRefused, match="shift_not_registered"):
        recurring_shifts(D_PREREG, D_ENTRY, 1.5)
    with pytest.raises(ShiftBenchRefused, match="shift_not_registered"):
        recurring_shifts(PREREG, D_ENTRY, 2.0)


@pytest.mark.parametrize(
    ("raw", "limit"),
    [
        ([1.0] * 40, 1.0),
        ([1.0] * 398 + [50.0, 80.0], None),  # the percentile binds
        ([0.1] * 97 + [100.0] * 3, 10.0),  # ten times the average binds
    ],
)
def test_d_weights_have_mean_one_and_respect_the_clip(raw, limit):
    weights = clip_weights(raw)
    assert math.fsum(weights) / len(weights) == pytest.approx(1.0)
    if limit is None:
        limit = 1.0 / (math.fsum(raw) / len(raw))  # the 99th percentile is an ordinary weight
        limit = max(1.0, limit)
    assert max(weights) <= limit + 1e-9
    assert all(a <= b + 1e-12 for a, b in zip(weights, weights[1:], strict=False))


def test_d_block_ess_share_is_one_when_uniform_and_small_when_concentrated():
    assert block_ess_share([1.0] * 50) == pytest.approx(1.0)
    assert block_ess_share([3.0] * 47) == pytest.approx(1.0)  # with a short oldest block
    one_week = [0.0] * 45 + [1.0] * 5
    assert block_ess_share(one_week) == pytest.approx(0.1)
    # Five neighbouring days are one block; the same five days spread out are five.
    spread_out = [1.0 if i % 10 == 0 else 0.0 for i in range(50)]
    assert block_ess_share(spread_out) == pytest.approx(0.5)
    by_hand = [1.0] * 5 + [3.0] * 5
    assert block_ess_share(by_hand) == pytest.approx((5 + 15) ** 2 / (5**2 + 15**2) / 2)


def test_d_tail_k_hat_is_the_hill_estimate():
    assert tail_k_hat([1.0] * 30) == 0.0
    assert tail_k_hat([1.0] * 18 + [math.e, math.e**3]) == pytest.approx(2.0)
    assert tail_k_hat([0.0] * 190 + [1.0] * 10) == math.inf  # odds that underflowed


@pytest.mark.parametrize(
    "log_odds",
    [
        [0.0] * 190 + [20.0] * 10,
        [-20.0] * 199 + [0.0],
        [-2000.0] * 100 + [2000.0] * 100,
        [i / 10 for i in range(200)],
        [3.0] * 50,
    ],
)
def test_d_relative_density_ratio_is_bounded_by_the_mixing_share(log_odds):
    ratios = relative_ratios(log_odds)
    limit = 1 / contestants_d.MIXING_SHARE
    assert all(0 <= ratio <= limit * (1 + 1e-12) for ratio in ratios)
    assert all(a <= b for a, b in zip(ratios, ratios[1:], strict=False))
    if len(set(log_odds)) == 1:
        assert ratios == pytest.approx([1.0] * len(ratios))


def test_d_relative_density_ratio_by_hand():
    # Odds of 1 and 3 are 0.5 and 1.5 at mean 1.
    expected = [0.5 / (0.4 * 0.5 + 0.6), 1.5 / (0.4 * 1.5 + 0.6)]
    assert relative_ratios([0.0, math.log(3)]) == pytest.approx(expected)


def test_d_fallback_below_the_ess_floor_uses_recency(monkeypatch):
    # Weights this concentrated also have a heavy tail, so that rule is switched off here.
    monkeypatch.setattr(contestants_d, "MAX_K_HAT", math.inf)
    found = choose_weighting([-20.0] * 380 + [0.0] * 20, 0.9, 0.9)
    assert 1 - found.ess_drop < contestants_d.MIN_ESS_SHARE
    assert (found.kind, found.fallback) == (RECENCY, True)
    assert found.weights == recency_weights(400, 0.9)
    wider = choose_weighting([-20.0] * 300 + [0.0] * 100, 0.9, 0.9)
    assert 1 - wider.ess_drop > contestants_d.MIN_ESS_SHARE
    assert (wider.kind, wider.fallback) == (SIMILARITY, False)


def test_d_fallback_on_a_heavy_tail_uses_recency_and_keeps_the_similarity_drop():
    # Ten days in ten of the forty weeks: a block share of 0.25 and a tail of nothing else.
    heavy = [0.0 if i % 20 == 0 else -20.0 for i in range(200)]
    found = choose_weighting(heavy, 0.9, 0.95)
    assert found.k_hat > contestants_d.MAX_K_HAT
    assert 1 - found.ess_drop > contestants_d.MIN_ESS_SHARE  # so only the tail distrusts them
    assert (found.kind, found.fallback, found.decay) == (RECENCY, True, 0.95)
    assert found.weights == recency_weights(200, 0.95)
    assert found.ess_share == block_ess_share(found.weights)
    assert found.ess_drop != pytest.approx(1 - found.ess_share)


def test_d_fallback_reads_k_hat_against_its_limit(monkeypatch):
    log_odds = [0.0] * 190 + [1.0] * 10
    assert choose_weighting(log_odds, 0.9, 0.95).kind == SIMILARITY
    monkeypatch.setattr(contestants_d, "tail_k_hat", lambda _: 0.7)
    assert not choose_weighting(log_odds, 0.9, 0.95).fallback
    monkeypatch.setattr(contestants_d, "tail_k_hat", lambda _: 0.71)
    found = choose_weighting(log_odds, 0.9, 0.95)
    assert (found.kind, found.fallback, found.k_hat) == (RECENCY, True, 0.71)


def test_d_skip_rule_applies_no_weighting_when_recent_looks_like_the_past():
    found = choose_weighting([0.0] * 50 + [6.0] * 10, 0.54, 0.9)
    assert (found.kind, found.weights, found.fallback) == (UNWEIGHTED, (1.0,) * 60, False)
    assert (found.ess_share, found.ess_drop) == (1.0, 0.0)


@pytest.mark.parametrize("share", [0.21, 0.5, 0.9, 1.0])
def test_d_matching_decay_gives_the_asked_effective_sample_size(share):
    decay = matching_decay(83, share)
    assert block_ess_share(recency_weights(83, decay)) == pytest.approx(share, abs=1e-6)


def test_d_rec_matches_the_effective_sample_size_of_d_sim_each_session(d_fallback_pair):
    sim, rec = d_fallback_pair
    assert list(sim.weightings) == list(rec.weightings) == list(sim.track.predictions)
    for index, ours in sim.weightings.items():
        theirs = rec.weightings[index]
        assert theirs.ess_share == pytest.approx(ours.ess_share, abs=1e-6)
        assert theirs.ess_share == block_ess_share(theirs.weights)
        assert theirs.kind == RECENCY and not theirs.fallback
        if ours.fallback:
            assert theirs.weights == pytest.approx(ours.weights, abs=1e-6)
    assert rec.ess_drop == sim.ess_drop


def test_d_sim_weights_the_earlier_episode_when_the_shift_returns(d_recurring, d_pair):
    scores, auc = similarity_scores(d_recurring, D_PREREG, 80)
    assert len(scores) == len(d_recurring.matured(80)) and auc > 0.9
    episode, calm = scores[16:29], scores[35:65]
    assert math.fsum(episode) / len(episode) > math.fsum(calm) / len(calm) + 1
    weighting = d_pair[0].weightings[77]
    assert weighting.kind == SIMILARITY
    assert math.fsum(weighting.weights[15:30]) / 15 > math.fsum(weighting.weights[35:65]) / 30


def test_d_run_scores_every_session_and_flags_its_fallback_days(d_recurring, d_fallback_pair):
    for run in d_fallback_pair:
        expected = list(range(START, len(d_recurring.days)))
        for scores in (run.crps_returns, run.crps_volatility, run.covered, run.half_width):
            assert list(scores) == expected
        assert min(*run.crps_returns.values(), *run.crps_volatility.values()) > 0
        hits = [hit for flags in run.covered.values() for hit in flags.values()]
        assert sum(hits) / len(hits) == pytest.approx(D_PREREG.nominal_coverage, abs=0.05)
        moves = max(run.track.moves.values())
        assert moves <= D_PREREG.b_daily_move_cap * (1 + 1e-9)
    sim, rec = d_fallback_pair
    assert 0 < sum(sim.fallback.values()) < len(sim.fallback)
    assert not any(rec.fallback.values())
    for index, item in sim.weightings.items():
        distrusted = item.kind != UNWEIGHTED and (
            1 - item.ess_drop < HIGH_ESS_FLOOR or item.k_hat > contestants_d.MAX_K_HAT
        )
        assert item.fallback == distrusted == (item.kind == RECENCY), index
        assert math.fsum(item.weights) == pytest.approx(len(item.weights))


def test_d_ranges_come_from_the_weighted_conformal_function(monkeypatch, d_recurring, d_pair):
    from tessera_stats import conformal

    assert contestants_d.weighted_conformal_interval is conformal.weighted_conformal_interval
    seen = []

    def spy(point, scores, weights, alpha):
        seen.append((len(scores), len(set(weights)), alpha))
        return conformal.weighted_conformal_interval(point, scores, weights, alpha)

    monkeypatch.setattr(contestants_d, "weighted_conformal_interval", spy)
    again = contestants_d.run_d_sim(d_recurring, D_PREREG)
    assert again == d_pair[0]
    assert len(seen) == len(again.weightings)
    assert {alpha for _, _, alpha in seen} == {1 - D_PREREG.nominal_coverage}
    matured = sum(len(day.labels) for day in d_recurring.matured(START))
    assert seen[0][0] == matured and seen[0][1] > 1


def test_d_pair_uses_matured_labels_only(d_recurring, d_pair):
    session = 75
    days = tuple(
        dataclasses.replace(day, labels={name: -2 * v for name, v in day.labels.items()})
        if day.index >= session - 1
        else day
        for day in d_recurring.days
    )
    changed = run_d_pair(dataclasses.replace(d_recurring, days=days), D_PREREG)
    for before, after in zip(d_pair, changed, strict=True):
        assert after.weightings == before.weightings  # states only, never labels
        for index in range(START, session + 1):
            assert after.track.predictions[index] == before.track.predictions[index]
            assert after.half_width[index] == before.half_width[index]
        for index in range(START, session - 1):
            assert after.crps_returns[index] == before.crps_returns[index]
            assert after.crps_volatility[index] == before.crps_volatility[index]
        assert after.track.weights[session + 1] != before.track.weights[session + 1]
        assert after.half_width[session + 1] != before.half_width[session + 1]


def test_d_similarity_reads_no_state_after_the_decision(d_recurring):
    days = tuple(
        dataclasses.replace(day, state=(9.0, 9.0)) if day.index > 75 else day
        for day in d_recurring.days
    )
    changed = dataclasses.replace(d_recurring, days=days)
    before = similarity_scores(d_recurring, D_PREREG, 75)
    assert similarity_scores(changed, D_PREREG, 75) == before
    assert similarity_scores(changed, D_PREREG, 76) != similarity_scores(d_recurring, D_PREREG, 76)


def test_d_similarity_refuses_a_history_shorter_than_a_week(d_recurring):
    with pytest.raises(ShiftBenchRefused, match="similarity_history_short"):
        similarity_scores(d_recurring, D_PREREG, 16)
    similarity_scores(d_recurring, D_PREREG, 17)
    with pytest.raises(ShiftBenchRefused, match="prereg_invalid"):  # caught before any run
        dataclasses.replace(D_PREREG, d_recent_window=35)


def test_d_classifier_cannot_overflow(monkeypatch):
    fits = iter([(-1e6,), (-1e6,)])
    monkeypatch.setattr(contestants_d, "ridge_fit", lambda *_, **__: next(fits))
    assert contestants_d._log_odds([(1.0,), (1.0,)], [True, False]) == (-1e6,)


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("weighted_conformal_interval", "conformal_invalid"),
        ("weighted_conformal_quantile", "conformal_invalid"),
        ("crps_gaussian", "scoring_invalid"),
        ("crps_from_quantiles", "scoring_invalid"),
    ],
)
def test_d_statistics_errors_are_coded_refusals(monkeypatch, d_recurring, name, code):
    def fails(*_, **__):
        raise ValueError("bad input")

    monkeypatch.setattr(contestants_d, name, fails)
    with pytest.raises(ShiftBenchRefused) as caught:
        contestants_d.run_d_sim(d_recurring, D_PREREG)
    assert (caught.value.code, caught.value.detail) == (code, "bad input")


def test_d_pair_is_deterministic(d_recurring, d_pair):
    assert run_d_pair(d_recurring, D_PREREG) == d_pair


# -- measures --------------------------------------------------------------------------------

import json  # noqa: E402

from tessera_trading_shiftbench import measures  # noqa: E402

M_PREREG = dataclasses.replace(
    D_PREREG,
    shift_grid=(
        PlantedShift("volatility", 15, (2.0,), 15),
        PlantedShift("signal_loading", 55, (2.0,), None),
        PlantedShift("volatility", 70, (2.0,), 20),
    ),
)
UPDATERS = {"A", "B", "A-long-window", "D-sim", "D-rec"}


@pytest.fixture(scope="module")
def measured():
    return measures.run_measures(M_PREREG)


def cell_of(measured, kind, magnitude, arm=FAVOURABLE):
    (found,) = (
        cell
        for cell in measured["cells"]
        if (cell["type"], cell["magnitude"], cell["arm"]) == (kind, magnitude, arm)
    )
    return found


def test_measures_cover_the_grid_in_both_arms_and_are_finite_json(measured):
    keys = [(c["type"], c["onset"], c["magnitude"], c["arm"]) for c in measured["cells"]]
    assert keys == [
        (kind, onset, magnitude, arm)
        for kind, onset, magnitude in (
            ("signal_loading", 55, 2.0),
            ("volatility", 70, 2.0),
        )
        for arm in (FAVOURABLE, UNINFORMATIVE)
    ]
    assert measured["label"] == "synthetic"
    assert measured["prereg_digest"] == M_PREREG.digest
    assert measured["unscored_entries"] == [{"type": "volatility", "onset": 15}]
    assert set(measured["no_shift"]) == {FAVOURABLE, UNINFORMATIVE}
    for part in (*measured["cells"], *measured["no_shift"].values()):
        assert set(part["updaters"]) == UPDATERS
        assert set(part["risk"]["heads"]) == {"A", "C", "C-uniform"}
    # allow_nan=False refuses NaN and infinity anywhere in it.
    assert json.loads(json.dumps(measured, allow_nan=False)) == measured
    assert cell_of(measured, "volatility", 2.0)["planted_onsets"] == [15, 70]


def test_measures_only_the_d_pair_depends_on_the_arm(measured):
    for kind, magnitude in (("signal_loading", 2.0), ("volatility", 2.0)):
        ours, other = (
            cell_of(measured, kind, magnitude, arm) for arm in (FAVOURABLE, UNINFORMATIVE)
        )
        for name in ("A", "B", "A-long-window"):
            assert ours["updaters"][name] == other["updaters"][name]
        assert (ours["risk"], ours["rollback"]) == (other["risk"], other["rollback"])
        assert ours["d_pair"] != other["d_pair"]


def test_measures_show_b_recovering_from_a_sign_flip(measured):
    cell = cell_of(measured, "signal_loading", 2.0)
    frozen, updated = cell["updaters"]["A"], cell["updaters"]["B"]
    assert cell["episode_sessions"] == M_PREREG.sessions - 2 - 55
    assert (frozen["detection_delay"], frozen["detection_status"]) == (None, "censored")
    assert updated["detection_status"] == "recovered"
    assert measures.RECOVERY_WINDOW - 1 <= updated["detection_delay"] < cell["episode_sessions"]
    assert frozen["regret_against_oracle"] > updated["regret_against_oracle"] > 0
    assert frozen["regret_against_frozen"] == frozen["advantage_over_frozen"] == 0
    assert updated["regret_against_frozen"] == pytest.approx(
        updated["regret_against_oracle"] - frozen["regret_against_oracle"]
    )
    assert updated["advantage_over_frozen"] == pytest.approx(updated["mean_ic"] - frozen["mean_ic"])
    largest = measured["b_advantage_at_largest_shift"]
    assert largest["by_type"]["signal_loading"] == {
        "magnitude": 2.0,
        "onset": 55,
        "advantage": updated["advantage_over_frozen"],
    }
    assert set(largest["by_type"]) == {"signal_loading", "volatility"}
    assert largest["minimum"] == min(v["advantage"] for v in largest["by_type"].values())


def test_measures_b_advantage_reads_the_largest_magnitude_of_each_type():
    def cell(kind, onset, magnitude, advantage):
        updaters = {"B": {"advantage_over_frozen": advantage}}
        return {"type": kind, "onset": onset, "magnitude": magnitude, "updaters": updaters}

    found = measures.b_advantage(
        [
            cell("volatility", 60, 1.0, -0.5),
            cell("volatility", 60, 2.0, 0.3),
            cell("volatility", 80, 2.0, 0.1),
            cell("signal_loading", 55, 1.0, 0.2),
        ]
    )
    assert found["by_type"]["volatility"] == {"magnitude": 2.0, "onset": 80, "advantage": 0.1}
    assert found["minimum"] == 0.1


def test_measures_detection_delay_counts_from_the_onset_and_never_reads_before_it():
    frozen = {index: 0.4 for index in range(55, 95)}
    regret = {index: 0.4 if index < 70 else 0.0 for index in range(55, 95)}
    # The window over 65..74 is the first with half its sessions recovered.
    assert measures.detection_delay(regret, frozen, 55) == (74 - 55, "recovered")
    at_once = dict.fromkeys(frozen, 0.0)
    assert measures.detection_delay(at_once, frozen, 55) == (9, "recovered")
    # A good stretch that does not last is not a recovery.
    relapse = {index: 0.0 if index < 70 else 0.4 for index in range(55, 95)}
    assert measures.detection_delay(relapse, frozen, 55) == (None, "censored")
    assert measures.detection_delay(frozen, frozen, 55) == (None, "censored")
    assert measures.detection_delay(regret, at_once, 55) == (None, "no_loss")


def test_measures_cost_of_adapting_is_what_b_loses_when_nothing_shifts(measured, unshifted):
    found = measured["no_shift"][FAVOURABLE]["updaters"]
    assert found["A"]["cost_of_adapting"] == 0
    frozen, updated = (
        late_mean_ic(unshifted, run(unshifted, M_PREREG), START) for run in (run_frozen, run_rls)
    )
    assert found["B"]["cost_of_adapting"] == pytest.approx(frozen - updated)


def test_measures_high_shift_sessions_are_a_third_by_the_replay_rule(measured):
    assert measures.high_shift_sessions({5: 0.1, 6: 0.9, 7: 0.9, 8: 0.9, 9: 0.0, 10: 0.2}) == (6, 7)
    with pytest.raises(ShiftBenchRefused, match="too_few_days"):
        measures.high_shift_sessions({1: 0.5, 2: 0.5})
    for cell in measured["cells"]:
        for name in ("d_pair", "d_pair_no_shift_same_state"):
            pair = cell[name]
            assert pair["scored_sessions"] == M_PREREG.sessions - 2 - START
            assert len(pair["high_shift_sessions"]) == pair["scored_sessions"] // 3
            assert 0 <= pair["fallback_share"] <= 1
            for run in ("D-sim", "D-rec"):
                assert 0 <= pair[run]["high_shift_coverage"] <= 1


def test_measures_score_the_d_pair_over_every_session_with_fallback_days(d_fallback_pair):
    sim, rec = d_fallback_pair
    found = measures.d_pair_measures(sim, rec)
    assert found["fallback_share"] == sum(sim.fallback.values()) / len(sim.fallback) > 0
    for name in ("crps_returns", "crps_volatility"):
        daily = getattr(sim, name)
        assert set(daily) == set(sim.fallback)
        assert found["D-sim"][name] == pytest.approx(math.fsum(daily.values()) / len(daily))
        assert found["sim_minus_rec"][name] == found["D-sim"][name] - found["D-rec"][name]


def test_measures_risk_heads_are_compared_with_frozen_a_on_its_tail_days(measured):
    for cell in measured["cells"]:
        risk = cell["risk"]
        assert len(risk["tail_sessions"]) == 7  # a tenth of 68, rounded up
        assert set(risk["minus_frozen"]) == {"C", "C-uniform"}
        for name, gaps in risk["minus_frozen"].items():
            for loss, gap in gaps.items():
                assert gap == risk["heads"][name][loss] - risk["heads"]["A"][loss]
        for head in risk["heads"].values():
            assert math.fsum(head["pit"]["histogram"]) == pytest.approx(1)


def test_measures_rollback_summary_counts_false_alarms_and_delays():
    def run(delay, false_alarm):
        return {"rollback": {"alarm_session": 1, "delay": delay, "false_alarm": false_alarm}}

    found = measures.rollback_summary(
        run(None, True), [run(8, False), run(None, True), run(4, False)]
    )
    assert (found["runs"], found["false_alarms"], found["false_alarm_rate"]) == (4, 2, 0.5)
    assert (found["alarms_after_onset"], found["median_delay"]) == (2, 6.0)
    assert measures.rollback_summary(run(None, False), [])["median_delay"] is None


def test_measures_refuse_an_onset_that_is_not_scored():
    with pytest.raises(ShiftBenchRefused, match="prereg_invalid"):
        dataclasses.replace(M_PREREG, shift_grid=M_PREREG.shift_grid[:1])
    with pytest.raises(ShiftBenchRefused, match="onset_unscored"):
        measures.measure_cell(M_PREREG, FAVOURABLE, M_PREREG.shift_grid[0], 2.0)


def test_measures_are_deterministic(measured):
    measures._common.cache_clear()
    entry = M_PREREG.shift_grid[2]
    again = measures.measure_cell(M_PREREG, FAVOURABLE, entry, 2.0)
    assert again == cell_of(measured, "volatility", 2.0)


# -- a whole run -----------------------------------------------------------------------------

from tessera_trading_shiftbench import result as results  # noqa: E402
from tessera_trading_shiftbench.runlog import RunLog  # noqa: E402

R_PREREG = dataclasses.replace(
    M_PREREG,
    shift_grid=(
        PlantedShift("signal_loading", 15, (2.0,), 15),
        PlantedShift("signal_loading", 55, (2.0,), None),
    ),
)


def new_log(path):
    log = RunLog.create(path)
    log.record_prereg(R_PREREG)
    return log


def test_a_run_is_recorded_and_deterministic(tmp_path):
    log = new_log(tmp_path / "one")
    result = results.run_benchmark(R_PREREG, log.path)
    assert (result["format"], result["label"]) == (
        "tessera-trading-shiftbench-result-v1",
        "synthetic",
    )
    assert result["run_log_head"] == log.head  # as of before the run
    assert {v["verdict"] for v in result["elimination"]["verdicts"].values()} <= {"cut", "survives"}
    log.verify()
    assert results.check_recorded(result, log) == "run-1"
    results.write_result(tmp_path / "result", result)
    assert results.read_result(tmp_path / "result") == result

    measures._common.cache_clear()
    again = results.run_benchmark(R_PREREG, new_log(tmp_path / "two").path)
    assert results.canonical_bytes(again) == results.canonical_bytes(result)


def test_a_run_on_a_changed_panel_is_refused_before_scoring(tmp_path, monkeypatch):
    log = new_log(tmp_path / "log")
    log.record_run(
        R_PREREG,
        panel_digest=results.panel_digest(R_PREREG),
        settings_digest=results.settings_digest(),
        result_digest="d" * 64,
    )
    monkeypatch.setattr(results, "GENERATOR", "another-generator")
    monkeypatch.setattr(measures, "run_measures", lambda _: pytest.fail("scored"))
    with pytest.raises(ShiftBenchRefused, match="runlog_panel_changed"):
        results.run_benchmark(R_PREREG, log.path)


def test_a_run_with_changed_settings_is_refused_before_scoring(tmp_path, monkeypatch):
    log = new_log(tmp_path / "log")
    log.record_run(
        R_PREREG,
        panel_digest=results.panel_digest(R_PREREG),
        settings_digest=results.settings_digest(),
        result_digest="d" * 64,
    )
    monkeypatch.setattr(contestants_d, "MIXING_SHARE", 0.5)
    monkeypatch.setattr(measures, "run_measures", lambda _: pytest.fail("scored"))
    with pytest.raises(ShiftBenchRefused, match="runlog_settings_changed"):
        results.run_benchmark(R_PREREG, log.path)


def test_the_panel_digest_covers_the_panel_and_not_the_thresholds():
    digest = results.panel_digest(R_PREREG)
    for change in (
        {"seed": 12},
        {"d_state_shift_tie_strength": 0.5},
        {"shift_grid": M_PREREG.shift_grid},
    ):
        assert results.panel_digest(dataclasses.replace(R_PREREG, **change)) != digest
    assert results.panel_digest(dataclasses.replace(R_PREREG, b_no_shift_margin=0.5)) == digest


def test_the_settings_digest_covers_the_fixed_constants(monkeypatch):
    digest = results.settings_digest()
    monkeypatch.setattr("tessera_trading_shiftbench.contestants_d.MIXING_SHARE", 0.5)
    assert results.settings_digest() != digest
