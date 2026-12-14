"""Connector kit (ADR 0199): custody first, kit-stamped times, atomic halts, diffs."""

from __future__ import annotations

from importlib.metadata import EntryPoint

import pytest

from tessera_control import connector_kit
from tessera_control.connector_fixture import LocalFileConnector, parse_cell
from tessera_control.connector_kit import (
    Connector,
    ConnectorError,
    Observation,
    RawCustody,
    RawPayload,
    discover_connectors,
    ingest,
    provenance_of,
)
from tessera_control.dated_rows import DatedRowLog

HEADER = "entity,field,event_time,value\n"


class Clock:
    """A deterministic clock that ticks one second per read."""

    def __init__(self, start="2026-01-05T12:00:00Z"):
        from datetime import datetime, timedelta

        self._now = datetime.strptime(start, "%Y-%m-%dT%H:%M:%SZ")
        self._step = timedelta(seconds=1)

    def __call__(self) -> str:
        value = self._now.strftime("%Y-%m-%dT%H:%M:%SZ")
        self._now += self._step
        return value

    def jump(self, days):
        from datetime import timedelta

        self._now += timedelta(days=days)


def _setup(tmp_path, rows, *, name="day.csv", **options):
    data = tmp_path / "files"
    data.mkdir(exist_ok=True)
    (data / name).write_text(HEADER + rows)
    connector = LocalFileConnector(data, licence_label="synthetic", **options)
    return connector, DatedRowLog(tmp_path / "log.jsonl"), RawCustody(tmp_path / "custody")


def test_ingest_keeps_raw_bytes_stamps_download_time_and_appends(tmp_path):
    connector, log, custody = _setup(tmp_path, "s1,close,2026-01-02T21:00:00Z,10.5\n")
    clock = Clock()
    report = ingest(connector, {"paths": ["day.csv"]}, log=log, custody=custody, clock=clock)
    assert report.status == "appended" and report.appended == 1
    payload = report.payloads[0]
    assert custody.read(payload["sha256"]).decode().endswith("10.5\n")
    assert custody.index()[0]["retrieved_at"] == payload["retrieved_at"]
    [row] = list(log.rows())
    assert row.known_at == payload["retrieved_at"] and row.payload_sha256 == payload["sha256"]
    assert row.source == "local.files" and row.value == 10.5
    journal = custody.ingests()[-1]
    assert journal["status"] == "appended"
    assert journal["connector"]["licence_label"] == "synthetic"
    assert journal["log_head"] == log.head_digest


def test_a_rerun_with_the_same_data_appends_nothing(tmp_path):
    connector, log, custody = _setup(tmp_path, "s1,close,2026-01-02T21:00:00Z,10.5\n")
    clock = Clock()
    ingest(connector, {"paths": ["day.csv"]}, log=log, custody=custody, clock=clock)
    again = ingest(connector, {"paths": ["day.csv"]}, log=log, custody=custody, clock=clock)
    assert again.status == "unchanged" and again.unchanged == 1 and len(log) == 1


def test_a_changed_past_value_becomes_a_correction_known_at_its_download(tmp_path):
    connector, log, custody = _setup(tmp_path, "s1,close,2026-01-02T21:00:00Z,10.5\n")
    clock = Clock()
    first = ingest(connector, {"paths": ["day.csv"]}, log=log, custody=custody, clock=clock)
    clock.jump(7)
    (tmp_path / "files" / "day.csv").write_text(HEADER + "s1,close,2026-01-02T21:00:00Z,10.75\n")
    second = ingest(connector, {"paths": ["day.csv"]}, log=log, custody=custody, clock=clock)
    assert second.corrections == 1
    old, new = log.vintages()
    assert old.row.value == 10.5 and new.row.value == 10.75
    assert old.superseded_at == new.row.known_at == second.payloads[0]["retrieved_at"]
    assert [v.row.value for v in log.as_of(first.finished_at)] == [10.5]


def test_bad_data_halts_the_whole_ingest_with_no_rows(tmp_path):
    rows = "s1,close,2026-01-02T21:00:00Z,1\ns2,close,not-a-time,2\n"
    connector, log, custody = _setup(tmp_path, rows)
    report = ingest(connector, {"paths": ["day.csv"]}, log=log, custody=custody, clock=Clock())
    assert report.status == "halted" and "halted_no_rows_written" in report.incidents
    assert "UTC time" in report.error
    assert len(log) == 0
    # Custody still has the bytes so the failure can be inspected.
    assert len(custody.index()) == 1 and custody.ingests()[-1]["status"] == "halted"


