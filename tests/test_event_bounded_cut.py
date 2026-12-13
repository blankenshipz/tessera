"""Event-bounded dated-rows cuts: an event-date upper bound separate from ``as_of``.

A cut's ``as_of`` bounds knowledge time; ``event_bound`` bounds the rows' event dates, so
``as_of`` can sit after a settlement tail without admitting rows dated after the bound.
Synthetic placeholder entities, dates and values only.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from tessera_control.dated_rows import (
    CUT_MANIFEST,
    CUT_ROWS,
    CutSource,
    DatedRowError,
    DatedRowLog,
    NewObservation,
    cut_available_at,
    cut_event_coverage,
    write_cut,
)

PAYLOAD = "b" * 64
SOURCE = CutSource("local.files", "synthetic", "retrieved")


def _obs(event_time, known_at, value, *, field="close"):
    return NewObservation(
        entity="SYNA",
        field=field,
        event_time=event_time,
        known_at=known_at,
        source="local.files",
        payload_sha256=PAYLOAD,
        value=value,
    )


def _log(tmp_path, observations):
    log = DatedRowLog(tmp_path / "rows.jsonl")
    log.append(observations, recorded_at="2027-06-01T00:00:00Z")
    return log


def _closes(tmp_path):
    return _log(
        tmp_path,
        [
            _obs("2026-12-30T21:00:00Z", "2026-12-31T01:00:00Z", 1.0),
            _obs("2026-12-31T21:00:00Z", "2027-01-01T01:00:00Z", 2.0),
            _obs("2027-01-04T21:00:00Z", "2027-01-05T01:00:00Z", 3.0),
        ],
    )


def _read(directory):
    return (directory / CUT_MANIFEST).read_bytes(), (directory / CUT_ROWS).read_bytes()


def _event_times(rows):
    return [json.loads(line)["event_time"] for line in rows.splitlines()]


def test_rows_after_the_event_bound_are_excluded_whatever_as_of(tmp_path):
    log = _closes(tmp_path)
    for index, as_of in enumerate(("2027-01-02T00:00:00Z", "2027-06-01T00:00:00Z")):
        out = tmp_path / f"cut{index}"
        write_cut(log, out, as_of=as_of, event_bound="2026-12-31")
        manifest, rows = _read(out)
        assert _event_times(rows) == ["2026-12-30T21:00:00Z", "2026-12-31T21:00:00Z"]
        assert cut_available_at(manifest, rows) == as_of
    # An instant bound is inclusive at the instant.
    write_cut(
        log, tmp_path / "instant", as_of="2027-06-01T00:00:00Z", event_bound="2026-12-31T21:00:00Z"
    )
    assert _event_times(_read(tmp_path / "instant")[1])[-1] == "2026-12-31T21:00:00Z"
    # as_of still bounds knowledge time inside the bound.
    write_cut(log, tmp_path / "early", as_of="2027-01-01T00:00:00Z", event_bound="2026-12-31")
    assert _event_times(_read(tmp_path / "early")[1]) == ["2026-12-30T21:00:00Z"]


def test_split_event_inside_the_test_window_is_present_when_as_of_covers_its_settle_lag(tmp_path):
    log = _log(
        tmp_path,
        [
            # A split dated inside the window, settled 90 days later.
            _obs("2026-12-15T21:00:00Z", "2027-03-16T01:00:00Z", 2.0, field="split"),
            # A split dated after the window, already known: must stay out.
            _obs("2027-01-10T21:00:00Z", "2027-01-11T01:00:00Z", 3.0, field="split"),
        ],
    )
    write_cut(log, tmp_path / "short", as_of="2027-01-01T00:00:00Z", event_bound="2026-12-31")
    assert _event_times(_read(tmp_path / "short")[1]) == []
    write_cut(log, tmp_path / "settled", as_of="2027-03-17T00:00:00Z", event_bound="2026-12-31")
    manifest, rows = _read(tmp_path / "settled")
    assert _event_times(rows) == ["2026-12-15T21:00:00Z"]
    assert cut_available_at(manifest, rows) == "2027-03-17T00:00:00Z"


def test_cut_records_row_date_coverage(tmp_path):
    log = _closes(tmp_path)
    manifest = write_cut(
        log,
        tmp_path / "cut",
        as_of="2027-06-01T00:00:00Z",
        event_bound="2026-12-31",
        sources=[SOURCE],
    )
    window = {"first": "2026-12-30T21:00:00Z", "last": "2026-12-31T21:00:00Z", "rows": 2}
    assert manifest["event_bound"] == "2026-12-31"
    assert manifest["row_date_coverage"] == window | {"by_source": {"local.files": window}}
    raw, rows = _read(tmp_path / "cut")
    assert cut_event_coverage(raw) == ("2026-12-31", manifest["row_date_coverage"])
    # Without sources there is no per-source breakdown; an empty cut covers nothing.
    empty = write_cut(
        log, tmp_path / "empty", as_of="2027-06-01T00:00:00Z", event_bound="2020-01-01"
    )
    assert empty["row_date_coverage"] == {"first": None, "last": None, "rows": 0}
    assert cut_available_at(*_read(tmp_path / "empty")) == "2027-06-01T00:00:00Z"
    # A coverage claim that does not match the rows is refused, even with the digest intact.
    forged = json.loads(raw)
    forged["row_date_coverage"]["last"] = "2026-12-30T21:00:00Z"
    with pytest.raises(DatedRowError, match="row_date_coverage does not match"):
        cut_available_at(json.dumps(forged).encode(), rows)
    # A row smuggled past the bound is refused even with digest and count fixed up.
    later = log.as_of("2027-06-01T00:00:00Z")[-1].to_json()
    smuggled = rows + (json.dumps(later) + "\n").encode()
    forged = json.loads(raw) | {
        "rows_sha256": hashlib.sha256(smuggled).hexdigest(),
        "row_count": 3,
    }
    with pytest.raises(DatedRowError, match="dated after its event_bound"):
        cut_available_at(json.dumps(forged).encode(), smuggled)


@pytest.mark.parametrize(
    "bound",
    ["2026-13-01", "2026-12-31T25:00:00Z", "2026-12-31T21:00:00.5Z", "31/12/2026", "", 20261231],
)
def test_a_malformed_event_bound_is_refused(tmp_path, bound):
    log = _closes(tmp_path)
    with pytest.raises(DatedRowError, match="event_bound"):
        write_cut(log, tmp_path / "cut", as_of="2027-06-01T00:00:00Z", event_bound=bound)
    assert not (tmp_path / "cut").exists()
    write_cut(log, tmp_path / "good", as_of="2027-06-01T00:00:00Z", event_bound="2026-12-31")
    raw, rows = _read(tmp_path / "good")
    forged = json.loads(raw) | {"event_bound": bound}
    with pytest.raises(DatedRowError):
        cut_event_coverage(json.dumps(forged).encode())
    with pytest.raises(DatedRowError):
        cut_available_at(json.dumps(forged).encode(), rows)
    for broken in (
        {k: v for k, v in json.loads(raw).items() if k != "row_date_coverage"},
        json.loads(raw) | {"row_date_coverage": {"first": None, "last": None, "rows": -1}},
        json.loads(raw) | {"row_date_coverage": {"rows": 2}},
    ):
        with pytest.raises(DatedRowError):
            cut_event_coverage(json.dumps(broken).encode())


def test_a_cut_without_a_bound_keeps_its_manifest_and_rows(tmp_path):
    log = _closes(tmp_path)
    plain = write_cut(log, tmp_path / "plain", as_of="2027-01-02T00:00:00Z", sources=[SOURCE])
    assert "event_bound" not in plain and "row_date_coverage" not in plain
    raw, rows = _read(tmp_path / "plain")
    assert cut_event_coverage(raw) is None
    # A bound that excludes nothing changes only the two new manifest keys, never the rows.
    bounded = write_cut(
        log,
        tmp_path / "bounded",
        as_of="2027-01-02T00:00:00Z",
        sources=[SOURCE],
        event_bound="2027-12-31",
    )
    assert _read(tmp_path / "bounded")[1] == rows
    assert {
        k: v for k, v in bounded.items() if k not in ("event_bound", "row_date_coverage")
    } == plain
    assert set(plain) == {
        "version",
        "kind",
        "mode",
        "rows_path",
        "rows_sha256",
        "row_count",
        "known_through",
        "log_head",
        "log_entries",
        "sources",
        "licence_verification",
        "as_of",
    }
    canonical = json.dumps(plain, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    assert raw == (canonical + "\n").encode()
