"""Coverage by year, manifest conflicts and the archive's non-session refusal (S46).

Every archive is synthetic placeholder data written to ``tmp_path``.
"""

from __future__ import annotations

import hashlib
import json

import pytest
from tessera_trading_historicaldata import HistoricalDataArchiveConnector
from tessera_trading_historicaldata.hdnet import DAY_BY_DATE_COLUMNS, DAY_COLUMNS
from tessera_trading_historicaldata.status import YEAR_COUNTS, archive_status
from tessera_trading_historicaldata.status_surfaces import ArchiveStatusOut, YearOut

from tessera_control.connector_kit import RawCustody, ingest
from tessera_control.dated_rows import DatedRowLog

PRICE = "77.125"
# The week of Good Friday 2024 (03-29): four sessions, then Monday and Tuesday.
WEEK = ["2024-03-25", "2024-03-26", "2024-03-27", "2024-03-28", "2024-04-01", "2024-04-02"]


def _row(day, columns=DAY_COLUMNS, *, priced=True, event=False, symbol="ZZTA"):
    row = dict.fromkeys(columns, "")
    row["date"] = day
    if "symbol" in row:
        row["symbol"] = symbol
    if priced:
        row |= dict.fromkeys(("open", "high", "low", "close"), PRICE) | {"volume": "4321"}
    if event:
        row |= {"dividend": "0.4375", "dividend_type": "CD"}
    return row


def _file(*rows, columns=DAY_COLUMNS) -> bytes:
    rows = [_row(r, columns) if isinstance(r, str) else r for r in rows]
    lines = [",".join(columns)] + [",".join(row[c] for c in columns) for row in rows]
    return ("\r\n".join(lines) + "\r\n").encode()


def _entry(name, body) -> dict:
    return {"name": name, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}


def _write(tmp_path, files, folder="day_by_symbol", **declared):
    root = tmp_path / "archive"
    (root / folder).mkdir(parents=True, exist_ok=True)
    for name, body in files.items():
        (root / folder / name).write_bytes(body)
    manifest = {"files": [_entry(n, b) for n, b in files.items()], **declared}
    (root / folder / "manifest.json").write_text(json.dumps(manifest))
    return root


def _status(root) -> dict:
    """The status, after the route's response model has accepted it unchanged."""
    status = archive_status(root)
    assert ArchiveStatusOut.model_validate(status).model_dump() == status
    return status


def _years(status, dataset="day_by_symbol") -> dict:
    return status["coverage_by_year"]["datasets"][dataset]["years"]


def _picked(year, *keys):
    return tuple(year[k] for k in keys)


LIFECYCLE_KEYS = ("lifecycles", "listed_lifecycles", "delisted_lifecycles")
DECLARED_KEYS = (
    "missing_days",
    "declared_missing_days",
    "declared_and_missing",
    "declared_not_missing",
    "declared_not_observable",
    "missing_not_declared",
)


def test_the_year_model_names_every_count():
    assert set(YearOut.model_fields) == {"state", *YEAR_COUNTS}


def test_lifecycles_and_priced_rows_by_year(tmp_path):
    files = {
        "ZZTA_day.csv": _file("2023-12-28", "2023-12-29", "2024-01-02"),
        "ZZTA_day_delisted_2023-06-30.csv": _file("2023-06-28", "2023-06-29"),  # an earlier holder
        "ZZTB_day_delisted_2024-01-04.csv": _file("2024-01-02", "2024-01-03"),
    }
    status = _status(_write(tmp_path, files))
    years = _years(status)
    assert list(years) == ["2023", "2024"]
    assert _picked(years["2023"], *LIFECYCLE_KEYS, "priced_rows") == (2, 1, 1, 4)
    assert _picked(years["2024"], *LIFECYCLE_KEYS, "priced_rows") == (2, 1, 1, 3)
    assert all(y["missing_sessions"] == 0 and y["state"] == "ok" for y in years.values())
    assert status["state"] == "ok" and status["coverage_by_year"]["state"] == "ok"


def test_a_listed_copy_and_its_delisted_copy_are_one_delisted_lifecycle(tmp_path):
    files = {
        "ZZTA_day.csv": _file(*WEEK[:3]),
        "ZZTA_day_delisted_2024-04-03.csv": _file(*WEEK),
    }
    year = _years(_status(_write(tmp_path, files)))["2024"]
    assert _picked(year, *LIFECYCLE_KEYS, "priced_rows") == (1, 0, 1, 6)
    assert year["missing_sessions"] == 0


