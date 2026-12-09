"""ADR 0266: a ``container_exited_nonzero`` receipt with an unconfirmed stop still gets the
executor's group-stop hold (ADR 0160).

The receipt reason names why the run ended; the stop is unconfirmed while neither
``stop_confirmed`` nor ``provider_stop_confirmed`` is true. In the Dec 5 2026 incident shape (the
guardian stopped and sealed the exact group, control's own observe never confirmed it) the
executor must report the guardian's confirmed stop as control termination evidence before the
outcome, the hold must settle, and the attempt must classify as
``salad_container_exited_nonzero``. Fakes and fake clocks only: no network, no provider.
"""

from __future__ import annotations

import json

from test_campaign_salad_executor import FakeControl, Harness, item
from test_salad_route_ended_promptly import ExitedSession, drive

from tessera_control.campaign_provider_salad import SaladRouteProvider
from tessera_control.campaign_salad_executor import (
    GROUP_STOP_MARKER,
    STOP_PENDING_FINAL_REASONS,
    STOP_UNRESOLVED_REASONS,
)
from tessera_control.salad_exit_watch import NONZERO_EXIT_CAUSE
from tessera_control.salad_live_check import _write_receipt

GROUP = "group-1"
EXITED_ONE = {"outcome": "read", "events": ["instance_exited"], "exit_codes": [1], "machines": 1}
CRASH_FINAL = {
    "status": "stopped",
    "reason": NONZERO_EXIT_CAUSE,
    "start_events": EXITED_ONE,
    "container_log": {"outcome": "unavailable", "reason": "not_read"},
}


class IncidentControl(FakeControl):
    """Control never confirmed termination of the created group; the guardian's status for the
    exact group is scripted. A group-stop report is recorded as control's termination evidence
    (``provider_group_stopped``)."""

    def __init__(self, stops):
        super().__init__()
        self.stops = list(stops)
        self.state = dict(
            self.state,
            provider_id=GROUP,
            termination_confirmed=False,
            effects=[{"action": "create"}, {"action": "start"}, {"action": "stop"}],
        )
        self.final = CRASH_FINAL
        self.termination_evidence: list[tuple[str, str]] = []

    def guardian_stop(self, route_id):
        self._c("guardian_stop", route_id)
        return self.stops.pop(0) if len(self.stops) > 1 else self.stops[0]

    def report_group_stopped(self, lease_id, epoch, operation_id, provider_id, observed_at):
        self._c("report_group_stopped", provider_id)
        self.termination_evidence.append(("provider_group_stopped", provider_id))


class _Never(dict):
    """Group-stop recheck pacing disabled (the guardian is read every pass)."""

    def get(self, key, default=None):
        return 0.0

    def __setitem__(self, key, value):
        pass


def _incident_receipt():
    session = ExitedSession(refuse_beat=True, control_confirms=False)
    receipt = drive(session)
    assert receipt["reason"] == NONZERO_EXIT_CAUSE
    assert receipt["stop_confirmed"] is False
    assert receipt.get("provider_stop_confirmed") is not True
    assert receipt["status"] != "passed"
    return json.loads(json.dumps(receipt))


def _run(h, receipt, passes=6):
    """The child ran and wrote this receipt (a created group, the stop never confirmed); the
    executor finishes the attempt from the receipt on disk."""
    receipts = h.executor._route_dir("route_1") / "receipts"
    receipts.mkdir(mode=0o700, parents=True)
    _write_receipt(receipts, receipt)
    h.control.items = [item("executing")]
    actions = []
    for _ in range(passes):
        if "record_outcome" in h.names():
            break
        actions += h.executor.run_once()
    return actions


def _classify(guardian_final):
    provider = SaladRouteProvider.__new__(SaladRouteProvider)

    class _Rt:
        def _one(self, sql, args):
            return {"guardian_final_json": json.dumps(guardian_final)}

    attempt = {"id": "a1", "salad_verdict": "failed", "salad_evidence_digest": "d" * 64}
    return provider.observe(_Rt(), attempt)


