"""A never-started group is not a run; the start check uses the guardian's bound (ADR 0292).

Smoke A5: the guardian read the fresh autostart=false group (``stopped``, no instances) between
create and start, backdated ``first_running_at`` as if it "may have run and stopped between two
polls", and the live check's start check then charged the whole remaining route deadline
("need 12 c, hold 10 c") while the guardian's own ``ready`` would have admitted the start.

These tests drive the REAL guardian (``SaladSafetyService``) through reserve -> bind -> a loop
pass over the stopped, empty group -> status, and hand that status to the live check's own cost
check (``salad_live_check._require_exposure_within_cap``). Fake provider only: no Salad call.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric import ec
from test_salad_safety_service import GROUP, Provider, make_service
from test_salad_workload_contract import contract, workload_reservation

from tessera_control import salad_safety_service as guardian
from tessera_control.remote_execution_models import salad_route_need_seconds
from tessera_control.salad_live_check import (
    ExposureCapBelowBilledBound,
    _billed_bound_seconds,
    _require_exposure_within_cap,
)

T0 = 1000.0  # late enough that a backdate by the gap stays positive
FRAMES = 8  # garage's max_open_billable_frames since 2026-12-12
GAP = guardian.admission_gap_seconds(FRAMES)
GRACE = guardian.RESERVED_UPLOAD_GRACE_SECONDS
SETTLE = 10  # create -> the pre-start read, as in a5 (10:32:55 -> 10:33:06)
RACE = 5  # start admission -> a guardian pass that still reads the group stopped

# (label, published USD/h, workload seconds, hold cents): smoke a5 and the round-3 main plan's
# GPU stages at the 3090 and the 3090ti price.
CASES = [
    ("a5", "0.20", 600, 10),
    ("main", "0.20", 600, 8),
    ("main", "0.20", 1800, 15),
    ("main", "0.20", 3600, 26),
    ("main", "0.22", 600, 8),
    ("main", "0.22", 1800, 15),
    ("main", "0.22", 3600, 26),
]
IDS = [f"{label}-{rate}-{seconds}s-{hold}c" for label, rate, seconds, hold in CASES]


def test_the_gap_at_eight_frames_is_344_seconds():
    assert GAP == 344 and GRACE == 120


class Case:
    """One route on a real guardian with ``FRAMES`` frames allowed, reserved and bound."""

    def __init__(self, tmp_path, rate, seconds, hold):
        tmp_path.chmod(0o700)
        self.clock = [T0]
        self.provider = Provider()
        self.provider.rate = rate
        self.rate, self.seconds, self.hold = Decimal(rate), seconds, hold
        self.service = make_service(
            tmp_path,
            lambda: self.clock[0],
            ec.generate_private_key(ec.SECP256R1()),
            self.provider,
            max_open_billable_frames=FRAMES,
        )
        self.window = salad_route_need_seconds(seconds)
        # The stop credential must outlive the route deadline (the 3600 s stage's is 5100 s).
        self.service.resolver.expires_at = T0 + self.window + 3600
        self.body = workload_reservation(
            contract(workload_seconds=seconds), seconds=self.window, now=int(T0), hold=hold
        )
        self.reservation = self.body["reservation"]
        # What the trusted server hands the live check: the proposal and the guardian deadline.
        self.state = dict(proposal=self.body["proposal"], guardian_deadline=self.body["deadline"])
        self.service.loop()
        self.service.admin(self.body)
        self.admin("bind", provider_id=GROUP, allocation_id=None)

    def admin(self, operation, **extra):
        return self.service.admin(dict(operation=operation, reservation=self.reservation, **extra))

    def row(self):
        return self.service._row(self.reservation)

    def tick(self, seconds):
        """Advance the clock and run one guardian pass (its own read of the group)."""
        self.clock[0] += seconds
        self.service.loop()

    def beat(self, seconds):
        """Advance, run one guardian pass, then heartbeat as the driver does."""
        self.tick(seconds)
        self.admin("heartbeat")

    def start_check(self):
        """The live check's start check on a fresh status; returns (need cents, status)."""
        status = self.admin("status")
        return _require_exposure_within_cap(self.state, status, self.hold, self.clock[0]), status

    def guardian_required(self):
        """What the guardian's own ``_budget`` charges at "ready" (accrued + rate x remaining)."""
        row = self.row()
        return Decimal(row["accrued_cents"]) + guardian.billed_bound_cents(
            self.rate, max(0, self.service._billed_remaining(row))
        )

    def allocation_seconds_left(self):
        """Seconds from now until the guardian would stop the frame with ``deadline``."""
        return self.service._stop_deadline(self.row()) - self.clock[0]


