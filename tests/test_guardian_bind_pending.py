"""ADR 0333: a frame whose group is recorded but not yet armed reads ``bind_pending``.

The guardian's own provider read writes ``provider_id`` before ``bind`` arms the assignment
(bind re-reads the rate and the group in between). Before v0.150.5 every status, heartbeat,
retried bind and open-frame count on such a frame raised ``assignment_missing`` (f-02:
``prestart_failure: group_unsettled``). It now reads ``reserved`` / ``bind_pending``: never armed,
never final, still counted open, and still stopped by the loop. Fakes only.
"""

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from test_salad_input_delivery import (  # noqa: E402, F401 - fixtures
    case,
    give,
    tiny_chunks,
)
from test_salad_safety_concurrent_frames import _reserve, _service  # noqa: E402
from test_salad_safety_service import (  # noqa: E402
    GROUP,
    Provider,
    claims,
    make_service,
    reservation,
    signed,
)

from tessera_control.salad_safety_service import (  # noqa: E402
    BEGIN_ONCE_PATH,
    BIND_PENDING,
    custody_refusal_status,
)

OUTAGE = 10**6


@pytest.fixture
def half_bound(tmp_path):
    """A reservation whose bind recorded the group, then failed before arming."""
    tmp_path.chmod(0o700)
    clock = [100.0]
    provider = Provider()
    key = ec.generate_private_key(ec.SECP256R1())
    s = make_service(tmp_path, lambda: clock[0], key, provider)
    s.retry_sleep = lambda _: None
    s.test_key = key  # the Salad JWT signing key, for a workload token
    body = reservation(seconds=300)
    s.loop()
    s.admin(body)
    _half_bind(s, body, provider)
    operation = body["proposal"]["operation_id"]
    yield s, body, clock, provider, operation
    s.close()


def _half_bind(s, body, provider):
    # The group read omits instances, and every instance read then fails: the bind writes
    # provider_id from the group read and raises before guardian.arm.
    provider.group_without_instances = True
    provider.instance_failures = OUTAGE
    with pytest.raises(ValueError):
        s.admin(_bind(body))
    assert s._row(body["reservation"])["provider_id"] == GROUP
    assert not s.guardian.assigned(body["proposal"]["operation_id"])


def _bind(body):
    return dict(
        operation="bind", reservation=body["reservation"], provider_id=GROUP, allocation_id=None
    )


def _status(s, body):
    return s.admin(dict(operation="status", reservation=body["reservation"]))


def test_status_reads_reserved_bind_pending_not_assignment_missing(half_bound):
    s, body, clock, provider, operation = half_bound
    status = _status(s, body)
    assert status["status"] == "reserved" and status["reason"] == BIND_PENDING
    assert status["provider_id"] == GROUP  # the recorded group is never hidden
    assert s._frame_verdict(s._row(body["reservation"])) == "reserved"
    assert s._blocker_state(s._row(body["reservation"])) == ("reserved", BIND_PENDING)


def test_heartbeat_is_accepted_but_ready_and_input_wait_for_the_armed_guardian(half_bound):
    s, body, clock, provider, operation = half_bound
    clock[0] += 1
    before = s._row(body["reservation"])["heartbeat"]
    s.admin(dict(operation="heartbeat", reservation=body["reservation"]))
    assert s._row(body["reservation"])["heartbeat"] > before
    with pytest.raises(ValueError, match="guardian_unready"):
        s.admin(dict(operation="ready", reservation=body["reservation"]))
    assert not s.guardian.assigned(operation)  # neither call armed it


def test_a_retried_bind_arms_the_recorded_group(half_bound):
    s, body, clock, provider, operation = half_bound
    provider.group_without_instances, provider.instance_failures = False, 0
    clock[0] += 1
    s.admin(_bind(body))
    assert s.guardian.status(operation)["status"] == "armed"
    assert _status(s, body)["status"] == "armed"


def test_a_retried_bind_naming_another_group_is_still_refused(half_bound):
    s, body, clock, provider, operation = half_bound
    provider.group_without_instances, provider.instance_failures = False, 0
    clock[0] += 1
    with pytest.raises(ValueError, match="provider_identity_mismatch"):
        s.admin(dict(_bind(body), provider_id="0" * 8 + "-0000-4000-8000-" + "0" * 12))
    assert not s.guardian.assigned(operation)


def test_the_next_loop_pass_arms_it(half_bound):
    s, body, clock, provider, operation = half_bound
    provider.group_without_instances, provider.instance_failures = False, 0
    clock[0] += 5
    s.loop()
    assert s.guardian.status(operation)["status"] == "armed"


def test_it_still_counts_as_an_open_billable_frame(half_bound):
    s, body, clock, provider, operation = half_bound
    assert s._counts_open(s._row(body["reservation"]))


