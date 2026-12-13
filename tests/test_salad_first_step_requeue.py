"""Opt-in, time-bounded requeue of a campaign's lost first steps (ADR 0308).

Fakes only: the campaign runner over its local-provider harness with a fake clock. The
provider's ``first_step_requeue_minutes`` attribute stands in for the Salad provider's operator
key, which is checked separately through the providers-file validators."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from campaign_runner_harness import World, dump, stage_spec
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_precustody_reallocation_retry import KILLED, METRIC, OK, reallocate  # noqa: F401

from tessera_control import campaign_first_step_requeue as first_step
from tessera_control.campaign_infra_retry import (
    INFRA_SALAD_START_SILENT,
    REALLOCATED_PRECUSTODY,
)
from tessera_control.campaign_runner import CampaignRunner

STEP = timedelta(seconds=20)
LOST = 91  # a stand-in exit code the fake classifies as an exhausted infrastructure loss


@pytest.fixture
def lost(monkeypatch):
    """Classify a LOST exit as Salad does once ``infra_retries`` is spent: a permanent
    failure under the infrastructure class."""
    original = CampaignRunner._infra_failure

    def classify(self, ctx, key, spec_stage, attempt, exit_code, status, failure_class, *a, **kw):
        if exit_code == LOST:
            return "failed_permanent", INFRA_SALAD_START_SILENT, "no infrastructure retry left"
        return original(
            self, ctx, key, spec_stage, attempt, exit_code, status, failure_class, *a, **kw
        )

    monkeypatch.setattr(CampaignRunner, "_infra_failure", classify)


def _turn_on(world, cid, monkeypatch, minutes=60):
    """Set the operator key on the stage's provider (the Salad provider reads it from the
    providers file; the local harness provider stands in here)."""
    del world, cid
    original = CampaignRunner._provider

    class On:
        def __init__(self, inner):
            self._inner = inner
            self.first_step_requeue_minutes = minutes

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(
        CampaignRunner, "_provider", staticmethod(lambda spec_stage: On(original(spec_stage)))
    )


def _world(tmp_path, stages=None, retry=None):
    world = World(tmp_path)
    spec = world.env.spec()
    retry = {"max_attempts": 1, "infra_retries": 1, "infra_exit_codes": [KILLED, LOST]} | (
        retry or {}
    )
    spec["stages"] = (
        stages(world.env, retry)
        if stages
        else [stage_spec(world.env, "s1", metrics=METRIC, retry=retry)]
    )
    return world, world.campaign(spec)["id"]


def _drive(world, cid, *, limit=600):
    clock = [datetime.now(UTC)]
    world.runner.now = lambda: clock[0]
    for _ in range(limit):
        world.runner.tick()
        world.poller.run(max_cycles=1)
        if world.status(cid) in {"succeeded", "stopped", "failed", "cancelled"}:
            return clock[0]
        clock[0] += STEP
    raise AssertionError("campaign did not finish\n" + dump(world, cid))


def _payloads(world, event_type, cid):
    out = []
    for event in world.events_of(event_type):
        payload = event["payload"]
        if payload["campaign_id"] == cid:
            out.append(payload)
    return out


def _stop(world, cid):
    return world.row("SELECT stop_reason FROM campaigns WHERE id=?", cid)["stop_reason"]


# -- the operator key -------------------------------------------------------------------------


def test_the_key_is_off_by_default_and_validated():
    assert first_step.requeue_minutes(None) is None
    assert first_step.requeue_minutes({}) is None
    assert first_step.requeue_minutes({first_step.CONFIG_KEY: None}) is None
    assert first_step.requeue_minutes({first_step.CONFIG_KEY: 60}) == 60
    for bad in (9, 121, 0, -5, True, 60.0, "60"):
        with pytest.raises(ValueError):
            first_step.requeue_minutes({first_step.CONFIG_KEY: bad})


def test_the_providers_file_accepts_and_refuses_the_key():
    from tessera_control.campaign_provider_salad import config_sections as salad_sections
    from tessera_control.campaign_provider_worker import ProvidersFile

    validate = salad_sections()[0].validate
    validate({first_step.CONFIG_KEY: 30})
    validate({})
    with pytest.raises(ValueError):
        validate({first_step.CONFIG_KEY: 5})
    assert ProvidersFile.model_validate({first_step.CONFIG_KEY: 30})
    with pytest.raises(ValueError):
        ProvidersFile.model_validate({first_step.CONFIG_KEY: True})


def test_the_salad_provider_carries_the_key_and_defaults_off(salad_provider_reset):  # noqa: F811
    from tessera_control.campaign_provider_salad import register_from_config

    assert register_from_config(None) is None
    from tessera_control.campaign_providers import get_provider

    assert get_provider("salad").first_step_requeue_minutes is None
    register_from_config({first_step.CONFIG_KEY: 45})
    assert get_provider("salad").first_step_requeue_minutes == 45


def test_the_window_and_backoff_rules():
    start = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
    first = first_step.decide([], start, start, 60)
    assert first is not None and first["requeue_number"] == 1
    assert first["due_at"] == (start + timedelta(seconds=60)).isoformat()
    later = start + timedelta(minutes=30)
    second = first_step.decide([first], later, later, 60)
    assert second is not None and second["window_started_at"] == start.isoformat()
    assert second["due_at"] == (later + timedelta(seconds=180)).isoformat()
    closed = start + timedelta(minutes=60)
    assert first_step.decide([first], closed, closed, 60) is None
    assert first_step.decide([{"window_started_at": "garbage"}], start, start, 60) is None
    assert first_step.eligible_class(INFRA_SALAD_START_SILENT)
    assert first_step.eligible_class(REALLOCATED_PRECUSTODY)
    assert not first_step.eligible_class("undeclared_exit_code")
    assert not first_step.eligible_class(None)


# -- the runner ---------------------------------------------------------------------------------


def test_off_by_default_an_exhausted_infra_loss_fails_the_campaign_as_today(tmp_path, lost):
    world, cid = _world(tmp_path)
    world.scenarios = [(KILLED, OK), (LOST, OK), (0, OK)]
    _drive(world, cid)
    assert world.status(cid) == "failed", dump(world, cid)
    assert len(world.attempts(cid)) == 2
    assert _payloads(world, first_step.FIRST_STEP_REQUEUE_EVENT, cid) == []


def test_on_an_infra_loss_of_the_first_step_is_requeued_after_backoff(tmp_path, lost, monkeypatch):
    world, cid = _world(tmp_path)
    _turn_on(world, cid, monkeypatch)
    world.scenarios = [(KILLED, OK), (LOST, OK), (0, OK)]
    _drive(world, cid)
    assert world.status(cid) == "succeeded", dump(world, cid)
    attempts = world.attempts(cid)
    assert [a["failure_class"] for a in attempts] == [
        "infra_container_killed",
        INFRA_SALAD_START_SILENT,
        None,
    ]
    records = _payloads(world, first_step.FIRST_STEP_REQUEUE_EVENT, cid)
    assert len(records) == 1 and records[0]["attempt_id"] == attempts[1]["id"]
    created = datetime.fromisoformat(attempts[2]["created_at"].replace("Z", "+00:00"))
    ended = datetime.fromisoformat(records[0]["ended_at"])
    assert timedelta(seconds=60) <= created - ended <= timedelta(seconds=60) + 2 * STEP
    # Each attempt took its own hold under the same cap, and every hold was released.
    held = world.row("SELECT held_cents FROM campaigns WHERE id=?", cid)["held_cents"]
    assert held == 0
    # Shown in the report and status.
    from tessera_control.campaign_report import build_report
    from tessera_control.status_cli import _losses
    from tessera_control.store import _connect

    with _connect(world.runner.store.database_path) as connection:
        report = build_report(connection, cid)
    stage = report["stages"][0]
    assert stage["first_step_requeues"] == 1
    assert _losses(report)["first_step_requeues"] == 1


def test_on_a_startup_pool_loss_is_requeued_too(tmp_path, reallocate, monkeypatch):  # noqa: F811
    reallocate["left"] = 3
    world, cid = _world(tmp_path, retry={"max_reallocation_retries": 1})
    _turn_on(world, cid, monkeypatch)
    world.scenarios = [(KILLED, OK)] * 3 + [(0, OK)]
    _drive(world, cid)
    assert world.status(cid) == "succeeded", dump(world, cid)
    assert len(_payloads(world, first_step.FIRST_STEP_REQUEUE_EVENT, cid)) == 2


def test_on_requeues_stop_at_the_window(tmp_path, lost, monkeypatch):
    world, cid = _world(tmp_path)
    _turn_on(world, cid, monkeypatch, minutes=10)
    world.scenarios = [(LOST, OK)] * 4 + [(0, OK)]
    _drive(world, cid)
    assert world.status(cid) == "failed", dump(world, cid)
    records = _payloads(world, first_step.FIRST_STEP_REQUEUE_EVENT, cid)
    ended = _payloads(world, first_step.FIRST_STEP_REQUEUE_ENDED_EVENT, cid)
    # Losses at about 0, 1.5 and 5 minutes are requeued (1, 3, 10 minutes of backoff); the
    # fourth, about 15 minutes after the first, is past the 10-minute window and fails the
    # stage below the 5 attempt-number cap.
    assert len(records) == 3 and len(ended) == 1, dump(world, cid)
    assert len(world.attempts(cid)) == 4
    assert _stop(world, cid).startswith(f"stage_failed:s1:{INFRA_SALAD_START_SILENT}")


def test_on_the_attempt_number_cap_still_ends_the_stage(tmp_path, lost, monkeypatch):
    world, cid = _world(tmp_path)
    _turn_on(world, cid, monkeypatch, minutes=120)
    world.scenarios = [(KILLED, OK)] + [(LOST, OK)] * 6
    _drive(world, cid)
    assert world.status(cid) == "failed", dump(world, cid)
    assert len(world.attempts(cid)) == 5  # MAX_ATTEMPT_NUMBERS, unchanged


def test_on_a_permanent_class_is_never_requeued(tmp_path, monkeypatch):
    world, cid = _world(tmp_path)
    _turn_on(world, cid, monkeypatch)
    world.scenarios = [(1, OK), (0, OK)]
    _drive(world, cid)
    assert world.status(cid) == "failed", dump(world, cid)
    assert len(world.attempts(cid)) == 1
    assert _payloads(world, first_step.FIRST_STEP_REQUEUE_EVENT, cid) == []


def _two_roots(env, retry):
    return [
        stage_spec(env, "a0", metrics=METRIC, retry=retry),
        stage_spec(env, "s1", metrics=METRIC, retry=retry),
    ]


def test_on_never_requeued_after_another_stage_ran(tmp_path, lost, monkeypatch):
    world, cid = _world(tmp_path, stages=_two_roots)
    _turn_on(world, cid, monkeypatch)
    # Both stages start; s1 (or a0) loses twice. A stage that is not its input has run.
    world.scenarios = [(0, OK), (KILLED, OK), (LOST, OK), (0, OK)]
    _drive(world, cid)
    assert world.status(cid) == "failed", dump(world, cid)
    assert _payloads(world, first_step.FIRST_STEP_REQUEUE_EVENT, cid) == []


def test_later_stage_rule_allows_only_the_stage_and_its_inputs():
    assert not first_step.later_stage_ran(["prep"], "prep", set())
    assert not first_step.later_stage_ran(["check", "prep"], "prep", {"check"})
    assert first_step.later_stage_ran(["check", "prep", "seed1"], "prep", {"check"})
