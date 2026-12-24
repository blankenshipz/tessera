"""v0.149.0: a not-passed Salad run that control itself fenced (its lease lapsed during a control
stall), whose guardian records positively show nothing ran, is retried as infrastructure
(``infra_salad_stopped_no_output``) within ``retry.infra_retries`` without the stage's opt-in.
A workload or spec failure, a person's cancel, a budget or deadline stop, or anything unknown
keeps ``salad_not_passed``; each refusal is recorded once as ``campaign.salad_stop_retry_refused``.

Fakes only: the Salad campaign world (no provider, no network, no credentials)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset, salad_stage  # noqa: F401
from test_completion_cancel_success import driver_cancel, human_grant_cancel
from test_salad_runtime_settle_classify import CLEAN_STOPPED

from tessera_control import campaign_provider_salad, campaign_runner, control_stall
from tessera_control.campaign_infra_retry import INFRA_SALAD_STOPPED_NO_OUTPUT, infra_attempts
from tessera_control.campaign_models import SALAD_NOT_PASSED_CLASSES
from tessera_control.campaign_salad_stop_retry import control_fence_nothing_ran_refusal

REFUSED = "campaign.salad_stop_retry_refused"
DETAIL = "salad:live receipt not passed: custody_stop_or_reconnect_unresolved"
FENCED = dict(
    status="inconclusive",
    reason="custody_stop_or_reconnect_unresolved",
    stop_confirmed=False,
    guardian_stop_cause="control_cancel",
    cancel_cause={"class": "control_refused"},
    custody_work_begun=False,
    outputs=[],
)
NO_EVENTS = {"outcome": "empty", "events": [], "exit_codes": [], "machines": 0}
# An events read that could not be made is no evidence: the rule refuses it (fail closed).
UNREAD = dict(NO_EVENTS, outcome="unavailable")
FINAL = dict(
    CLEAN_STOPPED,
    reason="exact_terminal_and_sealed",
    stop_cause="control_cancel",
    start_events=NO_EVENTS,
)


@pytest.fixture(autouse=True)
def _fresh_stall_record(request, monkeypatch):
    """A clean stall record per test. Except in the ``live_order`` test, ADR 0303's startup
    class is switched off: with an answered events read it classes this shape first (already
    retryable), so the runner would never reach the rule these tests exercise."""
    control_stall.clear()
    if "live_order" not in request.node.name:
        monkeypatch.setattr(
            campaign_provider_salad, "guardian_nothing_after_claim", lambda *a, **k: False
        )
    yield
    control_stall.clear()


def _stamp(seconds_ago):
    moment = datetime.now(UTC) - timedelta(seconds=seconds_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _world(tmp_path, *, infra=1):
    retry = {"max_attempts": 1, "infra_retries": infra}
    return SaladWorld(tmp_path, stages=lambda env: [salad_stage(env, retry=retry)])


def _attempts(world):
    return world.env.query("SELECT * FROM campaign_stage_attempts ORDER BY attempt")


def _lapse_leases(world, *, stalled=True):
    """The smoke-00 shape: the lease was last renewed 170 s ago and lapsed 20 s ago, and (when
    ``stalled``) this process recorded a control stall inside that renewal window."""
    with world.env.store.runner_connection() as connection:
        connection.execute(
            "UPDATE execution_leases SET renewed_at=?, expires_at=?", (_stamp(170), _stamp(20))
        )
    if stalled:
        now = datetime.now(UTC)
        control_stall.note(now - timedelta(seconds=120), now - timedelta(seconds=60))


def _run(world, *, receipt=FENCED, final=FINAL, lapse=True, stalled=True, cancel=driver_cancel):
    """Route started, the lease lapses, then the stop: ``cancel`` runs just before the provider
    stop is written (the live driver's own ``worker_cancel`` by default; None skips it)."""
    world.to_route_started()
    if lapse:
        _lapse_leases(world, stalled=stalled)
    original = world.terminate_route

    def terminate(**kwargs):
        if cancel is not None:
            cancel(world)
        original(**kwargs)

    world.terminate_route = terminate
    world.run_to_outcome(passed=False, outputs=False, guardian_final=final, receipt_extra=receipt)


def _not_passed_with(world, code):
    attempt = _settled(world)
    assert (
        attempt["status"] == "failed_permanent"
        and attempt["failure_class"] in SALAD_NOT_PASSED_CLASSES
    )
    assert [(e["rule"], e["code"]) for e in _refusal_events(world)] == [
        ("control_fence_nothing_ran", code)
    ]
    assert len(_attempts(world)) == 1


def _settled(world):
    world.tick_until(lambda: world.attempt()["failure_class"] is not None)
    world.tick(2)
    return world.attempt()


def _refusal_events(world):
    with world.env.store.runner_connection() as connection:
        rows = connection.execute(
            "SELECT payload_json FROM events WHERE event_type=?", (REFUSED,)
        ).fetchall()
    return [json.loads(r["payload_json"]) for r in rows]


def _admitted(tmp_path):
    world = _world(tmp_path)
    _run(world)
    world.tick_until(lambda: len(_attempts(world)) >= 2)
    return world, dict(_attempts(world)[0])


def _refusal_with(world, first, *, receipt=None, final=None, attempt=None):
    with world.env.store.runner_connection() as connection:
        if receipt is not None:
            connection.execute(
                "UPDATE campaign_salad_attempts SET live_receipt_json=? WHERE attempt_id=?",
                (json.dumps(receipt), first["id"]),
            )
        if final is not None:
            connection.execute(
                "UPDATE campaign_salad_attempts SET guardian_final_json=? WHERE attempt_id=?",
                (json.dumps(final), first["id"]),
            )
        return control_fence_nothing_ran_refusal(connection, attempt or first, DETAIL)


# -- admitted ------------------------------------------------------------------------------


def test_control_fenced_run_with_nothing_begun_is_retryable_without_opt_in(tmp_path):
    world, first = _admitted(tmp_path)
    assert (first["status"], first["failure_class"]) == (
        "failed_transient",
        INFRA_SALAD_STOPPED_NO_OUTPUT,
    )
    assert "control fenced the lease; nothing ran" in first["failure_detail"]
    assert "custody_stop_or_reconnect_unresolved" in first["failure_detail"]
    with world.env.store.runner_connection() as connection:
        assert control_fence_nothing_ran_refusal(connection, first, DETAIL) is None
    assert _refusal_events(world) == []


def test_spends_one_infra_retry_and_keeps_settlement(tmp_path_factory):
    world, first = _admitted(tmp_path_factory.mktemp("on"))
    assert "retry 1 of 1 allowed" in first["failure_detail"]
    assert infra_attempts(_attempts(world)) == 1
    second = _attempts(world)[1]
    assert second["attempt"] == 2 and second["grant_id"] != first["grant_id"]
    # The same run refused (custody began) settles as salad_not_passed: the same amounts.
    other = _world(tmp_path_factory.mktemp("off"))
    _run(other, receipt=dict(FENCED, custody_work_begun=True))
    other.tick_until(lambda: other.status() == "failed")
    before = other.attempt()
    assert before["failure_class"] in SALAD_NOT_PASSED_CLASSES
    world.tick_until(
        lambda: (
            world.row("SELECT settled_cents FROM campaign_stage_attempts WHERE id=?", first["id"])[
                "settled_cents"
            ]
            is not None
        )
    )
    after = world.row("SELECT * FROM campaign_stage_attempts WHERE id=?", first["id"])
    assert after["settled_cents"] == before["settled_cents"]
    assert after["hold_cents"] == before["hold_cents"]


def test_retry_budget_exhausted_fails_under_the_same_class(tmp_path):
    world = _world(tmp_path, infra=0)
    _run(world)
    world.tick_until(lambda: world.status() == "failed")
    attempt = world.attempt()
    assert (attempt["status"], attempt["failure_class"]) == (
        "failed_permanent",
        INFRA_SALAD_STOPPED_NO_OUTPUT,
    )
    assert "no infrastructure retry left" in attempt["failure_detail"]


# -- refused (each line of the rule) ---------------------------------------------------------


def test_refuses_custody_word_missing(tmp_path):
    world, first = _admitted(tmp_path)
    receipt = {k: v for k, v in FENCED.items() if k != "custody_work_begun"}
    assert _refusal_with(world, first, receipt=receipt) == "custody_word_missing"
    assert (
        _refusal_with(world, first, receipt=dict(FENCED, custody_work_begun=None))
        == "custody_word_missing"
    )


def test_refuses_custody_begun(tmp_path):
    world = _world(tmp_path)
    _run(world, receipt=dict(FENCED, custody_work_begun=True))
    attempt = _settled(world)
    assert (
        attempt["status"] == "failed_permanent"
        and attempt["failure_class"] in SALAD_NOT_PASSED_CLASSES
    )
    assert len(_attempts(world)) == 1


def test_refuses_nonzero_exit_in_receipt(tmp_path):
    world, first = _admitted(tmp_path)
    assert _refusal_with(
        world, first, receipt=dict(FENCED, guardian_container_exit={"code": 1})
    ) == ("custody_or_exit_recorded")
    assert _refusal_with(
        world, first, receipt=dict(FENCED, route_ended="container_exited_nonzero")
    ) == ("container_exited_nonzero")


def test_refuses_exit_in_events(tmp_path):
    world, first = _admitted(tmp_path)
    exited = dict(NO_EVENTS, outcome="read", events=["instance_exited"])
    assert _refusal_with(world, first, final=dict(FINAL, start_events=exited)) == (
        "start_events_show_exit"
    )
    code = dict(NO_EVENTS, outcome="read", exit_codes=[2])
    assert _refusal_with(world, first, final=dict(FINAL, start_events=code)) == (
        "start_events_show_exit"
    )
    assert _refusal_with(world, first, final=dict(FINAL, start_events=None)) == (
        "start_events_missing"
    )
    quota = dict(NO_EVENTS, outcome="log_quota_exhausted")
    assert _refusal_with(world, first, final=dict(FINAL, start_events=quota)) == (
        "start_events_unreadable"
    )


def test_refuses_workload_exit_code(tmp_path):
    world, first = _admitted(tmp_path)
    assert _refusal_with(world, first, final=dict(FINAL, workload_exit_code=0)) == (
        "workload_exit_recorded"
    )


def test_refuses_container_log(tmp_path):
    world, first = _admitted(tmp_path)
    assert _refusal_with(
        world,
        first,
        final=dict(FINAL, container_log={"outcome": "unavailable", "reason": "not_read"}),
    ) == ("guardian_final_names_other_class")


def test_refuses_output_retained(tmp_path):
    world, first = _admitted(tmp_path)
    for receipt in (
        dict(FENCED, control_cancel={"output_retained": True}),
        dict(FENCED, output_sha256="a" * 64),
        dict(FENCED, outputs=[{"name": "output.json"}]),
    ):
        assert _refusal_with(world, first, receipt=receipt) == "output_retained"


def test_refuses_manifest_present(tmp_path):
    world, first = _admitted(tmp_path)
    assert _refusal_with(world, first, attempt=dict(first, manifest_id="m")) == "output_collected"


def test_refuses_create_rejection(tmp_path):
    world, first = _admitted(tmp_path)
    receipt = dict(FENCED, create_rejection={"status": 400})
    assert _refusal_with(world, first, receipt=receipt) == "create_rejection"


def test_refuses_workload_failed_cause(tmp_path):
    world, first = _admitted(tmp_path)
    final = dict(FINAL, stop_cause="workload_failed:entry")
    assert _refusal_with(world, first, final=final) == "stop_cause_not_control_cancel"


def test_refuses_stop_cause_unrecorded(tmp_path):
    world, first = _admitted(tmp_path)
    final = {k: v for k, v in FINAL.items() if k != "stop_cause"}
    receipt = {k: v for k, v in FENCED.items() if k != "guardian_stop_cause"}
    assert _refusal_with(world, first, final=final, receipt=receipt) == "stop_cause_unrecorded"


def test_refuses_deadline_or_budget_cancel(tmp_path):
    world, first = _admitted(tmp_path)
    for cls in ("deadline", "budget", "execution_complete", "prestart", "error"):
        receipt = dict(FENCED, cancel_cause={"class": cls})
        assert _refusal_with(world, first, receipt=receipt) == "cancel_cause_not_liveness"
    for cause in ("deadline", "cost_cap"):
        final = dict(FINAL, stop_cause=cause)
        assert _refusal_with(world, first, final=final) == "stop_cause_not_control_cancel"


def test_refuses_owner_cancel(tmp_path):
    world, first = _admitted(tmp_path)
    with world.env.store.runner_connection() as connection:
        campaign = connection.execute(
            "SELECT * FROM campaigns WHERE id=?", (first["campaign_id"],)
        ).fetchone()
        world.env.store.record_runner_event(
            connection, dict(campaign), "campaign.cancel_requested", {"reason": "owner"}
        )
    assert _refusal_with(world, first) == "campaign_stopping"


def test_refuses_grant_cancel_command(tmp_path):
    world, first = _admitted(tmp_path)
    with world.env.store.runner_connection() as connection:
        campaign = connection.execute(
            "SELECT * FROM campaigns WHERE id=?", (first["campaign_id"],)
        ).fetchone()
        world.env.store.record_runner_event(
            connection,
            dict(campaign),
            "execution.grant_cancel_requested",
            {"grant_id": first["grant_id"]},
        )
    assert _refusal_with(world, first) == "grant_cancel_requested"


def test_live_order_startup_class_takes_the_answered_shape_first(tmp_path):
    """Unpatched: with the events read answered, ADR 0303 already retries the smoke-00 shape as
    ``infra_salad_startup_no_work``; the fence rule, read directly, agrees through the driver's
    own ``worker_cancel``."""
    world = _world(tmp_path)
    _run(world)
    world.tick_until(lambda: world.attempt()["failure_class"] is not None)
    first = dict(_attempts(world)[0])
    assert (first["status"], first["failure_class"]) == (
        "failed_transient",
        "infra_salad_startup_no_work",
    )
    probe = dict(first, salad_verdict="failed")
    with world.env.store.runner_connection() as connection:
        assert control_fence_nothing_ran_refusal(connection, probe, DETAIL) is None
    assert _refusal_events(world) == []


def test_refuses_a_persons_cancel_of_the_same_shape(tmp_path):
    """The smoke-00 shape, but a person cancelled the grant before the driver's own cancel."""

    def person_then_driver(world):
        human_grant_cancel(world)
        driver_cancel(world)

    world = _world(tmp_path)
    _run(world, cancel=person_then_driver)
    _not_passed_with(world, "grant_cancel_requested")


def test_refuses_when_no_worker_cancel_is_recorded(tmp_path):
    world = _world(tmp_path)
    _run(world, cancel=None)
    _not_passed_with(world, "worker_cancel_unrecorded")


def test_refuses_lapse_without_a_recorded_control_stall(tmp_path):
    world = _world(tmp_path)
    _run(world, stalled=False)  # e.g. after a control restart: the lapse cannot be attributed
    _not_passed_with(world, "control_stall_unrecorded")


def test_refuses_worker_cancel_without_executor_authority(tmp_path):
    world, first = _admitted(tmp_path)
    state = world.route_state()
    state["stop_provenance"] = dict(state["stop_provenance"], cancel_authority="owner")
    state["revision"] += 1
    world._append("remote_execution.state", state, state["revision"])
    assert _refusal_with(world, first) == "grant_cancel_requested"


def test_refuses_unread_events(tmp_path):
    world, first = _admitted(tmp_path)
    for outcome in ("unavailable", "log_quota_exhausted"):
        final = dict(FINAL, start_events=dict(NO_EVENTS, outcome=outcome))
        assert _refusal_with(world, first, final=final) == "start_events_unreadable"


def test_unread_events_keep_not_passed(tmp_path):
    world = _world(tmp_path)
    _run(world, final=dict(FINAL, start_events=UNREAD))
    _not_passed_with(world, "start_events_unreadable")


def test_refuses_campaign_stopping(tmp_path):
    world, first = _admitted(tmp_path)
    with world.env.store.runner_connection() as connection:
        connection.execute(
            "UPDATE campaigns SET stop_reason='stage_failed' WHERE id=?", (first["campaign_id"],)
        )
    assert _refusal_with(world, first) == "campaign_stopping"


def test_refuses_fence_origin_unproven(tmp_path):
    world = _world(tmp_path)
    _run(world, lapse=False)  # the lease never lapsed: nothing shows control's own fence
    attempt = _settled(world)
    assert (
        attempt["status"] == "failed_permanent"
        and attempt["failure_class"] in SALAD_NOT_PASSED_CLASSES
    )
    assert [(e["rule"], e["code"]) for e in _refusal_events(world)] == [
        ("control_fence_nothing_ran", "fence_origin_unproven")
    ]


def test_recheck_in_write_transaction_reverts_to_not_passed(tmp_path, monkeypatch):
    calls = []
    real = campaign_runner.control_fence_nothing_ran_refusal

    def flaky(connection, attempt, detail):
        calls.append(attempt["id"])
        found = real(connection, attempt, detail)
        return found if len(calls) == 1 else "fence_origin_unproven"

    monkeypatch.setattr(campaign_runner, "control_fence_nothing_ran_refusal", flaky)
    world = _world(tmp_path)
    _run(world)
    attempt = _settled(world)
    assert len(calls) >= 2
    assert (
        attempt["status"] == "failed_permanent"
        and attempt["failure_class"] in SALAD_NOT_PASSED_CLASSES
    )
    assert len(_attempts(world)) == 1
    assert [e["code"] for e in _refusal_events(world)] == ["fence_origin_unproven"]


def test_refusal_code_is_recorded_once(tmp_path):
    world = _world(tmp_path)
    _run(world, receipt=dict(FENCED, custody_work_begun=True))
    _settled(world)
    world.tick(3)
    events = _refusal_events(world)
    assert len(events) == 1
    assert events[0]["rule"] == "control_fence_nothing_ran"
    assert events[0]["code"] == "custody_or_exit_recorded"
    assert events[0]["stage_key"] == "g1" and events[0]["attempt"] == 1
