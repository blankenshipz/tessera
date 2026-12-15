"""Phase cadence of the guardian loop's provider poll, and why a slower first sighting is still
charged in full (v0.150.0 lane 6).

A bound, armed frame whose read positively showed nothing running yet is polled every 15 s; a
frame that is (or ever was) running, or whose read failed or was ambiguous, every 5 s; a stopping
frame every 2 s for its first 20 s, then every 5 s. Accrual is backdated to the last poll that
positively saw nothing running, and the running cap's start is shifted back by how much the
interval before the first sighting exceeded 5 s, so the worst case equals the 5 s cadence.

Real guardian (``SaladSafetyService``) with the fake provider only: no Salad call.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric import ec
from test_salad_safety_service import (
    GROUP,
    Provider,
    claims,
    make_service,
    reservation,
    signed,
)

from tessera_control import salad_safety_service as guardian

T0 = 100.0
RUN = guardian.RUNNING_POLL_SECONDS
SLOW = guardian.PRESTART_POLL_SECONDS
READS = {"read_group", "read_instance"}


def test_the_cadence_constants():
    assert (RUN, SLOW) == (5, 15)
    assert guardian.STOP_CONFIRM_POLL_SECONDS == 2
    assert guardian.STOP_CONFIRM_FAST_SECONDS == 20


class Frame:
    """One bound frame on a real guardian at the shipped (slow) pre-start cadence."""

    def __init__(self, root, prestart=SLOW, seconds=300):
        root.chmod(0o700)
        self.clock = [T0]
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.provider = Provider()
        self.service = make_service(root, lambda: self.clock[0], self.key, self.provider)
        self.service.prestart_poll_seconds = prestart
        self.body = reservation(seconds=seconds, workload_seconds=60)
        self.reservation = self.body["reservation"]
        self.service.loop()
        self.service.admin(self.body)
        self.admin("bind", provider_id=GROUP, allocation_id=None)
        self.allocating()

    def admin(self, operation, **extra):
        return self.service.admin(dict(operation=operation, reservation=self.reservation, **extra))

    def row(self):
        return self.service._row(self.reservation)

    def allocating(self):
        self.provider.state, self.provider.instance_state = "pending", "allocating"
        self.provider.machine = None

    def running(self):
        self.provider.state, self.provider.instance_state = "running", "running"
        self.provider.machine = Provider().machine

    def step(self, seconds=RUN):
        """Advance, run one pass, heartbeat; True when this pass read the provider."""
        self.clock[0] += seconds
        before = sum(call in READS for call in self.provider.calls)
        self.service.loop()
        try:
            self.admin("heartbeat")
        except ValueError:
            pass  # a stopping or not-yet-custodied frame refuses it; the cadence is under test
        return sum(call in READS for call in self.provider.calls) > before

    def interval(self):
        """The next poll's distance from now, as the loop scheduled it."""
        return self.service.next_poll[self.reservation] - self.clock[0]

    def begin_once(self):
        execution = self.body["proposal"]["selection"]["salad"]
        request = self.service._request(execution["execution"]["argv"])
        payload = claims()
        payload["salad_workload_name"] = (
            f"{execution['organization']}-{execution['project']}-{execution['group']}"
        )
        token = signed(self.key, payload)
        return self.service.workload("/v1/workload/begin-once", dict(binding=request), token)


@pytest.fixture
def frame(tmp_path):
    made = []

    def make(**kwargs):
        root = tmp_path / f"guardian{len(made)}"
        root.mkdir()
        made.append(Frame(root, **kwargs))
        return made[-1]

    yield make
    for item in made:
        item.service.close()


# -- cadence ------------------------------------------------------------------------------------


@pytest.mark.parametrize("instance_state", ["allocating", "creating", "downloading"])
def test_an_allocating_or_pulling_frame_is_polled_every_fifteen_seconds(frame, instance_state):
    f = frame()
    f.provider.instance_state = instance_state
    if instance_state != "allocating":
        f.provider.machine = Provider().machine  # pulling on an assigned machine
    assert f.step()
    assert f.interval() == SLOW
    polled = [f.step() for _ in range(9)]
    # Passes every 5 s, a provider read every third pass only.
    assert polled == [False, False, True] * 3
    assert f.row()["first_running_at"] is None


def test_a_running_frame_is_polled_every_five_seconds(frame):
    f = frame()
    f.step()
    f.running()
    f.step(SLOW)
    assert f.interval() == RUN
    assert all(f.step() for _ in range(6))
    assert f.interval() == RUN


