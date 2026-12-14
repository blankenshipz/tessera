"""ADR 0313: a recent verified backup (a deploy's or a scheduled one) stands in for a timer pass."""

from __future__ import annotations

import json
from datetime import timedelta

import pydantic
import pytest
from test_backup_schedule import T0, deps, make_bundle, names, receipts, setup

from tessera_control.backup_schedule import REASON_RECENT, due, last_attempt, scheduled_pass
from tessera_control.storage_retention_models import RetentionPolicy
from tessera_control.storage_retention_status import schedule_status

MINUTE = 1 / 1440  # make_bundle ages are in days


def _deploy_backup(root, minutes: float, n: int = 1):
    """A services-stopped deploy backup ``minutes`` old, like deploy-upgrade writes."""
    bundle = make_bundle(root, f"backup-deploy-{n}", n, age_days=minutes * MINUTE)
    return json.loads((bundle / "manifest.json").read_text())["event_watermark"]


def _ahead(mark: int, by: int):
    return deps(watermark=lambda _s: mark + by)


def test_a_two_minute_old_deploy_backup_suppresses_the_timer_backup(tmp_path):
    state, root = setup(tmp_path)
    mark = _deploy_backup(root, 2)
    result = scheduled_pass(state, now=T0, deps=_ahead(mark, 12))
    assert (result["status"], result["reason"]) == ("skipped", REASON_RECENT)
    assert result["backup"] is None and names(root) == ["backup-deploy-1"]
    recent = result["recent_backup"]
    assert recent["suppresses"] is True and recent["event_delta"] == 12
    assert recent["age_seconds"] in {119, 120} and recent["window_seconds"] == 6 * 3600
    assert "scheduled_backup_failed" not in result["alerts"]
    assert "scheduled_backup_refused" not in result["alerts"]
    # Recorded, and counted as an up-to-date check: not due again for the interval, which runs
    # from when the deploy backup was taken, and no one-hour failure retry.
    [saved] = receipts(state)
    assert saved["reason"] == REASON_RECENT
    assert last_attempt(state)["reason"] == REASON_RECENT
    policy = RetentionPolicy(backup_root=str(root), scheduled_backup=True)
    assert due(state, policy, T0 + timedelta(hours=1)) == (False, "not_due")
    assert due(state, policy, T0 + timedelta(hours=23, minutes=57)) == (False, "not_due")
    assert due(state, policy, T0 + timedelta(hours=23, minutes=58)) == (True, "due")
    quiet = scheduled_pass(state, now=T0 + timedelta(hours=2), deps=_ahead(mark, 50))
    assert quiet["reason"] == "not_due"
    status = schedule_status(state, now=T0 + timedelta(minutes=1))
    assert (status["status"], status["reason"]) == ("up_to_date", REASON_RECENT)
    # A day later the deploy backup is old: the timer backs up.
    later = scheduled_pass(state, now=T0 + timedelta(hours=24), deps=_ahead(mark, 80))
    assert later["status"] == "complete" and later["recent_backup"]["suppresses"] is False


def test_a_backup_older_than_the_window_does_not_suppress(tmp_path):
    state, root = setup(tmp_path)
    mark = _deploy_backup(root, 6 * 60 + 1)
    result = scheduled_pass(state, now=T0, deps=_ahead(mark, 12))
    assert result["status"] == "complete"
    assert result["recent_backup"]["suppresses"] is False
    assert len(names(root)) == 2


def test_an_unverified_newest_backup_does_not_suppress(tmp_path):
    state, root = setup(tmp_path)
    mark = _deploy_backup(root, 3 * 24 * 60, n=1)  # verified, three days old
    broken = make_bundle(root, "backup-deploy-2", 2, age_days=2 * MINUTE)
    with (broken / "snapshot.sqlite3").open("ab") as handle:
        handle.write(b"rot")
    result = scheduled_pass(state, now=T0, deps=_ahead(mark, 12))
    assert result["status"] == "complete", result
    assert result["newest_verified"]["name"] == "backup-deploy-1"
    assert result["recent_backup"]["suppresses"] is False


def test_a_regressed_watermark_keeps_the_existing_behaviour(tmp_path):
    state, root = setup(tmp_path)
    mark = _deploy_backup(root, 2)
    result = scheduled_pass(state, now=T0, deps=_ahead(mark, -1))
    assert result["watermark_regressed"] is True and result["status"] == "complete"
    assert "recent_backup" not in result


def test_an_equal_watermark_is_still_up_to_date(tmp_path):
    state, root = setup(tmp_path)
    mark = _deploy_backup(root, 2)
    result = scheduled_pass(state, now=T0, deps=_ahead(mark, 0))
    assert result["reason"] == "up_to_date" and "recent_backup" not in result


def test_zero_hours_turns_the_skip_off(tmp_path):
    state, root = setup(tmp_path, scheduled_backup_recent_hours=0)
    mark = _deploy_backup(root, 2)
    result = scheduled_pass(state, now=T0, deps=_ahead(mark, 12))
    assert result["status"] == "complete"


def test_the_window_is_capped_at_the_interval(tmp_path):
    state, root = setup(tmp_path, scheduled_backup_interval_hours=1)
    mark = _deploy_backup(root, 90)
    result = scheduled_pass(state, now=T0, deps=_ahead(mark, 12))
    assert result["status"] == "complete"
    assert result["recent_backup"]["window_seconds"] == 3600


@pytest.mark.parametrize(("delta", "skipped"), [(5, True), (10, True), (11, False)])
def test_an_event_bound_also_has_to_hold(tmp_path, delta, skipped):
    state, root = setup(tmp_path, scheduled_backup_recent_max_events=10)
    mark = _deploy_backup(root, 2)
    result = scheduled_pass(state, now=T0, deps=_ahead(mark, delta))
    assert (result["reason"] == REASON_RECENT) is skipped
    assert result["recent_backup"]["max_events"] == 10


def test_a_manual_pass_and_force_are_not_suppressed(tmp_path):
    state, root = setup(tmp_path)
    mark = _deploy_backup(root, 2)
    manual = scheduled_pass(state, trigger="manual", now=T0, deps=_ahead(mark, 12))
    assert manual["status"] == "complete" and "recent_backup" not in manual
    forced = scheduled_pass(state, force=True, now=T0 + timedelta(seconds=5), deps=_ahead(mark, 12))
    assert forced["status"] == "complete"


def test_a_future_stamped_backup_does_not_suppress(tmp_path):
    state, root = setup(tmp_path)
    mark = _deploy_backup(root, -60)  # an hour in the future
    result = scheduled_pass(state, now=T0, deps=_ahead(mark, 12))
    assert result["status"] == "complete"
    assert result["recent_backup"]["suppresses"] is False


@pytest.mark.parametrize(
    "knobs",
    [
        {"scheduled_backup_recent_hours": -1},
        {"scheduled_backup_recent_hours": 169},
        {"scheduled_backup_recent_max_events": -1},
        {"scheduled_backup_recent_max_events": 10_000_001},
    ],
)
def test_out_of_range_knobs_are_refused(knobs):
    with pytest.raises(pydantic.ValidationError):
        RetentionPolicy(backup_root="/b", scheduled_backup=True, **knobs)


def test_defaults():
    policy = RetentionPolicy()
    assert policy.scheduled_backup_recent_hours == 6
    assert policy.scheduled_backup_recent_max_events is None