def test_missing_sessions_skip_holidays_and_span_whole_years(tmp_path):
    # Two of the week's sessions are gone; Good Friday and the weekend are not missing.
    files = {"ZZTA_day.csv": _file(WEEK[0], WEEK[3], WEEK[5])}
    year = _years(_status(_write(tmp_path / "a", files)))["2024"]
    assert _picked(year, "missing_sessions", "missing_days", "priced_rows") == (3, 3, 3)
    # A year inside the span with no row at all still shows its sessions as missing.
    files = {"ZZTA_day.csv": _file("2022-12-30", "2024-01-02")}
    years = _years(_status(_write(tmp_path / "b", files)))
    assert _picked(years["2023"], "lifecycles", "missing_sessions") == (0, 250)
    assert years["2022"]["missing_sessions"] == years["2024"]["missing_sessions"] == 0


def test_missing_sessions_are_compared_with_the_declared_days(tmp_path):
    files = {
        "ZZTA_day.csv": _file(*(WEEK[i] for i in (0, 3, 4, 5))),  # misses 26 and 27
        "ZZTB_day.csv": _file(*(WEEK[i] for i in (0, 2, 3, 4, 5))),  # misses 26
    }
    declared = [
        WEEK[1],  # missing
        WEEK[3],  # every lifecycle has it
        "2024-03-29",  # a holiday
        "2024-06-03",  # after every lifecycle's last row
    ]
    year = _years(_status(_write(tmp_path, files, trading_days_missing=declared)))["2024"]
    assert year["missing_sessions"] == 3
    assert _picked(year, *DECLARED_KEYS) == (2, 4, 1, 1, 2, 1)


def test_event_only_days_are_not_missing_sessions(tmp_path):
    rows = [WEEK[0], _row(WEEK[1], priced=False, event=True), *WEEK[3:]]
    files = {"ZZTA_day.csv": _file(*rows)}  # an event row on 26, nothing on 27
    root = _write(tmp_path, files, event_only_days=[WEEK[1], WEEK[2]])
    year = _years(_status(root))["2024"]
    assert _picked(year, "event_only_sessions", "missing_sessions") == (1, 1)
    assert _picked(year, "declared_event_only_days", "event_only_and_missing") == (2, 1)
    assert year["missing_not_declared"] == 0
    # A row with neither prices nor an event does not explain the day.
    files = {"ZZTA_day.csv": _file(WEEK[0], _row(WEEK[1], priced=False), *WEEK[2:])}
    year = _years(_status(_write(tmp_path / "blank", files)))["2024"]
    assert _picked(year, "event_only_sessions", "missing_sessions") == (0, 1)


def test_non_session_rows_are_counted(tmp_path):
    weekend = _row("2024-03-30", priced=False, event=True)
    files = {"ZZTA_day.csv": _file(*WEEK[:4], "2024-03-29", weekend, *WEEK[4:])}
    year = _years(_status(_write(tmp_path, files)))["2024"]
    assert _picked(year, "non_session_rows", "non_session_priced_rows") == (2, 1)
    assert _picked(year, "missing_sessions", "priced_rows") == (0, 7)


def test_cross_sections_count_rows_and_whole_missing_days(tmp_path):
    def section(day):
        rows = [_row(day, DAY_BY_DATE_COLUMNS, symbol=s) for s in ("ZZTA", "ZZTB")]
        return _file(*rows, columns=DAY_BY_DATE_COLUMNS)

    files = {f"{day}_day.csv": section(day) for day in (WEEK[0], WEEK[1], WEEK[3])}
    root = _write(tmp_path, files, "day_by_date", trading_days_missing=[WEEK[2]])
    status = _status(root)
    year = _years(status, "day_by_date")["2024"]
    assert _picked(year, *LIFECYCLE_KEYS) == (None, None, None)
    assert _picked(year, "priced_rows", "missing_sessions", "declared_and_missing") == (6, 1, 1)
    assert _years(status) == {}  # a collection's declared days are not applied to the other


def test_a_root_manifests_declared_days_apply_to_both_datasets(tmp_path):
    root = _write(tmp_path, {"ZZTA_day.csv": _file(WEEK[0], WEEK[2])})
    (root / "manifest.json").write_text(
        json.dumps({"files": [], "trading_days_missing": [WEEK[1]]})
    )
    status = _status(root)
    assert _years(status)["2024"]["declared_and_missing"] == 1
    assert _years(status, "day_by_date")["2024"]["declared_not_observable"] == 1


