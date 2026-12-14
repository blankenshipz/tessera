"""Health and status for scheduled backups and the disk guard (ADR 0285)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tessera_control import disk_guard
from tessera_control.api import create_app
from tessera_control.storage_retention_models import POLICY_FILE, receipt_dir
from tessera_control.storage_retention_status import retention_status, schedule_status
from tessera_control.store import initialize_state

GIB = 1 << 30


def _setup(tmp_path: Path, policy: dict[str, Any] | None = None) -> tuple[Path, TestClient, dict]:
    state = tmp_path / "state"
    initialize_state(state)
    if policy is not None:
        (state / POLICY_FILE).write_text(json.dumps(policy))
    name, value = state.joinpath("owner.header").read_text().strip().split(": ", 1)
    return state, TestClient(create_app(state)), {name: value}


def _usage(free: int) -> Any:
    return lambda path: (100 * GIB, 100 * GIB - free, free)


def _receipt(state: Path, stamp: str, status: str, reason: str | None = None, **extra: Any) -> None:
    directory = receipt_dir(state)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    finished = extra.pop("finished_at", datetime.now(UTC).isoformat())
    body = {
        "run_id": stamp,
        "kind": "scheduled_backup",
        "trigger": "timer",
        "mode": "apply",
        "started_at": finished,
        "finished_at": finished,
        "status": status,
        "reason": reason,
        "live_watermark": 7,
        "newest_verified": {"name": "backup-auto-x", "event_watermark": 7},
        "backup": None,
        "quarantined": [],
        **extra,
    }
    (directory / f"{stamp}Z-{stamp}.backup.json").write_text(json.dumps(body))


def _codes(health: dict[str, Any]) -> set[str]:
    return {alert["code"] for alert in health["alerts"]}


def _make_stale(state: Path) -> None:
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        connection.execute(
            "UPDATE operator_backup_health SET last_success_at='2020-01-01T00:00:00Z'"
        )
        connection.commit()


def test_health_reports_disk_state_and_levels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, client, owner = _setup(tmp_path)
    monkeypatch.setattr(disk_guard, "_usage", _usage(50 * GIB))
    health = client.get("/operator/health", headers=owner).json()
    assert health["disk_state"]["level"] == "ok"
    assert "disk_space_low" not in _codes(health)
    monkeypatch.setattr(disk_guard, "_usage", _usage(3 * GIB))
    health = client.get("/operator/health", headers=owner).json()
    assert health["disk_state"]["level"] == "warn"
    assert "disk_space_low" in _codes(health)
    monkeypatch.setattr(disk_guard, "_usage", _usage(GIB // 2))
    health = client.get("/operator/health", headers=owner).json()
    assert health["disk_state"]["level"] == "floor"
    assert "disk_space_floor" in _codes(health)
    assert str(tmp_path) not in json.dumps(health["disk_state"])


def test_disk_failure_never_fails_health(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state, client, owner = _setup(tmp_path)

    def boom(path: Path) -> tuple[int, int, int]:
        raise OSError("no")

    monkeypatch.setattr(disk_guard, "_usage", boom)
    response = client.get("/operator/health", headers=owner)
    assert response.status_code == 200
    assert response.json()["disk_state"]["level"] == "unknown"
    monkeypatch.setattr(disk_guard, "disk_state", boom)
    response = client.get("/operator/health", headers=owner)
    assert response.status_code == 200
    assert "disk_state_unknown" in _codes(response.json())


def test_scheduled_receipts_drive_alerts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(disk_guard, "_usage", _usage(50 * GIB))
    state, client, owner = _setup(
        tmp_path, {"backup_root": str(tmp_path / "bk"), "scheduled_backup": True}
    )
    health = client.get("/operator/health", headers=owner).json()
    assert health["backups"]["scheduled"]["status"] == "none"
    assert health["backups"]["scheduled"]["enabled"] is True
    assert "backup_retention_unset" in _codes(health)
    _receipt(state, "20260101T000000", "failed", "backup_error")
    health = client.get("/operator/health", headers=owner).json()
    assert "scheduled_backup_failed" in _codes(health)
    assert health["backups"]["scheduled"]["reason"] == "backup_error"
    _receipt(state, "20260102T000000", "refused", "disk_insufficient")
    health = client.get("/operator/health", headers=owner).json()
    assert "scheduled_backup_refused" in _codes(health)
    assert "scheduled_backup_failed" not in _codes(health)
    moved = [{"name": "backup-x", "moved_to": ".quarantine/backup-x.ab", "reason": "digest"}]
    _receipt(state, "20260103T000000", "complete", quarantined=moved)
    health = client.get("/operator/health", headers=owner).json()
    assert {"backup_quarantined"} <= _codes(health)
    assert not _codes(health) & {"scheduled_backup_failed", "scheduled_backup_refused"}
    assert health["backups"]["scheduled"]["quarantined_count_7d"] == 1
    assert str(tmp_path) not in json.dumps(health["backups"])


def test_retention_rule_clears_unset_alert(tmp_path: Path) -> None:
    state, client, owner = _setup(
        tmp_path,
        {"backup_root": str(tmp_path / "bk"), "scheduled_backup": True, "backup_keep_daily": 7},
    )
    assert "backup_retention_unset" not in _codes(
        client.get("/operator/health", headers=owner).json()
    )


def test_stale_alert_suppressed_only_by_fresh_up_to_date_receipt(tmp_path: Path) -> None:
    state, client, owner = _setup(tmp_path)
    _make_stale(state)
    assert "backup_stale" in _codes(client.get("/operator/health", headers=owner).json())
    old = (datetime.now(UTC) - timedelta(hours=30)).isoformat()
    _receipt(state, "20200101T000000", "skipped", "up_to_date", finished_at=old)
    assert "backup_stale" in _codes(client.get("/operator/health", headers=owner).json())
    _receipt(state, "20260101T000000", "skipped", "maintenance_busy")
    assert "backup_stale" in _codes(client.get("/operator/health", headers=owner).json())
    _receipt(state, "20260102T000000", "skipped", "up_to_date")
    health = client.get("/operator/health", headers=owner).json()
    assert "backup_stale" not in _codes(health)
    assert health["backups"]["freshness"] == "stale"
    assert health["backups"]["status"] == "stale"
    assert health["backups"]["scheduled"]["status"] == "up_to_date"
    _receipt(state, "20260103T000000", "failed", "backup_error")
    assert "backup_stale" in _codes(client.get("/operator/health", headers=owner).json())


def test_a_recent_backup_skip_explains_staleness_only_while_that_backup_is_fresh(
    tmp_path: Path,
) -> None:
    state, client, owner = _setup(tmp_path)
    _make_stale(state)
    now = datetime.now(UTC)

    def recent(stamp: str, age_hours: int) -> None:
        taken = (now - timedelta(hours=age_hours)).isoformat()
        _receipt(
            state, stamp, "skipped", "recent_verified_backup", recent_backup={"created_at": taken}
        )

    recent("20260101T000000", 30)  # the skip is new, the backup it leaned on is not
    assert "backup_stale" in _codes(client.get("/operator/health", headers=owner).json())
    _receipt(state, "20260102T000000", "skipped", "recent_verified_backup")  # no backup time
    assert "backup_stale" in _codes(client.get("/operator/health", headers=owner).json())
    recent("20260103T000000", 5)
    assert "backup_stale" not in _codes(client.get("/operator/health", headers=owner).json())


def test_status_skips_malformed_and_ignores_other_receipts(tmp_path: Path) -> None:
    state = tmp_path / "state"
    initialize_state(state)
    directory = receipt_dir(state)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    (directory / "20260101T000000Z-bad.backup.json").write_text("{not json")
    (directory / "20260102T000000Z-odd.backup.json").write_text(json.dumps({"kind": "other"}))
    status = schedule_status(state)
    assert status["status"] == "none"
    assert status["unreadable_receipts"] == 2
    _receipt(state, "20260103T000000", "complete", backup={"event_watermark": 9})
    status = schedule_status(state)
    assert status["status"] == "complete"
    assert status["newest_backup_event_watermark"] == 9
    assert status["live_watermark"] == 7
    assert status["unreadable_receipts"] == 2


def test_run_receipt_listing_ignores_schedule_receipts(tmp_path: Path) -> None:
    state = tmp_path / "state"
    initialize_state(state)
    _receipt(state, "20260103T000000", "complete")  # carries mode "apply" like a run receipt
    status = retention_status(state)
    assert status["totals"]["receipts"] == 0
    assert status["unreadable_receipts"] == 0
    assert status["last_run"] is None
    assert status["scheduled"]["status"] == "complete"
