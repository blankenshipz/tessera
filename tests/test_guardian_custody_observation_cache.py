"""v0.150.0 lane 7: custody calls answered from the loop's last observation (fake provider).

An input piece, the output plan or a non-final output chunk may be answered without a provider
read while the last successful read (at most ``custody_observation_max_age_seconds`` old on both
clocks) showed exactly the bound running instance. Begin-once, the call that binds, the legacy
output, the failure report, any call while a change is pending and the step that makes outputs
final always read fresh. A cached answer moves no clock; a failed read refreshes nothing.
"""

import json

import pytest

pytest.importorskip("cryptography")
from test_salad_output_custody import CHUNK, OUTPUTS, PLAN, WEIGHTS, C, Case, sha  # noqa: F401
from test_salad_safety_service import make_service
from test_salad_workload_jwt import claims, signed

from tessera_control.salad_safety_service import (
    INPUT_PATH,
    MAX_CUSTODY_OBSERVATION_MAX_AGE_SECONDS,
    WORKLOAD_HEARTBEAT_FRESH_SECONDS,
    custody_refusal_status,
    validate_guardian_config,
    validate_service_parameters,
)

OTHER_MACHINE = "e" * 32
READS = {"read_group", "read_instance"}


class Inputs:
    """A held snapshot stand-in: serves manifest and chunk replies, counts what it served."""

    def __init__(self):
        self.served_pieces = 0

    def planned_requests(self, operation):
        return 40

    def manifest(self, operation):
        return {"schema": "manifest"}

    def chunk(self, operation, seq, offset, length):
        self.served_pieces += 1
        return {"seq": seq, "offset": offset, "length": length}

    def status(self, operation):
        return dict(ticket_held=False)

    def served(self, operation):
        return False

    def drop(self, operation):
        pass

    def refund(self, operation, length):
        pass


def reads(case):
    return sum(1 for call in case.provider.calls if call in READS)


def setup(tmp_path, max_age=15):
    """A begun frame; begin-once's fresh read (setting on) leaves a good entry."""
    case = Case(tmp_path)
    case.mono = [5000.0]
    case.service.monotonic = lambda: case.mono[0]
    case.service.custody_observation_max_age_seconds = max_age
    case.service.inputs = Inputs()
    assert case.begin()["granted"]
    case.reservation = case.body["reservation"]
    return case


def advance(case, seconds, *, loop=True):
    case.clock[0] += seconds
    case.mono[0] += seconds
    if loop:
        case.service.loop()


def piece(case, seq=0, token=None):
    return case.service.workload(
        INPUT_PATH,
        dict(binding=case.request, request="chunk", seq=seq, offset=0, length=8),
        token or case.token,
    )


def plan(case):
    return case.service.workload(PLAN, dict(binding=case.request), case.token)


def row(case):
    return dict(case.service._row(case.reservation))


def entry(case):
    return case.service._observations.get(case.reservation)


@pytest.fixture
def cached(tmp_path):
    value = setup(tmp_path)
    yield value
    value.service.close()


def refused(call):
    with pytest.raises((ValueError, TimeoutError)) as info:
        call()
    return info.value


# --- the setting ------------------------------------------------------------------------------


def test_the_setting_is_bounded_and_passed_only_when_configured():
    assert MAX_CUSTODY_OBSERVATION_MAX_AGE_SECONDS <= WORKLOAD_HEARTBEAT_FRESH_SECONDS == 30
    for bad in (-1, 31, float("nan"), float("inf"), "15", None, True):
        with pytest.raises(ValueError, match="^invalid_custody_observation_max_age$"):
            validate_service_parameters(custody_observation_max_age_seconds=bad)
    for good in (0, 0.5, 15, 30):
        validate_service_parameters(custody_observation_max_age_seconds=good)
    base = dict(
        state_directory="/state",
        credential_directory="/credentials",
        credential_reference="credential-ref:guardian",
        credential_version=1,
        organization_ids={"acme": "org"},
        destination="localhost",
        listen_host="127.0.0.1",
        listen_port=8443,
        tls_certificate="/tls/cert.pem",
        tls_key="/tls/key.pem",
        admin_token_file="/state/admin-token",
    )
    # Absent: the service keyword is not passed at all, so today's service is built.
    assert "custody_observation_max_age_seconds" not in validate_guardian_config(dict(base))
    on = validate_guardian_config({**base, "custody_observation_max_age_seconds": 15})
    assert on["custody_observation_max_age_seconds"] == 15
    with pytest.raises(ValueError, match="^invalid_custody_observation_max_age$"):
        validate_guardian_config({**base, "custody_observation_max_age_seconds": 31})