@pytest.fixture
def case(tmp_path):
    made = []

    def make(rate, seconds, hold):
        root = tmp_path / f"guardian{len(made)}"
        root.mkdir()
        made.append(Case(root, rate, seconds, hold))
        return made[-1]

    yield make
    for item in made:
        item.service.close()


# -- A: the root cause -------------------------------------------------------------------------


@pytest.mark.parametrize(("label", "rate", "seconds", "hold"), CASES, ids=IDS)
def test_a_created_never_started_group_is_not_backdated(case, label, rate, seconds, hold):
    c = case(rate, seconds, hold)
    c.tick(SETTLE)  # the guardian reads the fresh group: stopped, no instances
    row = c.row()
    assert c.service.guardian.status(row["operation"])["status"] == "armed"
    assert row["start_admitted_at"] is None
    assert row["first_running_at"] is None and row["seen_running"] == 0
    # The read is positive evidence that nothing ran up to it.
    assert row["last_unseen_at"] == c.clock[0]
    # Nothing accrues and the stop deadline is still the route deadline.
    c.tick(SETTLE)
    assert Decimal(c.row()["accrued_cents"]) == 0
    assert c.allocation_seconds_left() == c.window - 2 * SETTLE

    need, status = c.start_check()
    assert status["first_running_at"] is None and status["start_admitted_at"] is None
    assert status["billed_remaining_seconds"] == seconds + GRACE
    # The same bound the reserve admission charged, and never below the guardian's own charge.
    assert need == guardian.billed_bound_cents(rate, seconds + GRACE + GAP)
    assert c.guardian_required() <= need <= hold
    # The guardian's own start admission agrees.
    assert c.admin("ready")["state"] == "ready"
    assert c.row()["start_admitted_at"] == c.clock[0]


@pytest.mark.parametrize(("label", "rate", "seconds", "hold"), CASES, ids=IDS)
def test_a_start_admitted_then_read_stopped_is_charged_from_the_admission(
    case, label, rate, seconds, hold
):
    """The production order: the trusted server's start preflight asks "ready", then the live
    check reads status. A guardian pass in between still reads the group stopped; it may now
    have run, so accrual is backdated, but never to before the admission."""
    c = case(rate, seconds, hold)
    c.tick(SETTLE)
    assert c.admin("ready")["state"] == "ready"  # start preflight
    admitted = c.clock[0]
    c.tick(RACE)
    row = c.row()
    assert row["start_admitted_at"] == admitted
    assert row["first_running_at"] == admitted  # not now - 344 s
    assert c.allocation_seconds_left() == seconds + GRACE - RACE

    need, status = c.start_check()
    assert status["first_running_at"] == admitted
    assert status["billed_remaining_seconds"] == seconds + GRACE - RACE
    assert need == Decimal(status["estimated_exposure_cents"]) + guardian.billed_bound_cents(
        rate, seconds + GRACE - RACE + GAP
    )
    assert c.guardian_required() <= need <= hold
    # Never above what the create check charged (the same seconds: accrual since the admission
    # plus what remains; equal up to the last Decimal digit of the two-part sum), and far below
    # the whole remaining deadline.
    assert round(need, 20) <= round(guardian.billed_bound_cents(rate, seconds + GRACE + GAP), 20)
    assert guardian.billed_bound_cents(rate, c.window - SETTLE - RACE) > hold
    assert c.admin("ready")["state"] == "ready"  # the dispatch's own "ready"
    assert c.row()["start_admitted_at"] == admitted  # the first admission is kept


def test_a_run_that_stopped_between_two_polls_after_a_start_is_still_charged(case):
    c = case("0.20", 600, 10)
    c.tick(SETTLE)
    c.admin("ready")
    admitted = c.clock[0]
    # The start is sent: a pass reads the group pending with an allocating instance.
    c.provider.state, c.provider.instance_state, c.provider.machine = "pending", "allocating", None
    c.beat(20)
    unseen = c.clock[0]
    assert c.row()["first_running_at"] is None and c.row()["last_unseen_at"] == unseen
    # The next read of this frame comes a whole gap later and finds it stopped and empty: it may
    # have run in between, from the last read that saw nothing running.
    c.provider.state = "stopped"
    c.clock[0] += GAP
    c.service._observe(c.service._assignment(c.row()))
    assert c.row()["first_running_at"] == unseen > admitted
    c.service._account(c.row(), force=True)
    assert Decimal(c.row()["accrued_cents"]) == guardian.billed_bound_cents("0.20", GAP)


