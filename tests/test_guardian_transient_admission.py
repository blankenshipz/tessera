"""A transient failure at a guardian admission refuses the call and leaves the frame as it was.

Fakes only: a fake clock and a fake provider transport; no network, no provider.
"""

from __future__ import annotations

import sqlite3

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from test_salad_safety_service import GROUP, Provider, make_service, reservation  # noqa: E402

from tessera_control import salad_safety_service as guardian  # noqa: E402
from tessera_control.salad_limiter import SaladLimiter  # noqa: E402


class Case:
    def __init__(self, root, **settings):
        root.chmod(0o700)
        self.root, self.clock, self.provider = root, [100.0], Provider()
        self.key, self.settings = ec.generate_private_key(ec.SECP256R1()), settings
        self.body = reservation()
        self.service = self.make()

    def make(self):
        service = make_service(
            self.root, lambda: self.clock[0], self.key, self.provider, **self.settings
        )
        service.retry_sleep = lambda _: None
        return service

    def call(self, operation, **extra):
        # Every read is fresh: no shared price hides the scripted failure.
        self.service._shared_prices = {}
        return self.service.admin(
            dict(operation=operation, reservation=self.body["reservation"], **extra)
        )

    def bind(self):
        return self.call("bind", provider_id=GROUP, allocation_id=None)

    def row(self):
        return self.service._row(self.body["reservation"])


@pytest.fixture
def case(tmp_path):
    case = Case(tmp_path)
    case.service.loop()
    case.service.admin(case.body)
    yield case
    case.service.close()


def _untouched(case):
    row = case.row()
    return (row["recovery"], row["budget_fenced"], row["rate_unknown"], row["stop_cause"]) == (
        0,
        0,
        0,
        None,
    )


# -- bind, ready and an unbound heartbeat never fence on a transient price read -------------------


@pytest.mark.parametrize("call", ["ready", "bind", "heartbeat"])
def test_a_transient_price_read_refuses_the_call_without_a_fence(case, call):
    ask = case.bind if call == "bind" else lambda: case.call(call)
    case.provider.rate_failures = guardian.PROVIDER_READ_ATTEMPTS
    with pytest.raises(ValueError, match="^rate_unreadable$"):
        ask()
    assert _untouched(case) and "stop" not in case.provider.calls
    assert ask()["state"] == "ready"  # the same frame is admitted once the price reads again


def test_a_refused_ready_admits_no_create(case):
    case.provider.rate_failures = guardian.PROVIDER_READ_ATTEMPTS
    with pytest.raises(ValueError, match="rate_unreadable"):
        case.call("ready")
    assert case.row()["last_ready_at"] is None


def test_a_price_read_the_guardians_own_limiter_refused_does_not_fence(case):
    s = case.service
    mono = [0.0]
    s.limiter_monotonic = lambda: mono[0]
    s.limiter_sleep = lambda seconds: mono.__setitem__(0, mono[0] + seconds)
    s.limiter = SaladLimiter(150, clock=lambda: case.clock[0])
    s.limiter._sends.extend([case.clock[0] - 1.0] * 145)
    before = list(case.provider.calls)
    with pytest.raises(ValueError, match="rate_unreadable"):
        case.call("ready")
    assert _untouched(case) and case.provider.calls == before
    # Nothing was sent, so nothing is said about the provider's reads.
    assert s.provider_read_consecutive_failures == 0 and s.provider_read_failure_times == []


@pytest.mark.parametrize("call", ["ready", "bind"])
@pytest.mark.parametrize("change", ["stale", "price"])
def test_a_deterministic_failure_or_a_changed_price_still_fences(case, call, change):
    if change == "stale":
        case.provider.rate_age = 6
    else:
        case.provider.rate = "0.2"
    with pytest.raises(ValueError) as refused:
        case.bind() if call == "bind" else case.call(call)
    assert str(refused.value) != "rate_unreadable"
    assert case.row()["recovery"] == 1 and case.row()["budget_fenced"] == 1


def test_a_bound_heartbeat_past_the_stale_window_still_fences(case):
    case.call("ready")
    case.bind()
    with case.service.db:
        case.service.db.execute(
            "UPDATE reservations SET rate_at=rate_at-?", (guardian.RATE_STALE_WINDOW_SECONDS,)
        )
    case.provider.rate_failures = guardian.PROVIDER_READ_ATTEMPTS
    with pytest.raises(ValueError, match="^rate_unknown$"):
        case.call("heartbeat")
    assert case.row()["recovery"] == 1


def test_the_requests_own_alarm_is_not_a_rate_failure(case):
    case.call("ready")
    case.bind()

    def expired(_seconds):
        raise TimeoutError("service_deadline")

    case.service.retry_sleep = expired
    case.provider.rate_failures = 1
    with pytest.raises(TimeoutError):
        case.call("heartbeat")
    assert _untouched(case)
    case.service.retry_sleep = lambda _: None
    assert case.call("heartbeat")["state"] == "ready"


# -- a reserve that cannot be admitted leaves no frame --------------------------------------------


def test_a_reserve_refused_as_unready_leaves_no_reservation(tmp_path):
    case = Case(tmp_path)
    s = case.service
    try:
        assert s.loop_at is None
        with pytest.raises(ValueError, match="guardian_loop_unready"):
            s.admin(case.body)
        s.loop()
        refreshed, s.jwt.refreshed = s.jwt.refreshed, None
        with pytest.raises(ValueError, match="workload_verifier_unready"):
            s.admin(case.body)
        s.jwt.refreshed = refreshed
        assert s.db.execute("SELECT count(*) FROM reservations").fetchone()[0] == 0
        assert case.provider.calls.count("gpu_class") == 0
        other = reservation(operation="c" * 32)
        s.admin(other)  # nothing is left open to refuse another route
    finally:
        s.close()


def test_a_repeated_reserve_still_beats_while_the_loop_is_not_fresh(case):
    case.clock[0] += guardian.ADMIN_LOOP_FRESH_SECONDS + 1
    with pytest.raises(ValueError, match="guardian_loop_unready"):
        case.service.admin(case.body)
    assert case.row()["heartbeat"] == case.clock[0]


# -- a locked database at start does not cost the resume ------------------------------------------


@pytest.mark.parametrize(("message", "resumed"), [("database is locked", True), ("broken", False)])
def test_a_locked_guardian_database_at_start_keeps_the_resume(
    tmp_path, monkeypatch, message, resumed
):
    case = Case(tmp_path, restart_resume_seconds=60)
    case.service.loop()
    case.service.admin(case.body)
    case.service.close()
    case.clock[0] += 5
    real, failures = guardian.SaladGuardian, [sqlite3.OperationalError(message)]

    def flaky(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real(*args, **kwargs)

    monkeypatch.setattr(guardian, "SaladGuardian", flaky)
    if resumed:
        case.service = guardian.open_with_retry(case.make, sleep=lambda _: None)
    else:
        with pytest.raises(sqlite3.OperationalError):
            guardian.open_with_retry(case.make, sleep=lambda _: None)
        case.service = case.make()
    try:
        assert case.row()["recovery"] == (0 if resumed else 1)
    finally:
        case.service.close()