def test_setting_zero_reads_fresh_on_every_call(tmp_path):
    case = setup(tmp_path, max_age=0)
    try:
        assert case.service._observations == {}
        before = reads(case)
        for seq in range(3):
            piece(case, seq)
        plan(case)
        assert reads(case) == before + 4
        assert case.service._observations == {}
        assert "custody" not in case.service.salad_calls()
    finally:
        case.service.close()


def test_setting_zero_by_default_changes_nothing(tmp_path):
    """The default (no setting passed) is 0: the same calls and replies as an explicit 0."""
    runs = []
    for name, value in (("default", None), ("zero", 0)):
        directory = tmp_path / name
        directory.mkdir()
        case = Case(directory)
        try:
            if value is None:
                assert case.service.custody_observation_max_age_seconds == 0
            case.service.inputs = Inputs()
            case.begin()
            replies = [piece(case, seq) for seq in range(3)] + [plan(case)]
            case.provider.read_failures = 100
            error = refused(lambda case=case: piece(case, 9))
            runs.append(
                (
                    list(case.provider.calls),
                    replies,
                    custody_refusal_status(error, 401),
                    case.service._observations,
                )
            )
        finally:
            case.service.close()
    assert runs[0] == runs[1]
    assert runs[0][2] == 503 and runs[0][3] == {}


# --- calls answered from the observation ------------------------------------------------------


def test_thirty_input_pieces_after_one_good_poll_make_no_provider_read(cached):
    advance(cached, 5)  # one loop poll refreshes the good entry
    assert entry(cached)["good"]
    before = reads(cached)
    for seq in range(30):
        assert piece(cached, seq)["seq"] == seq
    assert reads(cached) == before
    assert cached.service.inputs.served_pieces == 30
    minutes = cached.service.salad_calls()["custody"]
    assert sum(m["cached"] for m in minutes) == 30


def test_output_plan_and_non_final_chunks_use_the_cache(cached):
    before = reads(cached)
    assert plan(cached)["outputs"]
    for seq in range(2):
        assert cached.chunk("weights.bin", WEIGHTS, seq)["stored"]
    assert reads(cached) == before
    assert row(cached)["output"] == 0


def test_begin_once_always_reads_fresh(tmp_path):
    case = Case(tmp_path)
    try:
        case.mono = [10.0]
        case.service.monotonic = lambda: case.mono[0]
        case.service.custody_observation_max_age_seconds = 15
        case.service.loop()  # no read due yet; even a good entry would not serve begin-once
        case.service._observations[case.body["reservation"]] = dict(
            good=True,
            provider_id=row_of(case)["provider_id"],
            allocation=row_of(case)["allocation"],
            machine=row_of(case)["machine"],
            wall=case.clock[0],
            mono=case.mono[0],
        )
        before = reads(case)
        assert case.begin()["granted"]
        assert reads(case) == before + 1
    finally:
        case.service.close()


def row_of(case):
    return dict(case.service._row(case.body["reservation"]))


def test_the_call_that_binds_always_reads_fresh(cached):
    service = cached.service
    with service.db:
        service.db.execute(
            "UPDATE reservations SET allocation=NULL,machine=NULL WHERE reservation=?",
            (cached.reservation,),
        )
    before = reads(cached)
    try:
        plan(cached)
    except ValueError:
        pass  # an unbound frame refuses a chunked-output call before any read
    piece_error = None
    try:
        piece(cached)
    except ValueError as error:
        piece_error = error
    # No cached answer for an unbound row: either refused at the charge or read fresh.
    assert service._custody_cache_hit(INPUT_PATH, row(cached), armed(), False) is False
    assert reads(cached) >= before
    assert piece_error is not None or reads(cached) > before


def armed():
    return {"status": "armed", "allocation_uncertain": False}


def test_the_legacy_output_and_the_failure_report_always_read_fresh(cached):
    service = cached.service
    for path in ("/v1/workload/output", "/v1/workload/failed", "/v1/workload/begin-once"):
        assert service._custody_cache_hit(path, row(cached), armed(), False) is False
    assert service._custody_cache_hit(INPUT_PATH, row(cached), armed(), False) is True
    before = reads(cached)
    reply = service.workload(
        "/v1/workload/failed",
        dict(binding=cached.request, reason="internal", exit_code=1),
        cached.token,
    )
    assert reply["recorded"]
    assert reads(cached) == before + 1


# --- the step that makes outputs final ---------------------------------------------------------


def upload_all_but_last(case):
    plan(case)
    case.upload("output.json", b"{}")
    for seq in range(2):
        case.chunk("weights.bin", WEIGHTS, seq)


