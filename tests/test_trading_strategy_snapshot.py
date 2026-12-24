"""The strategy's rows and book fed to the as-of snapshot package (tessera-trading)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from trading_package import trading  # noqa: F401  (puts tessera_trading on the path)

_PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in ("book", "panel", "snapshot", "strategy"):
    _src = str(_PACKAGES / f"tessera-trading-{_name}" / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

import tessera_trading_book as book  # noqa: E402
import tessera_trading_snapshot as snapshot  # noqa: E402
from tessera_trading_panel import PanelRefused, as_of_view  # noqa: E402
from tessera_trading_strategy import OPTIONAL_PACKAGE_ABSENT, StrategyError  # noqa: E402
from tessera_trading_strategy.book_step import SessionForecast, run_book  # noqa: E402
from tessera_trading_strategy.snapshot_adapter import (  # noqa: E402
    INVALID_SNAPSHOT_INPUTS,
    freeze_rows,
    gap_periods,
    margin_periods,
    run_exploitation_gap,
    run_margin_proposal,
    snapshot_entity,
)

DAY = "2022-03-10T00:00:00Z"
AS_OF = "2022-03-14T00:00:00Z"


def _row(field="close", value=10.0, known="2022-03-10T21:00:00Z", **more) -> dict:
    return {
        "entity": "lc:A",
        "field": field,
        "event_time": DAY,
        "dimension": "1d",
        "known_at": known,
        "value": value,
        **more,
    }


def _values(manifest) -> dict:
    return {item["entity"]: item["value"] for item in manifest["inputs"]}


# -- inputs


def test_two_fields_and_two_dimensions_of_one_entity_do_not_clash():
    rows = [_row("open", 9.0), _row("close", 10.0), _row("close", 11.0, dimension="1h")]
    manifest = freeze_rows(rows, as_of=AS_OF)
    assert _values(manifest) == {"lc:A/open/1d": 9.0, "lc:A/close/1d": 10.0, "lc:A/close/1h": 11.0}
    assert snapshot.verify(manifest)
    assert manifest == freeze_rows(reversed(rows), as_of=AS_OF)


def test_a_separator_inside_a_part_cannot_make_two_keys_equal():
    keys = [("a/b", "c", ""), ("a", "b/c", ""), ("a", "b", "c"), ("a%2Fb", "c", "")]
    assert len({snapshot_entity(*key) for key in keys}) == len(keys)


@pytest.mark.parametrize("value", ["10.0", "", None, True, float("nan")])
def test_a_value_that_is_not_a_number_is_refused(value):
    with pytest.raises(snapshot.SnapshotRefused) as caught:
        freeze_rows([_row("open", 9.0), _row(value=value)], as_of=AS_OF)
    assert caught.value.code == "value_invalid"
    assert "lc:A/close/1d" in caught.value.detail


def test_text_fields_are_left_out_only_by_naming_the_fields():
    rows = [_row(), _row("lifecycle.symbol", "AAA")]
    assert _values(freeze_rows(rows, as_of=AS_OF, fields={"close"})) == {"lc:A/close/1d": 10.0}
    with pytest.raises(StrategyError) as caught:
        freeze_rows(rows, as_of=AS_OF, fields="close")
    assert caught.value.code == INVALID_SNAPSHOT_INPUTS


def test_what_is_known_later_changes_nothing_even_when_it_is_not_a_number():
    later = [_row(value="text", known="2022-03-15T00:00:00Z", release=1)]
    later.append(_row(known="2022-03-16T00:00:00Z", release=2, retracted=True))
    assert freeze_rows([_row(), *later], as_of=AS_OF) == freeze_rows([_row()], as_of=AS_OF)


@pytest.mark.parametrize(
    "as_of", ["2022-03-10T21:00:00Z", "2022-03-11T21:00:00Z", "2022-03-12T21:00:00Z", AS_OF]
)
def test_restated_withdrawn_and_republished_values_are_those_of_the_panel(as_of):
    rows = [
        _row("open", 9.0),
        _row(value=10.0),
        _row(value=12.0, known="2022-03-11T21:00:00Z", release=1),
        _row(value=None, known="2022-03-12T21:00:00Z", release=2, retracted=True),
        _row(value=13.0, known="2022-03-13T21:00:00Z", release=3),
    ]
    view = as_of_view(rows, as_of)
    expected = {snapshot_entity(k[0], k[1], k[3]): row.value for k, row in view.items()}
    assert _values(freeze_rows(rows, as_of=as_of)) == expected


def test_a_value_withdrawn_at_the_instant_it_appeared_does_not_uncover_the_older_one():
    known = "2022-03-11T21:00:00Z"
    rows = [
        _row("open", 9.0),
        _row(value=10.0),
        _row(value=12.0, known=known, release=1),
        _row(known=known, release=2, retracted=True),
    ]
    assert _values(freeze_rows(rows, as_of=AS_OF)) == {"lc:A/open/1d": 9.0}
    rows[-1]["release"] = 1
    with pytest.raises(PanelRefused) as caught:
        freeze_rows(rows, as_of=AS_OF)
    assert caught.value.code == "release_ambiguous"


def test_a_withdrawal_reaches_the_snapshot_only_after_the_recorded_delay():
    rows = [_row(), _row(known="2022-03-13T23:00:00Z", release=1, retracted=True)]
    rows.append(_row("open", 9.0))
    delays = {"lc:A/close/1d": 7200, "lc:A/open/1d": 0}
    assert "lc:A/close/1d" in _values(freeze_rows(rows, as_of=AS_OF, delays=delays))
    delays["lc:A/close/1d"] = 3600
    assert "lc:A/close/1d" not in _values(freeze_rows(rows, as_of=AS_OF, delays=delays))


# -- periods

SESSIONS = ("2022-03-10", "2022-03-11", "2022-03-14", "2022-03-15", "2022-03-16")
FILLS = SESSIONS[1:]
OPENS = {"A": (100.0, 100.0, 110.0, 99.0, 99.0), "B": (50.0, 50.0, 50.0, 50.0, 55.0)}
CAP = 0.4
MARGIN = {"quantile": 1.0, "multiplier": 1.5, "min_periods": 2}
GAP = {
    "floor": 0.5,
    "persistence": 2,
    "min_predicted_return": 0.0,
    "correlation_threshold": 0.5,
    "min_periods": 3,
}


def _run(planned=SESSIONS[:-1], **options):
    market = book.MarketInputs(dollar_volume={"A": 1e6, "B": 1e6})
    return run_book(
        SESSIONS,
        [SessionForecast(s, f"{s}T21:00:00Z", {"A": 1.0, "B": 0.0}) for s in planned],
        {name: dict(zip(SESSIONS, opens, strict=True)) for name, opens in OPENS.items()},
        dict.fromkeys(SESSIONS, market),
        # Only A, the better ranked of the two, is held.
        book.PlannerConfig(
            cost_bps_per_side=10, rank_buffer=book.RankBufferConfig(0.5, 0.5), band_weight=0.0
        ),
        book.BookLimits(),
        **options,
    )


def _guarded():
    return _run(guard_limits=book.GuardLimits(max_position_weight=CAP))


def test_actual_is_the_book_after_the_guard_and_margins_measures_the_cut():
    run = _guarded()
    rows = margin_periods(run, synthetic=True)
    assert [row["period"] for row in rows] == list(FILLS)
    assert [row["actual"] for row in rows] == [dict(held) for held in run.result.weights]
    assert rows[0]["planned"] == {"A": 1.0}
    assert rows[0]["actual"] == {"A": pytest.approx(CAP)}

    proposal = run_margin_proposal(run, synthetic=True, **MARGIN)
    assert proposal["proposed_margin"] == pytest.approx(1.5 * (1 - CAP))
    assert (proposal["evidence_class"], proposal["synthetic"]) == ("replay", True)
    assert run_margin_proposal(_run(), synthetic=True, **MARGIN)["proposed_margin"] == 0.0


def test_gap_sets_each_plan_against_what_its_own_book_earned_next():
    run = _guarded()
    predicted, spread = dict.fromkeys(FILLS, 0.02), dict.fromkeys(FILLS, 0.1)
    rows = gap_periods(run, predicted, spread, synthetic=False)
    # The last fill has no next open. A gained 10%, then lost 10%, then stood still.
    assert [row["period"] for row in rows] == list(FILLS[:-1])
    assert [row["realized_return"] for row in rows] == pytest.approx([0.1 * CAP, -0.1 * CAP, 0.0])
    assert [row["actual"] for row in rows] == [dict(held) for held in run.result.weights[:-1]]

    result = run_exploitation_gap(run, predicted, spread, synthetic=False, **GAP)
    assert result["periods"][0]["ratio"] == pytest.approx(0.1 * CAP / 0.02)
    assert result["flags"]["stuck_below_floor"] is True
    assert (result["evidence_class"], result["synthetic"]) == ("replay", False)


def test_sessions_between_plans_have_no_row():
    run = _run(planned=(SESSIONS[0], SESSIONS[2]))
    assert [row["period"] for row in margin_periods(run, synthetic=True)] == [FILLS[0], FILLS[2]]
    numbers = {FILLS[0]: 0.02, FILLS[2]: 0.02}
    assert len(gap_periods(run, numbers, numbers, synthetic=True)) == 2


def test_missing_numbers_and_numbers_keyed_by_the_forecast_session_are_refused():
    run, numbers = _run(), dict.fromkeys(FILLS, 0.02)
    by_forecast = dict.fromkeys(SESSIONS[:-1], 0.02)
    absent = {period: 0.02 for period in FILLS[1:]}
    for predicted, spread, message in (
        (by_forecast, numbers, "predicted_return is given for '2022-03-10'"),
        (numbers, absent, "disagreement is missing for 2022-03-11"),
    ):
        with pytest.raises(StrategyError, match=message) as caught:
            gap_periods(run, predicted, spread, synthetic=True)
        assert caught.value.code == INVALID_SNAPSHOT_INPUTS


# -- the optional package


def test_without_the_snapshot_package_each_call_is_refused(monkeypatch):
    run, numbers = _run(), dict.fromkeys(FILLS, 0.02)
    monkeypatch.setitem(sys.modules, "tessera_trading_snapshot", None)
    for call in (
        lambda: freeze_rows([_row()], as_of=AS_OF),
        lambda: run_margin_proposal(run, synthetic=True, **MARGIN),
        lambda: run_exploitation_gap(run, numbers, numbers, synthetic=True, **GAP),
    ):
        with pytest.raises(StrategyError) as caught:
            call()
        assert caught.value.code == OPTIONAL_PACKAGE_ABSENT


def test_importing_the_adapter_does_not_import_the_snapshot_package():
    code = (
        f"import sys; sys.path[:0] = {sys.path!r}\n"
        "import tessera_trading_strategy.snapshot_adapter\n"
        "assert 'tessera_trading_snapshot' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
