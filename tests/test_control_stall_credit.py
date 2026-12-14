"""Stall credit for leases and heartbeats before the route (v0.149.0, item 2)."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest

from tessera_control import campaign_salad_lease_lapse as lapse
from tessera_control import control_stall


@pytest.fixture(autouse=True)
def _empty_record():
    control_stall.clear()
    yield
    control_stall.clear()


def test_stall_record_merges_bounds_and_forgets_old_intervals() -> None:
    now = time.time()
    control_stall.note(now - 100, now - 90)
    control_stall.note(now - 95, now - 80)  # overlaps the first: merged to 20 s
    control_stall.note(now - 50, now - 49)  # under 2 s: ignored
    control_stall.note(now - 40, now - 30)
    assert control_stall.stalled_seconds(now - 200, now) == pytest.approx(30)
    # Clipped to the asked window.
    assert control_stall.stalled_seconds(now - 85, now - 35) == pytest.approx(10)
    # Old history is forgotten.
    control_stall.note(
        now - control_stall.HISTORY_SECONDS - 100, now - control_stall.HISTORY_SECONDS - 50
    )
    assert control_stall.stalled_seconds(now - 10_000, now) == pytest.approx(30)
    # Bounded count.
    for index in range(control_stall.MAX_INTERVALS + 10):
        control_stall.note(now - 1000 + index * 0.001, now - 997 + index * 0.001)
    assert len(control_stall._intervals) == control_stall.MAX_INTERVALS
    # Never raises.
    control_stall.note("x", None)  # type: ignore[arg-type]
    assert control_stall.stalled_seconds("x", None) == 0.0  # type: ignore[arg-type]


def test_no_credit_without_a_recorded_stall() -> None:
    now = time.time()
    assert control_stall.stalled_seconds(now - 600, now) == 0.0
    control_stall.note_monotonic(time.monotonic() - 1.0)  # a short hold is no stall
    assert control_stall.stalled_seconds(now - 600, time.time()) == 0.0
    control_stall.note_monotonic(time.monotonic() - 5.0)
    assert control_stall.stalled_seconds(now - 600, time.time() + 1) == pytest.approx(5, abs=0.5)


class _Runner:
    def __init__(self, lease):
        self.lease = lease

    def _one(self, _sql, _params):
        return self.lease


class _Driver:
    def __init__(self, lease):
        self.runner = _Runner(lease)


def _iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _lapsed_lease(now: datetime, lapsed_by: int) -> dict:
    renewed = now - timedelta(seconds=150 + lapsed_by)
    return {
        "epoch": 1,
        "renewed_at": _iso(renewed),
        "expires_at": _iso(renewed + timedelta(seconds=150)),
        "hard_expires_at": _iso(now + timedelta(hours=1)),
    }


ROW = {"lease_id": "lease_x", "epoch": 1}


def test_soft_lapse_within_credit_is_not_a_lease_problem() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    driver = _Driver(_lapsed_lease(now, 40))
    assert lapse.lease_problem(driver, ROW, now) == lapse.LEASE_LAPSED_BEFORE_ROUTE
    control_stall.note(now - timedelta(seconds=120), now - timedelta(seconds=70))  # 50 s
    assert lapse.lease_problem(driver, ROW, now) is None
    # Hard expiry and epoch checks are unchanged.
    hard_gone = {**driver.runner.lease, "hard_expires_at": _iso(now - timedelta(seconds=1))}
    assert lapse.lease_problem(_Driver(hard_gone), ROW, now) == lapse.LEASE_LAPSED_BEFORE_ROUTE
    assert lapse.lease_problem(driver, {**ROW, "epoch": 2}, now) == lapse.LEASE_LAPSED_BEFORE_ROUTE
    assert lapse.lease_problem(_Driver(None), ROW, now) == lapse.LEASE_LAPSED_BEFORE_ROUTE


def test_soft_lapse_beyond_cap_requeues_as_before() -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    # Stalled the whole time, but lapsed past the 300 s cap.
    over = lapse.SOFT_LAPSE_CREDIT_CAP_SECONDS + 20
    control_stall.note(now - timedelta(seconds=1000), now)
    driver = _Driver(_lapsed_lease(now, over))
    assert lapse.lease_problem(driver, ROW, now) == lapse.LEASE_LAPSED_BEFORE_ROUTE
    # Lapsed longer than the stall measured since the renewal.
    control_stall.clear()
    control_stall.note(now - timedelta(seconds=30), now)
    assert lapse.lease_problem(_Driver(_lapsed_lease(now, 40)), ROW, now) == (
        lapse.LEASE_LAPSED_BEFORE_ROUTE
    )


def test_heartbeat_age_tolerated_only_within_stall_credit() -> None:
    from tessera_control.workers import HEARTBEAT_STALL_CREDIT_CAP_SECONDS, heartbeat_stale

    now = datetime.now(UTC)
    seen = now - timedelta(seconds=100)  # 40 s past the 60 s heartbeat window
    assert heartbeat_stale(seen, now)
    control_stall.note(now - timedelta(seconds=90), now - timedelta(seconds=60))  # 30 s
    assert heartbeat_stale(seen, now)
    control_stall.note(now - timedelta(seconds=50), now - timedelta(seconds=35))  # +15 s
    assert not heartbeat_stale(seen, now)
    # Capped however long the stall.
    control_stall.clear()
    old = now - timedelta(seconds=60 + HEARTBEAT_STALL_CREDIT_CAP_SECONDS + 10)
    control_stall.note(old, now)
    assert heartbeat_stale(old, now)
    assert not heartbeat_stale(now - timedelta(seconds=59), now)


class _Executions:
    def __init__(self):
        self.calls = []

    def renew_execution_lease(self, worker, lease_id, key, digest, epoch, *, renew_lapsed=False):
        self.calls.append((lease_id, epoch, renew_lapsed))
        return 200, {}


def _store_control():
    from tessera_control.campaign_salad_executor import StoreControl

    control = StoreControl.__new__(StoreControl)
    control.worker, control.on_write_event, control._renewed_at = {"id": "w"}, None, {}
    control.executions = _Executions()
    return control


class _RecordingControl:
    def __init__(self):
        self.calls = []

    def heartbeat(self):
        return None

    def renew(self, lease_id, epoch):
        self.calls.append(("renew", lease_id, epoch))

    def renew_before_route(self, lease_id, epoch):
        self.calls.append(("before_route", lease_id, epoch))


def test_executor_renews_lapsed_pre_route_lease_same_epoch() -> None:
    from tessera_control import campaign_salad_executor as ex

    control = _store_control()
    control.renew_before_route("lease_a", 3)
    control.renew("lease_b", 4)
    assert control.executions.calls == [("lease_a", 3, True), ("lease_b", 4, False)]
    # Pre-route is a lease-held phase not in flight; route_started/executing never are.
    for phase in sorted(ex.LEASE_HELD_PHASES):
        assert ex._pre_route({"attempt_id": "a", "phase": phase}, {})
    assert not ex._pre_route({"attempt_id": "a", "phase": "reviewed"}, {"a": object()})
    assert not ex._pre_route({"attempt_id": "a", "phase": "route_started"}, {})
    assert not ex._pre_route({"attempt_id": "a", "phase": "executing"}, {})
    # The keepalive renews only its pre-route attempts through the lapsed-renewal path.
    recording = _RecordingControl()
    keepalive = ex._Keepalive(
        recording,
        {"pre": ("lease_p", 1), "run": ("lease_r", 2)},
        60,
        own=("own", ("lease_o", 5)),
        pre_route=frozenset({"pre"}),
    )
    keepalive.beat()
    assert recording.calls == [
        ("before_route", "lease_p", 1),
        ("renew", "lease_r", 2),
        ("renew", "lease_o", 5),
    ]
    # A control without the method renews as before.
    plain = _LapsingOnly()
    ex._renew(plain, ("lease_x", 1), True)
    assert plain.calls == [("lease_x", 1)]


class _LapsingOnly:
    def __init__(self):
        self.calls = []

    def renew(self, lease_id, epoch):
        self.calls.append((lease_id, epoch))


def _lapsed_world(tmp_path, monkeypatch):
    from test_salad_route_ended_promptly import _hour_long_world

    from tessera_control.execution import LEASE_SECONDS, ExecutionStore
    from tessera_control.store import canonical_digest
    from tessera_control.workers import WorkerRegistryStore

    world = _hour_long_world(tmp_path)
    lease = dict(world.row("SELECT * FROM execution_leases WHERE id=?", world.lease["id"]))
    world.env.execute(
        "UPDATE worker_registry SET last_seen_at=? WHERE worker_principal_id=?",
        _iso(datetime.now(UTC) + timedelta(seconds=LEASE_SECONDS * 3)),
        world.worker["id"],
    )
    later = datetime.now(UTC) + timedelta(seconds=LEASE_SECONDS + 50)
    monkeypatch.setattr(ExecutionStore, "_now", staticmethod(lambda: later))
    monkeypatch.setattr(WorkerRegistryStore, "_now", staticmethod(lambda: later))
    payload = canonical_digest({"lease_id": lease["id"], "expected_epoch": lease["epoch"]})
    return world, lease, ExecutionStore(world.env.state), payload


def test_lapsed_renewal_refused_after_revoke_or_epoch_move(tmp_path, monkeypatch) -> None:
    from tessera_control.execution import LeaseFenced, LeaseLapsed

    world, lease, store, payload = _lapsed_world(tmp_path, monkeypatch)
    with pytest.raises(LeaseFenced) as moved:
        store.renew_execution_lease(
            world.worker, lease["id"], "m1", payload, lease["epoch"] + 1, renew_lapsed=True
        )
    assert not isinstance(moved.value, LeaseLapsed)
    # The runner unwound first: the grant is revoked, so the lapsed renewal is fenced.
    world.env.execute(
        "UPDATE execution_grants SET status='cancel_requested' WHERE id=?", lease["grant_id"]
    )
    with pytest.raises(LeaseFenced) as revoked:
        store.renew_execution_lease(
            world.worker, lease["id"], "m2", payload, lease["epoch"], renew_lapsed=True
        )
    assert not isinstance(revoked.value, LeaseLapsed)


def test_http_renewal_still_refuses_a_lapsed_lease(tmp_path, monkeypatch) -> None:
    import inspect

    from tessera_control import execution_api
    from tessera_control.execution import LeaseLapsed

    # The HTTP route never opts in.
    assert "renew_lapsed" not in inspect.getsource(execution_api.renew_lease)
    world, lease, store, payload = _lapsed_world(tmp_path, monkeypatch)
    control_stall.note(time.time() - 600, time.time())  # a stall grants the route nothing
    with pytest.raises(LeaseLapsed):
        store.renew_execution_lease(world.worker, lease["id"], "h1", payload, lease["epoch"])


def _budget_used(soft_left):
    import sqlite3

    from tessera_control.control_write_retry import retry_control_write

    clock = [0.0]

    def call():
        clock[0] += 2.0  # each attempt waits its full 2 s lock wait
        raise sqlite3.OperationalError("database is locked")

    def sleep(delay):
        clock[0] += delay

    with pytest.raises(sqlite3.OperationalError):
        retry_control_write(
            "renewal",
            call,
            sleep=sleep,
            clock=lambda: clock[0],
            rng=lambda: 1.0,
            lease_soft_seconds_left=soft_left,
        )
    return clock[0]


def test_renewal_with_little_soft_life_keeps_trying_for_twenty_seconds() -> None:
    assert _budget_used(None) <= 16
    assert _budget_used(120) <= 16
    assert 18 <= _budget_used(30) <= 24


# -- step E: hard-life credit at route start (real stores and runner, synthetic state) ---------


def _salad_world(tmp_path, phase: str = "route_proposed", *, renew: bool = True):
    from salad_campaign_fixture import SaladWorld

    world = SaladWorld(tmp_path)
    world.to_awaiting_review()
    world.resolve_decisions()
    world.tick_until_phase("route_proposed")
    if phase == "route_started":
        world.tick_until_phase("route_started")
    if renew:  # grant (with its release) and credential far away: shortfall and stall bind
        later = (datetime.now(UTC) + timedelta(hours=6)).isoformat()
        world.env.execute(
            "UPDATE credentials SET expires_at=? WHERE principal_id=?", later, world.worker["id"]
        )
        grant = world.attempt()["grant_id"]
        world.env.execute("UPDATE execution_grants SET expires_at=? WHERE id=?", later, grant)
        world.env.execute(
            "UPDATE snapshot_releases SET expires_at=? WHERE id=(SELECT snapshot_release_id "
            "FROM execution_grants WHERE id=?)",
            later,
            grant,
        )
    return world


def _window(world) -> int:
    return int(world.route_state()["proposal"]["selection"]["resources"]["max_seconds"])


def _short_lease(world, *, remaining: int, waited: int = 3600) -> str:
    now = datetime.now(UTC)
    hard = (now + timedelta(seconds=remaining)).isoformat()
    world.env.execute(
        "UPDATE execution_leases SET issued_at=?, expires_at=?, hard_expires_at=?, renewed_at=? "
        "WHERE id=?",
        (now - timedelta(seconds=waited)).isoformat(),
        hard,
        hard,
        now.isoformat(),
        world.salad()["lease_id"],
    )
    return hard


def _hard(world) -> datetime:
    from tessera_control.store import _parse_utc

    lease = world.row(
        "SELECT hard_expires_at FROM execution_leases WHERE id=?", world.salad()["lease_id"]
    )
    return _parse_utc(lease["hard_expires_at"])


def _first_closed(world) -> bool:
    first = world.row(
        "SELECT status FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key='g1' "
        "AND attempt=1",
        world.campaign_id,
    )
    return first["status"] in {"failed_transient", "failed_permanent"}


def _first(world):
    return world.row(
        "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key='g1' "
        "AND attempt=1",
        world.campaign_id,
    )


def _stalled(seconds: float) -> None:
    end = time.time() - 1
    control_stall.note(end - seconds, end)


def _call_credit(world) -> bool:
    from tessera_control.campaign_runner import _Ctx
    from tessera_control.campaign_salad_lease_cap import needed_seconds

    campaign = dict(world.row("SELECT * FROM campaigns WHERE id=?", world.campaign_id))
    ctx = _Ctx(campaign, None, None, 0)  # type: ignore[arg-type]
    attempt = dict(world.attempt())
    row = dict(world.salad())
    need = needed_seconds(_window(world), None)
    return lapse.stall_credit(world.driver, ctx, attempt, row, need, datetime.now(UTC))


def test_hard_credit_extends_once_within_grant_and_credential_expiry(tmp_path) -> None:
    from tessera_control.campaign_salad_executor import EXECUTOR_WINDOW_MARGIN_SECONDS

    world = _salad_world(tmp_path)
    window = _window(world)
    _short_lease(world, remaining=window - 100)
    before = _hard(world)
    _stalled(400)
    world.tick(2)
    assert not _first_closed(world), world.dump()
    credited = world.events(lapse.LEASE_STALL_CREDITED_EVENT)
    assert len(credited) == 1, world.dump()
    record = credited[0]
    lease = world.row("SELECT * FROM execution_leases WHERE id=?", world.salad()["lease_id"])
    assert record["lease_id"] == lease["id"] and record["epoch"] == lease["epoch"]
    assert record["grant_id"] == world.attempt()["grant_id"]
    assert 100 + EXECUTOR_WINDOW_MARGIN_SECONDS <= record["seconds"] <= 100 + 130
    assert record["stalled_seconds"] == pytest.approx(400, abs=1)
    assert (_hard(world) - before).total_seconds() == record["seconds"]
    assert not world.events(lapse.REQUEUE_EVENT)

    # Once per lease: shortened again, the same lease is requeued as before, not credited again.
    _short_lease(world, remaining=window - 100)
    world.tick_until(lambda: _first_closed(world))
    assert len(world.events(lapse.LEASE_STALL_CREDITED_EVENT)) == 1
    assert _first(world)["failure_class"] == "not_started", world.dump()


def test_hard_credit_never_exceeds_the_worker_credential(tmp_path) -> None:
    world = _salad_world(tmp_path)
    window = _window(world)
    _short_lease(world, remaining=window - 100)
    # The credential ends before old hard + shortfall: the bound leaves it short, no credit.
    soon = (datetime.now(UTC) + timedelta(seconds=window - 50)).isoformat()
    world.env.execute(
        "UPDATE credentials SET expires_at=? WHERE principal_id=?", soon, world.worker["id"]
    )
    before = _hard(world)
    _stalled(400)
    assert _call_credit(world) is False
    assert _hard(world) == before
    assert not world.events(lapse.LEASE_STALL_CREDITED_EVENT)


def test_hard_credit_refused_after_create_effect_or_in_executing_phase(tmp_path) -> None:
    world = _salad_world(tmp_path)
    _short_lease(world, remaining=_window(world) - 100)
    before = _hard(world)
    _stalled(400)
    state = world.route_state()
    # A create effect recorded on the route: never credited.
    world._append(
        "remote_execution.state",
        {**state, "effects": [*(state.get("effects") or []), {"id": "e1", "action": "create"}]},
    )
    assert _call_credit(world) is False
    world._append("remote_execution.state", state)
    # The attempt moved on to executing: never credited.
    world.env.execute(
        "UPDATE campaign_salad_attempts SET phase='executing' WHERE attempt_id=?",
        world.attempt()["id"],
    )
    assert _call_credit(world) is False
    # A grant no longer active: never credited.
    world.env.execute(
        "UPDATE campaign_salad_attempts SET phase='route_proposed' WHERE attempt_id=?",
        world.attempt()["id"],
    )
    grant = world.attempt()["grant_id"]
    world.env.execute("UPDATE execution_grants SET status='cancel_requested' WHERE id=?", grant)
    assert _call_credit(world) is False
    assert _hard(world) == before
    assert not world.events(lapse.LEASE_STALL_CREDITED_EVENT)
    # Control: with every condition restored the same lease is credited (the checks above were
    # what refused it).
    world.env.execute("UPDATE execution_grants SET status='active' WHERE id=?", grant)
    assert _call_credit(world) is True
    assert _hard(world) > before
    assert len(world.events(lapse.LEASE_STALL_CREDITED_EVENT)) == 1


def test_hard_credit_never_applies_to_a_running_route(tmp_path) -> None:
    world = _salad_world(tmp_path, "route_started")
    _short_lease(world, remaining=_window(world) - 100)
    _stalled(400)
    # Started (start_route completed): the direct call refuses, the runner requeues as before.
    assert _call_credit(world) is False
    world.tick_until(lambda: _first_closed(world))
    assert not world.events(lapse.LEASE_STALL_CREDITED_EVENT)
    assert _first(world)["failure_class"] == "not_started", world.dump()


def test_shortfall_above_credit_requeues_at_zero(tmp_path) -> None:
    world = _salad_world(tmp_path)
    _short_lease(world, remaining=_window(world) - 100)
    before = _hard(world)
    _stalled(60)  # far less than the ~220 s shortfall
    world.tick_until(lambda: _first_closed(world))
    first = _first(world)
    assert first["failure_class"] == "not_started", world.dump()
    assert first["settled_cents"] in (0, None)
    assert not world.events(lapse.LEASE_STALL_CREDITED_EVENT)
    assert _hard(world) == before


def test_hard_credit_reads_only_the_worker_audience_credential(tmp_path) -> None:
    # S3: the bound is the worker's own audience='worker' credential, the one the worker
    # registry binds; a credential of another audience never bounds (or allows) a credit.
    world = _salad_world(tmp_path)
    window = _window(world)
    _short_lease(world, remaining=window - 100)
    world.env.execute(
        "UPDATE credentials SET audience='control' WHERE principal_id=?", world.worker["id"]
    )
    before = _hard(world)
    _stalled(400)
    assert _call_credit(world) is False
    assert _hard(world) == before
    assert not world.events(lapse.LEASE_STALL_CREDITED_EVENT)
