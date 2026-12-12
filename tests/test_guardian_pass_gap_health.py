from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tessera_control.api import create_app
from tessera_control.guardian_health import CONFIG_FILE, alerts, guardian_status
from tessera_control.store import initialize_state

NOW = 1_000_000.0


def _configure(state: Path, health: Path, max_age: float = 120) -> None:
    (state / CONFIG_FILE).write_text(json.dumps({"path": str(health), "max_age_seconds": max_age}))


def _doc(**over):
    doc = {
        "schema": "tessera.service-health.v1",
        "name": "salad-guardian",
        "state": "running",
        "last_loop_at": NOW - 5,
        "loops": 9,
        "consecutive_errors": 0,
        "guardian_passes": {
            "max_pass_gap_seconds": 7.5,
            "last_pass_gap_seconds": 2.0,
            "admitted_pass_gap_seconds": 30.0,
            "passes_over_gap": 0,
            "frame_ticks_over_bound": 0,
            "open_frames": 2,
        },
    }
    doc.update(over)
    return doc


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    initialize_state(path)
    return path


def _write(tmp_path: Path, doc) -> Path:
    path = tmp_path / "guardian.json"
    path.write_text(doc if isinstance(doc, str) else json.dumps(doc))
    return path


def test_present_fresh_file_reports_gap_and_open_frames(state, tmp_path):
    _configure(state, _write(tmp_path, _doc()))
    report = guardian_status(state, now=lambda: NOW)
    assert report["status"] == "healthy"
    assert report["max_pass_gap_seconds"] == 7.5
    assert report["open_frames"] == 2
    assert report["passes_over_gap"] == 0
    assert report["age_seconds"] == 5.0
    assert alerts(report) == []


def test_over_gap_and_missing_metrics_raise_warnings(state, tmp_path):
    over = _doc()
    over["guardian_passes"]["passes_over_gap"] = 3
    _configure(state, _write(tmp_path, over))
    codes = [a["code"] for a in alerts(guardian_status(state, now=lambda: NOW))]
    assert codes == ["guardian_pass_gap_over_admitted"]
    bare = _doc()
    del bare["guardian_passes"]
    _configure(state, _write(tmp_path, bare))
    report = guardian_status(state, now=lambda: NOW)
    assert report["status"] == "healthy" and report["open_frames"] is None
    assert [a["code"] for a in alerts(report)] == ["guardian_pass_metrics_missing"]


def test_stale_and_not_running_are_not_healthy(state, tmp_path):
    _configure(state, _write(tmp_path, _doc()), max_age=10)
    report = guardian_status(state, now=lambda: NOW + 100)
    assert report["status"] == "stale"
    assert alerts(report)[0]["severity"] == "critical"
    _configure(state, _write(tmp_path, _doc(state="stopped")))
    assert guardian_status(state, now=lambda: NOW)["status"] == "not_running"


def test_missing_unreadable_and_malformed_fail_closed(state, tmp_path):
    _configure(state, tmp_path / "absent.json")
    report = guardian_status(state, now=lambda: NOW)
    assert report["status"] == "missing"
    assert alerts(report)[0]["code"] == "guardian_health_unavailable"
    for body in (
        "{not json",
        "[]",
        json.dumps(_doc(schema="other")),
        json.dumps(_doc(last_loop_at="x")),
    ):
        _configure(state, _write(tmp_path, body))
        report = guardian_status(state, now=lambda: NOW)
        assert report["status"] == "malformed", body
        assert alerts(report)
    _configure(state, _write(tmp_path, " " * (70 * 1024)))
    assert guardian_status(state, now=lambda: NOW)["status"] == "malformed"
    link = tmp_path / "link.json"
    os.symlink(_write(tmp_path, _doc()), link)
    _configure(state, link)
    assert guardian_status(state, now=lambda: NOW)["status"] == "unreadable"
    (state / CONFIG_FILE).write_text("{bad")
    assert guardian_status(state, now=lambda: NOW)["status"] == "malformed"


def test_not_configured_is_neither_healthy_nor_an_alert(state):
    report = guardian_status(state, now=lambda: NOW)
    assert report == {"status": "not_configured"}
    assert alerts(report) == []


def test_operator_health_route_carries_guardian_section(state, tmp_path):
    import time

    header = (state / "owner.header").read_text().strip().split(": ", 1)
    client = TestClient(create_app(state))
    body = client.get("/operator/health", headers={header[0]: header[1]}).json()
    assert body["guardian"] == {"status": "not_configured"}
    _configure(state, _write(tmp_path, _doc(last_loop_at=time.time())))
    body = client.get("/operator/health", headers={header[0]: header[1]}).json()
    assert body["guardian"]["status"] == "healthy"
    assert body["guardian"]["max_pass_gap_seconds"] == 7.5
    assert body["guardian"]["open_frames"] == 2
    _configure(state, tmp_path / "absent.json")
    body = client.get("/operator/health", headers={header[0]: header[1]}).json()
    assert {"code": "guardian_health_unavailable", "severity": "critical"} in body["alerts"]
