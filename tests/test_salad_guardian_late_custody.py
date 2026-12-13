"""ADR 0293: custody calls that survive a slow guardian.

The guardian keeps a per-frame record (``workload_late``) when it served one of the frame's own
authenticated begin-once/retain calls in an HTTPS drain that began after the loop left its
listener unattended, on its own frame and provider work, past the client timeout (or refused one
on a stale heartbeat). Time spent serving HTTPS, any frame's, and drain points skipped because the
pass's budget was spent never count, so a flood cannot manufacture a late record. A begin-once
is recorded only while the frame is not yet begun and a retain only on the frame's first retain
attempt. A keyed begin-once replay is granted again without being applied twice. Control classes
a runtime ``custody`` exit as retryable infrastructure only with that record, no later call
served on time since the late one and shortly before the guardian's first recorded stop, no
output kept, and no ``entry`` status line. Fakes only."""

from __future__ import annotations

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_guardian_ipc_drain import _running_frames
from test_guardian_transient_read_tolerance import long_case  # noqa: F401
from test_salad_provider_read_failure_exit import (
    PERMANENT,
    STOPPED,
    _guardian_status,
    _status_for_projection,
    observe,
    outcome,
    status_line,
    tail,
)

from tessera_control.campaign_infra_retry import (
    INFRA_SALAD_GUARDIAN_LATE,
    PLACEMENT_RETRY_CLASSES,
    is_infra_class,
)
from tessera_control.campaign_models import FAILURE_CLASSES
from tessera_control.campaign_provider_salad import (
    GUARDIAN_LATE_SIGNAL,
    GUARDIAN_LATE_WINDOW_SECONDS,
    SaladRouteProvider,
)
from tessera_control.campaign_report import _RETRY_ENDED
from tessera_control.campaign_salad_executor import project_guardian_final
from tessera_control.campaign_store import _GuardianFinal
from tessera_control.salad_safety_service import (
    IPC_PASS_CALL_LIMIT,
    WORKLOAD_CLIENT_TIMEOUT_SECONDS,
    drain_https,
)

BEGIN = "/v1/workload/begin-once"
INPUT = "/v1/workload/input"
RETAIN = "/v1/workload/output"
KEY = "ab" * 16
LATE = dict(STOPPED, workload_late=1, workload_late_lead_seconds=40)
RETRYABLE = ("failed_transient", INFRA_SALAD_GUARDIAN_LATE)

# -- the guardian's record ----------------------------------------------------------------------


def _heartbeat(s, b):
    """Control's heartbeat (served first at every drain point), so the stale path stays out."""
    s.mark_loop_live()
    s.admin(dict(operation="heartbeat", reservation=b["reservation"]))


def _new_pass(s):
    """The per-pass HTTPS/IPC budget reset ``_loop_pass`` does at a pass start."""
    s._pass_ipc_calls, s._pass_ipc_seconds = 0, 0.0
    s._pass_unix_calls, s._pass_https_slot_seconds = 0, None


def _drain_after(s, b, clock, unattended):
    """The loop leaves its listener unattended for ``unattended`` seconds, then starts a drain."""
    s.end_https_drain()
    clock[0] += unattended
    _heartbeat(s, b)
    s.begin_https_drain()


class _QueueServer:
    """Pending HTTPS requests as callables, served in order by ``drain_https``."""

    def __init__(self):
        self.queue = []

    def request_pending(self, wait=0.0):
        return bool(self.queue)

    def serve_pending_request(self):
        self.queue.pop(0)()
        return True


def _late(s, b):
    status = _guardian_status(s, b)
    return (
        status["workload_late"],
        status["workload_late_last"],
        status["workload_late_lead_seconds"],
    )


