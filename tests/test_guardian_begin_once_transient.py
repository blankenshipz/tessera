"""ADR 0336: begin-once answers 503 only for the guardian's own transient read trouble.

A begin-once refused because the guardian's fresh provider read (or its rate read) failed
transiently, on an unfenced armed frame whose token verifies for the bound group and machine,
is marked ``custody_transient`` (503 over HTTPS) so the runtime's keyed begin-once retry rides it
out (f-06). So is a begin-once refused only on the platform's stale controller heartbeat,
after its token verified, its binding matched and its deadline was checked. Every identity,
binding, scope, fence, recovery, deadline, stale-loop or consumed-operation refusal keeps 401.
Fakes only."""

import pytest

pytest.importorskip("cryptography")
from test_salad_safety_service import (  # noqa: E402
    claims,
    service_case,  # noqa: F401 (fixture)
    signed,
)

from tessera_control.salad_safety_service import (  # noqa: E402
    BEGIN_ONCE_PATH,
    RATE_STALE_WINDOW_SECONDS,
    WORKLOAD_HEARTBEAT_FRESH_SECONDS,
    custody_refusal_status,
)

OUTAGE = 10**6
KEY = "a" * 32


def _begin(s, request, token, key=KEY):
    body = dict(binding=request)
    if key is not None:
        body["key"] = key
    return s.workload(BEGIN_ONCE_PATH, body, token)


def _refusal(s, request, token, key=KEY):
    with pytest.raises((ValueError, TimeoutError)) as raised:
        _begin(s, request, token, key)
    return raised.value, custody_refusal_status(raised.value, 401)


@pytest.fixture
def case(service_case):  # noqa: F811
    s, body, request, token, clock, provider, key, _ = service_case
    s.retry_sleep = lambda _: None
    assert s._row(body["reservation"])["machine"]  # the loop bound the running machine
    return s, body, request, token, clock, provider, key


def test_provider_read_outage_on_begin_once_is_503_then_the_retry_is_granted(case):
    s, body, request, token, clock, provider, _ = case
    provider.read_failures = OUTAGE
    error, status = _refusal(s, request, token)
    assert status == 503
    row = s._row(body["reservation"])
    assert not row["begun"] and not row["recovery"]
    assert row["workload_read_failures"] >= 1
    provider.read_failures = 0
    assert _begin(s, request, token)["granted"]


def test_a_provider_read_timeout_on_begin_once_is_503(case):
    s, body, request, token, clock, provider, _ = case
    provider.read_error = TimeoutError("service_deadline")
    provider.read_failures = OUTAGE
    _, status = _refusal(s, request, token)
    assert status == 503


def test_wrong_machine_token_stays_401_even_during_a_read_outage(case):
    s, body, request, token, clock, provider, key = case
    payload = claims()
    payload["sub"] = payload["salad_machine_id"] = "0" * 8 + "-0000-4000-8000-" + "1" * 12
    payload["salad_workload_name"] = token_workload_name(body)
    other = signed(key, payload)
    provider.read_failures = OUTAGE
    _, status = _refusal(s, request, other)
    assert status == 401


def test_wrong_group_token_stays_401_even_during_a_read_outage(case):
    s, body, request, token, clock, provider, key = case
    payload = claims()
    payload["salad_workload_id"] = "0" * 8 + "-0000-4000-8000-" + "2" * 12
    payload["salad_workload_name"] = token_workload_name(body)
    provider.read_failures = OUTAGE
    _, status = _refusal(s, request, signed(key, payload))
    assert status == 401


def test_a_fenced_frame_stays_401_during_a_read_outage(case):
    s, body, request, token, clock, provider, _ = case
    with s.db:
        s.db.execute(
            "UPDATE reservations SET budget_fenced=1 WHERE reservation=?", (body["reservation"],)
        )
    provider.read_failures = OUTAGE
    _, status = _refusal(s, request, token)
    assert status == 401


def test_an_unbound_machine_stays_401_during_a_read_outage(case):
    """Without a bound machine the caller cannot be proven to be this frame's: no 503."""
    s, body, request, token, clock, provider, _ = case
    with s.db:
        s.db.execute(
            "UPDATE reservations SET allocation=NULL, machine=NULL WHERE reservation=?",
            (body["reservation"],),
        )
    provider.read_failures = OUTAGE
    _, status = _refusal(s, request, token)
    assert status == 401


def test_a_deterministic_read_failure_stays_401(case):
    s, body, request, token, clock, provider, _ = case
    provider.read_error = ValueError("provider_identity_changed")
    _, status = _refusal(s, request, token)
    assert status == 401


def test_keyed_replay_after_a_lost_reply_rides_a_read_outage(case):
    s, body, request, token, clock, provider, _ = case
    assert _begin(s, request, token)["granted"]  # begun=1 committed; the reply was "lost"
    provider.read_failures = OUTAGE
    _, status = _refusal(s, request, token)  # the replay meets a Salad slow patch
    assert status == 503
    provider.read_failures = 0
    assert _begin(s, request, token)["granted"]  # same key: granted again, nothing changes


