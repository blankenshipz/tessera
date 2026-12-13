"""A fold's test input and the vendor's end-of-day stamp (fold-cut honesty).

A purged walk-forward fold's ``test_inputs`` may be available up to its test end: the next
midnight UTC after its last test day key. The archive connector stamps a daily bar's raw
prices at 20:00 New York on the trading day. In daylight time that is exactly the test end;
in standard time it is one hour later, so an honest cut at a December fold's test end lacks
the last test session's bar, and a cut that holds it is refused.

Synthetic placeholder symbol, dates and numbers only.
"""

from __future__ import annotations

import pytest
from campaign_runner_harness import World
from tessera_trading_historicaldata import HistoricalDataArchiveConnector
from tessera_trading_historicaldata.hdnet import DAY_COLUMNS
from test_availability_inputs import _db, _fold_lock, _test_input_spec
from test_campaign_code_receipts import _grants_to
from test_trading_historicaldata import (
    Clock,
    _csv,
    _day,
    _library,
    _run,
)

from tessera_control.availability import (
    AS_OF_AFTER_FOLD_TEST_END,
    AvailabilityRefused,
    check_spec_availability,
)
from tessera_control.dated_rows import CUT_MANIFEST, CUT_ROWS, DatedRowLog, write_cut

SYNA = "historicaldata.net:SYNA"
DOWNLOADED = "2027-03-01T12:00:00Z"


@pytest.fixture
def env(tmp_path):
    world = World(tmp_path)
    _grants_to(world)
    return world.env


def _bar(day):
    return _day(day, "10.0", "11.0", "9.5", "10.5", "100")


def _ingested(tmp_path, days) -> DatedRowLog:
    by_symbol = {"SYNA_day.csv": _csv(DAY_COLUMNS, [_bar(day) for day in days])}
    connector = HistoricalDataArchiveConnector(local_root=_library(tmp_path, by_symbol=by_symbol))
    report, log, _ = _run(
        connector,
        {"paths": ["day_by_symbol/SYNA_day.csv"]},
        tmp_path,
        clock=Clock(DOWNLOADED),
    )
    assert report.status == "appended", report.error
    return log


def _cut(tmp_path, log, as_of, name):
    write_cut(log, tmp_path / name, as_of=as_of)
    return {
        CUT_MANIFEST: (tmp_path / name / CUT_MANIFEST).read_bytes(),
        CUT_ROWS: (tmp_path / name / CUT_ROWS).read_bytes(),
    }


def _closes(log, as_of):
    return {
        view.row.event_time[:10]
        for view in log.as_of(as_of)
        if view.row.entity == SYNA and view.row.field == "close"
    }


def _fold_db(env, files, *, test_start, test_last, train_last):
    connection = _db(env, locks=[_fold_lock(train_last, test_start, test_last)])
    connection.executemany(
        "INSERT INTO snapshot_files VALUES ('snap_test_cut', ?, ?)", list(files.items())
    )
    return connection


def test_last_test_session_bar_is_refused_at_a_standard_time_fold_end(env, tmp_path):
    """Characterises today's behaviour; a later step flips the December case.

    December (standard time): the last test session's close is known at 01:00Z on the next
    day, one hour after the fold's test end. A cut at the test end lacks that bar, and the
    earliest cut that holds it is refused with ``as_of_after_fold_test_end``. June (daylight
    time): the close is known exactly at the test end, so the cut holds it and is admitted."""
    spec = _test_input_spec(env).model_copy(update={"as_of": "2027-02-01T00:00:00Z"})

    december = _ingested(tmp_path / "dec", ["2026-12-29", "2026-12-30", "2026-12-31"])
    test_end, holds_bar = "2027-01-01T00:00:00Z", "2027-01-01T01:00:00Z"
    assert _closes(december, test_end) == {"2026-12-29", "2026-12-30"}
    assert _closes(december, holds_bar) == {"2026-12-29", "2026-12-30", "2026-12-31"}
    folds = {"test_start": "2026-12-29", "test_last": "2026-12-31", "train_last": "2026-12-24"}
    # The cut at the test end is admitted but is missing the last test session's bar.
    at_end = _fold_db(env, _cut(tmp_path, december, test_end, "dec_end"), **folds)
    check_spec_availability(at_end, spec)
    # The cut that holds the bar is refused. (A later step flips this for a bounded cut.)
    with_bar = _fold_db(env, _cut(tmp_path, december, holds_bar, "dec_bar"), **folds)
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(with_bar, spec)
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END
    assert test_end in str(caught.value)

    june = _ingested(tmp_path / "jun", ["2026-06-26", "2026-06-29", "2026-06-30"])
    june_end = "2026-07-01T00:00:00Z"
    assert _closes(june, june_end) == {"2026-06-26", "2026-06-29", "2026-06-30"}
    folds = {"test_start": "2026-06-26", "test_last": "2026-06-30", "train_last": "2026-06-19"}
    check_spec_availability(_fold_db(env, _cut(tmp_path, june, june_end, "jun_end"), **folds), spec)
