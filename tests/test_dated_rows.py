"""Dated rows (ADR 0199): append-only corrections, derived closes, exact as-of views."""

from __future__ import annotations

import hashlib
import json

import pytest

from tessera_control.dated_rows import (
    CUT_MANIFEST,
    CUT_ROWS,
    CutSource,
    DatedRow,
    DatedRowError,
    DatedRowLog,
    LogTampered,
    NewObservation,
    cut_available_at,
    write_cut,
    write_log_export,
)

PAYLOAD = "a" * 64
KEY = ("e1", "close", "2026-01-02T21:00:00Z", "")


def _obs(value, known_at, *, entity="e1", field="close", retracted=False):
    return NewObservation(
        entity=entity,
        field=field,
        event_time="2026-01-02T21:00:00Z",
        known_at=known_at,
        source="local.files",
        payload_sha256=PAYLOAD,
        value=value,
        retracted=retracted,
    )


def _log(tmp_path):
    return DatedRowLog(tmp_path / "rows.jsonl")


def test_a_correction_appends_a_release_and_closes_the_old_row(tmp_path):
    log = _log(tmp_path)
    first = log.append([_obs(10.0, "2026-01-02T22:00:00Z")], recorded_at="2026-01-02T22:00:05Z")
    assert [r.release for r in first.appended] == [1]
    before = (tmp_path / "rows.jsonl").read_bytes()
    second = log.append([_obs(10.5, "2026-01-05T09:00:00Z")], recorded_at="2026-01-05T09:00:01Z")
    assert second.corrections == 1 and second.appended[0].release == 2
    # Never overwritten: the first line is byte-for-byte what it was.
    assert (tmp_path / "rows.jsonl").read_bytes().startswith(before)
    vintages = log.vintages()
    assert [(v.row.value, v.superseded_at) for v in vintages] == [
        (10.0, "2026-01-05T09:00:00Z"),
        (10.5, None),
    ]


def test_as_of_returns_exactly_what_was_knowable(tmp_path):
    log = _log(tmp_path)
    log.append([_obs(10.0, "2026-01-02T22:00:00Z")], recorded_at="2026-01-02T22:00:05Z")
    log.append([_obs(10.5, "2026-01-05T09:00:00Z")], recorded_at="2026-01-05T09:00:01Z")
    assert log.as_of("2026-01-02T21:59:59Z") == []
    early = log.as_of("2026-01-03T00:00:00Z")
    assert [v.row.value for v in early] == [10.0]
    # The later correction is not visible, not even as a closing time.
    assert early[0].superseded_at is None
    late = log.as_of("2026-01-05T09:00:00Z")
    assert [v.row.value for v in late] == [10.5]


def test_as_of_equals_the_answer_from_the_log_as_it_stood_then(tmp_path):
    log = _log(tmp_path)
    times = ["2026-01-02T22:00:00Z", "2026-01-03T22:00:00Z", "2026-01-04T22:00:00Z"]
    for index, known in enumerate(times):
        log.append(
            [_obs(float(index), known), _obs(index, known, entity=f"e{index + 2}")],
            recorded_at=known,
        )
    for cut in ["2026-01-02T22:00:00Z", "2026-01-03T23:00:00Z", "2026-01-09T00:00:00Z"]:
        replay = DatedRowLog(tmp_path / f"replay-{cut[:10]}.jsonl")
        for row in log.rows():
            if row.known_at <= cut:
                replay.append(
                    [_obs(row.value, row.known_at, entity=row.entity)], recorded_at=row.recorded_at
                )
        strip = [(v.row.key, v.row.value, v.superseded_at) for v in log.as_of(cut)]
        assert strip == [(v.row.key, v.row.value, v.superseded_at) for v in replay.as_of(cut)]


