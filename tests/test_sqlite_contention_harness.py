"""Contention harness and synthetic lab DB builder.

A tiny synthetic database and short windows keep this test well under a minute. In rollback
(``delete``) mode a held read snapshot must stall the writers. In WAL mode it must not.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))

import sqlite_contention  # noqa: E402
import synthetic_control_db  # noqa: E402

from tessera_control.migrations import LATEST_SCHEMA_VERSION  # noqa: E402


@pytest.fixture(scope="module")
def lab(tmp_path_factory) -> Path:
    state_dir = tmp_path_factory.mktemp("lab") / "syn"
    result = synthetic_control_db.build(state_dir, 0.004, batch_rows=1000, quiet=True)
    assert result["schema_version"] == LATEST_SCHEMA_VERSION
    assert result["events"] >= 1000
    assert not (state_dir / synthetic_control_db.IN_PROGRESS).exists()
    # Resumable: a second run keeps the existing rows and reaches the same target. A leftover
    # in-progress flag (an unclean stop) makes the resume run quick_check first.
    (state_dir / synthetic_control_db.IN_PROGRESS).write_text("x\n")
    again = synthetic_control_db.build(state_dir, 0.004, batch_rows=1000, quiet=True)
    assert again["events"] >= result["events"]
    assert not (state_dir / synthetic_control_db.IN_PROGRESS).exists()
    connection = sqlite3.connect(state_dir / "tessera.sqlite3")
    try:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        route = connection.execute(
            "SELECT json_extract(payload_json,'$.id') FROM events "
            "WHERE event_type='remote_execution.state' LIMIT 1"
        ).fetchone()[0]
        assert route.startswith("route_syn_")
        payload = json.loads(
            connection.execute(
                "SELECT payload_json FROM events WHERE event_type='remote_execution.state' LIMIT 1"
            ).fetchone()[0]
        )
        assert {"project_id", "task_id", "revision"} <= set(payload)
    finally:
        connection.close()
    return state_dir


DEFAULTS = {
    "--duration": "7",
    "--slow-offset": "1",
    "--slow-hold": "4",
    "--slow-period": "100",
    "--readers": "2",
    "--min-writer-overlap": "2",
}


def _run(state_dir: Path, mode: str, report: Path, **overrides: str) -> dict:
    options = DEFAULTS | {f"--{k.replace('_', '-')}": v for k, v in overrides.items()}
    argv = ["--state-dir", str(state_dir), "--journal-mode", mode, "--report", str(report)]
    for flag, value in options.items():
        argv += [flag, value]
    assert sqlite_contention.main(argv) == 0
    return json.loads(report.read_text())


def test_rollback_mode_stalls_writers_and_wal_does_not(lab: Path, tmp_path: Path) -> None:
    rollback = _run(lab, "delete", tmp_path / "delete.json")
    wal = _run(lab, "wal", tmp_path / "wal.json")

    for report, mode in ((rollback, "delete"), (wal, "wal")):
        assert report["journal_mode"] == mode
        assert report["scope"] == ["reader_vs_writer"] + (["wal_bounded"] if mode == "wal" else [])
        assert report["pass"] == all(v["pass"] for v in report["verdicts"].values())
        assert report["journal_mode_restored_to"] == "delete"
        assert set(report["actors"]) == {"runner", "heartbeat", "slow-read", "reader-0", "reader-1"}
        assert len(report["slow_read_windows"]) == 1
        for actor in report["actors"].values():
            assert actor["ok"] + actor["busy_attempts"] + actor["other_errors"] >= 1
            assert actor["exited_early"] is None
            assert {"wait_p50_s", "wait_p95_s", "wait_max_s"} <= set(actor)
        assert isinstance(report["pass"], bool)

    # Rollback journal: the 4 s read snapshot blocks every COMMIT, so the 2 s-bounded
    # heartbeat fails busy or a writer waits well past a second.
    summary = rollback["summary"]
    assert not rollback["pass"]
    assert (
        summary["writer_busy_attempts"] > 0 or summary["max_writer_wait_during_slow_read_s"] >= 1.0
    )

    # WAL: readers never block writers, and each writer really overlapped the held read.
    assert wal["summary"]["writer_busy_attempts"] == 0
    assert min(wal["summary"]["writer_ops_overlapping_slow_read"].values()) >= 2
    assert wal["summary"]["max_writer_wait_during_slow_read_s"] < 1.0
    assert wal["pass"]
    assert not (lab / "tessera.sqlite3-wal").exists()


def test_harness_refuses_unmarked_database(tmp_path: Path) -> None:
    database = tmp_path / "tessera.sqlite3"
    sqlite3.connect(database).close()
    with pytest.raises(SystemExit, match="marker"):
        sqlite_contention.main(
            ["--db", str(database), "--journal-mode", "wal", "--report", str(tmp_path / "r.json")]
        )


def test_no_writer_overlapping_the_slow_read_cannot_pass(lab: Path, tmp_path: Path) -> None:
    # Writers tick once at the start and then not again: nothing overlaps the held read.
    for mode in ("delete", "wal"):
        report = _run(
            lab,
            mode,
            tmp_path / f"{mode}.json",
            runner_interval="100",
            heartbeat_interval="100",
            duration="3",
            slow_offset="0.5",
            slow_hold="1.5",
            readers="1",
        )
        assert report["slow_read_windows"]
        assert report["summary"]["writer_ops_overlapping_slow_read"] == {
            "runner": 0,
            "heartbeat": 0,
        }
        assert report["pass"] is False
        assert any(
            "overlapping" in r for r in report["verdicts"]["reader_vs_writer"]["fail_reasons"]
        )


def test_a_dead_writer_fails_the_run(lab: Path, tmp_path: Path, monkeypatch) -> None:
    def crash(self) -> None:
        raise RuntimeError("heartbeat crashed")

    monkeypatch.setattr(sqlite_contention.Harness, "heartbeat", crash)
    report = _run(lab, "wal", tmp_path / "wal.json", duration="3", slow_offset="0.5", slow_hold="2")
    assert report["actors"]["heartbeat"]["exited_early"] == "RuntimeError: heartbeat crashed"
    assert report["actors"]["runner"]["exited_early"] is None
    assert report["pass"] is False
    assert any("exited early" in r for r in report["verdicts"]["reader_vs_writer"]["fail_reasons"])


def test_runner_hold_is_measured_as_writer_vs_writer(lab: Path, tmp_path: Path) -> None:
    # WAL removes reader-vs-writer waits, not a long write transaction: a 2 s runner hold
    # makes the 0.5 s-bounded heartbeat fail busy in WAL too.
    report = _run(
        lab,
        "wal",
        tmp_path / "hold.json",
        duration="4",
        slow_offset="100",
        runner_hold="2",
        runner_hold_period="1",
        heartbeat_interval="0.25",
        heartbeat_bound="0.5",
        readers="1",
    )
    assert report["scope"][:2] == ["reader_vs_writer", "writer_vs_writer"]
    hold = report["verdicts"]["writer_vs_writer"]
    assert (
        hold["runner_hold_windows"]
        and hold["runner_hold_windows"][0][1] - hold["runner_hold_windows"][0][0] >= 1.5
    )
    assert hold["heartbeat_attempts_during_hold"] >= 2
    assert hold["heartbeat_busy_attempts_during_hold"] >= 1
    assert hold["pass"] is False
    assert report["pass"] is False
    # The runner's own wait excludes its deliberate sleep.
    assert report["actors"]["runner"]["wait_max_s"] < 1.5
    assert not (lab / "tessera.sqlite3-wal").exists()


def test_runner_hold_busy_attempts_do_not_fail_reader_vs_writer(lab: Path, tmp_path: Path) -> None:
    # WAL with a held read at [0.5, 2.5] s and a runner hold from about 3 s: the heartbeat's
    # busy attempts during the hold fail writer_vs_writer only; reader_vs_writer still passes.
    report = _run(
        lab,
        "wal",
        tmp_path / "both.json",
        duration="5.5",
        slow_offset="0.5",
        slow_hold="2",
        runner_interval="0.5",
        runner_hold="2",
        runner_hold_period="3",
        heartbeat_interval="0.25",
        heartbeat_bound="0.5",
        readers="1",
    )
    assert report["scope"][:2] == ["reader_vs_writer", "writer_vs_writer"]
    hold = report["verdicts"]["writer_vs_writer"]
    assert hold["heartbeat_busy_attempts_during_hold"] >= 1
    assert hold["pass"] is False
    reader = report["verdicts"]["reader_vs_writer"]
    assert reader["writer_busy_attempts"] == 0
    assert min(reader["writer_ops_overlapping_slow_read"].values()) >= 2
    assert reader["pass"] is True, reader["fail_reasons"]
    assert report["actors"]["heartbeat"]["busy_attempts"] >= 1  # still visible per actor
    assert report["pass"] is False


def test_campaign_finish_and_wal_bound_are_measured(lab: Path, tmp_path: Path) -> None:
    finish = {
        "finish_period": "100",
        "finish_offset": "2",
        "finish_stages": "4",
        "finish_rows_per_stage": "50",
    }
    wal = _run(lab, "wal", tmp_path / "wal.json", **finish)
    assert wal["scope"] == ["reader_vs_writer", "campaign_finish", "wal_bounded"]
    done = wal["verdicts"]["campaign_finish"]
    assert done["finishes"] == 1 and done["rows_per_finish"] == 200
    assert done["pass"], done["fail_reasons"]
    bounded = wal["verdicts"]["wal_bounded"]
    assert bounded["pass"], bounded["fail_reasons"]
    assert bounded["samples"] > 0 and bounded["wal_max_bytes_sampled"] > 0
    # The harness switches through the offline switch, which leaves no sidecar files.
    assert [r["journal_mode_after"] for r in wal["switch_receipts"]] == ["wal", "delete"]
    assert all(r["clean"] for r in wal["switch_receipts"])
    assert wal["sidecars_after_restore"] == {}
    assert wal["journal_mode_restored_to"] == "delete"

    rollback = _run(lab, "delete", tmp_path / "delete.json", **finish)
    assert rollback["scope"] == ["reader_vs_writer", "campaign_finish"]
    assert rollback["verdicts"]["campaign_finish"]["finishes"] == 1
    assert rollback["sidecars_after_restore"] == {}


def test_wal_bound_fails_when_the_wal_exceeds_its_limit(lab: Path, tmp_path: Path) -> None:
    report = _run(lab, "wal", tmp_path / "wal.json", wal_max_bytes="1")
    assert report["verdicts"]["wal_bounded"]["pass"] is False
    assert "the WAL exceeded --wal-max-bytes" in report["verdicts"]["wal_bounded"]["fail_reasons"]
    assert report["pass"] is False
