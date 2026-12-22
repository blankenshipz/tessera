"""ADR 0349: the guardian's and the live checks' requests share one budget per API key.

Fake clock and a private temporary ledger file; no network."""

from __future__ import annotations

import fcntl
import os
from types import SimpleNamespace

import pytest

from tessera_control import campaign_salad_executor, salad_live_check
from tessera_control.remote_execution_models import ExecutionSelection
from tessera_control.salad_limiter import MAX_REQUESTS_PER_MINUTE, SaladLimiter
from tessera_control.salad_request_ledger import (
    EXECUTOR,
    GUARDIAN,
    KEY_REQUESTS_PER_MINUTE,
    LAUNCH_REQUESTS,
    OBSERVE_DEFER_SECONDS,
    OBSERVE_REQUESTS,
    SHARED_REQUESTS_PER_MINUTE,
    UNSHARED_OBSERVE_SECONDS,
    WINDOW_SECONDS,
    ExecutorRequestGate,
    RequestLedger,
    ledger_path,
)

ROUTES = 16
OBSERVE_EVERY = 30.0
POLL_EVERY = 5.0


@pytest.fixture
def path(tmp_path):
    tmp_path.chmod(0o700)
    return ledger_path(tmp_path / "guardian.sock")


def _peak(sent):
    """The most requests in any window that ends at a send."""
    return max(sum(end - WINDOW_SECONDS < at <= end for at in sent) for end in set(sent))


def _simulate(path, *, shared):
    """Sixteen running routes on one key for ten minutes: guardian polls every five seconds,
    each route's live check observes every thirty, and every route launches near the start."""
    now = [1000.0]
    sent, observed = [], {route: [now[0]] for route in range(ROUTES)}

    def clock():
        return now[0]

    def sleep(seconds):
        now[0] += seconds

    # Each side has its own handle on the file, as two processes do.
    limiter = SaladLimiter(
        MAX_REQUESTS_PER_MINUTE,
        clock=clock,
        shared=RequestLedger(path, clock=clock) if shared else None,
    )
    gates = [
        ExecutorRequestGate(RequestLedger(path, clock=clock), clock=clock, sleep=sleep)
        for _ in range(ROUTES)
    ]

    def execute(gate, count):
        for _ in range(count):
            if shared:
                gate("observe")
            sent.append(now[0])

    polls = 0
    for gate in gates:
        if shared:
            gate.await_launch()
        execute(gate, LAUNCH_REQUESTS)
        now[0] += 1.0
    end = now[0] + 600
    while now[0] < end:
        for _ in range(ROUTES):
            if limiter.admit("P2", 2):
                polls += 1
                for _ in range(2):
                    limiter.note_send("P2")
                    sent.append(now[0])
        for route, gate in enumerate(gates):
            age = now[0] - observed[route][-1]
            if age >= OBSERVE_EVERY and not (shared and gate.observe_deferred(age)):
                execute(gate, OBSERVE_REQUESTS)
                observed[route].append(now[0])
        now[0] += POLL_EVERY
    return sent, observed, polls


def test_sixteen_routes_stay_under_the_key_limit_together(path):
    sent, observed, polls = _simulate(path, shared=True)
    assert _peak(sent) <= SHARED_REQUESTS_PER_MINUTE < KEY_REQUESTS_PER_MINUTE == 240
    # Bounded, not starved: every route is still observed and the guardian still polls.
    for times in observed.values():
        gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
        assert gaps and max(gaps) <= OBSERVE_DEFER_SECONDS + POLL_EVERY
    assert polls >= 10 * ROUTES


def test_the_same_demand_without_a_shared_count_exceeds_the_key_limit(path):
    sent, _, _ = _simulate(path, shared=False)
    assert _peak(sent) > KEY_REQUESTS_PER_MINUTE


def test_a_stop_is_counted_and_never_refused_or_delayed(path):
    ledger = RequestLedger(path, clock=lambda: 50.0)
    assert ledger.record(EXECUTOR, SHARED_REQUESTS_PER_MINUTE)
    limiter = SaladLimiter(clock=lambda: 50.0, shared=RequestLedger(path, clock=lambda: 50.0))
    assert [limiter.admit(cls) for cls in ("P0", "P1", "P2", "P3")] == [True, False, False, False]
    limiter.note_send("P0")
    assert ledger.others(EXECUTOR) == 1
    # The executor's own stop passes the transport hook with a full window too.
    slept = []
    gate = ExecutorRequestGate(ledger, clock=lambda: 50.0, sleep=slept.append)
    assert gate("stop") is None and slept == []
    assert ledger.others(GUARDIAN) == SHARED_REQUESTS_PER_MINUTE + 1


def test_take_is_one_step_and_the_window_moves(path):
    now = [10.0]
    one = RequestLedger(path, clock=lambda: now[0], limit=5)
    two = RequestLedger(path, clock=lambda: now[0], limit=5)
    assert one.take(EXECUTOR, 3) is True
    assert two.take(GUARDIAN, 3) is False and two.others(GUARDIAN) == 3
    assert two.take(GUARDIAN, 2) is True
    now[0] += WINDOW_SECONDS
    assert two.take(GUARDIAN, 5) is True
    now[0] -= 5  # a file from an earlier boot: entries of the future count for nothing
    assert one.others(EXECUTOR) == 0


def test_an_observe_takes_its_room_once(path):
    ledger = RequestLedger(path, clock=lambda: 10.0)
    gate = ExecutorRequestGate(ledger, clock=lambda: 10.0)
    assert gate.observe_deferred(30) is False
    for _ in range(OBSERVE_REQUESTS):
        gate("observe")
    assert ledger.others(GUARDIAN) == OBSERVE_REQUESTS
    gate("observe")
    assert ledger.others(GUARDIAN) == OBSERVE_REQUESTS + 1


