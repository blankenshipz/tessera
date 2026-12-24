"""Joint block resampling: seeded, contiguous, whole cross-sections, never the holdout."""

from __future__ import annotations

import random
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-stress" / "src")
)

from tessera_trading_stress import (  # noqa: E402
    MissingPrices,
    RunawayTrading,
    StaleData,
    StressRefused,
    Tape,
    TapeRow,
    canonical_bytes,
    make_tape,
    prices_from_returns,
    resample_blocks,
    returns_from_prices,
)


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(StressRefused) as error:
        call(*args, **kwargs)
    return error.value.code


def _weekdays(start: str, count: int) -> list[str]:
    day, found = date.fromisoformat(start), []
    while len(found) < count:
        if day.weekday() < 5:
            found.append(day.isoformat())
        day += timedelta(days=1)
    return found


def _tape(count: int = 200) -> Tape:
    rng = random.Random(11)
    return make_tape(
        (day, {name: rng.gauss(0.0, 0.01) for name in ("A", "B", "C")})
        for day in _weekdays("2019-01-02", count)
    )


def test_the_same_seed_gives_the_same_bytes_and_another_seed_does_not():
    tape = _tape()
    first, again, other = (resample_blocks(tape, seed=seed) for seed in (5, 5, 6))
    assert canonical_bytes(first.as_dict()) == canonical_bytes(again.as_dict())
    assert canonical_bytes(first.tape.as_dict()) == canonical_bytes(again.tape.as_dict())
    assert first.block_starts != other.block_starts
    assert canonical_bytes(first.tape.as_dict()) != canonical_bytes(other.tape.as_dict())


def test_each_row_is_one_whole_source_session():
    tape = _tape()
    source = {row.session: row.values for row in tape.rows}
    for row in resample_blocks(tape, seed=1).tape.rows:
        assert row.values == source[row.source_session]


def test_blocks_are_consecutive_source_sessions():
    tape = _tape()
    drawn = resample_blocks(tape, seed=3, length=40, block_sessions=15)
    index = [tape.sessions.index(row.source_session) for row in drawn.tape.rows]
    assert len(drawn.block_starts) == 3
    for block, start in enumerate(drawn.block_starts):
        members = index[block * 15 : (block + 1) * 15]
        first = tape.sessions.index(start)
        assert members == list(range(first, first + len(members)))


def test_the_output_uses_the_original_calendar_and_the_length_asked_for():
    tape = _tape()
    assert len(resample_blocks(tape, seed=0).tape.rows) == 200
    drawn = resample_blocks(tape, seed=0, length=37).tape
    assert drawn.sessions == tape.sessions[:37]
    assert all(row.as_of == row.session for row in drawn.rows)


def test_the_output_is_labelled_resampled():
    drawn = resample_blocks(_tape(), seed=0)
    assert drawn.label == drawn.tape.label == drawn.as_dict()["label"] == "resampled"
    assert drawn.as_dict()["gate_verdict"] is False


@pytest.mark.parametrize("block", [9, 66, 15.0, True])
def test_block_length_is_bounded(block):
    assert _code(resample_blocks, _tape(), seed=0, block_sessions=block) == "number_invalid"


def test_what_cannot_be_resampled_is_refused():
    tape = _tape(20)
    assert _code(resample_blocks, tape, seed=-1) == "number_invalid"
    assert _code(resample_blocks, tape, seed=0, length=21) == "length_too_long"
    assert _code(resample_blocks, tape, seed=0, block_sessions=21) == "tape_too_short"
    assert _code(resample_blocks, resample_blocks(tape, seed=0).tape, seed=0) == "already_resampled"
    assert _code(resample_blocks, prices_from_returns(tape), seed=0) == "prices_not_resampled"
    stale = TapeRow(tape.sessions[1], tape.rows[1].values, as_of=tape.sessions[0])
    lagging = Tape((tape.rows[0], stale, *tape.rows[2:]))
    assert _code(resample_blocks, lagging, seed=0) == "tape_stale"


@pytest.mark.parametrize("fault", [MissingPrices(), RunawayTrading(), StaleData()])
def test_a_faulted_tape_cannot_be_relabelled_resampled(fault):
    faulted = fault.inject(_tape(40)).tape
    assert _code(resample_blocks, faulted, seed=0) == "tape_not_input"


def test_bad_tapes_are_refused():
    assert _code(make_tape, []) == "tape_empty"
    for days in (("2020-01-03", "2020-01-02"), ("2020-01-02", "2020-01-02")):
        code = _code(make_tape, [(day, {"A": 0.0}) for day in days])
        assert code == "tape_dates_not_increasing"
    assert _code(make_tape, [("2020-1-2", {"A": 0.0})]) == "date_invalid"
    assert _code(make_tape, [("2020-01-02", {"A": float("nan")})]) == "number_invalid"
    assert _code(make_tape, [("2020-01-02", {"A": -1.5})]) == "tape_invalid"
    assert _code(make_tape, [("2020-01-02", {"A": 0.0})], kind="prices") == "tape_invalid"


def test_no_session_from_the_holdout_enters_a_tape():
    make_tape([("2022-12-30", {"A": 0.0})])
    sealed = [("2022-12-30", {"A": 0.0}), ("2023-01-03", {"A": 0.0})]
    assert _code(make_tape, sealed) == "holdout_sealed"
    hidden = {"values": {"A": 0.0}, "source_session": "2023-01-03"}
    assert _code(TapeRow, "2022-12-30", **hidden) == "holdout_sealed"


def test_prices_and_returns_convert_both_ways():
    prices = make_tape(
        [
            ("2020-01-02", {"A": 100.0}),
            ("2020-01-03", {"A": None}),
            ("2020-01-06", {"A": 110.0}),
        ],
        kind="prices",
    )
    returns = returns_from_prices(prices)
    assert returns.rows[0].values["A"] is None  # the move shows when the name prices again
    assert returns.rows[1].values["A"] == pytest.approx(0.1)
    back = prices_from_returns(returns, base=100.0)
    assert back.kind == "prices"
    assert [row.values["A"] for row in back.rows] == [None, pytest.approx(110.0)]