def test_unchanged_values_are_not_appended(tmp_path):
    log = _log(tmp_path)
    log.append([_obs(1, "2026-01-02T22:00:00Z")], recorded_at="2026-01-02T22:00:00Z")
    again = log.append([_obs(1.0, "2026-01-03T22:00:00Z")], recorded_at="2026-01-03T22:00:00Z")
    assert again.appended == [] and again.unchanged == 1
    assert len(log) == 1


def test_a_source_that_rewrites_history_in_place_is_restamped_and_reported(tmp_path):
    log = _log(tmp_path)
    log.append([_obs(1, "2026-01-02T22:00:00Z")], recorded_at="2026-01-02T22:00:00Z")
    # Same claimed known_at, different value: the vendor changed a past value silently.
    result = log.append([_obs(2, "2026-01-02T22:00:00Z")], recorded_at="2026-02-01T00:00:00Z")
    assert result.revised_in_place == [KEY]
    assert result.appended[0].known_at == "2026-02-01T00:00:00Z"
    assert [v.row.value for v in log.as_of("2026-01-31T00:00:00Z")] == [1]
    assert [v.row.value for v in log.as_of("2026-02-01T00:00:00Z")] == [2]


def test_late_arrivals_are_restamped_by_default_or_kept_on_request(tmp_path):
    log = _log(tmp_path)
    log.append([_obs(1, "2026-01-05T00:00:00Z")], recorded_at="2026-01-05T00:00:00Z")
    result = log.append([_obs(9, "2026-01-03T00:00:00Z")], recorded_at="2026-01-06T00:00:00Z")
    assert result.late_arrivals == [KEY]
    assert result.appended[0].known_at == "2026-01-06T00:00:00Z"
    kept = _log(tmp_path / "kept")
    kept.append([_obs(1, "2026-01-05T00:00:00Z")], recorded_at="2026-01-05T00:00:00Z")
    kept.append(
        [_obs(9, "2026-01-03T00:00:00Z")],
        recorded_at="2026-01-06T00:00:00Z",
        late_arrival="keep_source",
    )
    # Source time kept: a replay as of Jan 4 sees it, but a strict recorded_by replay does not.
    assert [v.row.value for v in kept.as_of("2026-01-04T00:00:00Z")] == [9]
    strict = kept.as_of("2026-01-04T00:00:00Z", recorded_by="2026-01-05T12:00:00Z")
    assert strict == []


def test_retractions_hide_a_key_and_are_kept_as_vintages(tmp_path):
    log = _log(tmp_path)
    log.append([_obs(1, "2026-01-02T00:00:00Z")], recorded_at="2026-01-02T00:00:00Z")
    log.append(
        [_obs(None, "2026-01-03T00:00:00Z", retracted=True)], recorded_at="2026-01-03T00:00:00Z"
    )
    assert log.as_of("2026-01-04T00:00:00Z") == []
    assert len(log.as_of("2026-01-04T00:00:00Z", include_retracted=True)) == 1
    assert [v.row.retracted for v in log.vintages()] == [False, True]


def test_the_contract_refuses_bad_rows(tmp_path):
    log = _log(tmp_path)
    with pytest.raises(DatedRowError, match="later than recorded_at"):
        log.append([_obs(1, "2026-01-03T00:00:00Z")], recorded_at="2026-01-02T00:00:00Z")
    with pytest.raises(DatedRowError, match="UTC time"):
        log.append([_obs(1, "2026-01-03 00:00:00")], recorded_at="2026-01-04T00:00:00Z")
    with pytest.raises(DatedRowError, match="finite"):
        log.append([_obs(float("nan"), "2026-01-03T00:00:00Z")], recorded_at="2026-01-04T00:00:00Z")
    # A bad row anywhere in the batch writes nothing.
    with pytest.raises(DatedRowError):
        log.append(
            [_obs(1, "2026-01-03T00:00:00Z"), _obs([1], "2026-01-03T00:00:00Z", entity="e9")],
            recorded_at="2026-01-04T00:00:00Z",
        )
    assert len(log) == 0 and not (tmp_path / "rows.jsonl").exists()
    log.append([_obs(1, "2026-01-03T00:00:00Z")], recorded_at="2026-01-04T00:00:00Z")
    with pytest.raises(DatedRowError, match="clock went back"):
        log.append([_obs(2, "2026-01-03T00:00:00Z")], recorded_at="2026-01-03T12:00:00Z")