def test_the_final_chunk_reads_fresh_before_outputs_are_complete(cached):
    upload_all_but_last(cached)
    before = reads(cached)
    order = []
    service = cached.service
    original_provider, original_complete = service._provider, service._outputs_complete
    service._provider = lambda *a, **k: order.append("read") or original_provider(*a, **k)
    service._outputs_complete = lambda *a, **k: (
        order.append("complete") or original_complete(*a, **k)
    )
    reply = cached.chunk("weights.bin", WEIGHTS, 2)
    assert reply["outputs_complete"]
    assert order == ["read", "complete"]
    assert reads(cached) == before + 1
    assert row(cached)["output"] == 1
    assert sum(m["fresh_final"] for m in service.salad_calls()["custody"]) == 1


def test_a_failed_final_read_answers_503_keeps_the_chunk_and_the_retry_completes(cached):
    upload_all_but_last(cached)
    cached.provider.read_failures = 100
    error = refused(lambda: cached.chunk("weights.bin", WEIGHTS, 2))
    assert custody_refusal_status(error, 401) == 503
    assert row(cached)["output"] == 0
    assert cached.guardian()["status"] == "armed"
    cached.provider.read_failures = 0
    reply = cached.chunk("weights.bin", WEIGHTS, 2)  # the runtime's retry of the same chunk
    assert reply["outputs_complete"]
    assert row(cached)["output"] == 1


def test_a_final_read_showing_another_machine_refuses_and_never_completes(cached):
    upload_all_but_last(cached)
    cached.provider.machine = OTHER_MACHINE
    error = refused(lambda: cached.chunk("weights.bin", WEIGHTS, 2))
    assert custody_refusal_status(error, 401) == 401
    assert row(cached)["output"] == 0
    assert cached.guardian()["reason"] != "output_retained"


# --- age, clocks and failed reads --------------------------------------------------------------


def test_an_entry_older_than_the_bound_reads_fresh(cached):
    cached.service._observations[cached.reservation]["mono"] -= 16
    cached.service._observations[cached.reservation]["wall"] -= 16
    before = reads(cached)
    piece(cached)
    assert reads(cached) == before + 1


@pytest.mark.parametrize("step", [-20, 20])
def test_a_wall_clock_step_backwards_or_forwards_never_extends_an_entry(cached, step):
    cached.clock[0] += step  # the monotonic clock has not moved
    cached.service.loop_at = cached.clock[0]
    with cached.service.db:
        cached.service.db.execute(
            "UPDATE reservations SET heartbeat=? WHERE reservation=?",
            (cached.clock[0], cached.reservation),
        )
    assert not cached.service._custody_cache_hit(INPUT_PATH, row(cached), armed(), False)
    # and a monotonic step alone, wall unchanged, is refused the same way
    cached.clock[0] -= step
    cached.mono[0] += abs(step)
    assert not cached.service._custody_cache_hit(INPUT_PATH, row(cached), armed(), False)


def test_a_failed_poll_does_not_refresh_the_entry(cached):
    first = dict(entry(cached))
    cached.provider.read_failures = 100
    advance(cached, 5)
    assert entry(cached) == first
    advance(cached, 11, loop=False)
    cached.service.loop_at = cached.clock[0]
    before = reads(cached)
    error = refused(lambda: piece(cached))  # older than the bound: reads fresh and fails
    assert custody_refusal_status(error, 401) == 503
    assert reads(cached) > before


def test_a_poll_showing_stopped_makes_the_next_call_read_fresh_and_refuse(cached):
    cached.provider.state = "stopped"
    advance(cached, 5)
    assert entry(cached) is None or not entry(cached)["good"]
    before = reads(cached)
    refused(lambda: piece(cached))
    assert reads(cached) >= before


def test_a_poll_showing_another_machine_makes_the_next_call_refuse(cached):
    cached.provider.machine = OTHER_MACHINE
    advance(cached, 5)
    assert not entry(cached)["good"]
    refused(lambda: plan(cached))
    assert not cached.service._custody_cache_hit(INPUT_PATH, row(cached), armed(), False)


def test_a_pending_allocation_change_bypasses_the_cache(cached):
    with cached.service.db:
        cached.service.db.execute(
            "UPDATE reservations SET allocation_pending=? WHERE reservation=?",
            (json.dumps({"since": cached.clock[0]}), cached.reservation),
        )
    assert not cached.service._custody_cache_hit(INPUT_PATH, row(cached), armed(), False)
    before = reads(cached)
    try:
        piece(cached)
    except ValueError:
        pass
    assert reads(cached) == before + 1