PHASE = guardian.PRESTART_POLL_SECONDS  # the real pre-start cadence (15 s), not the harness's 5


def _started_then_polled_unseen(case, polls=3):
    """A start is admitted and sent; ``polls`` real passes at the pre-start phase cadence each
    read the group pending with an allocating instance. Returns the case and the last such
    read: the instant accrual is backdated to if the group is next read stopped."""
    c = case("0.20", 600, 10)
    c.service.prestart_poll_seconds = PHASE
    c.tick(SETTLE)
    assert c.admin("ready")["state"] == "ready"
    admitted = c.clock[0]
    c.provider.state, c.provider.instance_state, c.provider.machine = "pending", "allocating", None
    for _ in range(polls):
        c.beat(PHASE)
        assert c.row()["first_running_at"] is None and c.row()["last_unseen_at"] == c.clock[0]
    # Every one of those passes accounted the frame: accounted_at moved to the last of them.
    assert c.row()["accounted_at"] == c.clock[0]
    assert Decimal(c.row()["accrued_cents"]) == 0
    return c, admitted, c.clock[0]


def test_loop_flow_a_run_that_stopped_between_two_phase_polls_is_charged(case):
    """Review S1: through the real pass (not a direct ``_observe``), the passes before the
    stopped read have already moved ``accounted_at`` to the last unseen poll. The terminal
    branch must move it back with ``first_running_at`` or the backdated interval is charged 0."""
    c, admitted, unseen = _started_then_polled_unseen(case)
    c.provider.state = "stopped"  # ran and stopped inside one 15 s poll interval
    c.beat(PHASE)
    row = c.row()
    # At least one admission gap is charged, but never from before the start admission.
    first = row["first_running_at"]
    assert first == max(admitted, c.clock[0] - GAP) == admitted < unseen
    assert row["accounted_at"] <= c.clock[0]
    c.service._account(c.row())
    accrued = Decimal(c.row()["accrued_cents"])
    assert accrued > 0
    # The backdated interval at the rate: admission -> now, 4 x 15 s.
    assert c.clock[0] - first == 4 * PHASE
    assert accrued == Decimal("0.20") * Decimal(str(c.clock[0] - first)) * 100 / 3600


def test_loop_flow_the_backdated_interval_is_frozen_when_the_frame_is_already_stopping(case):
    """Review S1: a frame that is already stopping has its amount frozen by the pass's forced
    account right after the stopped read; the frozen amount is the backdated interval, not 0."""
    c, admitted, unseen = _started_then_polled_unseen(case)
    c.admin("cancel")
    c.provider.state = "stopped"
    c.tick(PHASE)
    row = c.row()
    assert c.service.guardian.status(row["operation"])["status"] == "stopped"
    assert row["first_running_at"] == admitted < unseen
    accrued = Decimal(row["accrued_cents"])
    assert accrued > 0
    assert accrued == Decimal("0.20") * Decimal(str(c.clock[0] - admitted)) * 100 / 3600
    c.tick(60)  # frozen: a stopped frame accrues nothing more
    assert Decimal(c.row()["accrued_cents"]) == accrued


def test_a_database_from_before_the_column_keeps_the_old_backdate_for_bound_frames(tmp_path):
    c = Case(tmp_path, "0.20", 600, 10)
    assert c.row()["start_admitted_at"] is None
    c.service.close()
    with sqlite3.connect(tmp_path / "service.db") as db:
        db.execute("ALTER TABLE reservations DROP COLUMN start_admitted_at")
    service = make_service(
        tmp_path,
        lambda: c.clock[0],
        ec.generate_private_key(ec.SECP256R1()),
        c.provider,
        max_open_billable_frames=FRAMES,
    )
    try:
        assert service._row(c.reservation)["start_admitted_at"] == 0
    finally:
        service.close()