def test_an_edited_or_dropped_line_is_detected_on_open(tmp_path):
    log = _log(tmp_path)
    log.append([_obs(1, "2026-01-02T00:00:00Z")], recorded_at="2026-01-02T00:00:00Z")
    log.append([_obs(2, "2026-01-03T00:00:00Z")], recorded_at="2026-01-03T00:00:00Z")
    path = tmp_path / "rows.jsonl"
    lines = path.read_text().splitlines()
    path.write_text(lines[0].replace('"value":1', '"value":5') + "\n" + lines[1] + "\n")
    with pytest.raises(LogTampered):
        DatedRowLog(path)
    path.write_text(lines[1] + "\n")
    with pytest.raises(LogTampered):
        DatedRowLog(path)
    path.write_text("\n".join(lines) + "\n")
    assert len(DatedRowLog(path)) == 2


def test_a_cut_is_available_at_its_as_of_and_admission_rederives_it(tmp_path):
    log = _log(tmp_path)
    log.append([_obs(1, "2026-01-02T00:00:00Z")], recorded_at="2026-01-02T00:00:00Z")
    log.append([_obs(2, "2026-01-05T00:00:00Z")], recorded_at="2026-01-05T00:00:00Z")
    source = CutSource("local.files", "synthetic", "retrieved")
    manifest = write_cut(log, tmp_path / "cut", as_of="2026-01-03T00:00:00Z", sources=[source])
    assert manifest["as_of"] == "2026-01-03T00:00:00Z" and manifest["row_count"] == 1
    assert manifest["log_head"] == log.head_digest
    assert manifest["sources"][0]["licence_label"] == "synthetic"
    rows = (tmp_path / "cut" / CUT_ROWS).read_bytes()
    raw_manifest = (tmp_path / "cut" / CUT_MANIFEST).read_bytes()
    assert cut_available_at(raw_manifest, rows) == "2026-01-03T00:00:00Z"
    assert json.loads(rows)["superseded_at"] is None
    # A tampered cut that smuggles in a later row is refused even with a fixed-up digest.
    later = log.vintages()[1].to_json()
    smuggled = rows + (json.dumps(later) + "\n").encode()
    forged = json.loads(raw_manifest) | {
        "rows_sha256": hashlib.sha256(smuggled).hexdigest(),
        "row_count": 2,
    }
    with pytest.raises(DatedRowError, match="known after its as_of"):
        cut_available_at(json.dumps(forged).encode(), smuggled)
    with pytest.raises(DatedRowError, match="digest"):
        cut_available_at(raw_manifest, smuggled)


def test_a_vintage_cut_carries_only_closings_knowable_at_its_as_of(tmp_path):
    log = _log(tmp_path)
    for value, known in [
        (1, "2026-01-02T00:00:00Z"),
        (2, "2026-01-04T00:00:00Z"),
        (3, "2026-01-06T00:00:00Z"),
    ]:
        log.append([_obs(value, known)], recorded_at=known)
    write_cut(log, tmp_path / "v", as_of="2026-01-05T00:00:00Z", mode="vintages")
    lines = [json.loads(x) for x in (tmp_path / "v" / CUT_ROWS).read_text().splitlines()]
    assert [(x["value"], x["superseded_at"]) for x in lines] == [
        (1, "2026-01-04T00:00:00Z"),
        (2, None),
    ]


