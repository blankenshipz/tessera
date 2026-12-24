"""Eligibility, void days and the median reference (S22, items 5, 6 and 8)."""

from __future__ import annotations

import inspect
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-tournament" / "src"),
)

from tessera_trading_tournament.commitments import ValidatedForecast, commit_forecast
from tessera_trading_tournament.daily_scores import score_day
from tessera_trading_tournament.eligibility import MIN_COVERAGE, MIN_DAYS, assess_eligibility
from tessera_trading_tournament.median_reference import median_reference
from tessera_trading_tournament.void_days import DataCheck, decide_void_day, record_void_day
from test_trading_tournament_commitments import UNIVERSE, Season, assert_labelled, refused

BROKEN_FEED = DataCheck("closing_prices", passed=False, affects_all=True, detail="feed was empty")
ONE_SIDED = DataCheck("private_input", passed=False, affects_all=False, detail="one file missing")
FINE = DataCheck("row_count", passed=True, affects_all=True, detail="as expected")


@pytest.fixture
def ten(tmp_path):
    season = Season(tmp_path, days=10)
    yield season
    season.ledger.close()


def _end(season: Season) -> dict:
    season.clock.to(season.days[-1], 23)
    report = assess_eligibility(season.ledger, season.a)
    assert_labelled(report)
    return report


# -- eligibility ---------------------------------------------------------------------------------


def test_the_limits_are_95_percent_of_names_on_90_percent_of_days():
    assert (MIN_COVERAGE, MIN_DAYS) == (0.95, 0.90)


def test_exactly_95_percent_coverage_on_exactly_90_percent_of_days_is_eligible(ten):
    for day in ten.days[:9]:
        ten.commit(ten.a, day, UNIVERSE[:19])
    report = _end(ten)
    assert report["eligible"] is True
    assert report["covered_share"] == 0.9
    assert report["counts"]["covered"] == 9 and report["counts"]["no_entry"] == 1


def test_a_day_below_95_percent_coverage_does_not_count(ten):
    for day in ten.days[:8]:
        ten.commit(ten.a, day)
    for day in ten.days[8:]:
        ten.commit(ten.a, day, UNIVERSE[:18])
    report = _end(ten)
    assert report["eligible"] is False
    assert report["counts"]["under_covered"] == 2


@pytest.mark.parametrize(("missed", "eligible"), [(1, True), (2, False)])
def test_a_missed_cutoff_counts_against_the_90_percent(ten, missed, eligible):
    for index, day in enumerate(ten.days):
        ten.commit(ten.a, day, late=index < missed)
    report = _end(ten)
    assert report["counts"]["missed_cutoff"] == missed
    assert report["non_void_days"] == 10
    assert report["eligible"] is eligible


def test_void_days_leave_the_denominator(ten):
    for day in ten.days[:9]:
        ten.commit(ten.a, day)
    ten.clock.to(ten.days[-1], 23)
    record_void_day(ten.ledger, ten.days[-1], [BROKEN_FEED])
    report = _end(ten)
    assert report["non_void_days"] == 9 and report["covered_share"] == 1.0
    assert report["counts"]["void"] == 1 and report["counts"]["no_entry"] == 0


def test_names_outside_the_universe_add_no_coverage(ten):
    ten.commit(ten.a, ten.days[0], [*UNIVERSE[:18], "X1", "X2"])
    assert assess_after(ten, 0)["days"][0]["state"] == "under_covered"


def assess_after(season: Season, index: int) -> dict:
    season.clock.to(season.days[index], 14)
    return assess_eligibility(season.ledger, season.a)


def test_unknown_coverage_is_never_covered(ten):
    ten.clock.to(ten.days[0], 13)
    commit_forecast(
        ten.ledger,
        ten.a,
        ten.days[0],
        b"opaque",
        universe=UNIVERSE,
        validator=lambda _content: ValidatedForecast(20),
    )
    assert assess_after(ten, 0)["days"][0]["state"] == "under_covered"


