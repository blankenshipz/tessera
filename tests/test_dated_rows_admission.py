"""Admission reads dated-rows snapshots (ADR 0199): per-row times, not one instant."""

from __future__ import annotations

import sqlite3

import pytest
from campaign_runner_harness import World
from test_campaign_code_receipts import _grants_to, _spec, _stage

from tessera_control.availability import (
    AVAILABLE_AT_REQUIRED,
    DATED_ROWS_INVALID,
    INPUT_NOT_YET_AVAILABLE,
    AvailabilityRefused,
    check_spec_availability,
    snapshot_available_at,
)
from tessera_control.campaign_models import parse_spec
from tessera_control.dated_rows import (
    CUT_MANIFEST,
    CUT_ROWS,
    DatedRowLog,
    NewObservation,
    write_cut,
    write_log_export,
)

STRICT = ("lookahead_reidentification",)


def _log(tmp_path):
    log = DatedRowLog(tmp_path / "log.jsonl")
    for day, value in [(2, 1.0), (5, 2.0), (9, 3.0)]:
        known = f"2026-01-0{day}T22:00:00Z"
        log.append(
            [
                NewObservation(
                    entity="e1",
                    field="close",
                    event_time="2026-01-02T21:00:00Z",
                    known_at=known,
                    source="local.files",
                    payload_sha256="b" * 64,
                    value=value,
                )
            ],
            recorded_at=known,
        )
    return log


def _files(directory):
    return {name: (directory / name).read_bytes() for name in (CUT_MANIFEST, CUT_ROWS)}


def _db(**snapshots):
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE snapshot_files (snapshot_id, relative_path, content)")
    for snapshot_id, files in snapshots.items():
        for path, content in files.items():
            connection.execute(
                "INSERT INTO snapshot_files VALUES (?, ?, ?)", (snapshot_id, path, content)
            )
    return connection