# -- the hazard, quantified --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "hold", "before", "window"),
    [(600, 8, 376, 2100), (1800, 15, 1576, 3300), (3600, 26, 3376, 5100)],
)
def test_the_stop_deadline_before_and_after(case, seconds, hold, before, window):
    """Seconds the guardian leaves for allocation plus the image pull before a ``deadline`` stop
    (until an instance is itself seen running), measured from the pre-start read at 8 frames."""
    # Before ADR 0292 (kept for a frame bound before the column existed): the stopped read
    # backdates accrual by the whole gap and the running window counts from there.
    old = case("0.20", seconds, hold)
    with old.service.db:
        old.service.db.execute("UPDATE reservations SET start_admitted_at=0")
    old.tick(SETTLE)
    assert old.row()["first_running_at"] == old.clock[0] - GAP
    assert old.allocation_seconds_left() == before == seconds + GRACE - GAP
    old.service.close()

    # After: no start admitted, so the route deadline (run + 1500 s provisioning) still bounds.
    new = case("0.20", seconds, hold)
    new.tick(SETTLE)
    assert new.allocation_seconds_left() == window - SETTLE
    # Residual: a pass that reads the group stopped after the start was admitted leaves the
    # running window counted from that admission.
    new.admin("ready")
    new.tick(RACE)
    assert new.allocation_seconds_left() == seconds + GRACE - RACE
    # A start seen without such a read keeps the route deadline until the instance runs.
    clean = case("0.20", seconds, hold)
    clean.tick(SETTLE)
    clean.admin("ready")
    clean.provider.state, clean.provider.instance_state = "pending", "allocating"
    clean.provider.machine = None
    clean.beat(RACE)
    assert clean.row()["first_running_at"] is None
    assert clean.allocation_seconds_left() == window - SETTLE - RACE


# -- B: the live check on the old backdate, and on frames that really run -----------------------


@pytest.mark.parametrize(("label", "rate", "seconds", "hold"), CASES, ids=IDS)
def test_the_a5_state_itself_now_passes_the_start_check(case, label, rate, seconds, hold):
    """The exact a5 state (accrual backdated by the gap on the pre-start read), which a frame
    bound before the column existed still reaches: the start check follows the guardian."""
    c = case(rate, seconds, hold)
    with c.service.db:
        c.service.db.execute("UPDATE reservations SET start_admitted_at=0")
    c.tick(SETTLE)
    assert c.row()["first_running_at"] == c.clock[0] - GAP
    status = c.admin("status")
    remaining = c.state["guardian_deadline"] - c.clock[0]
    assert status["billed_remaining_seconds"] == seconds + GRACE - GAP
    assert _billed_bound_seconds(c.state, status, c.clock[0]) == seconds + GRACE
    # Without the guardian's number (the deployed b3e27734 reply) it is the whole deadline: a5.
    legacy = {k: v for k, v in status.items() if k != "billed_remaining_seconds"}
    assert _billed_bound_seconds(c.state, legacy, c.clock[0]) == remaining
    with pytest.raises(ExposureCapBelowBilledBound):
        _require_exposure_within_cap(c.state, legacy, hold, c.clock[0])

    need, status = c.start_check()
    # Review S1: accrual is accounted from the same backdated instant as first_running_at, so
    # the gap the legacy backdate assumes ran is charged too (it only ever charges more).
    assert Decimal(status["estimated_exposure_cents"]) == guardian.billed_bound_cents(rate, GAP)
    assert round(need, 20) == round(guardian.billed_bound_cents(rate, seconds + GRACE + GAP), 20)
    assert c.guardian_required() <= need <= hold
    assert c.admin("ready")["state"] == "ready"


def test_a_running_frame_is_charged_its_accrual_plus_the_guardians_remaining_bound(case):
    c = case("0.20", 600, 10)
    c.tick(SETTLE)
    c.admin("ready")
    c.provider.state = "running"  # the instance itself runs
    c.beat(20)
    seen = c.clock[0]
    row = c.row()
    # Accrual starts at the last read that saw nothing running; the running cap at the sighting,
    # shifted back by how much that 20 s interval exceeded the 5 s running cadence (lane 6).
    shift = 20 - guardian.RUNNING_POLL_SECONDS
    assert row["seen_running_at"] == seen - shift and row["first_running_at"] == T0 + SETTLE
    c.beat(20)
    c.beat(20)
    need, status = c.start_check()
    assert status["billed_remaining_seconds"] == 600 + GRACE - 40 - shift
    # Accrual is charged from the backdated first run (lane 6), not from the sighting.
    accrued = 40 + (seen - row["first_running_at"])
    assert round(Decimal(status["estimated_exposure_cents"]), 9) == round(
        guardian.billed_bound_cents("0.20", accrued), 9
    )
    assert round(need, 9) == round(
        guardian.billed_bound_cents("0.20", accrued + 680 - shift + GAP), 9
    )
    assert round(c.guardian_required(), 9) == round(
        guardian.billed_bound_cents("0.20", accrued + 680 - shift), 9
    )
    assert c.guardian_required() <= need <= 10