@pytest.mark.parametrize("day", ["2003-09-30", "2029-01-02"])
def test_a_year_the_calendar_does_not_cover_is_marked_not_guessed(tmp_path, day):
    files = {"ZZTA_day.csv": _file(*sorted([day, *WEEK]))}
    status = _status(_write(tmp_path, files))
    assert status["coverage_by_year"]["state"] == "calendar_out_of_range"
    years = _years(status)
    assert list(years) == sorted([day[:4], "2024"])  # the span does not reach the outside day
    outside = years[day[:4]]
    assert outside["state"] == "calendar_out_of_range"
    assert all(outside[key] is None for key in YEAR_COUNTS)
    assert _picked(years["2024"], "state", "priced_rows", "missing_sessions") == ("ok", 6, 0)


def test_a_declared_day_outside_the_calendar_marks_its_year(tmp_path):
    files = {"ZZTA_day.csv": _file(*WEEK)}
    status = _status(_write(tmp_path, files, trading_days_missing=["2031-01-02"]))
    assert _years(status)["2031"]["state"] == "calendar_out_of_range"
    assert _years(status)["2024"]["state"] == "ok"


@pytest.mark.parametrize("value", ["2024-03-26", [1], ["2024-02-30"], ["2024-03-26T00:00"], None])
def test_a_malformed_declared_list_is_reported_and_ignored(tmp_path, value):
    files = {"ZZTA_day.csv": _file(WEEK[0], WEEK[2])}
    status = _status(_write(tmp_path, files, trading_days_missing=value))
    assert status["coverage_by_year"]["declared_day_problems"] == [
        {
            "manifest": "day_by_symbol/manifest.json",
            "problem": "trading_days_missing is not a list of YYYY-MM-DD dates",
        }
    ]
    assert _picked(_years(status)["2024"], "declared_missing_days", "missing_days") == (0, 1)


def test_malformed_daily_files_are_counted_not_raised(tmp_path):
    files = {
        "ZZTA_day.csv": _file(*WEEK) + b"not-a-date,1\r\n",
        "ZZTB_day.csv": b"date,close\r\n2024-03-25,1\r\n",
        "ZZTC_day.csv": b"",
        "ZZTD_day.csv": b"date,open,high,low,close\n2024-03-25," + b"9" * 200_000 + b",1,1,1\n",
        "ZZTE_day.csv": b"\xff\xfe\x00",
        "ZZTF_day.csv": b"date,open,high,low,close\n2024-03-25,1\n",  # a short row: unpriced
    }
    root = _write(tmp_path, files)
    outside = tmp_path / "outside.csv"
    outside.write_bytes(_file("2010-01-04"))
    (root / "day_by_symbol" / "ZZTG_day.csv").symlink_to(outside)
    status = _status(root)
    audit = status["coverage_by_year"]["datasets"]["day_by_symbol"]
    assert _picked(audit, "files", "unusable_files", "undated_rows") == (6, 4, 1)
    assert list(audit["years"]) == ["2024"]  # the symlink was never read
    assert _picked(audit["years"]["2024"], "lifecycles", "priced_rows") == (2, 6)


def test_no_symbol_or_row_content_reaches_the_new_keys(tmp_path):
    rows = [WEEK[0], _row(WEEK[1], event=True), WEEK[3], "2024-03-30"]
    status = _status(_write(tmp_path, {"ZZTA_day.csv": _file(*rows)}))
    text = json.dumps(status["coverage_by_year"])
    assert not any(cell in text for cell in ("ZZT", PRICE, "4321", "0.4375", str(tmp_path)))
    assert status["manifest_conflicts"] == []


# -- manifest conflicts ----------------------------------------------------------------------


def _with_root_manifest(tmp_path, *entries):
    root = _write(tmp_path, {"ZZTA_day.csv": _file(*WEEK)})
    (root / "manifest.json").write_text(json.dumps({"files": list(entries)}))
    return root


def test_two_manifests_that_disagree_are_a_conflict(tmp_path):
    path, body = "day_by_symbol/ZZTA_day.csv", _file(*WEEK)
    wrong = _entry(path, b"another delivery")
    status = _status(_with_root_manifest(tmp_path, wrong))
    right = _entry(path, body)
    assert status["state"] == "mismatch"
    (conflict,) = status["manifest_conflicts"]
    assert conflict["path"] == path
    assert sorted(conflict["listings"], key=lambda item: item["manifest"]) == [
        {
            "manifest": "day_by_symbol/manifest.json",
            "sha256": right["sha256"],
            "bytes": right["bytes"],
        },
        {"manifest": "manifest.json", "sha256": wrong["sha256"], "bytes": wrong["bytes"]},
    ]


