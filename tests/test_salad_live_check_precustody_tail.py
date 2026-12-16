"""ADR 0315: a runtime that failed before custody, on a group control reads stopped with all
four counts zero, ends the live check's stop tail promptly instead of at the route window.

The rehearsal shape: the container's runtime exits on ``failed / custody / identity_timeout``
before any custody call, control fences the lease (its heartbeat is refused from then on, so the
poll loop leaves through control's cancel before ADR 0307's two stopped reads can be counted),
the guardian records ``control_cancel`` and never reports the provider's confirmation, and the
stop tail used to wait for the whole route window holding the route. Fakes on a fake clock only.
"""

from __future__ import annotations

import pytest
from test_salad_live_check_fenced_stop import WINDOW, FencedSession, drive
from test_salad_moved_runtime_exit import status_line, tail

from tessera_control.execution import LeaseFenced
from tessera_control.salad_live_check import (
    ROUTE_ENDED_FAILED_BEFORE_CUSTODY,
    ROUTE_ENDED_FENCED_STOPPED,
    STOP_CONFIRM_SECONDS,
    TAIL_ENDED_CAP,
    _runtime_failed_before_custody,
)

IDENTITY = tail(status_line("custody", detail="identity_timeout"))


class PrecustodySession(FencedSession):
    """The runtime fails before custody at ``fenced_at`` (its status line lands in the guardian's
    container-log tail); with ``fence`` control fences the lease then (heartbeat refused, control's
    authority read says the epoch moved). The guardian never confirms the provider's stop."""

    def __init__(self, *, log=IDENTITY, begun=False, fence=True, cause="control_cancel", **kw):
        super().__init__(fenced=fence, **kw)
        self.log, self.begun, self.fence, self.cause = log, begun, fence, cause

    def _failed(self):
        since = self._since()
        return since is not None and since >= self.fenced_at

    def keepalive(self, route):
        self.keepalives += 1
        if self.fence and self._failed():
            raise LeaseFenced("grant not active")

    def execution_authority(self, route):
        current = not (self.fence and self._failed())
        return {"grant_status": "active", "operation_desired": "admitted", "epoch_current": current}

    def evidence(self, route):
        proof = dict(self.proof, custody_work_begun=self.begun)
        if self._failed():
            proof["stop_cause"] = self.cause
            if self.log is not None:
                proof["container_log"] = self.log
        return proof


def test_the_rehearsal_shape_ends_the_stop_tail_promptly():
    session = PrecustodySession()
    receipt = drive(session)
    stopped = session.started_at + session.stopped_at
    assert session.now <= stopped + STOP_CONFIRM_SECONDS, session.now
    assert receipt["stop_tail_ended"] == ROUTE_ENDED_FAILED_BEFORE_CUSTODY
    assert ROUTE_ENDED_FAILED_BEFORE_CUSTODY == "runtime_failed_before_custody_provider_stopped"
    # Never a pass, never a confirmed stop it did not see; one stop, nothing deleted.
    assert receipt["status"] != "passed"
    assert receipt.get("stop_confirmed") is not True
    assert receipt.get("provider_stop_confirmed") is not True
    assert session.actions.count("start") == 1 and "delete" not in session.actions
    assert session.actions.count("stop") == 1


def test_an_unfenced_run_leaves_the_poll_loop_and_the_tail_on_the_same_facts():
    session = PrecustodySession(fence=False, cause=None)
    receipt = drive(session)
    assert session.now <= session.started_at + session.stopped_at + STOP_CONFIRM_SECONDS
    assert receipt["route_ended"] == ROUTE_ENDED_FAILED_BEFORE_CUSTODY
    assert receipt["stop_tail_ended"] == ROUTE_ENDED_FAILED_BEFORE_CUSTODY
    assert session.actions.count("stop") == 1


LESS = [
    {"begun": True},  # custody work began: ADR 0270's guardian-confirmed bound only
    {"begun": None},  # the guardian never said
    {"log": None},  # no runtime status line, no non-zero exit stop
    {"log": tail(status_line("entry", exit_code=1))},  # the stage argv ran
    {"log": tail(status_line("custody"), status_line("entry_timeout"))},
]


@pytest.mark.parametrize(
    "kwargs",
    [
        *({"fence": False, "cause": None, **less} for less in LESS),
        {"fence": False, "cause": None, "counts": "running"},
        {"fence": False, "cause": None, "counts": "unknown"},
        {"fence": False, "cause": None, "flaps": range(0, 2000, 2)},  # never two in a row
    ],
)
def test_anything_less_keeps_the_route_window(kwargs):
    session = PrecustodySession(**kwargs)
    receipt = drive(session)
    assert session.now >= WINDOW
    assert "stop_tail_ended" not in receipt


@pytest.mark.parametrize(
    "kwargs", [{"counts": "running"}, {"counts": "unknown"}, {"flaps": range(0, 2000, 2)}]
)
def test_a_fenced_tail_without_two_stopped_reads_leaves_at_the_absolute_cap(kwargs):
    # ADR 0329: never this ADR's token; the executor holds for the guardian's confirmed stop.
    session = PrecustodySession(**kwargs)
    receipt = drive(session)
    assert receipt["stop_tail_ended"] == TAIL_ENDED_CAP and receipt["stop_tail_bounded"] is True
    assert session.now < WINDOW


@pytest.mark.parametrize("kwargs", LESS)
def test_anything_less_on_a_fenced_lease_ends_under_the_fenced_rule_instead(kwargs):
    # ADR 0329: the fence plus control's two stopped reads end the tail; never this ADR's token.
    receipt = drive(PrecustodySession(**kwargs))
    assert receipt["stop_tail_ended"] == ROUTE_ENDED_FENCED_STOPPED


def test_retained_output_is_never_cut_short():
    session = PrecustodySession()
    session.proof["output_retained"] = True
    receipt = drive(session)
    assert "stop_tail_ended" not in receipt


def test_the_predicate_needs_the_guardians_no_custody_word():
    base = {"output_retained": False, "custody_work_begun": False, "container_log": IDENTITY}
    assert _runtime_failed_before_custody(base) is True
    assert _runtime_failed_before_custody(dict(base, custody_work_begun=True)) is False
    assert _runtime_failed_before_custody(dict(base, custody_work_begun=None)) is False
    assert _runtime_failed_before_custody(dict(base, output_retained=True)) is False
    assert _runtime_failed_before_custody(dict(base, container_log=None)) is False
    assert _runtime_failed_before_custody(dict(base, container_log={"forged": True})) is False
    exited = dict(base, container_log=None, stop_cause="container_exited_nonzero")
    assert _runtime_failed_before_custody(exited) is True
