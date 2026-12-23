"""P2-01: a refused disk-pressure prune becomes critical when space is short or it repeats."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tessera_control import disk_guard, observability, storage_retention
from tessera_control import storage_retention_status as status_mod
from tessera_control.storage_retention_models import POLICY_FILE

WARN = 5000
NOW = datetime(2026, 12, 22, tzinfo=UTC)


@pytest.fixture
def refusal(tmp_path, monkeypatch):
    """``refusal(free=..., **pressure fields)`` -> the alert ``/operator/health`` would carry."""
    monkeypatch.delenv(observability.PRESSURE_REPEATS_ENV, raising=False)
    root = tmp_path / "backups"
    root.mkdir()
    policy = {
        "backup_root": str(root),
        "disk_warn_free_bytes": WARN,
        "disk_floor_free_bytes": 1,
    }
    (tmp_path / POLICY_FILE).write_text(json.dumps(policy))

    def run(free=WARN, *, status="refused", enabled=True, **fields):
        def usage(path: Path):
            assert path == root
            if free is None:
                raise OSError("unreadable")
            return (10 * WARN, 0, free)

        monkeypatch.setattr(disk_guard, "_usage", usage)
        pressure = {"enabled": enabled, "status": status, **fields}
        monkeypatch.setattr(status_mod, "pressure_status", lambda _state: pressure)
        _, alerts, _ = observability._scheduled_backup_health(tmp_path, NOW)
        found = [a for a in alerts if a["code"].startswith("disk_pressure_")]
        assert len(found) <= 1
        return found[0] if found else None

    return run


PLAIN = {"code": "disk_pressure_prune_refused", "severity": "warning"}
SHORT = {**PLAIN, "severity": "critical", "reason": "free_space_below_warn"}
REPEATED = {**PLAIN, "severity": "critical", "reason": "repeated_refusals"}


def test_enough_space_and_no_repeats_stays_the_plain_warning(refusal):
    assert refusal(WARN) == PLAIN  # exactly at the threshold is not below it
    assert refusal(WARN, repeat_count=observability.DEFAULT_PRESSURE_REPEATS - 1) == PLAIN


def test_space_below_the_warn_threshold_is_critical(refusal):
    assert refusal(WARN - 1) == SHORT


def test_repeats_at_the_bound_are_critical(refusal):
    assert refusal(repeat_count=observability.DEFAULT_PRESSURE_REPEATS) == REPEATED


def test_the_bound_is_configurable_and_a_bad_value_means_the_default(refusal, monkeypatch):
    monkeypatch.setenv(observability.PRESSURE_REPEATS_ENV, "2")
    assert refusal(repeat_count=2) == REPEATED
    for bad in ("0", "-1", "x", "", "1.5", "9" * 40):
        monkeypatch.setenv(observability.PRESSURE_REPEATS_ENV, bad)
        assert refusal(repeat_count=2) == PLAIN
        assert refusal(repeat_count=6) == REPEATED


def test_the_receipt_figure_is_used_only_when_space_cannot_be_measured(refusal):
    assert refusal(None, free_bytes=1) == SHORT
    assert refusal(WARN, free_bytes=1) == PLAIN  # measured now: space has recovered
    assert refusal(None) == PLAIN


def test_space_is_measured_with_the_public_retention_reader(refusal, monkeypatch):
    monkeypatch.setattr(storage_retention, "free_space_reader", lambda _policy: lambda: WARN - 1)
    assert refusal(WARN) == SHORT


@pytest.mark.parametrize("value", [None, "9", True, -1, 9.5, [], {}])
def test_absent_or_odd_status_fields_never_break_health(refusal, value):
    assert refusal(None, free_bytes=value, repeat_count=value) == PLAIN


def test_other_outcomes_are_unchanged(refusal):
    failed = {"code": "disk_pressure_prune_failed", "severity": "warning"}
    assert refusal(0, status="failed", repeat_count=99) == failed
    assert refusal(0, status="complete") is None
    assert refusal(0, enabled=False, repeat_count=99) is None
