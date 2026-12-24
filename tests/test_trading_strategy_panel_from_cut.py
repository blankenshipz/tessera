"""S19's panel from a cut, on the exchange calendar and on the rows' own. Synthetic rows only."""

from __future__ import annotations

import sys
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _name in (
    "tessera-trading-panel",
    "tessera-trading-historicaldata",
    "tessera-trading-strategy",
):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_historicaldata.hdnet import opaque_lifecycle_id  # noqa: E402
from tessera_trading_panel import Panel, SynthSpec, synthesize  # noqa: E402
from tessera_trading_strategy.errors import (  # noqa: E402
    INVALID_STRATEGY_SPEC,
    LATEST_MODE_FORBIDDEN,
    NON_SESSION_ROW,
    OUT_OF_CALENDAR_RANGE,
    SEALED_WINDOW_FORBIDDEN,
    SESSION_WITHOUT_ROWS,
    UNMAPPED_CORRECTION_SYMBOL,
    StrategyError,
)
from tessera_trading_strategy.panel_builder import (  # noqa: E402
    CUTS_DISAGREE,
    SYNTHETIC_FLAG_MISMATCH,
    panel_from_cut,
)
from tessera_trading_strategy.spec import StrategySpec  # noqa: E402

from tessera_control.dated_rows import (  # noqa: E402
    CutSource,
    DatedRowLog,
    NewObservation,
    write_cut,
)
from tessera_control.dated_rows_segments import write_segmented_cut  # noqa: E402
from tessera_control.segment_store import SegmentStore  # noqa: E402

CONNECTOR = "trading.synthetic.panel"  # as S19's generator names its source
AS_OF = "2022-06-01T00:00:00Z"
# Thanksgiving week of 2021: closed on Thursday the 25th, a 13:00 close on Friday the 26th.
WEEK = ("2021-11-23", "2021-11-24", "2021-11-26", "2021-11-29")
EARLY = "2021-11-26"
LC = opaque_lifecycle_id("AAA", WEEK[0])
SPEC = StrategySpec(
    target="open_to_open",
    horizon=1,
    universe_size=8,
    max_excluded_label_share=0.1,
    max_unresolved_delisting_share=0.0,
    synthetic=True,
)


def _obs(entity, field, day, value, known, dimension="1d"):
    return NewObservation(
        entity=entity,
        field=field,
        event_time=day if "T" in day else f"{day}T00:00:00Z",
        known_at=known,
        source=CONNECTOR,
        payload_sha256="a" * 64,
        value=value,
        dimension=dimension,
    )


def _vendor_close(day: str) -> str:
    """20:00 New York in winter, as the vendor adapter stamps daily rows on every day."""
    return f"{date.fromisoformat(day) + timedelta(days=1)}T01:00:00Z"


def _days(days=WEEK, entity=LC, known=_vendor_close):
    return [
        _obs(entity, field, day, 10.0, known(day)) for day in days for field in ("open", "close")
    ]


