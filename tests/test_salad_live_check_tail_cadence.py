"""ADR 0329: the stop tail observes the provider every 30 s once two reads show it stopped.

Fakes on a fake clock only. The guardian's status is still read on every pass; only the
provider observe (three provider GETs each) is spaced out.
"""

from __future__ import annotations

from itertools import pairwise

from test_salad_live_check_fenced_stop import WINDOW, drive
from test_salad_live_check_precustody_tail import PrecustodySession

from tessera_control.salad_live_check import (
    STOP_TAIL_CAP_SECONDS,
    TAIL_ENDED_CAP,
    TAIL_STOPPED_OBSERVE_SECONDS,
    TAIL_STOPPED_READS,
    _tail_settled,
)


class Counting(PrecustodySession):
    def __init__(self, **kwargs):
        super().__init__(begun=True, log=None, **kwargs)
        self.evidence_reads = 0
        self.observed_at = []

    def dispatch(self, route, action):
        if action == "observe" and "stop" in self.actions:
            self.observed_at.append(self.now)
        return super().dispatch(route, action)

    def evidence(self, route):
        if "stop" in self.actions:
            self.evidence_reads += 1
        return super().evidence(route)


def test_a_ten_minute_tail_on_a_stopped_group_observes_every_thirty_seconds():
    # Stopped but the counts never read zero and the guardian stays silent: the tail runs to
    # its absolute cap. Two reads at the pass cadence, then one every 30 s.
    session = Counting(counts="unknown", fenced_at=100, stopped_at=100)
    receipt = drive(session)
    assert receipt["stop_tail_ended"] == TAIL_ENDED_CAP
    observes = len(session.observed_at)
    assert observes <= TAIL_STOPPED_READS + STOP_TAIL_CAP_SECONDS // TAIL_STOPPED_OBSERVE_SECONDS
    assert observes >= STOP_TAIL_CAP_SECONDS // TAIL_STOPPED_OBSERVE_SECONDS - 1
    gaps = [b - a for a, b in pairwise(session.observed_at[1:])]
    assert gaps and all(gap >= TAIL_STOPPED_OBSERVE_SECONDS for gap in gaps)
    # The guardian's status is read on every pass, so its confirmation is not delayed.
    assert session.evidence_reads >= 2 * observes
    assert receipt["tail_observes_reused"] == session.evidence_reads - observes


def test_a_group_that_does_not_read_stopped_is_observed_on_every_pass():
    session = Counting(counts="running", fenced_at=100, stopped_at=100)
    receipt = drive(session)
    assert receipt["stop_tail_ended"] == TAIL_ENDED_CAP
    assert "tail_observes_reused" not in receipt
    assert len(session.observed_at) == session.evidence_reads


def test_a_read_that_is_not_stopped_returns_to_the_pass_cadence():
    # Every third fresh observe reads running again: never two settled reads in a row twice.
    session = Counting(counts="unknown", flaps=range(0, 9000, 3), fenced_at=100, stopped_at=100)
    drive(session)
    slow = Counting(counts="unknown", fenced_at=100, stopped_at=100)
    drive(slow)
    assert len(session.observed_at) > len(slow.observed_at)


def test_the_guardians_confirmation_is_seen_on_a_reused_pass():
    session = Counting(counts="unknown", fenced_at=100, stopped_at=100)
    real = session.evidence

    def evidence(route):
        proof = real(route)
        if session.evidence_reads >= 4:  # two fresh passes, then on a reused one
            proof["provider_stop_confirmed"] = True
        return proof

    session.evidence = evidence
    receipt = drive(session)
    assert receipt["provider_stop_confirmed"] is True
    assert len(session.observed_at) == TAIL_STOPPED_READS
    assert session.now < WINDOW


def test_a_completed_run_slows_down_only_once_control_confirmed_termination():
    stopped = {"provider_status": "stopped", "termination_confirmed": False}
    assert _tail_settled(stopped, False) is True
    assert _tail_settled(stopped, True) is False
    assert _tail_settled(dict(stopped, termination_confirmed=True), True) is True
    assert _tail_settled(dict(stopped, reallocated=True), False) is False
    assert _tail_settled({"provider_status": "unknown"}, False) is False
    assert _tail_settled({"provider_status": "running"}, False) is False
