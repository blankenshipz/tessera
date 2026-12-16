"""ADR 0329: the live check's stop tail ends on a fenced lease plus control's own confirmed stop.

The smoke shape of 2026-12-15: control fences the lease, the driver leaves the poll loop through
control's cancel, the guardian never reports the stop in the form the tail waits for, and custody
work had begun (so ADR 0315's rule does not apply). The tail used to hold the route for the whole
route window. Fakes on a fake clock only (no network, no provider, no control database).
"""

from __future__ import annotations

import pytest
from test_salad_live_check_fenced_stop import WINDOW, drive
from test_salad_live_check_precustody_tail import PrecustodySession

from tessera_control.salad_live_check import (
    FENCED_REFUSED_READS,
    FENCED_STOP_CONFIRMATIONS,
    ROUTE_ENDED_FENCED_STOPPED,
    STOP_CONFIRM_SECONDS,
    STOP_TAIL_CAP_SECONDS,
    TAIL_ENDED_CAP,
    TAIL_ENDED_FENCED_READS_REFUSED,
    _read_refused_before_call,
)


def begun(**kwargs):
    """Custody work had begun and no runtime status line: only the new rule can end the tail."""
    return PrecustodySession(begun=True, log=None, **kwargs)


def tail_observes(session):
    return session.actions[session.actions.index("stop") + 1 :].count("observe")


def test_a_fenced_lease_and_two_stopped_reads_end_the_tail():
    session = begun()
    receipt = drive(session)
    assert session.now <= session.started_at + session.stopped_at + STOP_CONFIRM_SECONDS
    assert receipt["stop_tail_ended"] == ROUTE_ENDED_FENCED_STOPPED
    # Never a pass, never a confirmation the driver did not see; one stop, nothing deleted.
    assert receipt["status"] != "passed"
    assert receipt["stop_confirmed"] is False and receipt["provider_stop_confirmed"] is False
    assert "stop_tail_bounded" not in receipt
    assert session.actions.count("stop") == 1 and "delete" not in session.actions


def test_it_takes_exactly_the_two_consecutive_reads():
    session = begun(fenced_at=100, stopped_at=100)
    drive(session)
    assert tail_observes(session) == FENCED_STOP_CONFIRMATIONS


def test_one_read_that_is_not_stopped_resets_the_count():
    # Every other read flaps back to running: never two in a row, so the earlier bound stays.
    session = begun(flaps=range(0, 4000, 2))
    receipt = drive(session)
    assert receipt["stop_tail_ended"] == TAIL_ENDED_CAP  # the absolute cap, held by the executor
    assert session.now >= session.started_at + session.fenced_at + STOP_TAIL_CAP_SECONDS


@pytest.mark.parametrize("counts", ["running", "unknown"])
def test_a_running_group_or_unknown_counts_never_end_the_tail_this_way(counts):
    session = begun(counts=counts)
    receipt = drive(session)
    assert receipt.get("stop_tail_ended") != ROUTE_ENDED_FENCED_STOPPED


def test_an_unfenced_route_is_unchanged():
    session = begun(fence=False, cause=None)
    receipt = drive(session)
    assert session.now >= WINDOW
    assert "stop_tail_ended" not in receipt


def test_a_probe_that_raises_is_not_a_fence():
    session = begun()

    def broken(route):
        raise RuntimeError("probe failed")

    session.lease_fenced = broken
    receipt = drive(session)
    assert receipt.get("stop_tail_ended") != ROUTE_ENDED_FENCED_STOPPED


def test_retained_output_is_never_cut_short():
    session = begun()
    session.proof["output_retained"] = True
    receipt = drive(session)
    assert "stop_tail_ended" not in receipt


class RefusedReads(PrecustodySession):
    """From the fence on, the trusted server refuses every observe before the provider call:
    the recorded readback is unknown and carries the closed ``recheck_refused`` token."""

    def __init__(self, *, refused=None, **kwargs):
        super().__init__(begun=True, log=None, **kwargs)
        self.refused = refused

    def dispatch(self, route, action):
        state = super().dispatch(route, action)
        if action != "observe" or not self._failed():
            return state
        if self.refused is not None and self.observes in self.refused:
            return state
        return dict(
            state,
            provider_status="unknown",
            termination_confirmed=False,
            effects=[{"id": "e1", "action": "observe"}],
            receipts=[{"effect_id": "e1", "proxy_presend": "recheck_refused"}],
        )


def test_a_fenced_driver_whose_reads_are_refused_leaves_for_the_executor_to_hold():
    session = RefusedReads(fenced_at=100, stopped_at=100)
    receipt = drive(session)
    assert receipt["stop_tail_ended"] == TAIL_ENDED_FENCED_READS_REFUSED
    assert TAIL_ENDED_FENCED_READS_REFUSED == "lease_fenced_reads_refused"
    # Held by the executor for the guardian's confirmed stop (ADR 0266), never released here.
    assert receipt["stop_tail_bounded"] is True
    assert receipt["stop_confirmed"] is False and receipt["provider_stop_confirmed"] is False
    assert receipt["status"] != "passed"
    assert tail_observes(session) == FENCED_REFUSED_READS
    assert session.actions.count("stop") == 1


def test_refused_reads_on_an_unfenced_lease_do_not_end_the_tail():
    session = RefusedReads(fence=False, cause=None)
    session.lease_fenced = lambda route: False
    receipt = drive(session)
    assert receipt.get("stop_tail_ended") != TAIL_ENDED_FENCED_READS_REFUSED


def test_a_read_that_goes_through_resets_the_refused_count():
    # Every third observe is answered (running): never three refusals in a row.
    session = RefusedReads(counts="running", refused=range(0, 6000, 3))
    receipt = drive(session)
    assert receipt.get("stop_tail_ended") != TAIL_ENDED_FENCED_READS_REFUSED


def test_the_refused_read_predicate_needs_the_newest_observe_and_a_closed_token():
    state = {
        "effects": [{"id": "e1", "action": "observe"}],
        "receipts": [{"effect_id": "e1", "proxy_presend": "recheck_refused"}],
    }
    assert _read_refused_before_call(state) is True
    assert _read_refused_before_call(dict(state, receipts=[{"effect_id": "e0"}])) is False
    other = [{"effect_id": "e1", "proxy_presend": "tls_timeout"}]  # a transport failure
    assert _read_refused_before_call(dict(state, receipts=other)) is False
    stop = [{"id": "e1", "action": "stop"}]
    assert _read_refused_before_call(dict(state, effects=stop)) is False
    assert _read_refused_before_call({"effects": [], "receipts": []}) is False
    assert _read_refused_before_call({}) is False