def test_recovery_a_fence_or_an_unknown_rate_bypasses_the_cache(cached):
    service = cached.service
    assert service._custody_cache_hit(INPUT_PATH, row(cached), armed(), False)
    for column in ("recovery", "budget_fenced", "rate_unknown", "allocation_uncertain"):
        assert not service._custody_cache_hit(
            INPUT_PATH, {**row(cached), column: 1}, armed(), False
        )
    assert not service._custody_cache_hit(INPUT_PATH, row(cached), armed(), True)
    assert not service._custody_cache_hit(
        INPUT_PATH, row(cached), {"status": "unknown", "allocation_uncertain": False}, False
    )
    assert not service._custody_cache_hit(
        INPUT_PATH, row(cached), {"status": "armed", "allocation_uncertain": True}, False
    )
    with service.db:
        service.db.execute(
            "UPDATE reservations SET budget_fenced=1 WHERE reservation=?", (cached.reservation,)
        )
    before = reads(cached)
    refused(lambda: piece(cached))
    assert reads(cached) == before + 1


def test_a_stale_control_heartbeat_refuses_a_cached_call(cached):
    with cached.service.db:
        cached.service.db.execute(
            "UPDATE reservations SET heartbeat=? WHERE reservation=?",
            (cached.clock[0] - WORKLOAD_HEARTBEAT_FRESH_SECONDS, cached.reservation),
        )
    assert not cached.service._custody_cache_hit(INPUT_PATH, row(cached), armed(), False)
    refused(lambda: piece(cached))
    assert cached.service.inputs.served_pieces == 0


def test_a_token_for_another_machine_is_refused_with_a_good_entry(cached):
    assert entry(cached)["good"]
    payload = claims()
    payload["salad_machine_id"] = payload["sub"] = OTHER_MACHINE
    salad = cached.body["proposal"]["selection"]["salad"]
    payload["salad_workload_name"] = f"{salad['organization']}-{salad['project']}-{salad['group']}"
    token = signed(cached.key, payload)
    before = reads(cached)
    refused(lambda: piece(cached, token=token))
    assert reads(cached) == before
    assert cached.service.inputs.served_pieces == 0


# --- no clock moves ---------------------------------------------------------------------------


def guardian_rows(case):
    db = case.service.guardian.db
    names = [d[0] for d in db.execute("SELECT * FROM assignments").description]
    return [
        dict(zip(names, r, strict=True)) for r in db.execute("SELECT * FROM assignments").fetchall()
    ]


def test_a_cached_answer_writes_no_clock_column(cached):
    reservation_before, guardian_before = row(cached), guardian_rows(cached)
    events_before = cached.service.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    before = reads(cached)
    piece(cached)
    plan(cached)
    cached.chunk("weights.bin", WEIGHTS, 0)
    assert reads(cached) == before
    after = row(cached)
    changed = {k for k in after if after[k] != reservation_before[k]}
    assert changed <= {"input_requests", "output_requests"}
    assert guardian_rows(cached) == guardian_before
    assert cached.service.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == events_before


def test_a_cached_answer_does_not_move_provider_read_health(cached):
    service = cached.service

    def health():
        return (
            service.provider_read_last_success,
            service.provider_read_consecutive_failures,
            list(service.provider_read_failure_times),
        )

    snapshot = health()
    cached.clock[0] += 1
    cached.mono[0] += 1
    piece(cached)
    assert health() == snapshot


def test_accrual_and_the_stop_deadline_are_identical_with_the_cache_on_and_off(tmp_path):
    results, counted = [], []
    for max_age in (0, 15):
        directory = tmp_path / str(max_age)
        directory.mkdir()
        case = setup(directory, max_age=max_age)
        try:
            for _ in range(4):
                for seq in range(5):
                    piece(case, seq)
                plan(case)
                advance(case, 5)
            frame = row(case)
            results.append(
                (
                    {
                        k: v
                        for k, v in frame.items()
                        if k not in {"reservation", "operation", "binding", "proposal"}
                    },
                    case.service._stop_deadline(frame),
                    case.guardian()["status"],
                )
            )
            counted.append(reads(case))
        finally:
            case.service.close()
    assert results[0] == results[1]
    assert counted[1] < counted[0]


def test_a_restart_starts_with_no_entries(cached):
    assert cached.service._observations
    cached.service.close()
    again = make_service(
        cached.root,
        lambda: cached.clock[0],
        cached.key,
        cached.provider,
        custody_observation_max_age_seconds=15,
    )
    try:
        assert again._observations == {}
        assert again.custody_observation_max_age_seconds == 15
    finally:
        again.close()
    cached.service = make_service(
        cached.root, lambda: cached.clock[0], cached.key, cached.provider
    )  # closed by the fixture


def test_a_provider_timeout_inside_the_bound_no_longer_refuses_an_input_piece(cached):
    cached.provider.read_error = TimeoutError("deadline")
    assert piece(cached)["seq"] == 0
    assert cached.provider.read_error is not None  # no provider read was made
    cached.service._observations[cached.reservation]["mono"] -= 16
    cached.provider.read_failures = 100
    error = refused(lambda: piece(cached, 1))
    assert custody_refusal_status(error, 401) == 503