def test_a_stopping_frame_is_polled_every_two_seconds_for_twenty_then_five(frame):
    f = frame()
    f.step()
    f.running()
    f.step(SLOW)
    with f.service.db:
        f.service.db.execute(
            "UPDATE reservations SET recovery=1 WHERE reservation=?", (f.reservation,)
        )
    first = f.clock[0] + 2
    seen = []
    for _ in range(14):
        # The provider still lists it running: the stop is not confirmed. Record the interval
        # each polling pass scheduled (a pass that did not poll only shows the time left).
        if f.step(2):
            seen.append((f.clock[0] - first, f.interval()))
    assert f.service.guardian.status(f.row()["operation"])["status"] != "stopped"
    assert all(interval == 2 for at, interval in seen if at < 20), seen
    assert all(interval == RUN for at, interval in seen if at >= 20), seen
    assert {interval for _, interval in seen} == {2, RUN}


def test_a_failed_or_ambiguous_read_never_selects_the_slow_cadence(frame):
    f = frame()
    f.step()
    assert f.interval() == SLOW
    for fail in ("read_failures", "instance_failures"):
        f.step(SLOW)
        assert f.reservation in f.service._slow_poll
        setattr(f.provider, fail, 10**6)
        unseen = f.row()["last_unseen_at"]
        f.step(SLOW)
        setattr(f.provider, fail, 0)
        assert f.row()["last_unseen_at"] == unseen  # no positive "not running" this tick
        assert f.reservation not in f.service._slow_poll
        backoff = f.service.guardian.read_retry_backoff(f.row()["operation"])
        assert f.interval() == max(RUN, backoff or 0)
    # A group-level ``running`` over an instance still pulling: not positively not running.
    f.step(SLOW)
    f.provider.state, f.provider.instance_state = "running", "creating"
    f.provider.machine = Provider().machine
    f.step(SLOW)
    assert f.interval() == RUN


def test_a_frame_that_ever_ran_never_returns_to_the_slow_cadence(frame):
    f = frame()
    f.step()
    f.running()
    f.step(SLOW)
    assert f.row()["seen_running"] == 1
    f.allocating()  # e.g. a restart after a start failure: back to allocating
    for _ in range(5):
        assert f.step()
        # The running cadence, or faster while the guardian is not armed: never the slow one.
        assert f.interval() <= RUN
        assert f.reservation not in f.service._slow_poll


def test_a_pending_allocation_change_keeps_the_five_second_cadence(frame):
    f = frame()
    f.step()
    assert f.interval() == SLOW
    with f.service.db:
        f.service.db.execute(
            "UPDATE reservations SET allocation_pending=? WHERE reservation=?",
            ("{}", f.reservation),
        )
    f.step(SLOW)
    # Never the slow cadence: the running one, or faster while the guardian is not armed.
    assert f.interval() <= RUN
    assert f.reservation not in f.service._slow_poll


def test_the_guardian_read_backoff_still_wins_when_longer(frame):
    f = frame()
    f.service.guardian.read_retry_backoff = lambda operation: 40
    f.step()
    assert f.interval() == 40
    f.service.guardian.read_retry_backoff = lambda operation: 3
    f.step(40)
    assert f.interval() == SLOW