def test_a_begin_served_after_a_long_unattended_stretch_is_recorded_late(long_case):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    assert _late(s, b) == (0, False, None)
    _drain_after(s, b, clock, WORKLOAD_CLIENT_TIMEOUT_SECONDS + 5)
    assert s.workload(BEGIN, dict(binding=request, key=KEY), token)["granted"]
    s.end_https_drain()
    status = _guardian_status(s, b)
    assert status["workload_late"] == 1 and status["workload_late_at"] == clock[0]
    assert status["workload_late_last"] is True


def test_a_call_served_promptly_is_not_recorded(long_case):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    _drain_after(s, b, clock, 1)
    assert s.workload(BEGIN, dict(binding=request), token)["granted"]
    assert _late(s, b) == (0, False, None)


def test_only_begin_once_and_retain_are_recorded(long_case):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    assert s.workload(BEGIN, dict(binding=request, key=KEY), token)["granted"]
    _drain_after(s, b, clock, 60)
    with pytest.raises(Exception):  # noqa: B017 - a malformed input read, but authenticated
        s.workload(INPUT, dict(binding=request), token)
    assert _late(s, b)[0] == 0


def test_an_unauthenticated_or_unbound_call_is_never_recorded(long_case):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    _drain_after(s, b, clock, 60)
    with pytest.raises(ValueError):  # binding mismatch: not this frame's call
        s.workload(BEGIN, dict(binding=dict(request, epoch=999)), token)
    with pytest.raises(Exception):  # noqa: B017 - a forged token never reaches the record
        s.workload(BEGIN, dict(binding=request), "aaa.bbb.ccc")
    assert _late(s, b)[0] == 0


def test_a_flood_that_spends_every_drain_budget_never_makes_a_call_late(long_case):  # noqa: F811
    # Review round 1, finding 1: the workload floods the listener (no authentication needed),
    # so every drain ends on its budget, never on an empty listener, and its own begin-once
    # waits several passes. Only the loop's own work between drain points is unattended time;
    # serving the flood is attended, and a drain point skipped on a spent budget is too.
    s, b, request, token, clock, provider = long_case
    server = _QueueServer()

    def junk():
        clock[0] += 0.25  # accept + TLS + refusal of an unauthenticated connection

    answers = []

    def begin():
        answers.append(s.workload(BEGIN, dict(binding=request, key=KEY), token, clock[0]))

    s.ipc_drain = lambda prepare: drain_https(s, server, prepare)
    server.queue = [junk] * (3 * IPC_PASS_CALL_LIMIT) + [begin]
    s.end_https_drain()  # the listener was last found empty here
    empty_at = clock[0]
    passes = 0
    while server.queue and passes < 10:
        passes += 1
        _new_pass(s)
        s.note_ipc(0.0)  # control's heartbeat over unix, served first in every pass
        for _ in range(3):  # three frames of 6 s each, a drain point after each
            clock[0] += 6
            _heartbeat(s, b)
            s._drain_ipc_mid_pass()
        clock[0] += 1
        _heartbeat(s, b)
        drain_https(s, server)  # the after-pass drain (budget already spent: attended)
    assert answers and answers[0]["granted"]
    assert passes > 1  # the begin waited through several passes behind the flood
    # The old signal (time since the listener was last empty) would have called it late.
    assert clock[0] - empty_at > 3 * WORKLOAD_CLIENT_TIMEOUT_SECONDS
    assert _late(s, b) == (0, False, None)


def test_another_frames_slow_calls_never_mark_this_frame(long_case):  # noqa: F811
    # Cross-frame: another frame's slow uploads are HTTPS serving time, not an unattended
    # stretch, so this frame's begin, served after them (more than the client timeout after the
    # listener was last empty), is on time.
    s, b, request, token, clock, provider = long_case
    server = _QueueServer()
    answers = []

    def other_frames_slow_upload():
        clock[0] += 8

    def begin():
        answers.append(s.workload(BEGIN, dict(binding=request, key=KEY), token, clock[0]))

    s.end_https_drain()
    empty_at = clock[0]
    for queue in ([other_frames_slow_upload], [other_frames_slow_upload, begin]):
        _new_pass(s)
        clock[0] += 2  # the loop's own frame work: well under the client timeout
        _heartbeat(s, b)
        server.queue = list(queue)
        drain_https(s, server)
    assert answers and answers[0]["granted"]
    assert clock[0] - empty_at > WORKLOAD_CLIENT_TIMEOUT_SECONDS
    assert _late(s, b) == (0, False, None)


