"""A moved or stopped Salad route ends promptly; a fenced lease stops renewing (ADR 0257).

Two live shapes, reproduced on fake clocks and fakes (no network, no provider):

* A: a healthy run, renewing its lease every ~10 s, is moved by the provider ~55 min in
  (reallocation), the guardian stops it on ``allocation_changed`` and the provider confirms the
  exact group stopped seconds later. The live check must leave for its stop tail then, not poll
  to the route window, and the executor must note one fenced renewal instead of one per pass.
* B: a run that stops itself ~51 min in with its output retained completes as before; the
  renewals control refuses after the route's own stop are harmless.

Plus the lease itself: on the real control stores, a Salad lease renewed every 10 s for well
over an hour is never refused while its grant is active and its hard expiry is in the future.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset, salad_stage  # noqa: F401
from test_salad_executor_concurrent_routes import (
    ConcurrentControl,
    GatedRunner,
    actions,
    executor_for,
    started,
)
from test_salad_live_check import LocalSession

from tessera_control import salad_live_check
from tessera_control.campaign_salad_executor import keepalive_counts
from tessera_control.control_write_retry import retry_control_write
from tessera_control.execution import LEASE_SECONDS, ExecutionStore, LeaseFenced
from tessera_control.remote_execution_models import SALAD_PROVISIONING_ALLOWANCE_SECONDS
from tessera_control.salad_exit_watch import NONZERO_EXIT_CAUSE
from tessera_control.salad_live_check import (
    LATE_EXIT_EVENTS_WAIT_SECONDS,
    PRECUSTODY_REALLOCATION,
    ROUTE_ENDED_EXITED_NONZERO,
    ROUTE_ENDED_FAILED_BEFORE_CUSTODY,
    ROUTE_ENDED_REALLOCATED,
    ROUTE_ENDED_STOPPED,
    STOP_CONFIRM_SECONDS,
    STOP_TAIL_CAP_SECONDS,
    TAIL_ENDED_CAP,
    _drive,
    _route_ended,
)
from tessera_control.salad_server import GuardianRefused
from tessera_control.store import Conflict, canonical_digest
from tessera_control.workers import WorkerRegistryStore

WINDOW = 6900  # the incident's route window (seconds)
RENEW_EVERY = 10
EXITED = {"outcome": "read", "events": ["instance_exited"], "exit_codes": [1], "machines": 2}


# -- 1. the lease is not the limit ---------------------------------------------------------------


def _iso(when: datetime) -> str:
    return when.isoformat().replace("+00:00", "Z")


def _hour_long_world(tmp_path) -> SaladWorld:
    def stages(env):
        stage = salad_stage(env, max_duration_seconds=3600)
        stage["salad"]["workload"]["workload_seconds"] = 3600
        return [stage]

    world = SaladWorld(tmp_path, stages=stages, route_max_seconds=WINDOW)
    # Every expiring credential (worker, approver) far away, as in the incident.
    world.env.execute(
        "UPDATE credentials SET expires_at=? WHERE expires_at IS NOT NULL",
        _iso(datetime.now(UTC) + timedelta(hours=6)),
    )
    world.start()
    world.tick_until(lambda: world.row("SELECT 1 FROM campaign_salad_stages") is not None)
    world.tick_until(
        lambda: (
            world.row("SELECT source_id FROM campaign_salad_stages WHERE source_id IS NOT NULL")
            is not None
        )
    )
    world.assess_source()
    world.tick_until_phase("awaiting_lease")
    # The worker credential far away, as in the incident (its grant expired hours later): the
    # operator renews it through its own path (simulated, as other lease tests do).
    world.env.execute(
        "UPDATE credentials SET expires_at=? WHERE principal_id=?",
        _iso(datetime.now(UTC) + timedelta(hours=6)),
        world.worker["id"],
    )
    world.lease_and_package()
    return world


def test_a_healthy_salad_lease_renews_for_seventy_minutes_and_ends_only_at_hard_expiry(
    tmp_path, monkeypatch
):
    world = _hour_long_world(tmp_path)
    lease = dict(world.row("SELECT * FROM execution_leases WHERE id=?", world.lease["id"]))
    issued = datetime.fromisoformat(lease["issued_at"].replace("Z", "+00:00"))
    hard = datetime.fromisoformat(lease["hard_expires_at"].replace("Z", "+00:00"))
    grant = world.row("SELECT expires_at FROM execution_grants WHERE id=?", lease["grant_id"])

    # hard expiry = min(grant, credential, issue + declared duration + provisioning allowance):
    # here the task deadline binds, at 3600 + 1500 s from issue, under a far grant expiry.
    assert (hard - issued).total_seconds() == 3600 + SALAD_PROVISIONING_ALLOWANCE_SECONDS
    assert datetime.fromisoformat(grant["expires_at"].replace("Z", "+00:00")) > hard
    # The guardian ends a run at first running + workload + its 120 s upload grace, so the lease
    # outlasts a full 3600 s run whenever provisioning took under 1380 s (incident A: ~275 s).
    provisioning = 275
    assert (hard - issued).total_seconds() >= provisioning + 3600 + 120

    clock = {"now": issued}
    monkeypatch.setattr(ExecutionStore, "_now", staticmethod(lambda: clock["now"]))
    monkeypatch.setattr(WorkerRegistryStore, "_now", staticmethod(lambda: clock["now"]))
    store = ExecutionStore(world.env.state)

    def renew(n):
        # The registry heartbeat goes out with every renewal, as the keepalive sends it.
        world.env.execute(
            "UPDATE worker_registry SET last_seen_at=? WHERE worker_principal_id=?",
            _iso(clock["now"]),
            world.worker["id"],
        )
        payload = {"lease_id": lease["id"], "expected_epoch": lease["epoch"]}
        return store.renew_execution_lease(
            world.worker, lease["id"], f"renew-{n}", canonical_digest(payload), lease["epoch"]
        )[1]

    seventy_minutes = 70 * 60
    n = 0
    while clock["now"] + timedelta(seconds=RENEW_EVERY) < hard:
        n += 1
        clock["now"] += timedelta(seconds=RENEW_EVERY)
        renewed = renew(n)
        expires = datetime.fromisoformat(renewed["expires_at"].replace("Z", "+00:00"))
        assert expires == min(clock["now"] + timedelta(seconds=LEASE_SECONDS), hard)
    assert n * RENEW_EVERY > seventy_minutes  # renewed every 10 s for more than 70 minutes

    # Only past the hard expiry is renewal refused, and that refusal is final (fenced).
    clock["now"] = hard + timedelta(seconds=1)
    with pytest.raises(LeaseFenced):
        renew(n + 1)


def test_a_cancelled_grant_refuses_renewal_as_fenced_but_a_disconnected_worker_does_not(
    tmp_path, monkeypatch
):
    world = _hour_long_world(tmp_path)
    lease = dict(world.row("SELECT * FROM execution_leases WHERE id=?", world.lease["id"]))
    store = ExecutionStore(world.env.state)
    payload = canonical_digest({"lease_id": lease["id"], "expected_epoch": lease["epoch"]})

    stale = _iso(datetime.now(UTC) - timedelta(hours=1))
    world.env.execute("UPDATE worker_registry SET last_seen_at=?", stale)
    with pytest.raises(Conflict) as disconnected:
        store.renew_execution_lease(world.worker, lease["id"], "r1", payload, lease["epoch"])
    assert not isinstance(disconnected.value, LeaseFenced)  # transient: retried

    world.env.execute("UPDATE worker_registry SET last_seen_at=?", _iso(datetime.now(UTC)))
    world.env.execute(
        "UPDATE execution_grants SET status='cancel_requested', epoch=epoch+1 WHERE id=?",
        lease["grant_id"],
    )
    with pytest.raises(LeaseFenced):
        store.renew_execution_lease(world.worker, lease["id"], "r2", payload, lease["epoch"])


def test_a_fenced_refusal_is_never_a_write_give_up():
    events = []

    def refused():
        raise LeaseFenced("Execution grant is not active for lease authority.")

    with pytest.raises(LeaseFenced):
        retry_control_write("renewal lease_1", refused, on_event=lambda *a: events.append(a))
    assert events == []


# -- 2. the live check leaves a moved or stopped route promptly ---------------------------------


class MovedSession(LocalSession):
    """Incident A on a clock: running until ``moved_at`` (seconds after start), then the provider
    reads a different allocation (control marks the route reallocated, the guardian stops it on
    ``allocation_changed``); a stop is recorded at ``stop_at`` and the provider reads the exact
    group stopped from ``stopped_at``; the guardian's post-stop events read lands at
    ``events_at``. Heartbeats always go through (the beat is not what ends it)."""

    def __init__(self, *, moved_at, stop_at, stopped_at, events_at, custody=False, events=None):
        super().__init__()
        self.events = dict(EXITED if events is None else events)
        self.now = 0.0
        self.started_at = None
        self.moved_at, self.stop_at = moved_at, stop_at
        self.stopped_at, self.events_at = stopped_at, events_at
        self.proof = dict(
            self.proof,
            output_retained=False,
            stop_confirmed=False,
            provider_stop_confirmed=False,
            custody_work_begun=custody,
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
        if since < self.moved_at:
            return dict(state, provider_status="running", reallocated=False, desired="run")
        desired = "stop" if since >= self.stop_at or self.cancelled else "run"
        status = "stopped" if since >= self.stopped_at else "unknown"
        # Control never confirms termination of a reallocated route (ADR 0149).
        return dict(
            state,
            provider_status=status,
            reallocated=True,
            desired=desired,
            termination_confirmed=False,
        )

    def evidence(self, route):
        proof = dict(self.proof)
        since = self._since()
        if since is not None and since >= self.moved_at:
            proof["stop_cause"] = "allocation_changed"
        if since is not None and since >= self.stopped_at:
            proof["provider_stop_confirmed"] = True
        if since is not None and since >= self.events_at:
            proof["start_events"] = dict(self.events)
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


def incident_a(**over):
    shape = dict(moved_at=3310, stop_at=3319, stopped_at=3322, events_at=3340)
    shape.update(over)
    return MovedSession(**shape)


@pytest.mark.parametrize(
    ("custody", "reason"),
    [(False, PRECUSTODY_REALLOCATION), (True, "provider_stopped_custody_unsealed")],
)
def test_incident_a_a_moved_route_ends_within_the_stop_bound_not_at_the_window(custody, reason):
    session = incident_a(custody=custody)
    receipt = drive(session)

    stopped = session.started_at + session.stopped_at
    assert session.now <= stopped + STOP_CONFIRM_SECONDS, session.now
    assert session.now < WINDOW / 2
    assert receipt["route_ended"] == ROUTE_ENDED_REALLOCATED
    # Classified exactly as before (ADR 0179 / 0149): never imported, never passed.
    assert receipt["reason"] == reason
    assert receipt["status"] == "inconclusive"
    assert receipt["provider_stop_confirmed"] is True and receipt["stop_confirmed"] is False
    assert receipt["cancel_cause"]["class"] == "guardian_stop_cause"
    # Nothing restarted or deleted through the moved route; one exact stop.
    assert session.actions.count("start") == 1 and "delete" not in session.actions
    assert session.actions.count("stop") == 1
    # The late exit is named from the guardian's one post-stop events read.
    assert receipt["late_exit_events"] == "recorded"
    assert receipt["guardian_start_events"]["events"] == ["instance_exited"]


def test_incident_a_without_the_early_exit_polls_to_the_route_window(monkeypatch):
    # The regression shape: with the new rule disabled the same run waits for the window.
    monkeypatch.setattr(salad_live_check, "_route_ended", lambda state, evidence: None)
    session = incident_a()
    receipt = drive(session)
    assert session.now >= WINDOW
    assert "route_ended" not in receipt
    assert receipt["reason"] == PRECUSTODY_REALLOCATION


def test_a_late_events_read_that_never_lands_is_waited_for_a_bounded_time():
    session = incident_a(events_at=10**6)
    receipt = drive(session)
    stopped = session.started_at + session.stopped_at
    assert session.now <= stopped + LATE_EXIT_EVENTS_WAIT_SECONDS + 20
    assert receipt["late_exit_events"] == "not_recorded"
    assert receipt["reason"] == PRECUSTODY_REALLOCATION


@pytest.mark.parametrize("delay", [200, 600])
@pytest.mark.parametrize("early_exit", [True, False])
def test_a_slowly_confirmed_move_is_classified_as_on_the_route_window_path(
    monkeypatch, delay, early_exit
):
    # The provider confirms the stop minutes after the move: the ended route's tail keeps the
    # route-window path's bound, so the result is the same pre-custody infrastructure retry
    # with the early exit on or off, and the tail still leaves on the first confirmation.
    if not early_exit:
        monkeypatch.setattr(salad_live_check, "_route_ended", lambda state, evidence: None)
    session = incident_a(stopped_at=3310 + delay, events_at=3310 + delay + 5)
    receipt = drive(session)
    assert receipt["reason"] == PRECUSTODY_REALLOCATION
    assert receipt["status"] == "inconclusive"
    assert receipt["provider_stop_confirmed"] is True and receipt["stop_confirmed"] is False
    assert session.actions.count("start") == 1 and "delete" not in session.actions
    assert session.actions.count("stop") == 1
    if early_exit:
        assert receipt["route_ended"] == ROUTE_ENDED_REALLOCATED
        stopped = session.started_at + session.stopped_at
        assert stopped <= session.now <= stopped + STOP_CONFIRM_SECONDS, session.now
        assert session.now < WINDOW  # not held to the route window
    else:
        assert session.now >= WINDOW
        assert "route_ended" not in receipt


@pytest.mark.parametrize("outcome", ["unavailable", "log_quota_exhausted"])
def test_a_failed_post_stop_events_read_is_not_called_recorded(outcome):
    session = incident_a(events={"outcome": outcome, "events": [], "exit_codes": [], "machines": 0})
    receipt = drive(session)
    assert receipt["late_exit_events"] == outcome
    assert receipt["reason"] == PRECUSTODY_REALLOCATION


def test_a_moved_route_still_running_on_a_rebound_allocation_is_not_ended():
    # Control fenced the route (reallocated) but neither the guardian nor the provider says it
    # stopped: no early exit on that alone.
    state = {"reallocated": True, "provider_status": "running", "desired": "run"}
    assert _route_ended(state, {"output_retained": False, "stop_cause": None}) is None


@pytest.mark.parametrize(
    ("state", "evidence", "expected"),
    [
        # A transient or unknown read: nothing affirmative.
        ({"provider_status": "unknown"}, {"output_retained": False}, None),
        # A provider_unavailable blip on a healthy run (incident B had two).
        ({"provider_status": "running", "desired": "run"}, {"stop_cause": None}, None),
        # A self-stop on its way to custody: the provider stopped, no stop recorded at control.
        (
            {"provider_status": "stopped", "desired": "run", "termination_confirmed": True},
            {"output_retained": False, "provider_stop_confirmed": True},
            None,
        ),
        # Retained output always waits for custody to seal.
        (
            {"reallocated": True, "desired": "stop", "provider_status": "stopped"},
            {"output_retained": True, "stop_cause": "allocation_changed"},
            None,
        ),
        # A stop anyone recorded, with the provider's confirmation of the exact group.
        (
            {"provider_status": "stopped", "desired": "stop", "termination_confirmed": True},
            {"output_retained": False},
            ROUTE_ENDED_STOPPED,
        ),
        (
            {"provider_status": "stopped", "desired": "stop"},
            {"output_retained": False, "provider_stop_confirmed": True},
            ROUTE_ENDED_STOPPED,
        ),
        # A stop recorded, provider not yet stopped: keep polling.
        ({"provider_status": "running", "desired": "stop"}, {"output_retained": False}, None),
    ],
)
def test_only_affirmative_facts_end_the_poll_loop(state, evidence, expected):
    assert _route_ended(state, evidence) == expected


class SelfStoppedSession(LocalSession):
    """Incident B: the run stops itself ~51 min in; the guardian retains its output."""

    def __init__(self, *, done_at=3083):
        super().__init__()
        self.now = 0.0
        self.started_at = None
        self.done_at = done_at
        self.proof = dict(self.proof, output_retained=False, stop_confirmed=False)

    def dispatch(self, route, action):
        if action == "start":
            self.started_at = self.now
        state = super().dispatch(route, action)
        if action == "observe" and self.started_at is not None:
            done = self.now - self.started_at >= self.done_at
            return dict(state, provider_status="stopped" if done else "running", desired="run")
        return state

    def evidence(self, route):
        if self.started_at is not None and self.now - self.started_at >= self.done_at:
            self.proof.update(output_retained=True, stop_confirmed=True)
        return self.proof


def test_incident_b_a_self_stopped_run_with_output_completes_as_before():
    session = SelfStoppedSession()
    receipt = drive(session)
    assert receipt["status"] == "passed", receipt
    assert receipt["cancel_cause"]["class"] == "execution_complete"
    assert "route_ended" not in receipt and "late_exit_events" not in receipt


# -- 2b. a container that exited non-zero ends the live check promptly (ADR 0266) -------------

EXITED_ONE = {
    "outcome": "read",
    "events": ["instance_allocated", "image_pull", "instance_exited"],
    "exit_codes": [1],
    "machines": 1,
}


class ExitedSession(LocalSession):
    """The Dec 5 2026 incident on a clock: running until ``exit_at`` (seconds after start), then
    the guardian's exit watch records stop cause ``container_exited_nonzero`` (exit code 1, one
    machine) and puts the frame into stop-only recovery; it seals the stopped group at
    ``sealed_at``. ``refuse_beat``: the guardian refuses the driver's heartbeat with
    ``stop_only`` once it stopped. ``control_confirms``: control's own observe confirms the exact
    group terminated after the seal (in the incident it never did). ``evidence_mode``:
    ``recorded`` (the stop cause is read), ``partial`` (the read names no stop cause),
    ``unknown`` (an unrecognised stop cause), ``failed`` (every evidence read after the exit
    times out), ``retained`` (the output was retained before the stop)."""

    def __init__(
        self,
        *,
        exit_at=600,
        sealed_at=609,
        refuse_beat=False,
        control_confirms=True,
        evidence_mode="recorded",
        guardian_stops=True,
    ):
        super().__init__()
        self.now = 0.0
        self.started_at = None
        self.exit_at, self.sealed_at = exit_at, sealed_at
        self.refuse_beat, self.control_confirms = refuse_beat, control_confirms
        self.evidence_mode = evidence_mode
        self.guardian_stops = guardian_stops
        self.evidence_reads = 0
        self.proof = dict(
            self.proof,
            output_retained=False,
            stop_confirmed=False,
            provider_stop_confirmed=False,
            custody_work_begun=False,
        )

    def _since(self):
        return None if self.started_at is None else self.now - self.started_at

    def _exited(self):
        since = self._since()
        return since is not None and since >= self.exit_at

    def _sealed(self):
        since = self._since()
        return since is not None and since >= self.sealed_at

    def keepalive(self, route):
        self.keepalives += 1
        if self.refuse_beat and self._exited():
            raise GuardianRefused("stop_only")

    def dispatch(self, route, action):
        self.actions.append(action)
        self.record["effects"].append({"action": action})
        if action == "start":
            self.started_at = self.now
        state = self.state(route)
        if action != "observe" or self._since() is None:
            return state
        desired = "stop" if self.cancelled else "run"
        if not self._exited() or self.evidence_mode in {"partial", "unknown", "failed"}:
            # The group keeps running as far as control can tell.
            return dict(state, provider_status="running", desired=desired, reallocated=False)
        if self._sealed() and self.control_confirms:
            return dict(
                state,
                provider_status="stopped",
                desired=desired,
                termination_confirmed=True,
                reallocated=False,
            )
        return dict(
            state,
            provider_status="unknown",
            desired=desired,
            termination_confirmed=False,
            reallocated=False,
        )

    def evidence(self, route):
        self.evidence_reads += 1
        proof = dict(self.proof)
        if not self._exited():
            return proof
        mode = self.evidence_mode
        if mode == "failed":
            raise TimeoutError("evidence read timed out")
        if mode == "partial":
            return proof
        if mode == "unknown":
            return dict(proof, stop_cause="invalid_code")
        proof.update(stop_cause=NONZERO_EXIT_CAUSE, start_events=dict(EXITED_ONE))
        if mode == "retained":
            proof.update(output_retained=True, writers_quiescent=True)
        if self._sealed() and self.guardian_stops:
            # The guardian's status: it stopped and sealed the exact group.
            proof.update(guardian_group_stopped=True)
            if self.control_confirms or mode == "retained":
                proof.update(stop_confirmed=True, provider_stop_confirmed=True)
        return proof


def test_a_nonzero_exit_ends_the_poll_loop_early_with_closed_tokens():
    session = ExitedSession()
    receipt = drive(session)

    exited = session.started_at + session.exit_at
    assert session.now <= exited + STOP_CONFIRM_SECONDS, session.now
    assert receipt["route_ended"] == ROUTE_ENDED_EXITED_NONZERO == "container_exited_nonzero"
    assert receipt["reason"] == NONZERO_EXIT_CAUSE
    assert receipt["guardian_stop_cause"] == NONZERO_EXIT_CAUSE
    assert receipt["cancel_cause"]["class"] == "guardian_stop_cause"
    assert receipt["status"] == "inconclusive"
    assert receipt["stop_confirmed"] is True
    # One exact cancel and stop; nothing restarted or deleted.
    assert session.cancelled is True
    assert session.actions.count("start") == 1 and "delete" not in session.actions
    assert session.actions.count("stop") == 1
    assert receipt["guardian_start_events"]["exit_codes"] == [1]


def test_the_incident_shape_ends_at_the_stop_bound_not_the_route_window():
    # The guardian refuses the next beat (stop_only) and control's observe never confirms the
    # exact group terminated although the guardian sealed it: the stop tail used to poll to the
    # route window (2 h 10 min in the incident) with the attempt held executing.
    session = ExitedSession(refuse_beat=True, control_confirms=False)
    receipt = drive(session)

    exited = session.started_at + session.exit_at
    assert session.now <= exited + STOP_CONFIRM_SECONDS + 10, session.now
    assert session.now < WINDOW / 2
    assert receipt["reason"] == NONZERO_EXIT_CAUSE
    assert receipt["guardian_stop_cause"] == NONZERO_EXIT_CAUSE
    assert receipt["stop_confirmed"] is False
    assert session.cancelled is True
    assert session.actions.count("stop") == 1 and "delete" not in session.actions


@pytest.mark.parametrize("refuse_beat", [False, True])
def test_a_nonzero_exit_without_controls_confirmation_still_ends_promptly(refuse_beat):
    session = ExitedSession(refuse_beat=refuse_beat, control_confirms=False)
    receipt = drive(session)
    exited = session.started_at + session.exit_at
    assert session.now <= exited + STOP_CONFIRM_SECONDS + 10, session.now
    assert receipt["reason"] == NONZERO_EXIT_CAUSE
    if not refuse_beat:
        # Read before the cancel: the guardian's stop is the cancel's cause.
        assert receipt["route_ended"] == ROUTE_ENDED_EXITED_NONZERO
        assert receipt["cancel_cause"]["class"] == "guardian_stop_cause"


@pytest.mark.parametrize("refuse_beat", [False, True])
def test_a_nonzero_exit_whose_guardian_never_stops_the_group_leaves_at_the_tail_cap(refuse_beat):
    # The cause alone is not enough to leave at the shorter bound (ADR 0266): a guardian whose
    # own stop of the exact group is failing is waited for longer. Since ADR 0329 that wait is
    # the absolute tail cap, not the route window, and the receipt is marked bounded so the
    # executor holds the outcome for the guardian's confirmed stop.
    session = ExitedSession(refuse_beat=refuse_beat, control_confirms=False, guardian_stops=False)
    receipt = drive(session)
    exited = session.started_at + session.exit_at
    assert session.now > exited + STOP_CONFIRM_SECONDS + 10, session.now  # not the short bound
    assert exited + STOP_TAIL_CAP_SECONDS <= session.now <= exited + STOP_TAIL_CAP_SECONDS + 60
    assert session.now < WINDOW / 2  # not held to the route window
    assert receipt["stop_tail_ended"] == TAIL_ENDED_CAP == "stop_tail_cap"
    assert receipt["stop_tail_bounded"] is True
    assert receipt["reason"] == NONZERO_EXIT_CAUSE
    assert receipt["stop_confirmed"] is False
    assert receipt["provider_stop_confirmed"] is False
    assert receipt["status"] != "passed"
    assert session.actions.count("stop") == 1 and "delete" not in session.actions


def test_a_refused_beat_then_a_confirmed_stop_still_names_the_exit():
    # The loop is left on the guardian's stop_only refusal before any read saw the stop cause,
    # and the stop tail's first read is already confirmed: the reason is still the exit, and
    # the cancel class is what the driver actually sent.
    session = ExitedSession(refuse_beat=True, sealed_at=600)
    receipt = drive(session)
    assert receipt["reason"] == NONZERO_EXIT_CAUSE
    assert receipt["stop_confirmed"] is True
    assert receipt["cancel_cause"]["class"] == "guardian_refusal"
    assert receipt["cancel_cause"]["guardian_refusal"] == "stop_only"
    assert "route_ended" not in receipt
    assert session.now <= session.started_at + 600 + 30


def test_without_either_early_end_the_same_run_polls_to_the_route_window(monkeypatch):
    # The regression shape: with ADR 0266's early end and ADR 0315's "runtime failed before
    # custody, group stopped" end both disabled, the run waits for the window.
    monkeypatch.setattr(salad_live_check, "_route_ended", lambda state, evidence: None)
    monkeypatch.setattr(salad_live_check, "_runtime_failed_before_custody", lambda evidence: False)
    session = ExitedSession()
    drive(session)
    assert session.now >= WINDOW


def test_without_the_exit_rule_a_confirmed_stop_before_custody_still_ends_promptly(monkeypatch):
    # ADR 0315: with ADR 0266's rule disabled, control's own read of the exact group stopped
    # (all counts zero, twice in a row) on a run that failed before custody still ends the loop.
    monkeypatch.setattr(salad_live_check, "_route_ended", lambda state, evidence: None)
    session = ExitedSession()
    receipt = drive(session)
    exited = session.started_at + session.exit_at
    assert session.now <= exited + STOP_CONFIRM_SECONDS, session.now
    assert receipt["route_ended"] == ROUTE_ENDED_FAILED_BEFORE_CUSTODY
    assert receipt["stop_confirmed"] is True
    assert session.actions.count("stop") == 1 and "delete" not in session.actions


@pytest.mark.parametrize("mode", ["partial", "unknown", "failed"])
def test_a_partial_unknown_or_failed_read_never_ends_the_run(mode):
    session = ExitedSession(evidence_mode=mode)
    receipt = drive(session)
    assert session.now >= WINDOW, session.now
    assert "route_ended" not in receipt
    assert receipt["reason"] != NONZERO_EXIT_CAUSE
    assert session.evidence_reads > 100  # kept polling through the window


def test_retained_output_is_never_cut_short_by_a_nonzero_exit():
    session = ExitedSession(evidence_mode="retained")
    receipt = drive(session)
    assert receipt["status"] == "passed", receipt
    assert receipt["reason"] == "verified_journey"
    assert receipt["cancel_cause"]["class"] == "execution_complete"
    assert "route_ended" not in receipt


@pytest.mark.parametrize(
    ("evidence", "expected"),
    [
        ({"output_retained": False, "stop_cause": NONZERO_EXIT_CAUSE}, ROUTE_ENDED_EXITED_NONZERO),
        # Retained output always waits for custody to seal.
        ({"output_retained": True, "stop_cause": NONZERO_EXIT_CAUSE}, None),
        # A partial read (no stop cause) or an unrecognised cause is nothing affirmative.
        ({"output_retained": False}, None),
        ({"output_retained": False, "stop_cause": None}, None),
        ({"output_retained": False, "stop_cause": "invalid_code"}, None),
    ],
)
def test_route_ended_names_a_nonzero_exit_only_from_the_recorded_cause(evidence, expected):
    state = {"provider_status": "running", "desired": "run"}
    assert _route_ended(state, evidence) == expected


# -- 3. the executor stops renewing a fenced running lease -------------------------------------


class RenewalControl(ConcurrentControl):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.renew_errors = {}

    def renew(self, lease_id, epoch):
        self._c("renew", lease_id, epoch)
        make = self.renew_errors.get(lease_id)
        if make is not None:
            raise make()


def _running(tmp_path):
    control = RenewalControl(limit=2)
    control.items = started((1,))
    runner = GatedRunner()
    executor = executor_for(tmp_path, control, runner, routes=2)
    executor.run_once()
    runner.wait_started("route_1")
    lease_id = executor._leases["att_1"][0]
    return control, runner, executor, lease_id


def _renewals(control, lease_id):
    return sum(1 for call in control.calls if call[:2] == ("renew", lease_id))


def test_incident_a_a_fenced_running_lease_is_noted_once_and_not_renewed_again(tmp_path):
    control, runner, executor, lease_id = _running(tmp_path)
    control.renew_errors[lease_id] = lambda: LeaseFenced("Execution grant is not active.")

    logs = [executor.run_once() for _ in range(6)]  # a minute of 10 s passes
    noted = [a for log in logs for a in log if a["action"] == "running_lease_fenced"]
    assert len(noted) == 1 and noted[0]["attempt_id"] == "att_1"
    assert _renewals(control, lease_id) == 2  # the pre-launch renewal and the one refused
    assert not [a for log in logs for a in log if a["action"] == "running_lease_renewal_refused"]
    assert not [a for log in logs for a in log if a["action"] == "lease_renewal_transient"]
    # Never a fence of the attempt; the child is untouched and still in flight.
    assert "att_1" not in executor.fenced and "att_1" in executor._in_flight

    # Incident B's tail: the finish still records the outcome; refusals after the stop are quiet.
    runner.finish(executor, "route_1")
    log = executor.run_once()
    assert ("outcome_recorded", "manifest") in actions(log, "att_1")
    assert not [a for a in log if a["action"] == "running_lease_renewal_refused"]
    assert executor._running_lease_fenced == set()


@pytest.mark.parametrize(
    ("error", "note"),
    [
        (lambda: sqlite3.OperationalError("database is locked"), "lease_renewal_transient"),
        (lambda: TimeoutError("bounded call ran out"), "lease_renewal_transient"),
        # A worker that is only disconnected is a plain Conflict: still retried.
        (
            lambda: Conflict("Worker is disconnected and cannot receive lease authority."),
            "running_lease_renewal_refused",
        ),
    ],
)
def test_a_transient_or_unproven_renewal_failure_is_still_retried_every_pass(tmp_path, error, note):
    control, runner, executor, lease_id = _running(tmp_path)
    control.renew_errors[lease_id] = error
    logs = [executor.run_once() for _ in range(3)]
    assert _renewals(control, lease_id) == 1 + 3
    assert sum(1 for log in logs for a in log if a["action"] == note) == 3
    assert executor._running_lease_fenced == set()
    control.renew_errors.clear()
    runner.finish(executor, "route_1")
    executor.run_once()


def test_a_fenced_own_lease_is_not_counted_as_a_refused_renewal():
    record = {
        "transient": {},
        "heartbeat_failures": [],
        "refused": {},
        "own_refused": "LeaseFenced",
        "own_fenced": True,
        "beats": 4,
        "join_timed_out": False,
    }
    assert keepalive_counts(record) is None
    unfenced = dict(record, own_refused="Conflict", own_fenced=False)
    assert keepalive_counts(unfenced)["renewals_refused"] == 1