def test_another_key_after_begin_stays_401(case):
    s, body, request, token, clock, provider, _ = case
    assert _begin(s, request, token)["granted"]
    error, status = _refusal(s, request, token, key="b" * 32)
    assert str(error) == "operation_consumed" and status == 401


def test_a_transient_rate_read_failure_within_the_window_is_tolerated(case):
    s, body, request, token, clock, provider, _ = case
    provider.rate_failures = OUTAGE
    clock[0] += 6  # past the shared price reuse, still inside the stale window
    assert clock[0] - s._row(body["reservation"])["rate_at"] < RATE_STALE_WINDOW_SECONDS
    s.loop()  # a tolerated pass
    s.admin(dict(operation="heartbeat", reservation=body["reservation"]))  # tolerated beat
    assert _begin(s, request, token)["granted"]
    assert not s._row(body["reservation"])["budget_fenced"]


def _set(s, body, **columns):
    assignments = ", ".join(f"{name}=?" for name in columns)
    with s.db:
        s.db.execute(
            f"UPDATE reservations SET {assignments} WHERE reservation=?",
            (*columns.values(), body["reservation"]),
        )


def _stale_heartbeat(s, body, clock):
    """The platform's last heartbeat is just past the refusal age; the loop stays live."""
    _set(s, body, heartbeat=clock[0] - WORKLOAD_HEARTBEAT_FRESH_SECONDS - 1)


def test_a_stale_controller_heartbeat_on_begin_once_is_503_then_granted_after_a_beat(case):
    """S3: refused only because the controller heartbeat is stale (token verified, binding
    matched, deadline checked first): 503, nothing begun; a fresh beat lets the retry through."""
    s, body, request, token, clock, provider, _ = case
    _stale_heartbeat(s, body, clock)
    error, status = _refusal(s, request, token)
    assert str(error) == "workload_rejected" and status == 503
    row = s._row(body["reservation"])
    assert not row["begun"] and not row["recovery"] and not row["budget_fenced"]
    # Only the input path's own counter is named; begin-once does not touch it.
    assert not row["input_heartbeat_refusals"]
    s.admin(dict(operation="heartbeat", reservation=body["reservation"]))
    assert _begin(s, request, token)["granted"]


def test_a_stale_heartbeat_with_a_wrong_machine_token_stays_401(case):
    s, body, request, token, clock, provider, key = case
    payload = claims()
    payload["sub"] = payload["salad_machine_id"] = "0" * 8 + "-0000-4000-8000-" + "1" * 12
    payload["salad_workload_name"] = token_workload_name(body)
    _stale_heartbeat(s, body, clock)
    _, status = _refusal(s, request, signed(key, payload))
    assert status == 401


def test_a_stale_heartbeat_on_a_frame_in_recovery_stays_401(case):
    s, body, request, token, clock, provider, _ = case
    _stale_heartbeat(s, body, clock)
    _set(s, body, recovery=1)
    _, status = _refusal(s, request, token)
    assert status == 401


def test_a_stale_heartbeat_past_the_stop_deadline_stays_401(case):
    """The deadline is checked first: a definite refusal, never the transient one."""
    s, body, request, token, clock, provider, _ = case
    _stale_heartbeat(s, body, clock)
    _set(s, body, deadline=clock[0] - 1)
    _, status = _refusal(s, request, token)
    assert status == 401
    assert not s._row(body["reservation"])["begun"]


def test_a_stale_guardian_loop_stays_401(case):
    """``accepted - loop_at > 2`` is judged before any token check: kept a definite 401."""
    s, body, request, token, clock, provider, _ = case
    clock[0] += 3  # the loop has not run since; the heartbeat is still fresh
    _, status = _refusal(s, request, token)
    assert status == 401


def test_a_rate_read_outage_past_the_stale_window_fences_and_stays_401(case):
    """N1: a rate-read failure never reaches the 503 check. ``_budget`` tolerates it within the
    window and, past it, fences the frame and raises a fresh ``rate_unknown`` (401)."""
    s, body, request, token, clock, provider, _ = case
    provider.rate_failures = OUTAGE
    clock[0] += 6  # past the shared price reuse: begin-once makes its own rate read
    s.loop_at = clock[0]  # the loop is live; only begin-once's rate read is judged here
    _set(s, body, rate_at=clock[0] - RATE_STALE_WINDOW_SECONDS - 1)
    error, status = _refusal(s, request, token)
    assert str(error) == "rate_unknown" and status == 401
    row = s._row(body["reservation"])
    assert row["budget_fenced"] and not row["begun"]


def token_workload_name(body):
    salad = body["proposal"]["selection"]["salad"]
    return f"{salad['organization']}-{salad['project']}-{salad['group']}"
