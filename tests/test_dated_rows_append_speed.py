"""Minute-bar append speed, with the log format and hash chain unchanged.

The 166 s / 67k-row ingest was dominated by ``RawPayload.sha256`` re-hashing the whole
payload once per observation (quadratic), then by ``strptime`` and a full rescan of every
recorded row on each ``plan``, and by encoding each plan twice. The fixes are caches only;
this file pins the bytes the log writes to the digest the code produced before them.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from tessera_control import dated_rows
from tessera_control.connector_kit import RawPayload
from tessera_control.dated_rows import DatedRowError, DatedRowLog, NewObservation, format_utc

# sha256 of the file below as written by the code before the speed-up
GOLDEN_FILE_SHA256 = "25598d897be4c79d684be420251ab1c6a7181e1a5b5d7ec0e93ff6d891755396"
GOLDEN_HEAD = "656f85db7bed179e9320231f8488638fb58605e7ed9f533237a612d67bc5bb93"
T0 = datetime(2022, 7, 1, 8, 0, tzinfo=UTC)


def _batch(n: int, bump: int, known_shift: int) -> list[NewObservation]:
    observations = []
    for i in range(n):
        t = T0 + timedelta(minutes=i)
        for field in ("open", "close"):
            observations.append(
                NewObservation(
                    entity="TWTR",
                    field=field,
                    event_time=format_utc(t),
                    known_at=format_utc(t + timedelta(seconds=known_shift)),
                    source="hd",
                    payload_sha256="a" * 64,
                    value=float(i + bump),
                )
            )
    return observations


def test_the_log_bytes_and_hash_chain_are_unchanged(tmp_path):
    path = tmp_path / "rows.jsonl"
    log = DatedRowLog(path)
    log.append(_batch(3000, 0, 60), recorded_at="2026-11-27T00:00:00Z")  # new rows
    log.append(_batch(3000, 1, 120), recorded_at="2026-11-28T00:00:00Z")  # corrections
    log.append(_batch(1000, 1, 30), recorded_at="2026-11-29T00:00:00.5Z")  # late arrivals
    assert len(log) == 12000 and log.head_digest == GOLDEN_HEAD
    assert hashlib.sha256(path.read_bytes()).hexdigest() == GOLDEN_FILE_SHA256
    reopened = DatedRowLog(path)  # full re-verification of every line
    assert reopened.head_digest == GOLDEN_HEAD


def test_a_payload_is_hashed_once_and_stays_equal(monkeypatch):
    calls = []
    real = hashlib.sha256

    def counting(data=b""):
        calls.append(len(data))
        return real(data)

    payload = RawPayload("file:x", b"x" * 1_000_000, "2026-11-27T00:00:00Z")
    monkeypatch.setattr("tessera_control.connector_kit.hashlib.sha256", counting)
    digests = {payload.sha256 for _ in range(1000)}
    assert digests == {real(b"x" * 1_000_000).hexdigest()} and calls == [1_000_000]
    assert payload == RawPayload("file:x", b"x" * 1_000_000, "2026-11-27T00:00:00Z")
    with pytest.raises(AttributeError):
        payload.content = b"y"  # still frozen: the cached digest cannot go stale


def test_the_clock_check_uses_the_tracked_maximum_and_survives_reload(tmp_path):
    log = DatedRowLog(tmp_path / "rows.jsonl")
    log.append(_batch(2, 0, 60), recorded_at="2026-11-28T00:00:00Z")
    with pytest.raises(DatedRowError, match="clock went back"):
        log.plan(_batch(2, 5, 60), recorded_at="2026-11-27T00:00:00Z")
    log.reload()
    with pytest.raises(DatedRowError, match="clock went back"):
        log.plan(_batch(2, 5, 60), recorded_at="2026-11-27T00:00:00Z")
    fresh = DatedRowLog(tmp_path / "rows.jsonl")
    with pytest.raises(DatedRowError, match="clock went back"):
        fresh.plan(_batch(2, 5, 60), recorded_at="2026-11-27T00:00:00Z")
    assert fresh.plan(_batch(2, 5, 60), recorded_at="2026-11-28T00:00:00Z").appended


def test_encoding_is_reused_only_for_the_same_plan_and_state(tmp_path):
    log = DatedRowLog(tmp_path / "rows.jsonl")
    plan = log.plan(_batch(5, 0, 60), recorded_at="2026-11-27T00:00:00Z")
    first = log.encode(plan)
    assert log.encode(plan) == first
    lines, head = first
    lines.append("mutated by a caller")
    assert log.encode(plan) == (lines[:-1], head)  # callers get a copy
    plan.appended.pop()
    assert log.encode(plan)[1] != head  # a changed batch is encoded again
    other = log.plan(_batch(5, 0, 60), recorded_at="2026-11-27T00:00:00Z")
    log.write(other)
    with pytest.raises(DatedRowError):
        log.write(plan)  # a plan for the old head is still refused


def test_impossible_times_are_refused_every_time():
    for _ in range(3):
        with pytest.raises(DatedRowError, match="real UTC time"):
            dated_rows.parse_utc("2026-02-30T00:00:00Z", name="known_at")
    assert dated_rows.parse_utc("2026-02-28T00:00:00Z") == datetime(2026, 2, 28, tzinfo=UTC)