@pytest.mark.parametrize("pass_gap", [1, 5])
def test_the_slow_cadence_never_reaches_the_missed_poll_bound(frame, pass_gap):
    f = frame()
    assert SLOW + 10 < f.service.missed_poll_seconds
    f.step()
    polls = []
    for _ in range(60 // pass_gap):
        if f.step(pass_gap):
            polls.append(f.clock[0])
    gaps = [b - a for a, b in zip(polls, polls[1:], strict=False)]
    assert set(gaps) == {SLOW}
    # A tighter bound: the measured-pace guard takes the tick before the 15 s slot.
    bound = f.service.missed_poll_seconds = 2 * pass_gap + 10 + 3
    polls = []
    for _ in range(60 // pass_gap):
        if f.step(pass_gap):
            polls.append(f.clock[0])
    gaps = [b - a for a, b in zip(polls, polls[1:], strict=False)]
    assert gaps and max(gaps) < SLOW and max(gaps) < bound


# -- the backdating proof -----------------------------------------------------------------------


def test_first_sighting_after_a_fifteen_second_interval_is_backdated_to_the_last_unseen_poll(
    frame,
):
    f = frame()
    f.step()
    f.step(SLOW)
    unseen = f.clock[0]
    assert f.row()["last_unseen_at"] == unseen
    f.running()  # starts just after that poll
    assert not f.step() and not f.step()
    assert f.step()
    row = f.row()
    assert row["first_running_at"] == unseen == f.clock[0] - SLOW


def run_both(frame, start_offset):
    """The same true start on a 5 s and a 15 s pre-start cadence; both passes run every second,
    and the comparison ends before either running cap can stop a frame."""
    fast, slow = frame(prestart=RUN), frame(prestart=SLOW)
    for item in (fast, slow):
        item.step()
    elapsed = 0
    started = False
    while elapsed < 45:
        elapsed += 1
        for item in (fast, slow):
            if not started and elapsed >= start_offset:
                item.running()
            item.step(1)
        started = started or elapsed >= start_offset
    return fast, slow


@pytest.mark.parametrize("start_offset", [1, 4, 6, 9, 14, 16, 22])
def test_accrued_cents_after_a_slow_first_sighting_is_never_below_the_five_second_case(
    frame, start_offset
):
    fast, slow = run_both(frame, start_offset)
    for item in (fast, slow):  # both accounted at the same instant
        item.service._account(item.row(), force=True)
    true_start = T0 + RUN + start_offset - 1
    assert slow.row()["first_running_at"] <= true_start
    assert slow.row()["first_running_at"] <= fast.row()["first_running_at"]
    slow_cents = round(Decimal(slow.row()["accrued_cents"]), 12)
    assert slow_cents >= round(Decimal(fast.row()["accrued_cents"]), 12) > 0
    # Accounted from the backdated start, not from the pass before the sighting.
    elapsed = slow.clock[0] - slow.row()["first_running_at"]
    assert slow_cents == round(Decimal("0.1") * Decimal(str(elapsed)) * 100 / 3600, 12)


@pytest.mark.parametrize("start_offset", [1, 4, 6, 9, 14, 16, 22])
def test_the_running_cap_starts_no_later_than_it_would_at_five_seconds(frame, start_offset):
    fast, slow = run_both(frame, start_offset)
    service = slow.service
    assert service._cap_start(slow.row()) <= fast.service._cap_start(fast.row())
    assert service._stop_deadline(slow.row()) <= fast.service._stop_deadline(fast.row())
    # The shift never moves the cap start before the backdated accrual start.
    assert service._cap_start(slow.row()) > slow.row()["first_running_at"]


def test_the_cap_shift_is_zero_after_a_five_second_interval(frame):
    f = frame(prestart=RUN)
    f.step()
    assert f.interval() == RUN
    f.running()
    assert f.step()
    row = f.row()
    assert row["seen_running_at"] == f.clock[0] and row["first_running_at"] == f.clock[0] - RUN


def test_a_first_read_that_already_shows_running_is_charged_from_the_start_admission(tmp_path):
    root = tmp_path / "guardian"
    root.mkdir()
    f = Frame(root)
    try:
        f.clock[0] += 1
        f.admin("ready")
        admitted = f.row()["start_admitted_at"]
        assert admitted == T0 + 1 and f.row()["last_unseen_at"] is None
        gap = f.service.admission_gap_seconds
        # Every read fails for longer than the gap, then the first good read shows it running.
        f.provider.read_failures = 10**6
        for _ in range(int(gap * 2 / RUN)):
            f.step()
        assert f.row()["recovery"] == 0 and f.row()["last_unseen_at"] is None
        f.provider.read_failures = 0
        f.running()
        f.service.next_poll.clear()
        f.step()
        row = f.row()
        assert f.clock[0] - gap > admitted
        assert row["first_running_at"] == admitted  # not now - gap: that would under-charge
    finally:
        f.service.close()


def pulling(f):
    f.provider.state, f.provider.instance_state = "pending", "creating"
    f.provider.machine = Provider().machine


def test_begin_once_before_any_sighting_backdates_the_same_way(frame):
    # begin-once needs the machine the guardian read; a pulling read is positively not running.
    f = frame()
    pulling(f)
    f.step()
    unseen = f.clock[0]
    assert f.interval() == SLOW
    f.provider.instance_state = "running"
    # Between two 15 s polls: loop passes run (begin-once needs a fresh loop), none reads.
    assert not f.step() and not f.step()
    f.clock[0] += 2
    assert f.begin_once()["granted"]
    row = f.row()
    assert row["first_running_at"] == unseen
    # The cap starts as a 5 s poll would have seen it.
    assert row["seen_running_at"] == f.clock[0] - (12 - RUN)
    f.service._account(f.row(), force=True)
    assert round(Decimal(f.row()["accrued_cents"]), 12) == round(
        Decimal("0.1") * 12 * 100 / 3600, 12
    )


def test_begin_once_with_no_unseen_poll_is_charged_from_the_start_admission(frame):
    f = frame()
    pulling(f)
    f.step()
    f.clock[0] += 1
    f.admin("ready")
    admitted = f.row()["start_admitted_at"]
    # The state of a frame whose every read failed: no positive "not running" read at all.
    with f.service.db:
        f.service.db.execute(
            "UPDATE reservations SET last_unseen_at=NULL WHERE reservation=?", (f.reservation,)
        )
    f.clock[0] += 3 * f.service.admission_gap_seconds
    f.provider.instance_state = "running"
    # begin-once needs a fresh loop; no pass may poll here (that would latch the run itself).
    f.service.loop_at = f.clock[0]
    f.admin("heartbeat")
    assert f.begin_once()["granted"]
    row = f.row()
    assert row["first_running_at"] == admitted
    assert row["seen_running_at"] == f.clock[0]  # no unseen poll: no cap shift