def test_a_cancel_while_bind_pending_still_stops_the_group(half_bound):
    """Stop authority is not weakened: control's cancel fences the frame, and the loop arms it
    stop-only and sends the exact stop."""
    s, body, clock, provider, operation = half_bound
    provider.group_without_instances, provider.instance_failures = False, 0
    provider.state, provider.instance_state = "deploying", "creating"  # something to stop
    s.admin(dict(operation="cancel", reservation=body["reservation"]))
    assert s._row(body["reservation"])["recovery"]
    clock[0] += 5
    s.loop()
    clock[0] += 5
    s.loop()
    status = s.guardian.status(operation)
    assert status["reason"] != "armed"
    assert "stop" in provider.calls


def test_reserve_waits_for_the_armed_guardian(half_bound):
    """S5: a replayed ``reserve`` of the pending frame is refused ``guardian_unready`` by the
    readiness gate and does not arm the frame."""
    s, body, clock, provider, operation = half_bound
    with pytest.raises(ValueError, match="guardian_unready"):
        s.admin(body)
    assert not s.guardian.assigned(operation)


def test_input_ticket_waits_for_the_armed_guardian(case):  # noqa: F811
    """S5: the readiness gate in front of ``input_ticket``, on a frame with an input store. The
    frame's group is recorded and its assignment row is removed (the ``bind_pending`` shape a
    bind that failed before ``guardian.arm`` leaves); the ticket is refused ``guardian_unready``
    and nothing is installed."""
    s, operation = case.service, case.body["proposal"]["operation_id"]
    with s.guardian.db:
        s.guardian.db.execute("DELETE FROM assignments WHERE operation=?", (operation,))
    row = s._row(case.body["reservation"])
    assert s._frame_branch(row) == BIND_PENDING
    with pytest.raises(ValueError, match="guardian_unready"):
        give(case)
    assert not s._row(case.body["reservation"])["input_ticket_installed"]
    assert not s.inputs.status(operation).get("ticket_held")


def test_a_second_frame_cannot_bind_the_pending_frames_group(tmp_path):
    """S5: the pending frame holds its recorded group; another frame binding the same group id
    is refused ``provider_identity_in_use``."""
    s, clock, provider = _service(tmp_path, max_open_billable_frames=2)
    s.retry_sleep = lambda _: None
    try:
        a = _reserve(s, clock, "a" * 32)
        b = _reserve(s, clock, "b" * 32)
        _half_bind(s, a, provider)
        assert s._frame_branch(s._row(a["reservation"])) == BIND_PENDING
        provider.group_without_instances, provider.instance_failures = False, 0
        with pytest.raises(ValueError, match="provider_identity_in_use"):
            s.admin(_bind(b))
        assert s._row(b["reservation"])["provider_id"] is None
    finally:
        s.close()


def test_begin_once_on_a_pending_frame_is_a_definite_refusal(half_bound):
    """S5: no workload call is served before the guardian is armed: begin-once is refused 401
    (never the transient 503) and nothing is begun."""
    s, body, clock, provider, operation = half_bound
    provider.group_without_instances, provider.instance_failures = False, 0
    provider.state = "running"
    request = s._request(body["proposal"]["selection"]["salad"]["execution"]["argv"])
    payload = claims()
    salad = body["proposal"]["selection"]["salad"]
    payload["salad_workload_name"] = f"{salad['organization']}-{salad['project']}-{salad['group']}"
    token = signed(s.test_key, payload)
    with pytest.raises(ValueError) as raised:
        s.workload(BEGIN_ONCE_PATH, dict(binding=request, key="a" * 32), token)
    assert custody_refusal_status(raised.value, 401) == 401
    row = s._row(body["reservation"])
    assert not row["begun"] and not row["machine"]
    assert not s.guardian.assigned(operation)


def test_close_frame_on_a_pending_frame_fences_and_the_loop_stops_the_group(half_bound):
    """S4: ``close_frame`` keeps the stop path: it fences (first cause ``control_cancel``)
    instead of raising ``assignment_missing``; the next loop pass arms it stop-only and sends
    the exact stop. A later ``close_frame`` takes the bound path."""
    s, body, clock, provider, operation = half_bound
    provider.group_without_instances, provider.instance_failures = False, 0
    provider.state, provider.instance_state = "deploying", "creating"  # something to stop
    status = s.admin(dict(operation="close_frame", reservation=body["reservation"]))
    assert status["status"] == "reserved" and status["reason"] == BIND_PENDING
    row = s._row(body["reservation"])
    assert row["recovery"]
    assert row["stop_cause"] == "control_cancel"
    clock[0] += 5
    s.loop()
    clock[0] += 5
    s.loop()
    assert s.guardian.assigned(operation)
    assert "stop" in provider.calls
    again = s.admin(dict(operation="close_frame", reservation=body["reservation"]))
    assert again["status"] != "armed"


@pytest.mark.parametrize(
    "request_body",
    [dict(operation="import"), dict(operation="import_chunk", name="output.json", seq=0)],
    ids=["import", "import_chunk"],
)
def test_import_on_a_pending_frame_is_guardian_unready(half_bound, request_body):
    """S4: an import on a pending frame is refused ``guardian_unready`` (not
    ``assignment_missing``); nothing is sealed."""
    s, body, clock, provider, operation = half_bound
    with pytest.raises(ValueError, match="guardian_unready"):
        s.admin(dict(request_body, reservation=body["reservation"]))
    assert not s.guardian.assigned(operation)
