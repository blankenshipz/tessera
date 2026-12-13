"""ADR 0307: a fenced lease plus a provider-confirmed stop ends the live check's poll loop.

Fakes on a fake clock only (no network, no provider, no control database): the group runs,
the route's lease is fenced, and control's observe then reads the exact group stopped with all
four instance counts zero (``termination_confirmed``). Two such consecutive reads go to the stop
tail; anything less keeps polling exactly as before.
"""

from __future__ import annotations

import pytest
from test_salad_live_check import LocalSession

from tessera_control import salad_live_check
from tessera_control.salad_live_check import (
    ROUTE_ENDED_FENCED_STOPPED,
    STOP_CONFIRM_SECONDS,
    SaladLiveSession,
    _drive,
)

WINDOW = 6900


class FencedSession(LocalSession):
    """Running until ``fenced_at`` (the lease is fenced), the provider reads the exact group
    stopped from ``stopped_at`` (``counts`` decides whether all four counts are zero) and the
    guardian reports the provider's stop from ``stopped_at``. Heartbeats always go through."""

    def __init__(self, *, fenced_at=100, stopped_at=130, fenced=True, counts="zero", flaps=()):
        super().__init__()
        self.now = 0.0
        self.started_at = None
        self.fenced_at, self.stopped_at = fenced_at, stopped_at
        self.fenced, self.counts, self.flaps = fenced, counts, set(flaps)
        self.observes = 0
        self.proof = dict(
            self.proof,
            output_retained=False,
            stop_confirmed=False,
            provider_stop_confirmed=False,
            custody_work_begun=False,
        )

    def _since(self):
        return None if self.started_at is None else self.now - self.started_at

    def dispatch(self, route, action):
        self.actions.append(action)
        self.record["effects"].append({"action": action})
        if action == "start":
            self.started_at = self.now
        state = self.state(route)
        since = self._since()
        if action != "observe" or since is None:
            return state
        self.observes += 1
        running = dict(state, provider_status="running", desired="run", reallocated=False)
        if since < self.stopped_at:
            return dict(running, termination_confirmed=False)
        if self.counts == "running" or self.observes in self.flaps:
            return dict(running, termination_confirmed=False)
        if self.counts == "unknown":
            # Counts missing or incomplete: control never reads termination as confirmed.
            return dict(running, provider_status="stopped", termination_confirmed=False)
        return dict(running, provider_status="stopped", termination_confirmed=True)

    def lease_fenced(self, route):
        since = self._since()
        return self.fenced is True and since is not None and since >= self.fenced_at

    def evidence(self, route):
        proof = dict(self.proof)
        since = self._since()
        if since is not None and since >= self.stopped_at and self.counts == "zero":
            proof["provider_stop_confirmed"] = True
        return proof


def drive(session, *, max_seconds=WINDOW, max_polls=690):
    def sleep(seconds):
        session.now += seconds

    return _drive(
        session,
        route_id="exact-route",
        source_revision="a" * 40,
        max_seconds=max_seconds,
        max_polls=max_polls,
        sleep=sleep,
        clock=lambda: session.now,
    )


def test_a_fenced_lease_and_a_confirmed_stop_end_the_poll_loop_promptly():
    session = FencedSession()
    receipt = drive(session)
    stopped = session.started_at + session.stopped_at
    assert session.now <= stopped + STOP_CONFIRM_SECONDS, session.now
    assert receipt["route_ended"] == ROUTE_ENDED_FENCED_STOPPED == "lease_fenced_provider_stopped"
    assert receipt["provider_stop_confirmed"] is True
    assert receipt["reason"] == "provider_stopped_custody_unsealed"
    assert receipt["status"] == "inconclusive"
    assert session.actions.count("start") == 1 and "delete" not in session.actions
    assert session.actions.count("stop") == 1


def test_without_the_rule_the_same_run_polls_to_the_route_window():
    session = FencedSession(fenced=False)
    receipt = drive(session)
    assert session.now >= WINDOW
    assert "route_ended" not in receipt


def test_one_confirmed_read_is_not_enough():
    # Every other read after the stop flaps back to running: never two in a row.
    session = FencedSession(flaps=range(0, 2000, 2))
    receipt = drive(session)
    assert session.now >= WINDOW
    assert "route_ended" not in receipt


@pytest.mark.parametrize("counts", ["running", "unknown"])
def test_a_running_group_or_unknown_counts_never_end_the_run(counts):
    session = FencedSession(counts=counts)
    receipt = drive(session)
    assert session.now >= WINDOW
    assert "route_ended" not in receipt


def test_a_failed_read_between_two_confirmed_reads_resets_the_count(monkeypatch):
    session = FencedSession()
    real = session.evidence
    calls = {"n": 0}

    def evidence(route):
        since = session._since()
        if since is not None and since >= session.stopped_at:
            calls["n"] += 1
            if calls["n"] % 2 == 0:
                raise TimeoutError("read stalled")
        return real(route)

    session.evidence = evidence
    seen = []
    original = salad_live_check._route_ended

    def spy(state, proof):
        seen.append(state.get("termination_confirmed"))
        return original(state, proof)

    monkeypatch.setattr(salad_live_check, "_route_ended", spy)
    receipt = drive(session)
    assert session.now >= WINDOW
    assert "route_ended" not in receipt
    assert True in seen  # confirmed reads were seen, never two in a row


def test_a_probe_that_raises_is_not_a_fence():
    session = FencedSession()

    def broken(route):
        raise RuntimeError("probe failed")

    session.lease_fenced = broken
    receipt = drive(session)
    assert session.now >= WINDOW
    assert "route_ended" not in receipt


def test_a_session_without_the_probe_is_never_fenced():
    session = FencedSession()
    session.lease_fenced = None
    receipt = drive(session)
    assert session.now >= WINDOW
    assert "route_ended" not in receipt


def test_retained_output_is_never_cut_short():
    session = FencedSession()
    session.proof["output_retained"] = True
    session.proof["stop_confirmed"] = True
    receipt = drive(session)
    assert "route_ended" not in receipt


def test_the_real_session_reports_only_its_own_recorded_fence():
    session = SaladLiveSession.__new__(SaladLiveSession)
    session.config = {"route_id": "exact-route"}
    session.state = lambda route: {"proposal": {"lease_id": "lease-a", "epoch": 3}}
    assert session.lease_fenced("exact-route") is False
    session._fenced_leases = {("lease-a", 2): "older epoch"}
    assert session.lease_fenced("exact-route") is False
    session._fenced_leases[("lease-a", 3)] = "grant not active"
    assert session.lease_fenced("exact-route") is True
    with pytest.raises(ValueError):
        session.lease_fenced("other-route")
