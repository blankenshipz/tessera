"""Trading panel: point-in-time selection, input ages and the two ways of reading a view."""

from __future__ import annotations

import itertools
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
PANEL_SRC = ROOT / "packages" / "tessera-trading-panel" / "src"
HD_SRC = ROOT / "packages" / "tessera-trading-historicaldata" / "src"
for _src in (PANEL_SRC, HD_SRC):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

from tessera_trading_panel import (  # noqa: E402
    Panel,
    PanelRefused,
    PitRow,
    SessionStamp,
    SynthSpec,
    as_of_view,
    build_batch,
    input_ages,
    synthesize,
)

from tessera_control.dated_rows import DatedRow, DatedRowView  # noqa: E402

DAY = "2026-03-02"
ORIGINAL_AT = "2026-03-03T01:00:00Z"
RESTATED_AT = "2026-07-01T12:00:00Z"
TICK = timedelta(microseconds=1)


def _row(value, known_at, *, field="close", entity="AAA", day=DAY, **extra) -> PitRow:
    return PitRow(entity, field, f"{day}T00:00:00Z", known_at, value, "1d", **extra)


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


@pytest.fixture(scope="module")
def panel() -> Panel:
    return synthesize(SynthSpec(seed=7))


# -- as_of_view ----------------------------------------------------------------------------


def test_a_mid_year_restatement_is_invisible_before_its_known_at():
    rows = [_row(100.0, ORIGINAL_AT, release=1), _row(90.0, RESTATED_AT, release=2)]
    restated = _utc(RESTATED_AT)
    assert as_of_view(rows, _utc(ORIGINAL_AT) - TICK).value("AAA", "close", DAY) is None
    assert as_of_view(rows, ORIGINAL_AT).value("AAA", "close", DAY) == 100.0
    assert as_of_view(rows, restated - TICK).value("AAA", "close", DAY) == 100.0
    assert as_of_view(rows, restated).value("AAA", "close", DAY) == 90.0


def test_selection_does_not_depend_on_row_order():
    rows = [
        _row(1.0, ORIGINAL_AT, release=1),
        _row(2.0, RESTATED_AT, release=2),
        _row(3.0, RESTATED_AT, release=3),  # same instant: the later release wins
        _row(9.0, "2026-09-01T00:00:00Z", release=4),
    ]
    for order in itertools.permutations(rows):
        assert dict(as_of_view(order, RESTATED_AT)) == {rows[2].key: rows[2]}


def test_a_retraction_hides_the_key_only_from_its_own_known_at():
    rows = [_row(1.0, ORIGINAL_AT, release=1), _row(None, RESTATED_AT, release=2, retracted=True)]
    assert len(as_of_view(rows, _utc(RESTATED_AT) - TICK)) == 1
    view = as_of_view(rows, RESTATED_AT)
    assert len(view) == 0 and view.entities("close", DAY) == []


def test_two_different_rows_with_no_defined_order_are_refused():
    first, second = _row(1.0, ORIGINAL_AT, release=1), _row(2.0, ORIGINAL_AT, release=1)
    for rows in ([first, second], [second, first]):
        with pytest.raises(PanelRefused) as error:
            as_of_view(rows, RESTATED_AT)
        assert error.value.code == "release_ambiguous"
    # The same row twice is one row, and a later release settles an earlier tie.
    assert len(as_of_view([first, first], RESTATED_AT)) == 1
    settled = as_of_view([first, second, _row(3.0, RESTATED_AT, release=2)], RESTATED_AT)
    assert settled.value("AAA", "close", DAY) == 3.0


def test_core_dated_rows_are_read_and_superseded_at_never_reaches_a_view():
    core = DatedRow(
        entity="AAA",
        field="close",
        event_time=f"{DAY}T00:00:00Z",
        known_at=ORIGINAL_AT,
        recorded_at=ORIGINAL_AT,
        release=1,
        source="synthetic",
        payload_sha256="0" * 64,
        value=5.0,
        dimension="1d",
    )
    plain = _row(5.0, ORIGINAL_AT, release=1)
    mapping = {**plain.to_json(), "superseded_at": RESTATED_AT}
    sequence = SimpleNamespace(**{**plain.to_json(), "release": None, "release_seq": 1})
    for item in (core, DatedRowView(core, superseded_at=RESTATED_AT), mapping, sequence):
        view = as_of_view([item], RESTATED_AT)
        assert dict(view) == {plain.key: plain}
        assert "superseded_at" not in view[plain.key].to_json()


@pytest.mark.parametrize(
    ("moment", "code"),
    [
        (datetime(2026, 3, 3), "time_naive"),
        ("2026-03-03", "time_malformed"),
        ("2026-03-03T01:00:00", "time_malformed"),
        ("2026-03-03T01:00:00-05:00", "time_malformed"),
        ("2026-02-30T01:00:00Z", "time_malformed"),
        (None, "time_malformed"),
    ],
)
def test_a_time_that_is_not_utc_is_refused(moment, code):
    with pytest.raises(PanelRefused) as error:
        as_of_view([], moment)
    assert error.value.code == code
    with pytest.raises(PanelRefused) as error:
        _row(1.0, moment)
    assert error.value.code == code