def test_only_days_whose_cutoff_has_passed_are_counted(ten):
    ten.commit(ten.a, ten.days[0])
    before = assess_eligibility(ten.ledger, ten.a)
    assert before["days"] == [] and before["eligible"] is False
    after = assess_after(ten, 0)
    assert after["non_void_days"] == 1 and after["eligible"] is True


def test_a_late_joiner_is_charged_for_the_days_it_was_absent(ten):
    ten.clock.to(ten.days[4], 23)
    late = ten.contestant("A", {"model": "a", "seed": 2})
    for day in ten.days[5:]:
        ten.commit(late, day)
    ten.clock.to(ten.days[-1], 23)
    report = assess_eligibility(ten.ledger, late)
    assert report["counts"] == {
        "covered": 5,
        "under_covered": 0,
        "missed_cutoff": 0,
        "no_entry": 5,
        "void": 0,
    }
    assert report["eligible"] is False


@pytest.mark.parametrize("limits", [{"min_coverage": 0}, {"min_days": 1.1}])
def test_a_limit_outside_zero_to_one_is_refused(ten, limits):
    with refused("invalid_number"):
        assess_eligibility(ten.ledger, ten.a, **limits)


# -- void days -----------------------------------------------------------------------------------


def test_the_void_decision_takes_a_date_and_data_checks_and_nothing_else():
    assert list(inspect.signature(decide_void_day).parameters) == ["trading_date", "checks"]
    assert list(inspect.signature(record_void_day).parameters) == [
        "ledger",
        "trading_date",
        "checks",
    ]
    assert set(DataCheck.__dataclass_fields__) == {"name", "passed", "affects_all", "detail"}


@pytest.mark.parametrize(
    ("checks", "void"),
    [([BROKEN_FEED, FINE], True), ([ONE_SIDED, FINE], False), ([FINE], False)],
)
def test_only_an_incident_that_reaches_everyone_voids_a_day(checks, void):
    decision = decide_void_day("2030-01-01", checks)
    assert_labelled(decision)
    assert decision["void"] is void


def test_a_void_decision_needs_data_checks():
    for checks in ([], [{"name": "x", "passed": False}]):
        with refused("data_checks_missing"):
            decide_void_day("2030-01-01", checks)
    with refused("invalid_field"):
        DataCheck("x", passed=0, affects_all=True, detail="a number is not a result")


def test_a_day_its_checks_do_not_void_is_not_recorded(ten):
    with refused("day_not_void"):
        record_void_day(ten.ledger, ten.days[0], [ONE_SIDED, FINE])
    assert ten.ledger.rows("void_days") == []


def test_a_voided_day_cannot_be_scored(ten):
    day = ten.days[0]
    ten.commit(ten.a, day)
    ten.outcome(day)
    row = record_void_day(ten.ledger, day, [BROKEN_FEED])
    assert_labelled(row)
    assert row["checks"][0]["name"] == "closing_prices"
    with refused("day_is_void"):
        score_day(ten.ledger, day)
    with refused("day_is_void"):  # the ledger refuses too, not only the scorer
        ten.ledger.add_daily_scores(day, {ten.a: 1.0}, scorer="rank_ic")
    with refused("day_is_void"):
        record_void_day(ten.ledger, day, [BROKEN_FEED])
    assert ten.ledger.rows("daily_scores") == []


def test_a_scored_day_cannot_be_voided(ten):
    day = ten.days[0]
    ten.commit(ten.a, day)
    ten.outcome(day)
    score_day(ten.ledger, day)
    with refused("void_after_scores"):
        record_void_day(ten.ledger, day, [BROKEN_FEED])
    assert ten.ledger.rows("void_days") == []