def test_a_running_frame_whose_accrual_leaves_too_little_is_refused(case):
    # 0.30 USD/h: the reserve admits (1064 s = 8.87 c of 10). The start is admitted, a pass
    # still reads the group stopped (accrual starts), and the instance only runs 400 s later.
    c = case("0.30", 600, 10)
    c.tick(SETTLE)
    c.admin("ready")
    c.tick(RACE)
    assert c.row()["first_running_at"] == T0 + SETTLE
    c.provider.state, c.provider.instance_state, c.provider.machine = "pending", "allocating", None
    for _ in range(19):
        c.beat(20)
    c.provider.state, c.provider.instance_state = "running", "running"
    c.provider.machine = Provider().machine
    c.beat(20)
    assert c.row()["seen_running_at"] == c.clock[0]
    status = c.admin("status")
    # The guardian's own budget still holds (accrued 405 s + 720 s = 9.375 c), so it is not
    # fenced; the live check adds the gap and refuses a further start. Review S1: accrual is
    # accounted from the admission the stopped read backdated to, not from that read (400 s).
    assert status["budget_fenced"] is False and status["billed_remaining_seconds"] == 720
    assert round(Decimal(status["estimated_exposure_cents"]), 6) == Decimal("3.375000")  # 405 s
    with pytest.raises(ExposureCapBelowBilledBound) as refused:
        _require_exposure_within_cap(c.state, status, 10, c.clock[0])
    assert refused.value.need_cents == 13 and refused.value.hold_cents == 10
    assert round(guardian.billed_bound_cents("0.30", 405 + 720 + GAP), 2) == Decimal("12.24")
    assert c.guardian_required() <= 10 < refused.value.need_cents


def test_a_frame_accruing_over_a_pull_is_charged_the_whole_deadline_by_both(case):
    c = case("0.20", 600, 10)
    c.tick(SETTLE)
    c.admin("ready")
    c.provider.state, c.provider.instance_state = "running", "creating"  # group-level running
    c.tick(20)
    row = c.row()
    assert row["accrual_only"] == 1 and row["seen_running_at"] is None
    status = c.admin("status")
    remaining = c.state["guardian_deadline"] - c.clock[0]
    assert status["billed_remaining_seconds"] == remaining
    assert _billed_bound_seconds(c.state, status, c.clock[0]) == remaining
    with pytest.raises(ExposureCapBelowBilledBound):
        _require_exposure_within_cap(c.state, status, 10, c.clock[0])
    assert c.guardian_required() > 10
    with pytest.raises(ValueError, match="exposure_fenced"):
        c.admin("ready")


# -- fail closed on the reply -------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [None, "376", True, float("nan"), float("inf"), -1, -0.5, 2090.5, 10**9, [376], {}],
)
def test_a_missing_or_malformed_remaining_bound_charges_the_whole_deadline(value):
    body = workload_reservation(contract(workload_seconds=600), seconds=2100, now=int(T0))
    state = dict(proposal=body["proposal"], guardian_deadline=T0 + 2100)
    status = dict(max_open_billable_frames=FRAMES, first_running_at=50.0)
    assert _billed_bound_seconds(state, status, T0 + 10) == 2090
    assert (
        _billed_bound_seconds(state, status | {"billed_remaining_seconds": value}, T0 + 10) == 2090
    )


def test_a_valid_remaining_bound_adds_the_gap_and_never_passes_the_deadline():
    body = workload_reservation(contract(workload_seconds=600), seconds=2100, now=int(T0))
    state = dict(proposal=body["proposal"], guardian_deadline=T0 + 2100)

    def bound(ahead, frames=FRAMES):
        status = dict(
            max_open_billable_frames=frames, first_running_at=50.0, billed_remaining_seconds=ahead
        )
        return _billed_bound_seconds(state, status, T0 + 10)

    assert bound(376) == 720 and bound(376.5) == 720.5 and bound(0) == GAP
    assert bound(376, frames=1) == 436
    assert bound(2090) == 2090 and bound(1800) == 2090
    # An unreadable frame count still charges the whole deadline.
    assert bound(376, frames=0) == 2090 and bound(376, frames="8") == 2090