def test_a_call_behind_a_probe_in_a_late_drain_is_not_recorded(long_case):  # noqa: F811
    # A workload times a cheap probe to find a slow pass, then sends its begin-once into the
    # same drain. Only the drain's first request can be recorded against the unattended
    # stretch, so the begin behind the probe is not recorded (and clears nothing either).
    s, b, request, token, clock, provider = long_case
    server = _QueueServer()
    answers = []

    def probe():
        clock[0] += 0.25

    def begin():
        answers.append(s.workload(BEGIN, dict(binding=request, key=KEY), token, clock[0]))

    s.end_https_drain()
    _new_pass(s)
    clock[0] += 60  # a genuinely slow pass: the platform's own work
    _heartbeat(s, b)
    server.queue = [probe, begin]
    drain_https(s, server)
    assert answers and answers[0]["granted"]
    assert _late(s, b) == (0, False, None)


def test_begins_after_the_one_that_applied_never_add_a_record(long_case):  # noqa: F811
    # A workload cannot fish for a slow pass with repeated begin-once calls: once the frame is
    # begun, a further begin (replayed or refused) adds no late record however late it is served.
    s, b, request, token, clock, provider = long_case
    _drain_after(s, b, clock, 1)
    assert s.workload(BEGIN, dict(binding=request, key=KEY), token)["granted"]
    s.end_https_drain()
    _drain_after(s, b, clock, 60)
    assert s.workload(BEGIN, dict(binding=request, key=KEY), token)["granted"]  # keyed replay
    s.end_https_drain()
    _drain_after(s, b, clock, 60)
    with pytest.raises(ValueError):
        s.workload(BEGIN, dict(binding=request, key="f" * 32), token)
    assert _late(s, b) == (0, False, None)


def _retain(s, request, token):
    """An authenticated legacy retain call (a malformed body, refused after the record)."""
    with pytest.raises(ValueError):
        s.workload(RETAIN, dict(binding=request), token)


def test_retains_after_the_first_never_add_a_record(long_case):  # noqa: F811
    # A workload cannot fish for a slow pass with repeated retains: only the frame's first retain
    # attempt can be recorded, so later ones add no record however late they are served.
    s, b, request, token, clock, provider = long_case
    _drain_after(s, b, clock, 1)
    assert s.workload(BEGIN, dict(binding=request, key=KEY), token)["granted"]
    s.end_https_drain()
    _drain_after(s, b, clock, 1)
    _retain(s, request, token)  # the first retain attempt, served on time
    s.end_https_drain()
    for _ in range(3):
        _drain_after(s, b, clock, 60)
        _retain(s, request, token)
        s.end_https_drain()
    assert _late(s, b) == (0, False, None)


def test_a_late_first_retain_is_recorded_and_later_retains_never_refresh_it(long_case):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    _drain_after(s, b, clock, 1)
    assert s.workload(BEGIN, dict(binding=request, key=KEY), token)["granted"]
    s.end_https_drain()
    _drain_after(s, b, clock, 60)
    _retain(s, request, token)
    s.end_https_drain()
    first_at = _guardian_status(s, b)["workload_late_at"]
    assert _late(s, b)[:2] == (1, True)
    _drain_after(s, b, clock, 1)
    _retain(s, request, token)  # on time: clears the last flag
    s.end_https_drain()
    for _ in range(2):
        _drain_after(s, b, clock, 60)
        _retain(s, request, token)
        s.end_https_drain()
    assert _late(s, b) == (1, False, None)
    assert _guardian_status(s, b)["workload_late_at"] == first_at