def test_the_database_itself_enforces_the_order(ten):
    scored, voided = ten.days[:2]
    ten.commit(ten.a, scored)
    ten.outcome(scored)
    score_day(ten.ledger, scored)
    ten.clock.to(voided, 21)
    record_void_day(ten.ledger, voided, [BROKEN_FEED])
    common = "seq, recorded_at, payload_json, prev_hash, entry_hash"
    db = sqlite3.connect(ten.ledger.path)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="a scored day cannot be voided"):
            db.execute(
                f"INSERT INTO void_days (trading_date, {common}) VALUES (?, 99, 't', '{{}}', 'p', "
                "'h')",
                (scored,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="a voided day cannot be scored"):
            db.execute(
                f"INSERT INTO daily_scores (contestant_id, trading_date, {common}) "
                "VALUES ('c', ?, 99, 't', '{}', 'p', 'h')",
                (voided,),
            )
    finally:
        db.close()


# -- the median reference ------------------------------------------------------------------------

LEVELS = [0.1, 0.5, 0.9]
MEMBERS = {
    "a": {"N1": [-3.0, 0.0, 1.0], "N2": [0.0, 0.0, 0.0]},
    "b": {"N1": [-1.0, 1.0, 9.0], "N2": [1.0, 2.0, 3.0]},
    "c": {"N1": [-2.0, 5.0, 6.0], "N2": [2.0, 4.0, 6.0]},
    "d": {"N1": [-9.0, 7.0, 8.0], "N2": [3.0, 6.0, 9.0]},
}


def _median(*idents: str, **kinds: str) -> dict:
    members = {ident: MEMBERS[ident] for ident in idents}
    result = median_reference(LEVELS, members, kinds={**dict.fromkeys(idents, "frozen"), **kinds})
    assert_labelled(result)
    assert result["kind"] == "median_reference" and result["promotable"] is False
    return result


def test_one_member_is_returned_unchanged_and_marked_degenerate():
    result = _median("a")
    assert result["quantiles"] == MEMBERS["a"] and result["degenerate"] is True


def test_two_members_are_averaged_and_marked_degenerate():
    result = _median("a", "b")
    assert result["quantiles"] == {"N1": [-2.0, 0.5, 5.0], "N2": [0.5, 1.0, 1.5]}
    assert result["degenerate"] is True


def test_three_members_give_the_middle_value_at_each_level():
    result = _median("a", "b", "c")
    # N1 takes its levels from three different members: the median is per quantile.
    assert result["quantiles"] == {"N1": [-2.0, 1.0, 6.0], "N2": [1.0, 2.0, 3.0]}
    assert result["degenerate"] is False


def test_four_members_average_the_middle_two():
    assert _median("a", "b", "c", "d")["quantiles"]["N1"] == [-2.5, 3.0, 7.0]


def test_only_frozen_contestants_are_members():
    with refused("member_not_frozen"):
        _median("a", "b", b="adaptive")
    with refused("no_members"):
        _median()


def test_a_name_missing_from_any_member_is_dropped_and_listed():
    result = median_reference(
        [0.5],
        {"a": {"N1": [1.0], "N2": [1.0]}, "b": {"N1": [3.0]}},
        kinds={"a": "frozen", "b": "frozen"},
    )
    assert result["quantiles"] == {"N1": [2.0]} and result["dropped_names"] == ["N2"]
    with refused("no_common_names"):
        median_reference(
            [0.5],
            {"a": {"N1": [1.0]}, "b": {"N2": [1.0]}},
            kinds={"a": "frozen", "b": "frozen"},
        )


@pytest.mark.parametrize("row", [[1.0, 0.0, 2.0], [0.0, 1.0], [0.0, 1.0, float("nan")]])
def test_crossed_missing_or_non_finite_quantiles_are_refused(row):
    with pytest.raises(ValueError, match="quantiles_invalid|invalid_number"):
        median_reference(LEVELS, {"a": {"N1": row}}, kinds={"a": "frozen"})


@pytest.mark.parametrize("levels", [[], [0.5, 0.1], [0.0, 0.5], [0.5, 0.5]])
def test_levels_must_increase_inside_zero_to_one(levels):
    with refused("invalid_field"):
        median_reference(levels, {"a": {"N1": [0.0] * len(levels)}}, kinds={"a": "frozen"})
