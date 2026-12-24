"""The overlap diagnostics, against the shift benchmark's own numbers. All data is made up."""

from __future__ import annotations

import json
import random
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from tessera_trading_marketstate import (
    MarketStateRefused,
    OverlapRule,
    StateConfig,
    StateRow,
    build_states,
    compare_windows,
    normalise_states,
)
from tessera_trading_marketstate.state import NormalisationRule
from tessera_trading_panel import SynthSpec, synthesize
from tessera_trading_shiftbench import PREREG_FORMAT, Prereg, contestants_d
from tessera_trading_shiftbench.contestants_basic import STATE_FIELDS, ShiftDay, ShiftPanel
from tessera_trading_shiftbench.contestants_d import (
    RECENCY,
    SIMILARITY,
    UNWEIGHTED,
    choose_weighting,
    d_panel,
    similarity_scores,
)

# Test values only: none is a proposal for a real pre-registration.
PREREG = Prereg.from_mapping(
    {
        "format": PREREG_FORMAT,
        "seed": 11,
        "sessions": 100,
        "names": 14,
        "panel_ic": 0.4,
        "panel_half_life": 6.0,
        "panel_phi": 0.8,
        "panel_reducible_share": 0.7,
        "panel_log_vol_sd": 0.3,
        "panel_universe_size": 9,
        "shift_grid": [
            {"type": "volatility", "onset": 15, "magnitudes": [2.0], "duration": 15},
            {"type": "signal_loading", "onset": 55, "magnitudes": [2.0], "duration": None},
            {"type": "volatility", "onset": 70, "magnitudes": [2.0], "duration": 20},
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
        "d_state_shift_tie_strength": 1.0,
        "d_fallback_day_share": 0.4,
        "d_shift_type_rule": "all_types_must_pass",
        "nominal_coverage": 0.9,
        "d_pair_when_b_cut_no_shift": "replay_regardless",
        "rollback_cusum_threshold": 5.0,
        "rollback_cusum_scale": 1.5,
        "rollback_cusum_allowance": 0.25,
        "b_rls_forgetting": 0.95,
        "b_rls_ridge": 5.0,
        "b_daily_move_cap": 0.05,
        "a_frozen_sessions": 40,
        "long_window_sessions": 55,
        "d_recent_window": 10,
    }
)
RULE = OverlapRule(PREREG.d_recent_window, PREREG.b_rls_forgetting)


def stamp(index):
    return str(date(2024, 1, 1) + timedelta(days=index))


def rows_of(vectors, names=("a", "b")):
    return [
        StateRow(stamp(i), f"{stamp(i)}T21:00:00Z", tuple(zip(names, vector, strict=True)))
        for i, vector in enumerate(vectors)
    ]


def panel_of(vectors):
    days = tuple(ShiftDay(i, stamp(i), {}, tuple(v), {}, {}) for i, v in enumerate(vectors))
    return ShiftPanel("", days, (), ())


def assert_parity(report, panel, recent, decay, index):
    scores, auc = similarity_scores(panel, SimpleNamespace(d_recent_window=recent), index)
    chosen = choose_weighting(scores, auc, decay)
    assert report.auc == auc
    assert report.ess_share == chosen.ess_share
    assert report.k_hat == chosen.k_hat
    assert tuple(weight for _, weight in report.weights) == chosen.weights
    assert report.weighting == chosen.kind
    assert report.skip_rule == (chosen.kind == UNWEIGHTED)
    assert report.fallback == chosen.fallback
    # Under the skip rule the benchmark does not report these, so take its own steps to them.
    scaled = contestants_d._mean_one(contestants_d.relative_ratios(scores))
    share = contestants_d.block_ess_share(contestants_d.clip_weights(scaled))
    assert report.similarity_ess_share == share
    assert report.similarity_k_hat == contestants_d.tail_k_hat(scaled)
    if chosen.kind != UNWEIGHTED:
        assert 1 - report.similarity_ess_share == chosen.ess_drop
        assert report.similarity_k_hat == chosen.k_hat
    return chosen


def noise(count, seed=0, shift_from=None, width=2, by=3.0):
    rng = random.Random(seed)
    return [
        tuple(
            rng.gauss(0, 1) + (by if shift_from is not None and i >= shift_from else 0.0)
            for _ in range(width)
        )
        for i in range(count)
    ]


# -- parity ----------------------------------------------------------------------------------


@pytest.mark.parametrize("arm", ["favourable", "uninformative"])
def test_parity_on_the_shift_benchmark_panel(arm):
    panel = d_panel(PREREG, arm, PREREG.shift_grid[2], 2.0)
    rows = [
        StateRow(
            day.session,
            f"{day.session}T21:00:00Z",
            tuple(zip(STATE_FIELDS, day.state, strict=True)),
        )
        for day in panel.days
    ]
    for index in (40, 52, 69, 72, 78, 85, 96):
        # The benchmark's own calls, with its real pre-registration.
        scores, auc = similarity_scores(panel, PREREG, index)
        chosen = choose_weighting(scores, auc, PREREG.b_rls_forgetting)
        report = compare_windows(rows, RULE, session=panel.days[index].session)
        assert (report.auc, report.ess_share, report.k_hat) == (
            auc,
            chosen.ess_share,
            chosen.k_hat,
        )
        assert report.weights == tuple(
            (day.session, weight)
            for day, weight in zip(panel.matured(index), chosen.weights, strict=True)
        )
        assert_parity(report, panel, PREREG.d_recent_window, PREREG.b_rls_forgetting, index)


def test_parity_in_every_weighting(monkeypatch):
    seen = set()
    for vectors in (noise(80, 1), noise(80, 2, 60), [(1.0, 2.0)] * 80):
        for floor in (0.2, 0.95):
            monkeypatch.setattr(contestants_d, "MIN_ESS_SHARE", floor)
            report = compare_windows(rows_of(vectors), RULE)
            chosen = assert_parity(report, panel_of(vectors), 10, RULE.recency_decay, 79)
            assert dict(report.thresholds)["min_ess_share"] == floor
            seen.add(chosen.kind)
    assert seen == {SIMILARITY, UNWEIGHTED, RECENCY}


def test_parity_under_the_skip_rule_with_weights_that_are_not_uniform(monkeypatch):
    # The classifier separates a little, so its own diagnostics are not those of equal weights.
    monkeypatch.setattr(contestants_d, "SKIP_AUC", 0.99)
    vectors = noise(80, 1)
    report = compare_windows(rows_of(vectors), RULE)
    assert assert_parity(report, panel_of(vectors), 10, RULE.recency_decay, 79).kind == UNWEIGHTED
    assert (report.ess_share, report.k_hat) == (1.0, None)
    assert report.similarity_ess_share < 1 and report.similarity_k_hat > 0


def test_parity_with_more_features_than_the_benchmark_has():
    vectors = noise(90, 4, 75, width=7, by=0.8)
    report = compare_windows(rows_of(vectors, tuple("abcdefg")), RULE)
    assert_parity(report, panel_of(vectors), 10, RULE.recency_decay, 89)


def test_parity_with_an_excluded_session_is_that_of_the_remaining_ones():
    vectors = noise(60, 6, 50)
    holed = list(vectors)
    holed[20] = (None, 1.0)
    report = compare_windows(rows_of(holed), RULE)
    assert report.excluded_sessions == ((stamp(20), ("a",)),)
    assert_parity(report, panel_of(vectors[:20] + vectors[21:]), 10, RULE.recency_decay, 58)
    assert stamp(20) not in dict(report.weights)


@pytest.mark.parametrize("holes", [(48,), (47, 49), (47, 48, 49)])
def test_sessions_excluded_inside_the_purge_gap_move_it_back(holes):
    vectors = noise(60, 6, 50)
    holed = [(None, 1.0) if i in holes else v for i, v in enumerate(vectors)]
    report = compare_windows(rows_of(holed), RULE)
    assert [day for day, _ in report.excluded_sessions] == [stamp(i) for i in holes]
    # Three usable sessions are still purged, so the history ends earlier.
    kept = [i for i in range(60) if i not in holes]
    assert (report.reference_sessions, report.purged_sessions, report.recent_sessions) == (
        len(kept) - 13,
        3,
        10,
    )
    assert report.reference_bounds == (stamp(0), stamp(kept[-14]))
    assert report.recent_bounds == (stamp(50), stamp(59))
    remaining = panel_of([vectors[i] for i in kept])
    assert_parity(report, remaining, 10, RULE.recency_decay, len(kept) - 1)
    assert not {stamp(i) for i in holes} & set(dict(report.weights))


# -- what the numbers say --------------------------------------------------------------------


def test_a_shifted_window_overlaps_less_than_a_similar_one():
    # The recent regime also occurred once before.
    shifted = [
        (v[0] + 4, v[1]) if 20 <= i < 30 or i >= 70 else v for i, v in enumerate(noise(80, 3))
    ]
    alike, moved = (
        compare_windows(rows_of(noise(80, 3)), RULE),
        compare_windows(rows_of(shifted), RULE),
    )
    assert moved.auc > alike.auc and moved.similarity_ess_share < alike.similarity_ess_share
    weights = dict(moved.weights)
    earlier = [weights[stamp(i)] for i in range(20, 30)]
    others = [weights[stamp(i)] for i in range(20)]
    assert sum(earlier) / 10 > 2 * sum(others) / 20


def test_constant_features_give_no_separation_and_are_flagged():
    report = compare_windows(rows_of([(0.1, 5.0)] * 40), RULE)
    assert (report.auc, report.skip_rule, report.ess_share, report.k_hat) == (0.5, True, 1.0, None)
    assert all(item.constant for item in report.availability)


def test_an_infinite_tail_index_is_text_in_json(monkeypatch):
    monkeypatch.setattr(contestants_d, "similarity_scores", _underflowing)
    report = compare_windows(rows_of(noise(40)), RULE)
    assert report.k_hat_too_high and report.fallback
    assert json.loads(report.canonical_bytes())["similarity_k_hat"] == "inf"


def _underflowing(panel, window, index):
    count = len(panel.matured(index))
    return (-2000.0,) * (count - 2) + (0.0, 0.0), 1.0


# -- windows, missing values -----------------------------------------------------------------


def test_later_states_change_nothing():
    vectors = noise(80, 5, 60)
    early = compare_windows(rows_of(vectors[:70]), RULE)
    wild = [*vectors[:70], *noise(10, 8, 0, by=50.0)]
    assert compare_windows(rows_of(wild), RULE, session=stamp(69)) == early


def test_the_order_of_later_states_is_not_read():
    rows = rows_of(noise(80, 5, 60))
    early = compare_windows(rows[:70], RULE)
    later = [*rows[:70], *rows[:69:-1]]
    assert compare_windows(later, RULE, session=stamp(69)) == early
    # Later states may also stand between the ones that are read.
    assert compare_windows([rows[75], *rows[:70]], RULE, session=stamp(69)) == early
    for states, session in ((later, None), ([*rows[:69][::-1], rows[69]], stamp(69))):
        with pytest.raises(MarketStateRefused) as refused:
            compare_windows(states, RULE, session=session)
        assert refused.value.code == "states_unordered"


def test_windows_are_counted_and_the_reference_can_be_limited():
    vectors = noise(80, 5, 60)
    report = compare_windows(rows_of(vectors), RULE)
    assert (report.reference_sessions, report.purged_sessions, report.recent_sessions) == (
        67,
        3,
        10,
    )
    short = compare_windows(rows_of(vectors), OverlapRule(10, 0.95, reference_sessions=30))
    assert short.reference_sessions == 30 and len(short.weights) == 30 + 3 + 10 - 2
    assert_parity(short, panel_of(vectors[37:]), 10, 0.95, 42)


def test_a_feature_missing_everywhere_is_dropped_and_one_missing_sometimes_is_not():
    rows = [
        StateRow(
            row.session,
            row.as_of,
            (*row.values, ("vix_level", None)),
            (("vix_level", "absent"),),
        )
        for row in rows_of(noise(60, 6, 50))
    ]
    report = compare_windows(rows, RULE)
    assert report.dropped_features == ("vix_level",) and report.features == ("a", "b")
    assert report.excluded_sessions == ()
    vix = report.availability[2]
    assert (vix.available, vix.unavailable, vix.reasons) == (0, 60, (("absent", 60),))
    assert report.auc == compare_windows(rows_of(noise(60, 6, 50)), RULE).auc

    # One session has it, so it is not dropped, and every other session is then unusable.
    one = StateRow(rows[5].session, rows[5].as_of, (*rows[5].values[:2], ("vix_level", 20.0)))
    with pytest.raises(MarketStateRefused, match="overlap_history_short.*59 excluded"):
        compare_windows([*rows[:5], one, *rows[6:]], RULE)
    # The caller may leave the feature out by name.
    chosen = OverlapRule(10, 0.95, features=("a", "b"))
    assert compare_windows([*rows[:5], one, *rows[6:]], chosen).auc == report.auc


def test_missing_recent_sessions_are_reported_and_then_refused():
    vectors = noise(60, 6)
    vectors[-4:] = [(None, 0.0)] * 4
    report = compare_windows(rows_of(vectors), RULE)
    assert report.session == stamp(59) and report.recent_sessions == 6
    assert [day for day, _ in report.excluded_sessions] == [stamp(i) for i in range(56, 60)]
    # The numbers end at an earlier session than the one asked for, and the report says so.
    assert report.last_used_session == stamp(55)
    assert report.last_weighted_session == stamp(53) == report.weights[-1][0]
    assert report.recent_bounds == (stamp(50), stamp(55))
    assert report.reference_bounds == (stamp(0), stamp(46))
    payload = json.loads(report.canonical_bytes())
    assert payload["session"] == stamp(59) and payload["last_used_session"] == stamp(55)
    assert payload["last_weighted_session"] == stamp(53)
    assert payload["recent_bounds"] == [stamp(50), stamp(55)]
    assert payload["reference_bounds"] == [stamp(0), stamp(46)]
    vectors[-6:] = [(None, 0.0)] * 6
    with pytest.raises(MarketStateRefused, match="overlap_history_short"):
        compare_windows(rows_of(vectors), RULE)


def test_the_shortest_history_and_one_session_less():
    assert compare_windows(rows_of(noise(18)), RULE).reference_sessions == 5
    with pytest.raises(MarketStateRefused, match="overlap_history_short"):
        compare_windows(rows_of(noise(17)), RULE)


def test_refusals_carry_codes():
    rows = rows_of(noise(40))
    odd = StateRow(stamp(40), f"{stamp(40)}T21:00:00Z", (("a", 1.0),))
    cases = {
        "overlap_history_short": lambda: compare_windows([], RULE),
        "session_unknown": lambda: compare_windows(rows, RULE, session="2030-01-01"),
        "states_unordered": lambda: compare_windows(rows[::-1], RULE),
        "features_mismatch": lambda: compare_windows([*rows, odd], RULE),
        "feature_unknown": lambda: compare_windows(rows, OverlapRule(10, 0.9, features=("z",))),
        "value_invalid": lambda: compare_windows(rows_of([(float("nan"), 0.0)] * 40), RULE),
        "parameter_invalid": lambda: OverlapRule(10, 0.0),
    }
    for code, call in cases.items():
        with pytest.raises(MarketStateRefused) as refused:
            call()
        assert refused.value.code == code


def test_values_too_large_to_compute_with_are_refused():
    cases = {
        "squares overflow": [(1e200 * (i % 3), 0.0) for i in range(40)],
        "too large for a float": [(10**400, 0.0)] * 40,
        # Only the purge gap, which is scored but not learned from.
        "scores overflow": [
            (1e308, -1e308) if i == 28 else (v[0] * 1e-9, v[1] * 1e-9)
            for i, v in enumerate(noise(40))
        ],
    }
    for vectors in cases.values():
        with pytest.raises(MarketStateRefused) as refused:
            compare_windows(rows_of(vectors), RULE)
        assert refused.value.code == "value_invalid"


# -- only like with like ---------------------------------------------------------------------

SMALL = StateConfig(features=("market_volatility_20", "return_dispersion"))


@pytest.fixture(scope="module")
def small_panel():
    return synthesize(SynthSpec(seed=3, sessions=90, names=14))


def refusal(states):
    with pytest.raises(MarketStateRefused) as refused:
        compare_windows(states, RULE)
    return refused.value.code


def test_states_of_different_definitions_are_refused(small_panel):
    raw = build_states(small_panel, config=SMALL)
    other = build_states(small_panel, config=replace(SMALL, min_names=3))
    rule = NormalisationRule(min_observations=5)
    scaled = normalise_states(raw, rule)
    longer = normalise_states(raw, NormalisationRule(min_observations=6))
    assert raw[-1].values.keys() == other[-1].values.keys() == scaled[-1].values.keys()
    assert refusal([*raw[:80], *other[80:]]) == "config_mismatch"
    assert refusal([*raw[:80], *scaled[80:]]) == "config_mismatch"
    assert refusal([*scaled[:80], *longer[80:]]) == "config_mismatch"
    # A row that does not say how it was defined is not taken to match.
    bare = replace(StateRow.of(raw[80]), definition_digest=None)
    assert refusal([*raw[:80], bare, *raw[81:]]) == "config_mismatch"

    for states in (raw, scaled):
        report = compare_windows(states, RULE)
        assert report.definition_digest == states[0].definition_digest
        assert json.loads(report.canonical_bytes())["definition_digest"] == report.definition_digest
    assert compare_windows(rows_of(noise(40)), RULE).definition_digest is None


def test_the_data_label_reaches_the_report_and_mixed_labels_are_refused(small_panel):
    raw = build_states(small_panel, config=SMALL)
    for states in (raw, normalise_states(raw, NormalisationRule(min_observations=5))):
        report = compare_windows(states, RULE)
        assert report.data_label == "synthetic"
        assert json.loads(report.canonical_bytes())["data_label"] == "synthetic"
        for label in ("vendor", None):
            mixed = [*states[:80], *(replace(state, data_label=label) for state in states[80:])]
            assert refusal(mixed) == "label_mismatch"


# -- from a panel to a report ----------------------------------------------------------------


def test_states_of_a_panel_go_straight_into_the_comparison():
    panel = synthesize(SynthSpec(seed=3, sessions=90, names=14))
    states = build_states(panel)
    report = compare_windows(states, RULE)
    # 60 returns need 61 prices; no macro series was given.
    assert len(report.excluded_sessions) == 60
    assert states[0].missing["return_dispersion"] == "insufficient_history"
    assert states[59].missing["market_volatility_60"] == "insufficient_history"
    assert report.reference_sessions == 90 - 60 - 3 - 10
    assert set(report.dropped_features) == set(states[-1].missing)
    assert report.canonical_bytes() == compare_windows(build_states(panel), RULE).canonical_bytes()
    payload = json.loads(report.canonical_bytes())
    assert payload["availability"][-1]["reasons"] == {"absent": 90}
    assert payload["session"] == panel.sessions[-1]

    scaled = normalise_states(states, NormalisationRule(min_observations=5))
    assert compare_windows(scaled, RULE).session == report.session


def test_constant_ignores_the_sessions_the_classifier_does_not_learn_from():
    # "b" is 1.0 except on one session of the purge gap, which the classifier never learns from.
    # Weighted sessions are the usable ones less the last two (label maturity); the purge gap is
    # the PURGE_SESSIONS weighted sessions just before the recent window.
    count, recent = 60, 10
    weighted = count - 2
    purged = weighted - recent - 1
    vectors = [(float(i % 7), 1.0 if i != purged else 9.0) for i in range(count)]
    report = compare_windows(rows_of(vectors), OverlapRule(recent, 0.95))
    assert not report.excluded_sessions
    flags = {item.feature: item.constant for item in report.availability}
    assert flags == {"a": False, "b": True}