def test_an_unusable_ledger_slows_the_observes_and_blocks_nothing(tmp_path):
    tmp_path.chmod(0o755)  # not the service's private directory
    ledger = RequestLedger(ledger_path(tmp_path / "guardian.sock"))
    gate = ExecutorRequestGate(ledger, sleep=lambda _: pytest.fail("must not wait"))
    assert gate.observe_deferred(UNSHARED_OBSERVE_SECONDS - 1) is True
    assert gate.observe_deferred(UNSHARED_OBSERVE_SECONDS) is False
    gate.await_launch()
    gate("stop")
    assert not ledger.path.exists()
    limiter = SaladLimiter(shared=ledger)  # the own limit still applies
    assert limiter.admit("P2", 2) and not limiter.admit("P2", MAX_REQUESTS_PER_MINUTE)


def test_a_linked_ledger_is_never_written(path, tmp_path):
    target = tmp_path / "target"
    target.write_bytes(b"keep")
    path.symlink_to(target)
    assert RequestLedger(path).record(GUARDIAN) is False
    assert target.read_bytes() == b"keep"


def test_the_callers_own_alarm_is_not_swallowed(path):
    def clock():
        raise TimeoutError("service_deadline")

    with pytest.raises(TimeoutError, match="service_deadline"):
        RequestLedger(path, clock=clock).record(EXECUTOR)


def test_a_launch_waits_a_bounded_time_and_then_goes_on(path):
    now = [10.0]
    ledger = RequestLedger(path, clock=lambda: now[0])
    ledger.record(GUARDIAN, SHARED_REQUESTS_PER_MINUTE)

    def sleep(seconds):
        now[0] += seconds

    ExecutorRequestGate(ledger, clock=lambda: now[0], sleep=sleep).await_launch()
    assert 20.0 <= now[0] <= 20.5


def _descriptors(path):
    """This process's open descriptors of ``path``."""
    found = 0
    for entry in os.listdir("/proc/self/fd"):
        try:
            found += os.readlink(f"/proc/self/fd/{entry}") == str(path)
        except OSError:
            continue
    return found


needs_proc = pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc/self/fd")


def test_a_held_lock_costs_that_call_only(path):
    ledger = RequestLedger(path)
    assert ledger.record(EXECUTOR) is True
    descriptor = ledger._fd
    with open(path, "rb") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        assert ledger.record(EXECUTOR) is False
        assert ledger.others(GUARDIAN) is None and ledger.take(EXECUTOR, 1) is None
    # Free again: the next call counts at once, on the same open file.
    assert ledger.others(GUARDIAN) == 1
    assert ledger._fd == descriptor and ledger.failures == 0
    ledger.close()


@needs_proc
@pytest.mark.parametrize("width", [4, 8])
def test_repeated_trusted_observes_do_not_leak_the_ledgers_file(path, monkeypatch, width):
    """The real ``trusted_observer`` and ledger; only the provider side is a stand-in."""
    gates = []

    class Server:
        store = None

        def __init__(self, **kwargs):
            self.transport = SimpleNamespace(attach=lambda *, gate: gates.append(gate))

    class Dispatcher:
        def __init__(self, *args):
            pass

        def dispatch(self, route_id, action):
            assert action == "observe"
            if width > 4:
                gates[-1]("observe")

    route = {"proposal": {"selection": {}}}
    policy = SimpleNamespace(target=SimpleNamespace(selection=SimpleNamespace(target_digest="d")))
    for name, value in {
        "tessera_control.remote_execution.RemoteExecutionStore": lambda state: SimpleNamespace(
            get=lambda worker, route_id: route
        ),
        "tessera_control.salad_live_check._private_bytes": lambda *args: b"",
        "tessera_control.salad_secret_files.PrivateFileSecretResolver": lambda directory: (
            SimpleNamespace(close=lambda: None)
        ),
        "tessera_control.salad_server.SaladSafetyHTTPSClient": lambda **fields: None,
        "tessera_control.salad_server.TrustedSaladServer": Server,
        "tessera_worker.remote_dispatch.RemoteDispatcher": Dispatcher,
        "tessera_worker.salad_remote.SaladTrustedAdapter": lambda server, route_id: None,
    }.items():
        monkeypatch.setattr(name, value)
    monkeypatch.setattr(ExecutionSelection, "model_validate", lambda value: value)
    monkeypatch.setattr(campaign_salad_executor, "proxy_policy", lambda *args: policy)
    config = SimpleNamespace(
        max_concurrent_paid_routes=width,
        guardian_socket=str(path.parent / "guardian.sock"),
        worker_credential_file=None,
        credential_directory=None,
        custody=SimpleNamespace(client_fields=dict),
    )
    observe = campaign_salad_executor.trusted_observer(config, None, None)
    observe("route", None)
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(20):
        observe("route", None)
    assert len(os.listdir("/proc/self/fd")) == before
    if width == 4:
        assert gates == [] and not path.exists()
        return
    assert _descriptors(path) == 1
    assert gates[0].ledger.others(GUARDIAN) == 21  # every observe was still counted
    gates[0].ledger.close()


@needs_proc
def test_closing_a_live_session_closes_its_ledger(path):
    session = object.__new__(salad_live_check.SaladLiveSession)
    session.resolver = SimpleNamespace(close=lambda: None)
    session._request_gate = ExecutorRequestGate(RequestLedger(path))
    session._request_gate("observe")
    assert _descriptors(path) == 1
    session.close()
    assert _descriptors(path) == 0