def test_a_log_export_is_available_only_from_its_latest_time(tmp_path):
    log = _log(tmp_path)
    log.append([_obs(1, "2026-01-02T00:00:00Z")], recorded_at="2026-01-02T00:00:00Z")
    log.append([_obs(2, "2026-01-05T00:00:00.250000Z")], recorded_at="2026-01-05T00:00:01Z")
    manifest = write_log_export(log, tmp_path / "all")
    assert manifest["kind"] == "log" and "as_of" not in manifest
    available = cut_available_at(
        (tmp_path / "all" / CUT_MANIFEST).read_bytes(), (tmp_path / "all" / CUT_ROWS).read_bytes()
    )
    # A fractional time rounds up so availability is never early.
    assert available == "2026-01-05T00:00:01Z"


def test_rows_round_trip_and_reject_unknown_fields():
    row = DatedRow(
        entity="e",
        field="f",
        event_time="2026-01-01T00:00:00Z",
        known_at="2026-01-01T00:00:00Z",
        recorded_at="2026-01-01T00:00:00Z",
        release=1,
        source="local.files",
        payload_sha256=PAYLOAD,
        value="x",
        attributes=(("form", "10-K"),),
    )
    assert DatedRow.from_json(row.to_json()) == row
    with pytest.raises(DatedRowError, match="unexpected"):
        DatedRow.from_json(row.to_json() | {"extra": 1})
    with pytest.raises(DatedRowError, match="retraction"):
        DatedRow(**{**row.__dict__, "retracted": True})


def _append_many(path, entity, count):
    from datetime import UTC, datetime

    from tessera_control.dated_rows import DatedRowLog as Log
    from tessera_control.dated_rows import format_utc

    log = Log(path)
    for index in range(count):
        # A shared real clock: under the lock, recorded_at never goes back across writers.
        with log.locked():
            stamp = format_utc(datetime.now(UTC))
            log.append(
                [_obs(float(index), "2026-01-02T22:00:00Z", entity=entity)], recorded_at=stamp
            )


def test_two_processes_appending_one_log_keep_the_chain(tmp_path):
    # M-8: each writer reloads under the flock, so interleaved appends serialize.
    import multiprocessing

    context = multiprocessing.get_context("fork")
    path = tmp_path / "rows.jsonl"
    workers = [
        context.Process(target=_append_many, args=(path, entity, 25)) for entity in ("a1", "b1")
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
        assert worker.exitcode == 0
    log = DatedRowLog(path)  # verifies every line of the chain
    assert len(log) == 50
    assert {r.entity for r in log.rows()} == {"a1", "b1"}


def test_a_plan_made_before_another_append_is_refused(tmp_path):
    log = _log(tmp_path)
    log.append([_obs(1.0, "2026-01-02T22:00:00Z")], recorded_at="2026-01-02T22:00:01Z")
    stale = log.plan([_obs(2.0, "2026-01-03T22:00:00Z")], recorded_at="2026-01-03T22:00:01Z")
    other = DatedRowLog(tmp_path / "rows.jsonl")
    other.append([_obs(3.0, "2026-01-04T22:00:00Z")], recorded_at="2026-01-04T22:00:01Z")
    with pytest.raises(DatedRowError, match="plan again"):
        log.write(stale)
    assert len(DatedRowLog(tmp_path / "rows.jsonl")) == 2


def test_a_cut_needs_a_new_or_empty_directory(tmp_path):
    # L-3: stale files would be adopted with the snapshot.
    log = _log(tmp_path)
    log.append([_obs(1.0, "2026-01-02T22:00:00Z")], recorded_at="2026-01-02T22:00:01Z")
    (tmp_path / "empty").mkdir()
    write_cut(log, tmp_path / "empty", as_of="2026-01-03T00:00:00Z")
    (tmp_path / "used").mkdir()
    (tmp_path / "used" / "stale.csv").write_text("x")
    with pytest.raises(DatedRowError, match="new or empty"):
        write_cut(log, tmp_path / "used", as_of="2026-01-03T00:00:00Z")
    with pytest.raises(DatedRowError, match="new or empty"):
        write_log_export(log, tmp_path / "empty")