def test_full_file_diffs_report_missing_keys_and_revision_incidents(tmp_path):
    rows = "".join(f"s{i},close,2026-01-02T21:00:00Z,{i}\n" for i in range(10))
    connector, log, custody = _setup(tmp_path, rows)
    clock = Clock()
    ingest(connector, {"paths": ["day.csv"]}, log=log, custody=custody, clock=clock)
    revised = "".join(f"s{i},close,2026-01-02T21:00:00Z,{i + (i < 3)}\n" for i in range(9))
    (tmp_path / "files" / "day.csv").write_text(HEADER + revised)
    report = ingest(
        connector,
        {"paths": ["day.csv"]},
        log=log,
        custody=custody,
        clock=clock,
        full_file=True,
        revision_incident_threshold=0.2,
    )
    assert report.missing == 1 and report.corrections == 3
    assert report.revision_share == pytest.approx(0.3)
    assert "keys_missing_from_full_file" in report.incidents
    assert "revision_share_above_threshold" in report.incidents
    # A vanished key is reported, not deleted or retracted.
    assert len(log.as_of(clock())) == 10


def test_source_basis_uses_the_source_time_and_refuses_one_from_the_future(tmp_path):
    connector, log, custody = _setup(
        tmp_path, "", known_at_basis="source", connector_id="local.filed"
    )
    path = tmp_path / "files" / "day.csv"
    path.write_text(
        "entity,field,event_time,value,known_at\ns1,eps,2025-12-31T00:00:00Z,1.2,"
        "2026-01-04T23:59:59Z\n"
    )
    report = ingest(connector, {"paths": ["day.csv"]}, log=log, custody=custody, clock=Clock())
    assert report.status == "appended"
    assert next(log.rows()).known_at == "2026-01-04T23:59:59Z"
    path.write_text(
        "entity,field,event_time,value,known_at\ns2,eps,2025-12-31T00:00:00Z,1.2,"
        "2027-01-01T00:00:00Z\n"
    )
    late = ingest(connector, {"paths": ["day.csv"]}, log=log, custody=custody, clock=Clock())
    assert late.status == "halted" and "after the payload was downloaded" in late.error


class _Backdating(Connector):
    connector_id = "tests.backdating"

    def fetch(self, request, context):
        yield RawPayload("mem:x", b"x", "2000-01-01T00:00:00Z")

    def normalize(self, payload):
        return [Observation("e", "f", "2000-01-01T00:00:00Z", 1)]


class _Secretive(_Backdating):
    connector_id = "tests.secretive"

    def public_config(self):
        return {"api_key": "nope"}


def test_the_kit_refuses_backdated_downloads_and_secret_config(tmp_path):
    log, custody = DatedRowLog(tmp_path / "l.jsonl"), RawCustody(tmp_path / "c")
    report = ingest(_Backdating(), {}, log=log, custody=custody, clock=Clock())
    assert report.status == "halted" and "kit clock" in report.error
    with pytest.raises(ConnectorError, match="looks like a secret"):
        provenance_of(_Secretive())


def test_the_fixture_reads_only_under_its_root(tmp_path):
    connector, log, custody = _setup(tmp_path, "s1,close,2026-01-02T21:00:00Z,1\n")
    (tmp_path / "outside.csv").write_text(HEADER)
    report = ingest(
        connector, {"paths": ["../outside.csv"]}, log=log, custody=custody, clock=Clock()
    )
    assert report.status == "halted" and "not a file under" in report.error
    assert [parse_cell(x) for x in ["", "3", "3.5", "abc", "nan"]] == [None, 3, 3.5, "abc", "nan"]


def test_discovery_lists_broken_entry_points_without_failing(monkeypatch):
    good = EntryPoint("fixture", "tessera_control.connector_fixture:LocalFileConnector", "g")
    broken = EntryPoint("broken", "tessera_control.no_such_module:Thing", "g")
    monkeypatch.setattr(connector_kit, "_entry_points", lambda group: [good, broken])
    found = {item.name: item for item in discover_connectors()}
    assert found["fixture"].connector is LocalFileConnector
    assert found["broken"].connector is None and found["broken"].error
    monkeypatch.undo()
    # Nothing is registered by default in a plain tessera-control install.
    assert all(item.name != "fixture" for item in discover_connectors())


def test_the_journal_records_a_started_entry_before_rows_are_written(tmp_path):
    # L-7: a crash between the log append and the report leaves a visible started entry.
    from tessera_control.connector_kit import INGEST_JOURNAL, interrupted_ingests

    connector, log, custody = _setup(tmp_path, "s1,close,2026-01-02T21:00:00Z,10.5\n")
    real = custody._journal

    def crash_on_finish(name, entry):
        if name == INGEST_JOURNAL and entry.get("event") == "finished":
            raise KeyboardInterrupt("process killed")
        real(name, entry)

    custody._journal = crash_on_finish
    with pytest.raises(KeyboardInterrupt):
        ingest(connector, {"paths": ["day.csv"]}, log=log, custody=custody, clock=Clock())
    [started] = custody.journal()
    assert started["event"] == "started" and started["rows"] == 1
    assert custody.ingests() == []
    [lost] = interrupted_ingests(custody, DatedRowLog(tmp_path / "log.jsonl"))
    assert lost["rows_written"] is True and lost["ingest_id"] == started["ingest_id"]
    custody._journal = real
    report = ingest(connector, {"paths": ["day.csv"]}, log=log, custody=custody, clock=Clock())
    assert report.status == "unchanged"
    assert [e["event"] for e in custody.journal()] == ["started", "finished"]