def _cut(tmp_path, observations, *, name="cut", version="v1", as_of=AS_OF, mode="vintages", **more):
    log = DatedRowLog(tmp_path / f"{name}-log" / "rows.jsonl")
    log.append(observations, recorded_at="2024-01-01T00:00:00Z")
    directory = tmp_path / name
    source = CutSource(CONNECTOR, more.get("licence", "synthetic"), "source")
    options = {"as_of": as_of, "mode": mode, "sources": [source]}
    if version == "v1":
        write_cut(log, directory, **options)
        return directory
    store = SegmentStore(tmp_path / f"{name}-data")
    for entry in write_segmented_cut(log, directory, store=store, **options)["segments"]:
        path = directory / entry["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        with store.open(entry["sha256"]) as handle:
            path.write_bytes(handle.read())
    return directory


def _refused(code, cuts, spec=SPEC, **options) -> str:
    with pytest.raises(StrategyError) as caught:
        panel_from_cut(cuts, spec, **options)
    assert caught.value.code == code
    return caught.value.detail


def _utc(*parts) -> datetime:
    return datetime(*parts, tzinfo=UTC)


def test_the_holiday_is_no_session_and_the_early_close_decides_earlier(tmp_path):
    known = {EARLY: f"{EARLY}T22:00:00Z"}
    cut = _cut(tmp_path, _days(known=lambda day: known.get(day) or _vendor_close(day)))
    built = panel_from_cut(cut, SPEC)
    assert built.sessions == WEEK
    assert built.panel.decision_time("2021-11-24") == _utc(2021, 11, 25, 1)  # 16:00 + 4 h
    assert built.panel.decision_time(EARLY) == _utc(2021, 11, 26, 22)  # 13:00 + 4 h
    assert built.day_end_sessions == ()
    assert built.panel.view(EARLY).number(LC, "close", EARLY) == 10.0
    assert built.panel.replay_policy == "provisional_all"
    assert built.panel.label == "synthetic"
    assert built.panel_digest == built.panel.digest
    assert len(built.cut_ids) == 1
    settled = panel_from_cut(cut, SPEC, replay_policy="strict_settled")
    assert settled.panel.replay_policy == "strict_settled"


def test_an_early_close_stamped_at_the_vendors_day_end_still_sees_its_own_prices(tmp_path):
    built = panel_from_cut(_cut(tmp_path, _days()), SPEC)
    assert built.day_end_sessions == (EARLY,)
    assert built.panel.decision_time(EARLY) == _utc(2021, 11, 27, 1)
    assert built.panel.view(EARLY).number(LC, "close", EARLY) == 10.0


def test_the_decision_follows_new_york_through_summer_time(tmp_path):
    days = ("2021-03-12", "2021-03-15")  # the clocks change in between
    known = {days[0]: "2021-03-13T01:00:00Z", days[1]: "2021-03-16T00:00:00Z"}
    built = panel_from_cut(_cut(tmp_path, _days(days, known=known.get)), SPEC)
    assert [stamp.decision_time for stamp in built.panel.stamps] == [
        _utc(2021, 3, 13, 1),
        _utc(2021, 3, 16, 0),
    ]


def test_a_missing_session_is_refused(tmp_path):
    cut = _cut(tmp_path, _days([day for day in WEEK if day != EARLY]))
    assert EARLY in _refused(SESSION_WITHOUT_ROWS, cut)
    whole = _cut(tmp_path, _days(), name="whole")
    # Outside the rows, the spec's own dates say what must be there; a holiday need not be.
    assert "2021-11-22" in _refused(
        SESSION_WITHOUT_ROWS, whole, replace(SPEC, start_date="2021-11-20")
    )
    assert "2021-11-30" in _refused(
        SESSION_WITHOUT_ROWS, whole, replace(SPEC, end_date="2021-11-30")
    )
    inside = replace(SPEC, start_date="2021-11-25", end_date=EARLY)
    assert panel_from_cut(whole, inside).sessions == WEEK


def test_a_session_whose_closes_came_too_late_is_refused(tmp_path):
    late = {WEEK[1]: "2021-12-24T00:00:00Z"}
    cut = _cut(tmp_path, _days(known=lambda day: late.get(day) or _vendor_close(day)))
    assert WEEK[1] in _refused(SESSION_WITHOUT_ROWS, cut)


@pytest.mark.parametrize("day", ["2021-11-25", "2021-11-27"])
def test_a_row_on_a_holiday_or_a_weekend_is_refused(tmp_path, day):
    rows = [*_days(), _obs(LC, "dividend", day, 0.5, _vendor_close(day))]
    assert day in _refused(NON_SESSION_ROW, _cut(tmp_path, rows))


def test_minutes_belong_to_their_new_york_day(tmp_path):
    def minute(at):
        return _obs(LC, "close", at, 10.0, at.replace(":30:", ":31:"), "1m")

    evening = minute("2021-11-25T00:30:00Z")  # 19:30 on Wednesday the 24th
    assert panel_from_cut(_cut(tmp_path, [*_days(), evening]), SPEC).sessions == WEEK
    holiday = _cut(tmp_path, [*_days(), minute("2021-11-25T15:30:00Z")], name="holiday")
    assert "2021-11-25" in _refused(NON_SESSION_ROW, holiday)


def test_dates_outside_the_calendar_or_in_the_sealed_window_are_refused(tmp_path):
    early = _cut(tmp_path, _days(["2003-09-30", "2003-10-01"]), name="early")
    assert "2003-09-30" in _refused(OUT_OF_CALENDAR_RANGE, early)
    good = _cut(tmp_path, _days(), name="good")
    _refused(OUT_OF_CALENDAR_RANGE, good, replace(SPEC, start_date="2003-09-30"))
    as_of = "2023-06-01T00:00:00Z"
    sealed = _cut(tmp_path, _days(["2022-12-30", "2023-01-03"]), name="sealed", as_of=as_of)
    assert "2023-01-03" in _refused(SEALED_WINDOW_FORBIDDEN, sealed)
    _refused(SEALED_WINDOW_FORBIDDEN, good, replace(SPEC, sealed_window_start=EARLY))


def _correction(symbol, day=WEEK[1]):
    entity = f"historicaldata.net:xs:{symbol}"
    known = "2021-12-20T00:00:00Z"
    return [
        _obs(entity, f"correction.{field}", day, "", known, "")
        for field in ("split", "dividend", "dividend_type")
    ]


def test_corrections_reach_the_panel_and_those_of_absent_symbols_are_counted(tmp_path):
    day, closed = WEEK[1], _vendor_close(WEEK[1])
    rows = [
        *_days(),
        _obs(LC, "lifecycle.symbol", WEEK[0], "AAA", _vendor_close(WEEK[0]), ""),
        _obs(LC, "dividend.provisional", day, 0.5, closed),
        _obs(LC, "dividend_type.provisional", day, "CD", closed),
        *_correction("AAA"),
        *_correction("ZZZ"),
    ]
    built = panel_from_cut(_cut(tmp_path, rows), SPEC)
    counts = built.corrections
    assert (counts.rows, counts.skipped, counts.revisions) == (6, 3, 2)
    assert counts.outside_lifecycles == 0
    assert counts.skipped_symbols == ("ZZZ",)
    assert counts.lifecycles_without_symbol == 0
    last = WEEK[-1]
    assert built.panel.view(last).number(LC, "dividend.provisional", day) == 0.5
    later = built.panel.view(last, "2021-12-20T00:00:00Z")
    assert later.number(LC, "dividend.provisional", day) is None
    assert sum(row.entity.endswith("xs:ZZZ") for row in built.panel.rows) == 3


def test_corrections_outside_every_lifecycle_are_counted(tmp_path):
    named = _obs(LC, "lifecycle.symbol", WEEK[0], "AAA", _vendor_close(WEEK[0]), "")
    rows = [*_days(), named, *_correction("AAA", day="2021-11-01")]
    counts = panel_from_cut(_cut(tmp_path, rows), SPEC).corrections
    assert (counts.rows, counts.outside_lifecycles) == (3, 3)
    assert (counts.skipped, counts.revisions) == (0, 0)


def test_a_skipped_correction_does_not_hide_prices_it_may_be_for(tmp_path):
    unnamed = _cut(tmp_path, [*_days(), *_correction("AAA")], name="unnamed")
    counts = panel_from_cut(unnamed, SPEC).corrections
    assert (counts.skipped, counts.lifecycles_without_symbol) == (3, 1)
    entity = "historicaldata.net:xs:AAA"
    crossed = _cut(tmp_path, [*_days(entity=entity), *_correction("AAA")], name="crossed")
    _refused(UNMAPPED_CORRECTION_SYMBOL, crossed)


def test_several_cuts_make_one_panel_when_they_share_an_as_of(tmp_path):
    one = _cut(tmp_path, _days(), name="one")
    two = _cut(tmp_path, _days(entity="synthetic:B"), name="two")
    built = panel_from_cut([one, two], SPEC)
    assert len(set(built.cut_ids)) == 2
    assert {row.entity for row in built.panel.rows} == {LC, "synthetic:B"}
    assert len(built.panel.sources) == 1
    other = _cut(tmp_path, _days(), name="other", as_of="2022-07-01T00:00:00Z")
    _refused(CUTS_DISAGREE, [one, other])
    _refused(CUTS_DISAGREE, [])


def test_a_latest_cut_is_refused(tmp_path):
    _refused(LATEST_MODE_FORBIDDEN, _cut(tmp_path, _days(), mode="latest"))


def test_the_synthetic_flag_must_match_the_sources(tmp_path):
    real = replace(SPEC, synthetic=False)
    licensed = _cut(tmp_path, _days(), name="licensed", licence="vendor-licensed")
    assert panel_from_cut(licensed, real).panel.label is None
    _refused(SYNTHETIC_FLAG_MISMATCH, licensed)
    _refused(SYNTHETIC_FLAG_MISMATCH, licensed, replace(SPEC, calendar="rows"))
    _refused(SYNTHETIC_FLAG_MISMATCH, _cut(tmp_path, _days()), real)


def test_the_rows_calendar_is_refused_for_data_that_is_not_synthetic():
    with pytest.raises(StrategyError) as caught:
        replace(SPEC, calendar="rows", synthetic=False)
    assert caught.value.code == INVALID_STRATEGY_SPEC


@pytest.fixture(scope="module")
def synthetic() -> Panel:
    # Weekdays from January: the generator trades on two exchange holidays, and into summer time.
    return synthesize(SynthSpec(seed=7, sessions=80, names=14, start="2019-01-02"))


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_a_synthetic_panel_survives_the_round_trip_through_a_cut(tmp_path, synthetic, version):
    rows = [
        _obs(row.entity, row.field, row.event_time, row.value, row.known_at, row.dimension)
        for row in sorted(synthetic.rows, key=lambda row: row.order)
    ]
    as_of = synthetic.to_json()["as_of"]
    cut = _cut(tmp_path, rows, version=version, as_of=as_of)
    spec = replace(SPEC, calendar="rows", universe_size=synthetic.universe_size)
    built = panel_from_cut(cut, spec)
    # The planted truth is no data row, so a cut cannot carry it. Everything else is equal.
    assert built.panel_digest == replace(synthetic, truth=None).digest
    assert built.sessions == synthetic.sessions
    assert built.cuts[0].version == f"tessera-dated-rows-{version}"
    assert "2019-01-21" in _refused(NON_SESSION_ROW, cut, replace(spec, calendar="nyse"))