def test_one_frames_late_record_stays_on_that_frame(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path, latency=0.0)
    try:
        first = service._row(bodies[0]["reservation"])
        service._note_workload_timing(first, BEGIN, True)
        late = [
            service.admin(dict(operation="status", reservation=body["reservation"]))
            for body in bodies
        ]
        assert [x["workload_late"] for x in late] == [1] + [0] * (len(bodies) - 1)
        assert [x["workload_late_last"] for x in late] == [True] + [False] * (len(bodies) - 1)
    finally:
        service.close()


def test_a_later_call_served_on_time_clears_the_last_flag(long_case):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    _drain_after(s, b, clock, 60)
    assert s.workload(BEGIN, dict(binding=request, key=KEY), token)["granted"]
    _drain_after(s, b, clock, 1)
    # The runtime's keyed replay reached the guardian on time: the late call is not its last.
    assert s.workload(BEGIN, dict(binding=request, key=KEY), token)["granted"]
    assert _late(s, b) == (1, False, None)


def test_the_lead_runs_from_the_late_call_to_the_first_recorded_stop(long_case):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    _drain_after(s, b, clock, 60)
    assert s.workload(BEGIN, dict(binding=request, key=KEY), token)["granted"]
    s.end_https_drain()
    assert _late(s, b) == (1, True, None)  # no stop recorded yet
    clock[0] += 95.6
    with s.db:
        s._frame_note(b["reservation"], "container_exited_nonzero", {"exit_codes": [1]})
    clock[0] += 50
    with s.db:
        s._frame_note(b["reservation"], "stop_requested")
    assert _late(s, b) == (1, True, 95)


def test_a_stop_recorded_before_the_late_call_gives_no_lead(long_case):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    with s.db:
        s._frame_note(b["reservation"], "stop_requested")
    _drain_after(s, b, clock, 60)
    assert s.workload(BEGIN, dict(binding=request, key=KEY), token)["granted"]
    assert _late(s, b) == (1, True, None)


# -- keyed begin-once ---------------------------------------------------------------------------


def test_a_keyed_begin_once_replay_is_granted_and_applied_once(long_case):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    first = s.workload(BEGIN, dict(binding=request, key=KEY), token)
    started = s.db.execute(
        "SELECT first_running_at FROM reservations WHERE reservation=?", (b["reservation"],)
    ).fetchone()[0]
    assert s.workload(BEGIN, dict(binding=request, key=KEY), token) == first
    again = s.db.execute(
        "SELECT first_running_at,begun FROM reservations WHERE reservation=?",
        (b["reservation"],),
    ).fetchone()
    assert tuple(again) == (started, 1)


@pytest.mark.parametrize("second", [None, "cd" * 16])
def test_a_second_begin_without_the_same_key_stays_refused(long_case, second):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    assert s.workload(BEGIN, dict(binding=request, key=KEY), token)["granted"]
    body = dict(binding=request) if second is None else dict(binding=request, key=second)
    with pytest.raises(ValueError):
        s.workload(BEGIN, body, token)


def test_a_keyless_begin_is_never_replayable(long_case):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    assert s.workload(BEGIN, dict(binding=request), token)["granted"]
    with pytest.raises(ValueError):
        s.workload(BEGIN, dict(binding=request), token)


@pytest.mark.parametrize("key", ["", "AB" * 16, "ab" * 15, 7, None, "ab" * 17])
def test_a_malformed_key_is_refused(long_case, key):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    with pytest.raises(ValueError):
        s.workload(BEGIN, dict(binding=request, key=key), token)


# -- projection and classification --------------------------------------------------------------


