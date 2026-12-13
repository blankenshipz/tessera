"""The trading plan's optional test-input tail helper (fold-cut honesty)."""

from __future__ import annotations

import pytest
from tessera_trading.fold_tail import (
    MAX_TAIL_DAYS,
    TestInputTail,
    check_tail_matches_plan,
    parse_test_input_tail,
    split_policy_entries,
)

from tessera_control.fold_input_tail import TAIL_KEY, policy_tail_days
from tessera_control.split_policy import purged_walk_forward


def test_unset_tail_omits_the_key():
    assert parse_test_input_tail(None) is None
    assert split_policy_entries(None) == {}
    check_tail_matches_plan(None, label_horizon_sessions=5)


def test_set_tail_emits_core_key_in_the_form_core_parses():
    tail = parse_test_input_tail({"days": 35, "horizon_sessions": 5})
    assert tail == TestInputTail(days=35, horizon_sessions=5)
    entries = split_policy_entries(tail)
    assert entries == {TAIL_KEY: "35"}
    assert policy_tail_days(entries) == 35
    check_tail_matches_plan(tail, label_horizon_sessions=5)


def test_entries_match_the_core_policy_record_key():
    fold = purged_walk_forward(
        [f"2000-01-{day:02d}" for day in range(3, 29)],
        test_start="2000-01-20",
        test_end="2000-01-21",
        embargo_sessions=2,
        label_horizon=1,
        test_input_tail_days=10,
    )
    assert set(split_policy_entries(TestInputTail(10, 1))) <= set(fold.policy_record())


@pytest.mark.parametrize(
    "value",
    [
        {"days": -1, "horizon_sessions": 5},
        {"days": 0, "horizon_sessions": 5},
        {"days": 1.5, "horizon_sessions": 5},
        {"days": "30", "horizon_sessions": 5},
        {"days": True, "horizon_sessions": 5},
        {"days": MAX_TAIL_DAYS + 1, "horizon_sessions": 5},
        {"days": 30},
        {"days": 30, "horizon_sessions": 0},
        {"days": 30, "horizon_sessions": -2},
        {"days": 30, "horizon_sessions": 5, "extra": 1},
        [30, 5],
        30,
    ],
)
def test_invalid_tail_is_refused(value):
    with pytest.raises(ValueError):
        parse_test_input_tail(value)


def test_maximum_tail_is_accepted():
    assert parse_test_input_tail({"days": MAX_TAIL_DAYS, "horizon_sessions": 1}).days == 120


def test_horizon_must_match_the_plan_label_horizon():
    with pytest.raises(ValueError, match="label_horizon_sessions"):
        check_tail_matches_plan(TestInputTail(30, 3), label_horizon_sessions=5)
