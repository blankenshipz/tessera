"""ADR 0263: an attempt that ends without a manifest emits one closed terminal journal action.

Fakes only (no subprocess, no network, no Salad). The executor journals
``attempt_ended_without_manifest`` with a closed reason once per attempt, after control accepted
the terminal report (an outcome with no manifest, a no-receipt report, a lost route), also across
a restart; a normal completion journals ``outcome_recorded manifest`` and nothing else of the
kind. Control's ``campaign.salad_outcome_recorded`` event carries the same closed reason only when
no manifest is linked.
"""

from __future__ import annotations

import json

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset, salad_stage  # noqa: F401
from test_campaign_salad_executor import PROFILE, RECEIPT, WORKER, FakeControl, Harness, item

from tessera_control import campaign_salad_executor as module
from tessera_control.campaign_salad_executor import NO_MANIFEST_MARKER, ROUTE_LOST_MARKER
from tessera_control.salad_no_manifest import (
    NO_MANIFEST_ACTION,
    NO_MANIFEST_EVENT_FIELD,
    NO_MANIFEST_REASONS,
    outcome_reason,
)

EXITED_ONE = {"outcome": "read", "events": ["instance_exited"], "exit_codes": [1], "machines": 1}
# The early-crash case: the guardian stopped the group after the workload's exit 1, with the
# container-log read already recorded (so the finish is not deferred for it).
CRASH_FINAL = {
    "status": "stopped",
    "reason": "container_exited_nonzero",
    "start_events": EXITED_ONE,
    "container_log": {"outcome": "unavailable", "reason": "not_read"},
}
CRASH_RECEIPT = dict(
    RECEIPT, status="inconclusive", reason="guardian_stopped", stop_confirmed=False
)


def _signals(notes):
    return [(n["attempt_id"], n["detail"]) for n in notes if n["action"] == NO_MANIFEST_ACTION]


def _restart(h, control, runner=None):
    """A new executor process over the same configuration and work directory."""
    return module.SaladCampaignExecutor(
        h.config,
        PROFILE,
        control,
        worker_principal_id=WORKER,
        route_runner=runner or (lambda *a: None),
        importer=lambda *a: [],
        sleep=lambda _s: None,
    )


def _actions(notes):
    return [n["action"] for n in notes]


def test_an_early_exit_without_a_manifest_signals_once_with_a_closed_reason(tmp_path):
    h = Harness(tmp_path, receipt=CRASH_RECEIPT)
    h.control.final = CRASH_FINAL
    h.control.items = [item("route_started")]
    notes = h.executor.run_once()
    assert ("outcome_recorded", "no_manifest") in [(n["action"], n["detail"]) for n in notes]
    assert _signals(notes) == [("att_1", "container_exited_nonzero")]
    # The signal follows the accepted outcome, and the journal line is closed JSON.
    assert _actions(notes).index(NO_MANIFEST_ACTION) > _actions(notes).index("outcome_recorded")
    line = json.dumps(notes[_actions(notes).index(NO_MANIFEST_ACTION)], sort_keys=True)
    assert line == (
        '{"action": "attempt_ended_without_manifest", "attempt_id": "att_1", '
        '"detail": "container_exited_nonzero"}'
    )
    marker = tmp_path / "work" / "route_1" / NO_MANIFEST_MARKER
    assert json.loads(marker.read_text()) == {
        "attempt_id": "att_1",
        "reason": "container_exited_nonzero",
    }
    assert marker.stat().st_mode & 0o777 == 0o600
    # Nothing else changed: one outcome, no import, no upload.
    assert h.names().count("record_outcome") == 1 and h.imports == []


def test_a_normal_completion_signals_manifest_only(tmp_path):
    h = Harness(tmp_path)
    h.control.items = [item("route_started")]
    notes = h.executor.run_once()
    assert ("outcome_recorded", "manifest") in [(n["action"], n["detail"]) for n in notes]
    assert _signals(notes) == []
    assert not (tmp_path / "work" / "route_1" / NO_MANIFEST_MARKER).exists()


def test_a_restart_that_replays_the_outcome_signals_no_second_time(tmp_path):
    h = Harness(tmp_path, receipt=CRASH_RECEIPT)
    h.control.final = CRASH_FINAL
    h.control.items = [item("route_started")]
    assert len(_signals(h.executor.run_once())) == 1
    # A restarted executor finds the attempt still ``executing`` (say control's reply was lost)
    # and finishes it again from the receipt on disk: the outcome is replayed, the signal is not.
    receipts = tmp_path / "work" / "route_1" / "receipts"
    receipts.mkdir(exist_ok=True, mode=0o700)
    (tmp_path / "work" / "route_1" / "outputs").mkdir(exist_ok=True, mode=0o700)
    target = receipts / module.RECEIPT_NAME
    target.write_text(json.dumps(CRASH_RECEIPT))
    target.chmod(0o600)
    restarted = _restart(h, h.control)
    h.control.items = [item("executing")]
    notes = restarted.run_once()
    assert ("outcome_recorded", "no_manifest") in [(n["action"], n["detail"]) for n in notes]
    assert _signals(notes) == []
    assert _signals(restarted.run_once()) == []