@pytest.mark.parametrize(("value", "kept"), [(2, 2), (0, None), (True, None), ("2", None)])
def test_the_projection_keeps_only_a_counted_late_record(value, kept):
    projected = project_guardian_final(_status_for_projection(workload_late=value))
    assert projected.get("workload_late") == kept
    _GuardianFinal.model_validate(projected)


@pytest.mark.parametrize(
    ("late", "lead", "kept"),
    [(1, 30, 30), (1, 0, 0), (1, -1, None), (1, 3.5, None), (1, True, None), (0, 30, None)],
)
def test_the_projection_keeps_the_lead_only_with_a_late_record(late, lead, kept):
    projected = project_guardian_final(
        _status_for_projection(workload_late=late, workload_late_lead_seconds=lead)
    )
    assert projected.get("workload_late_lead_seconds") == kept
    _GuardianFinal.model_validate(projected)


@pytest.mark.parametrize("step", [None, "claim", "output_plan", "upload"])
def test_a_custody_exit_on_a_late_frame_is_retryable(step):
    extra = {} if step is None else {"step": step}
    observation = observe(dict(LATE, container_log=tail(status_line("custody", **extra))))
    assert outcome(observation) == RETRYABLE
    assert observation.detail.startswith(
        f"{INFRA_SALAD_GUARDIAN_LATE}: signal={GUARDIAN_LATE_SIGNAL};"
    )
    assert INFRA_SALAD_GUARDIAN_LATE in FAILURE_CLASSES
    assert INFRA_SALAD_GUARDIAN_LATE in PLACEMENT_RETRY_CLASSES
    assert INFRA_SALAD_GUARDIAN_LATE in _RETRY_ENDED
    assert is_infra_class(INFRA_SALAD_GUARDIAN_LATE)


@pytest.mark.parametrize(
    ("lead", "expected"),
    [
        (0, RETRYABLE),
        (GUARDIAN_LATE_WINDOW_SECONDS, RETRYABLE),
        (GUARDIAN_LATE_WINDOW_SECONDS + 1, PERMANENT),  # a late call long before the exit
        (6 * 3600, PERMANENT),
        (None, PERMANENT),  # not the last call, no stop recorded, or an older guardian
    ],
)
def test_the_late_call_must_fall_shortly_before_the_stop(lead, expected):
    # Review round 1, finding 2: a late call earlier in the frame's life never relabels a later,
    # unrelated custody exit.
    final = dict(STOPPED, workload_late=1, container_log=tail(status_line("custody")))
    if lead is not None:
        final["workload_late_lead_seconds"] = lead
    assert outcome(observe(final)) == expected


def test_workload_text_alone_never_classes_the_exit():
    # No guardian record: the runtime's own custody line is forgeable and stays permanent.
    assert outcome(observe(dict(STOPPED, container_log=tail(status_line("custody"))))) == PERMANENT


@pytest.mark.parametrize(
    "lines",
    [
        (status_line("entry"),),
        (status_line("custody"), status_line("entry_timeout")),
        (status_line("input_fetch"),),
        (),
    ],
)
def test_other_reasons_on_a_late_frame_stay_permanent(lines):
    assert outcome(observe(dict(LATE, container_log=tail(*lines)))) == PERMANENT


@pytest.mark.parametrize(
    "receipt",
    [
        {"status": "failed", "outputs": [{"name": "x"}]},
        {"status": "failed", "output_sha256": "e" * 64},
        {"status": "failed", "control_cancel": {"output_retained": True}},
        "not a dict",
    ],
)
def test_a_late_frame_that_kept_output_stays_permanent(receipt):
    from test_salad_provider_read_failure_exit import DIGEST, _Rt

    provider = SaladRouteProvider.__new__(SaladRouteProvider)
    attempt = {"id": "a1", "salad_verdict": "failed", "salad_evidence_digest": DIGEST}
    final = dict(LATE, container_log=tail(status_line("custody")))
    assert outcome(provider.observe(_Rt(final, receipt), attempt)) == PERMANENT