def test_the_final_exit_reason_is_held_for_an_unconfirmed_stop():
    assert NONZERO_EXIT_CAUSE in STOP_PENDING_FINAL_REASONS
    assert not STOP_PENDING_FINAL_REASONS & STOP_UNRESOLVED_REASONS


def test_the_incident_receipt_reports_the_guardian_stop_then_settles_and_classifies(tmp_path):
    receipt = _incident_receipt()
    control = IncidentControl(
        [
            # The guardian has not sealed yet on the first look, then names the exact group
            # stopped (exact terminal, custody sealed).
            dict(provider_id=GROUP, status="armed", reason="armed"),
            dict(provider_id=GROUP, status="stopped", reason="exact_terminal_and_sealed"),
        ]
    )
    h = Harness(tmp_path, control)
    h.executor._group_stop_next = _Never()
    actions = _run(h, receipt)
    names = [a["action"] for a in actions]

    # Held while the guardian had not confirmed the exact group stopped: no outcome then.
    assert "finish_deferred" in names
    assert names.index("finish_deferred") < names.index("outcome_recorded")
    # The guardian's confirmed stop reached control as termination evidence, once, before the
    # outcome; the hold then settled with one outcome.
    assert control.termination_evidence == [("provider_group_stopped", GROUP)]
    assert h.names().count("report_group_stopped") == 1
    assert h.names().index("report_group_stopped") < h.names().index("record_outcome")
    assert names.index("group_stop_reported") < names.index("outcome_recorded")
    assert h.names().count("record_outcome") == 1
    marker = json.loads((tmp_path / "work" / "route_1" / GROUP_STOP_MARKER).read_text())
    assert marker["reported"] is True and marker["provider_id"] == GROUP
    assert ("outcome_recorded", "no_manifest") in [(a["action"], a["detail"]) for a in actions]
    assert ("attempt_ended_without_manifest", NONZERO_EXIT_CAUSE) in [
        (a["action"], a["detail"]) for a in actions
    ]

    # The outcome carries the receipt and the guardian's final; control classifies from the
    # guardian's record: exit 1 on one machine is the permanent workload failure.
    payload = next(c for c in control.calls if c[0] == "record_outcome")[2]
    assert payload["live_receipt"]["reason"] == NONZERO_EXIT_CAUSE
    observation = _classify(payload["guardian_final"])
    assert observation.failure_class == "salad_container_exited_nonzero"
    assert observation.outcome == "failed_permanent"


def test_a_guardian_that_never_confirms_holds_bounded_and_reports_nothing(tmp_path):
    receipt = _incident_receipt()
    control = IncidentControl([dict(provider_id=GROUP, status="armed", reason="armed")])
    h = Harness(tmp_path, control)
    h.executor._group_stop_next = _Never()
    actions = _run(h, receipt, passes=3)
    names = [a["action"] for a in actions]
    assert "report_group_stopped" not in h.names()
    assert "record_outcome" not in h.names()
    assert names.count("finish_deferred") >= 1
    assert control.termination_evidence == []


def test_a_confirmed_stop_with_the_exit_reason_is_not_held(tmp_path):
    session = ExitedSession()  # control confirms the exact group after the seal
    receipt = json.loads(json.dumps(drive(session)))
    assert receipt["reason"] == NONZERO_EXIT_CAUSE and receipt["stop_confirmed"] is True
    control = IncidentControl([dict(provider_id=GROUP, status="armed", reason="armed")])
    h = Harness(tmp_path, control)
    h.executor._group_stop_next = _Never()
    actions = _run(h, receipt, passes=1)
    assert "guardian_stop" not in h.names()
    assert "finish_deferred" not in [a["action"] for a in actions]
    assert h.names().count("record_outcome") == 1