class _NoReceiptControl(FakeControl):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.state = dict(self.state, provider_id=None, effects=[])

    def record_no_receipt(self, attempt_id, route_id):
        self._c("record_no_receipt", attempt_id, route_id)


def test_a_live_check_exit_without_a_receipt_signals_once_across_a_restart(tmp_path):
    def runner(config_path, receipt_dir, timeout):
        raise module.RouteExitedWithoutReceipt("failed:container_exited")

    control = _NoReceiptControl()
    h = Harness(tmp_path, control, runner=runner)
    control.items = [item("route_started")]
    notes = h.executor.run_once()
    assert _signals(notes) == [("att_1", "live_check_no_receipt")]
    # Still ``executing`` at control: later passes and a restart re-check it, never re-signal.
    control.items = [item("executing")]
    assert _signals(h.executor.run_once()) == []
    restarted = _restart(h, control, runner)
    notes = restarted.run_once()
    assert "record_no_receipt" in [c[0] for c in control.calls]
    assert _signals(notes) == []


class _RouteLostControl(FakeControl):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.lost = []

    def record_route_lost(self, attempt_id, route_id, guardian_final):
        self.lost.append((attempt_id, route_id, guardian_final["status"]))


def test_a_guardian_reconciled_lost_route_signals_once(tmp_path, monkeypatch):
    clock = [1000.0]
    control = _RouteLostControl()
    control.final = {"status": "reconciled", "reason": "orphan"}
    h = Harness(tmp_path, control)
    h.executor.clock = lambda: clock[0]
    (tmp_path / "work" / "route_1").mkdir(parents=True, mode=0o700)
    control.items = [item("executing")]
    seen = []
    for _ in range(6):
        seen += _signals(h.executor.run_once())
        clock[0] += module.ROUTE_LOST_SETTLE_SECONDS
    assert control.lost == [("att_1", "route_1", "reconciled")]
    assert seen == [("att_1", "route_lost_reconciled")]
    assert json.loads((tmp_path / "work" / "route_1" / ROUTE_LOST_MARKER).read_text())["reported"]
    # A restart replays nothing (the route-lost marker), and signals nothing.
    restarted = _restart(h, control)
    assert _signals(restarted.run_once()) == []


@pytest.mark.parametrize(
    "receipt, final, reason",
    [
        pytest.param(CRASH_RECEIPT, CRASH_FINAL, "container_exited_nonzero", id="crash"),
        pytest.param(dict(RECEIPT, status="passed"), None, "receipt_passed", id="passed"),
        pytest.param(dict(RECEIPT, status="inconclusive"), None, "receipt_inconclusive", id="inc"),
        pytest.param({"status": "<script>"}, "garbage", "receipt_other", id="other"),
        pytest.param(
            {"guardian_stop_cause": "allocation_changed", "custody_work_begun": True},
            {"status": "reconciled"},
            "interrupted_after_custody",
            id="moved",
        ),
    ],
)
def test_the_outcome_reason_is_closed(receipt, final, reason):
    assert outcome_reason(receipt, final) == reason
    assert reason in NO_MANIFEST_REASONS


# -- control's outcome event carries the same closed reason --------------------------------


def _final(**over):
    return dict(
        status="stopped",
        reason="container_exited_nonzero",
        orphan=False,
        allocation_uncertain=False,
        escalation_pending=False,
        budget_fenced=False,
        rate_unknown=False,
        published_hourly_rate_usd="0.5",
        estimated_exposure_cents="3.5",
        actual_billed_cost_cents=None,
        observed_at="2026-12-05T03:45:00Z",
        **over,
    )


def test_the_outcome_event_names_the_closed_reason_only_without_a_manifest(tmp_path):
    world = SaladWorld(tmp_path)
    world.to_route_started()
    row = world.salad()
    world.env.store.record_salad_outcome(
        world.worker,
        row["attempt_id"],
        "k-crash",
        dict(
            route_id=row["route_id"],
            live_receipt={"schema": "x", "status": "inconclusive"},
            guardian_final=_final(start_events=EXITED_ONE),
        ),
    )
    event = world.events("campaign.salad_outcome_recorded")[-1]
    assert event["manifest_id"] is None
    assert event[NO_MANIFEST_EVENT_FIELD] == "container_exited_nonzero"


@pytest.mark.parametrize(
    ("receipt", "final", "reason"),
    [
        ({"schema": "x", "status": "passed"}, None, "receipt_passed"),
        ({"schema": "x", "status": "failed"}, {"status": "reconciled"}, "guardian_reconciled"),
    ],
)
def test_the_outcome_event_reason_matches_the_one_reason_function(tmp_path, receipt, final, reason):
    world = SaladWorld(tmp_path)
    world.to_route_started()
    row = world.salad()
    body = dict(route_id=row["route_id"], live_receipt=receipt)
    if final is not None:
        body["guardian_final"] = {**_final(start_events=None), **final}
    world.env.store.record_salad_outcome(world.worker, row["attempt_id"], "k-r", body)
    event = world.events("campaign.salad_outcome_recorded")[-1]
    assert event["manifest_id"] is None
    assert (
        event[NO_MANIFEST_EVENT_FIELD]
        == reason
        == outcome_reason(receipt, body.get("guardian_final"))
    )