def _world(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    world = World(tmp_path)
    _grants_to(world)
    return world


def _spec_with(env, snapshot_id, **extra):
    stage = _stage(env)
    stage["inputs"][0]["snapshot_id"] = snapshot_id
    return parse_spec(_spec(env, stage) | extra)


def test_one_log_yields_a_cut_per_fold_each_admitted_only_from_its_as_of(tmp_path):
    log = _log(tmp_path)
    folds = {}
    for index, as_of in enumerate(["2026-01-03T00:00:00Z", "2026-01-06T00:00:00Z"]):
        write_cut(log, tmp_path / f"fold{index}", as_of=as_of)
        folds[f"fold{index}"] = _files(tmp_path / f"fold{index}")
    connection = _db(**folds)
    assert snapshot_available_at(connection, "fold0") == "2026-01-03T00:00:00Z"
    assert snapshot_available_at(connection, "fold1") == "2026-01-06T00:00:00Z"
    env = _world(tmp_path / "w").env
    check_spec_availability(connection, _spec_with(env, "fold0", as_of="2026-01-03T00:00:00Z"))
    # Strict modules accept a dated-rows snapshot: availability is derived, not undeclared.
    check_spec_availability(
        connection, _spec_with(env, "fold1", as_of="2026-01-06T00:00:00Z"), STRICT
    )
    with pytest.raises(AvailabilityRefused) as early:
        check_spec_availability(connection, _spec_with(env, "fold1", as_of="2026-01-05T23:00:00Z"))
    assert early.value.code == INPUT_NOT_YET_AVAILABLE


def test_a_full_log_export_is_refused_before_its_last_row(tmp_path):
    log = _log(tmp_path)
    write_log_export(log, tmp_path / "all")
    connection = _db(all=_files(tmp_path / "all"))
    assert snapshot_available_at(connection, "all") == "2026-01-09T22:00:00Z"
    env = _world(tmp_path / "w").env
    with pytest.raises(AvailabilityRefused) as refused:
        check_spec_availability(connection, _spec_with(env, "all", as_of="2026-01-06T00:00:00Z"))
    assert refused.value.code == INPUT_NOT_YET_AVAILABLE


def test_a_tampered_or_incomplete_dated_rows_snapshot_is_refused(tmp_path):
    log = _log(tmp_path)
    write_cut(log, tmp_path / "cut", as_of="2026-01-06T00:00:00Z")
    files = _files(tmp_path / "cut")
    connection = _db(
        edited={CUT_MANIFEST: files[CUT_MANIFEST], CUT_ROWS: files[CUT_ROWS].replace(b"2.0", b"9")},
        missing={CUT_MANIFEST: files[CUT_MANIFEST]},
    )
    env = _world(tmp_path / "w").env
    for snapshot_id in ("edited", "missing"):
        with pytest.raises(AvailabilityRefused) as refused:
            check_spec_availability(
                connection, _spec_with(env, snapshot_id, as_of="2026-02-01T00:00:00Z")
            )
        assert refused.value.code == DATED_ROWS_INVALID


def test_a_snapshot_without_dated_rows_is_read_exactly_as_before(tmp_path):
    connection = _db(
        plain={"dataset-manifest.json": b'{"available_at": "2026-01-04T00:00:00Z"}'},
        none={"other.txt": b"x"},
    )
    assert snapshot_available_at(connection, "plain") == "2026-01-04T00:00:00Z"
    assert snapshot_available_at(connection, "none") is None
    env = _world(tmp_path / "w").env
    with pytest.raises(AvailabilityRefused) as missing:
        check_spec_availability(
            connection, _spec_with(env, "none", as_of="2026-02-01T00:00:00Z"), STRICT
        )
    assert missing.value.code == AVAILABLE_AT_REQUIRED


def test_both_declarations_take_the_later_instant(tmp_path):
    log = _log(tmp_path)
    write_cut(log, tmp_path / "cut", as_of="2026-01-06T00:00:00Z")
    files = _files(tmp_path / "cut") | {
        "dataset-manifest.json": b'{"available_at": "2026-01-07T00:00:00Z"}'
    }
    assert snapshot_available_at(_db(both=files), "both") == "2026-01-07T00:00:00Z"


def test_submit_admits_a_cut_and_refuses_an_earlier_as_of(tmp_path):
    world = _world(tmp_path)
    env = world.env
    log = _log(tmp_path)
    write_cut(log, tmp_path / "cut", as_of="2026-01-06T00:00:00Z")
    for path, content in _files(tmp_path / "cut").items():
        env.execute(
            "INSERT INTO snapshot_files (snapshot_id, relative_path, content) VALUES (?, ?, ?)",
            env.snapshot_id,
            path,
            content,
        )
    spec = _spec(env, _stage(env))
    with pytest.raises(AvailabilityRefused) as refused:
        env.submit(spec=spec | {"as_of": "2026-01-05T00:00:00Z"})
    assert refused.value.code == INPUT_NOT_YET_AVAILABLE
    submitted = env.submit(spec=spec | {"as_of": "2026-01-06T00:00:00Z"})
    assert submitted["status"] == "submitted"


def test_a_chunked_dated_rows_snapshot_is_refused_in_every_mode(tmp_path):
    # L-2: a snapshot listing dated-rows files that are not both inline is refused.
    import json

    log = _log(tmp_path)
    write_cut(log, tmp_path / "cut", as_of="2026-01-06T00:00:00Z")
    files = _files(tmp_path / "cut")
    connection = _db(chunked={CUT_MANIFEST: files[CUT_MANIFEST]})
    connection.execute("CREATE TABLE source_snapshots (id, manifest_json)")
    entries = [{"relative_path": CUT_MANIFEST}, {"relative_path": CUT_ROWS}]
    connection.execute(
        "INSERT INTO source_snapshots VALUES ('chunked', ?)", (json.dumps({"entries": entries}),)
    )
    with pytest.raises(AvailabilityRefused) as refused:
        snapshot_available_at(connection, "chunked")
    assert refused.value.code == DATED_ROWS_INVALID
    assert "inline" in str(refused.value)
