"""Disk guard levels, backup room, the floor refusal and the deploy-check finding."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tessera_control import disk_guard
from tessera_control.disk_guard import (
    DiskFloor,
    DiskThresholds,
    backup_requirement,
    check_backup_room,
    check_disk,
    disk_state,
    level,
    require_room,
    thresholds_from,
)
from tessera_control.store import DATABASE_NAME, initialize_state

GIB = 1 << 30
T = DiskThresholds(warn_free_bytes=5 * GIB, floor_free_bytes=GIB, backup_margin_bytes=GIB)


def fake(free: int, total: int = 100 * GIB):
    def usage(_path: Path) -> tuple[int, int, int]:
        return total, total - free, free

    return usage


def test_defaults_without_a_policy_or_attributes():
    assert thresholds_from(None) == T
    assert thresholds_from(SimpleNamespace()) == T
    custom = SimpleNamespace(
        disk_warn_free_bytes=10, disk_floor_free_bytes=3, disk_backup_margin_bytes=0
    )
    assert thresholds_from(custom) == DiskThresholds(10, 3, 0)


def test_level_boundaries():
    assert level(T.floor_free_bytes - 1, T) == "floor"
    assert level(T.floor_free_bytes, T) == "warn"
    assert level(T.warn_free_bytes - 1, T) == "warn"
    assert level(T.warn_free_bytes, T) == "ok"


def test_requirement_formula_keeps_the_backup_out_of_the_warn_band():
    big = 10 * GIB
    assert backup_requirement(big, T) == big + T.warn_free_bytes
    assert backup_requirement(0, T) == T.warn_free_bytes
    wide = DiskThresholds(5 * GIB, 4 * GIB, 100 * GIB)
    assert backup_requirement(100, wide) == 100 + 10 + 100 * GIB  # a large margin dominates
    t = DiskThresholds(5 * GIB, 4 * GIB, 0)
    assert backup_requirement(100, t) == 100 + 5 * GIB
    # free space exactly at the requirement leaves exactly the warn threshold free afterwards
    for estimate in (0, GIB, 10 * GIB):
        assert backup_requirement(estimate, T) - estimate >= T.warn_free_bytes


def test_check_backup_room_reasons(tmp_path):
    estimate = GIB
    need = backup_requirement(estimate, T)
    ok = check_backup_room(tmp_path, estimate, T, usage=fake(need))
    assert ok["ok"] and ok["reason"] is None and ok["required_bytes"] == need
    short = check_backup_room(tmp_path, estimate, T, usage=fake(need - 1))
    assert not short["ok"] and short["reason"] == "disk_insufficient"
    floor = check_backup_room(tmp_path, estimate, T, usage=fake(GIB - 1))
    warn_band = check_backup_room(tmp_path, estimate, T, usage=fake(estimate + 4 * GIB))
    assert not warn_band["ok"] and warn_band["reason"] == "disk_insufficient"
    assert not floor["ok"] and floor["reason"] == "disk_floor" and floor["level"] == "floor"


def test_check_backup_room_measures_the_nearest_existing_parent(tmp_path):
    seen: list[Path] = []

    def usage(path: Path):
        seen.append(path)
        return 100 * GIB, 0, 100 * GIB

    check_backup_room(tmp_path / "missing" / "deeper", 1, T, usage=usage)
    assert seen == [tmp_path]


def test_require_room_raises_without_a_path(tmp_path):
    require_room(tmp_path, "scheduled backup", None, usage=fake(GIB))
    with pytest.raises(DiskFloor) as raised:
        require_room(tmp_path, "scheduled backup", None, usage=fake(GIB - 1))
    text = str(raised.value)
    assert "scheduled backup refused" in text and "below the disk floor" in text
    assert str(tmp_path) not in text


def test_module_hook_is_used_when_usage_is_none(tmp_path, monkeypatch):
    monkeypatch.setattr(disk_guard, "_usage", fake(10))
    with pytest.raises(DiskFloor):
        require_room(tmp_path, "x")


def test_disk_state_dedupes_one_filesystem_and_lists_both_roles(tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir()
    policy = SimpleNamespace(backup_root=str(backups))
    state = disk_state(tmp_path, policy, usage=fake(3 * GIB))
    assert len(state["filesystems"]) == 1
    assert state["filesystems"][0]["roles"] == ["state", "backup_root"]
    assert state["level"] == "warn"
    assert state["alerts"] == [{"code": "disk_space_low", "severity": "warning"}]
    assert str(tmp_path) not in json.dumps(state)


def test_disk_state_two_filesystems_report_the_worst(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    backups.mkdir()
    devices = {str(tmp_path): 1, str(backups): 2}
    monkeypatch.setattr(disk_guard, "_device", lambda path: devices[str(path)])

    def usage(path: Path):
        free = 50 * GIB if path == tmp_path else GIB // 2
        return 100 * GIB, 0, free

    state = disk_state(tmp_path, SimpleNamespace(backup_root=str(backups)), usage=usage)
    assert [f["level"] for f in state["filesystems"]] == ["ok", "floor"]
    assert state["level"] == "floor"
    assert state["alerts"] == [{"code": "disk_space_floor", "severity": "critical"}]


def test_disk_state_ok_has_no_alerts_and_unknown_on_error(tmp_path):
    ok = disk_state(tmp_path, None, usage=fake(50 * GIB))
    assert ok["level"] == "ok" and ok["alerts"] == []

    def broken(_path: Path):
        raise OSError("boom")

    unknown = disk_state(tmp_path, None, usage=broken)
    assert unknown["level"] == "unknown"
    assert unknown["alerts"] == [{"code": "disk_state_unknown", "severity": "warning"}]


def test_compaction_suggestion_only_when_recommended(tmp_path):
    usage = fake(50 * GIB)
    assert disk_state(tmp_path, None, usage=usage)["suggestions"] == []
    assert (
        disk_state(tmp_path, None, usage=usage, compaction={"recommended": False})["suggestions"]
        == []
    )
    hinted = disk_state(tmp_path, None, usage=usage, compaction={"recommended": True})
    assert hinted["suggestions"] == [
        {"code": "db_compact", "command": "tessera db compact", "note": "stop the service first"}
    ]


def _state(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    initialize_state(state)
    return state


def test_check_disk_statuses(tmp_path):
    state = _state(tmp_path)
    ok = check_disk(state, usage=fake(50 * GIB))
    assert (ok.check_id, ok.area, ok.status) == ("disk.state", "disk", "ok")
    warn = check_disk(state, usage=fake(2 * GIB))
    assert warn.status == "warn"
    floor = check_disk(state, usage=fake(GIB // 2))
    assert floor.status == "warn" and "below the disk floor" in floor.summary

    def broken(_path: Path):
        raise OSError("boom")

    assert check_disk(state, usage=broken).status == "warn"
    assert str(tmp_path) not in json.dumps(floor.payload())


def test_check_disk_with_an_invalid_policy_uses_defaults_and_notes_it(tmp_path):
    state = _state(tmp_path)
    (state / "storage-retention.json").write_text("{not json")
    finding = check_disk(state, usage=fake(50 * GIB))
    assert finding.status == "ok"
    assert finding.detail["notes"]


def test_check_disk_suggests_compaction_for_a_bloated_database(tmp_path, monkeypatch):
    state = _state(tmp_path)
    from tessera_control import db_compaction_health

    monkeypatch.setattr(db_compaction_health, "recommendation", lambda _c: {"recommended": True})
    finding = check_disk(state, usage=fake(50 * GIB))
    assert finding.detail["suggestions"][0]["code"] == "db_compact"
    # read-only open: the database is untouched and never created when absent
    empty = tmp_path / "empty"
    empty.mkdir()
    assert check_disk(empty, usage=fake(50 * GIB)).detail["suggestions"] == []
    assert not (empty / DATABASE_NAME).exists()


def test_gather_and_control_side_findings_include_disk_state(tmp_path, monkeypatch):
    from tessera_control import deploy_check_api, deploy_check_cli

    monkeypatch.setattr(disk_guard, "_usage", fake(50 * GIB))
    state = _state(tmp_path)
    gathered = deploy_check_cli.gather(
        state_dir=state,
        executor_configs=[],
        live_configs=[],
        providers_file=None,
        max_backup_bytes=None,
        smoke=False,
    )
    assert any(f.check_id == "disk.state" and f.status == "ok" for f in gathered)
    control = deploy_check_api.control_side_findings(state, None)
    assert [f.check_id for f in control][1] == "disk.state"