def test_a_conflict_is_reported_even_when_the_first_listing_verifies(tmp_path):
    """The case the per-file check hides: the first ok listing wins and no file is listed."""
    body = _file(*WEEK)
    good = _entry("ZZTA_day.csv", body)
    root = _write(tmp_path, {"ZZTA_day.csv": body})
    manifest = root / "day_by_symbol" / "manifest.json"
    manifest.write_text(json.dumps({"files": [good, good | {"sha256": "0" * 64}]}))
    status = _status(root)
    assert status["files"] == [] and status["counts"]["ok"] == 1
    assert len(status["manifest_conflicts"]) == 1 and status["state"] == "mismatch"


def test_identical_listings_are_not_a_conflict(tmp_path):
    same = _entry("day_by_symbol/ZZTA_day.csv", _file(*WEEK))
    status = _status(_with_root_manifest(tmp_path, same, same))
    assert status["manifest_conflicts"] == [] and status["state"] == "ok"


def test_the_conflict_list_is_capped_and_flagged(tmp_path):
    entries = [
        {"name": f"ZZT{i}_day.csv", "bytes": size, "sha256": "0" * 64}
        for i in range(3)
        for size in (1, 2)
    ]
    status = archive_status(_with_root_manifest(tmp_path, *entries), max_listed=2)
    assert len(status["manifest_conflicts"]) == 2 and status["manifest_conflicts_truncated"]


# -- archive ingest --------------------------------------------------------------------------


def _ingest(root, tmp_path, path, **request):
    log = DatedRowLog(tmp_path / "log.jsonl")
    report = ingest(
        HistoricalDataArchiveConnector(local_root=root),
        {"paths": [path], **request},
        log=log,
        custody=RawCustody(tmp_path / "raw"),
        clock=lambda: "2026-11-25T12:00:00Z",
    )
    return report, list(log.rows())


@pytest.mark.parametrize(
    ("day", "message"),
    [
        ("2024-03-30", "not an exchange session"),  # Saturday
        ("2024-03-29", "not an exchange session"),  # Good Friday
        ("2025-01-09", "not an exchange session"),  # a special closure
        ("2029-01-02", "outside the exchange calendar"),
    ],
)
def test_the_archive_refuses_a_priced_non_session_row(tmp_path, day, message):
    root = _write(tmp_path, {"ZZTA_day.csv": _file(*sorted([*WEEK, day]))})
    report, rows = _ingest(root, tmp_path, "day_by_symbol/ZZTA_day.csv")
    assert report.status != "appended" and message in report.error and rows == []


def test_the_refusal_covers_the_whole_file_whatever_the_window(tmp_path):
    root = _write(tmp_path, {"ZZTA_day.csv": _file(*WEEK[:4], "2024-03-29", *WEEK[4:])})
    window = {"start": WEEK[0], "end": WEEK[1]}
    report, rows = _ingest(root, tmp_path, "day_by_symbol/ZZTA_day.csv", window=window)
    assert "not an exchange session" in report.error and rows == []


def test_the_archive_refuses_a_priced_non_session_cross_section(tmp_path):
    body = _file(_row("2024-03-29", DAY_BY_DATE_COLUMNS), columns=DAY_BY_DATE_COLUMNS)
    root = _write(tmp_path, {"2024-03-29_day.csv": body}, "day_by_date")
    report, rows = _ingest(root, tmp_path, "day_by_date/2024-03-29_day.csv")
    assert "not an exchange session" in report.error and rows == []


def test_sessions_and_unpriced_event_rows_are_ingested(tmp_path):
    event = _row("2024-03-30", priced=False, event=True)
    early_close = "2024-07-03"
    files = {"ZZTA_day.csv": _file(*WEEK[:4], event, *WEEK[4:], early_close)}
    report, rows = _ingest(_write(tmp_path, files), tmp_path, "day_by_symbol/ZZTA_day.csv")
    assert report.status == "appended", report.error
    assert {r.event_time[:10] for r in rows if r.field == "close"} == {*WEEK, early_close}
    assert [r.value for r in rows if r.event_time[:10] == "2024-03-30" and r.field == "dividend"]