# -- input_ages ----------------------------------------------------------------------------


def test_input_ages_count_from_known_at_not_from_the_event():
    rows = [_row(1.0, ORIGINAL_AT), _row(2.0, "2026-03-04T01:00:00Z", field="volume")]
    decision = datetime(2026, 3, 5, 1, tzinfo=UTC)
    ages = input_ages(as_of_view(rows, decision), decision)
    assert ages == {rows[0].key: timedelta(days=2), rows[1].key: timedelta(days=1)}
    assert input_ages(rows, decision) == ages
    assert input_ages([rows[0]], ORIGINAL_AT) == {rows[0].key: timedelta(0)}


def test_input_ages_refuse_a_future_row_and_a_repeated_key():
    with pytest.raises(PanelRefused) as error:
        input_ages([_row(1.0, ORIGINAL_AT)], _utc(ORIGINAL_AT) - TICK)
    assert error.value.code == "known_after_decision"
    with pytest.raises(PanelRefused) as error:
        input_ages([_row(1.0, ORIGINAL_AT), _row(2.0, RESTATED_AT)], RESTATED_AT)
    assert error.value.code == "view_not_unique"


# -- panel views ---------------------------------------------------------------------------


def test_the_planted_restatement_reaches_no_earlier_decision(panel):
    (event,) = [e for e in panel.truth["events"] if e["kind"] == "restatement"]
    assert event["original"] != event["restated"]
    seen = set()
    for stamp in panel.stamps[panel.index(event["session"]) :]:
        value = panel.view(stamp.session).number(event["entity"], "close", event["session"])
        known = stamp.decision_time >= _utc(event["restated_known_at"])
        assert value == event["restated" if known else "original"], stamp.session
        seen.add(known)
    assert seen == {True, False}


def test_no_view_holds_a_row_known_after_its_decision(panel):
    assert any(row.known > panel.stamps[-1].decision_time for row in panel.rows)
    for view in panel.sweep(panel.sessions[::10]):
        ages = input_ages(view.rows, view.decision_time)
        assert ages and min(ages.values()) >= timedelta(0)


def test_the_sweep_and_the_single_view_select_the_same_rows(panel):
    asked = panel.sessions[::7]
    swept = list(panel.sweep(reversed(asked)))
    assert [view.session for view in swept] == list(asked)
    for view in swept:
        alone = panel.view(view.session)
        assert dict(view.rows) == dict(alone.rows) and view.stamps == alone.stamps


def test_a_view_cannot_look_past_its_session_or_the_cut(panel):
    view = panel.view(panel.sessions[10])
    with pytest.raises(PanelRefused) as error:
        view.number("synthetic:N000", "close", panel.sessions[11])
    assert error.value.code == "session_not_in_view"
    with pytest.raises(PanelRefused) as error:
        panel.view(panel.sessions[10], panel.as_of + TICK)
    assert error.value.code == "after_cut"


def test_a_panel_refuses_rows_after_its_cut_and_an_unordered_calendar():
    stamps = [SessionStamp(DAY, ORIGINAL_AT), SessionStamp("2026-03-03", "2026-03-04T01:00:00Z")]
    common = {"replay_policy": "provisional_all", "sources": ()}
    with pytest.raises(PanelRefused) as error:
        Panel(stamps, [_row(1.0, RESTATED_AT)], "2026-03-04T01:00:00Z", **common)
    assert error.value.code == "known_after_cut"
    with pytest.raises(PanelRefused) as error:
        Panel(stamps[::-1], [], RESTATED_AT, **common)
    assert error.value.code == "panel_malformed"
    with pytest.raises(PanelRefused) as error:
        Panel(stamps, [], RESTATED_AT, replay_policy="latest", sources=())
    assert error.value.code == "replay_policy_unknown"


# -- packaging -----------------------------------------------------------------------------


def test_importing_every_module_loads_only_the_standard_library():
    code = f"""
import importlib, pkgutil, sys
sys.path.insert(0, {str(PANEL_SRC)!r})
before = set(sys.modules)
import tessera_trading_panel as package
for item in pkgutil.iter_modules(package.__path__):
    importlib.import_module("tessera_trading_panel." + item.name)
loaded = {{name.split(".")[0] for name in set(sys.modules) - before}}
print(sorted(loaded - set(sys.stdlib_module_names)))
"""
    done = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "['tessera_trading_panel']"


def test_returns_are_refused_without_the_vendor_package(panel, monkeypatch):
    monkeypatch.setitem(sys.modules, "tessera_trading_historicaldata", None)
    with pytest.raises(PanelRefused) as error:
        build_batch(panel, [panel.sessions[30]])
    assert error.value.code == "returns_package_absent"
