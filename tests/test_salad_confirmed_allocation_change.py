"""ADR 0226: a changed allocation is acted on only once a second read confirms it."""

import json
import re

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric import ec
from test_salad_safety_service import (
    Provider,
    make_service,
    reservation,
    service_case,  # noqa: F401  (fixture)
)
from test_salad_workload_jwt import GROUP, MACHINE, claims, signed

from tessera_control.salad_guardian import POSTSTART_READ_WINDOW_SECONDS
from tessera_control.salad_safety_service import (
    ALLOCATION_CONFIRM_GAP_SECONDS,
    OUTPUT_CHUNK_PATH,
    OUTPUT_PLAN_PATH,
)

ALLOCATION_CONFIRM_SECONDS = POSTSTART_READ_WINDOW_SECONDS

OTHER = "e" * 32
HEX12 = re.compile(r"^[0-9a-f]{12}$")


def _row(s, b):
    return s._row(b["reservation"])


def _read(s, b):
    return s._provider(_row(s, b))


def _events(s, b):
    out = []
    for (detail,) in s.db.execute(
        "SELECT detail FROM events WHERE reservation=? AND kind='allocation_read' ORDER BY rowid",
        (b["reservation"],),
    ):
        out.append(json.loads(detail))
    return out


def _outcomes(s, b):
    return [
        json.loads(d)["outcome"]
        for (d,) in s.db.execute(
            "SELECT detail FROM frame_records WHERE reservation=? AND kind='allocation_change' "
            "ORDER BY sequence",
            (b["reservation"],),
        )
    ]


def _clean(s, b):
    row = _row(s, b)
    assert row["allocation_uncertain"] == 0 and row["recovery"] == 0
    assert not s.guardian.status(row["operation"])["allocation_uncertain"]
    return row


def _spy_writers(s):
    closed = []
    real = s.custody.close_writers
    s.custody.close_writers = lambda binding: (closed.append(binding), real(binding))[1]
    return closed


@pytest.fixture
def case(service_case):  # noqa: F811
    s, b, request, token, clock, provider, key, _ = service_case
    row = _row(s, b)
    assert row["allocation"] and row["machine"] == MACHINE and row["seen_running"]
    closed = _spy_writers(s)
    return s, b, request, token, clock, provider, key, closed


def test_failing_read_does_not_flag(case):
    s, b, _, _, clock, provider, _, closed = case
    provider.fail = True
    clock[0] += 5
    with pytest.raises(Exception):  # noqa: B017
        _read(s, b)
    provider.fail = False
    _clean(s, b)
    assert _row(s, b)["allocation_pending"] is None and not closed


def test_timeout_read_does_not_flag(case):
    s, b, _, _, clock, provider, _, closed = case
    provider.read_failures = 100  # every attempt answers "unknown" (provider unavailable)
    clock[0] += 5
    with pytest.raises(Exception):  # noqa: B017
        _read(s, b)
    provider.read_failures = 0
    _clean(s, b)
    assert not closed


def test_empty_instance_list_does_not_flag(case):
    s, b, _, _, clock, provider, _, closed = case
    provider.state = "stopped"  # empty instances
    clock[0] += 5
    _read(s, b)
    _clean(s, b)
    assert not closed and _row(s, b)["allocation_pending"] is None


def test_partial_instance_read_does_not_flag(case, monkeypatch):
    s, b, _, _, clock, provider, _, closed = case
    for missing in ("machine_id", "instance_id"):
        original = s._send

        def partial(row, action, provider_id=None, missing=missing, original=original):
            result = original(row, action, provider_id)
            for instance in (result.observation or {}).get("instances", []):
                instance.pop(missing, None)
            return result

        monkeypatch.setattr(s, "_send", partial)
        clock[0] += 5
        with pytest.raises(Exception):  # noqa: B017
            _read(s, b)
        monkeypatch.setattr(s, "_send", original)
        _clean(s, b)
    assert not closed


def test_one_differing_read_is_unconfirmed_and_stores_digests_only(case):
    s, b, _, _, clock, provider, _, closed = case
    bound = _row(s, b)
    provider.machine = OTHER
    clock[0] += 5
    _, _, allocation, machine = _read(s, b)
    # The bound identity is returned: the guardian sees no change.
    assert (allocation, machine) == (bound["allocation"], bound["machine"])
    row = _clean(s, b)
    pending = json.loads(row["allocation_pending"])
    assert pending["machine"] == OTHER and pending["reads"] == 1
    assert row["allocation"] == bound["allocation"] and row["machine"] == MACHINE
    events = _events(s, b)
    assert len(events) == 1 and events[0]["result"] == "differs"
    assert HEX12.match(events[0]["instance"]) and HEX12.match(events[0]["machine"])
    assert {"state", "version", "instances"} <= set(events[0])
    assert events[0]["instances"] == 1
    assert _outcomes(s, b) == ["unconfirmed"]
    dump = json.dumps(
        [
            tuple(r)
            for table in ("events", "frame_records")
            for r in s.db.execute(f"SELECT * FROM {table}")  # noqa: S608
        ]
    )
    for raw in (OTHER, MACHINE, "d" * 32):
        assert raw not in dump
    assert not closed
    s.loop()  # the guardian tick still sees the bound identity
    assert not s.guardian.status(bound["operation"])["allocation_uncertain"]


def test_two_consistent_differing_reads_ten_seconds_apart_flag(case):
    s, b, _, _, clock, provider, _, closed = case
    provider.machine = OTHER
    clock[0] += 5
    s.loop()
    assert _row(s, b)["allocation_pending"] and not closed
    clock[0] += ALLOCATION_CONFIRM_GAP_SECONDS
    s.loop()
    row = _row(s, b)
    assert row["allocation_uncertain"] == 1 and row["recovery"] == 1
    # The changed identity is kept with its basis (review B1): a later read cannot undo it.
    assert json.loads(row["allocation_pending"])["flagged"] == "confirmed_two_reads" and closed
    assert _outcomes(s, b)[0] == "unconfirmed"
    assert _outcomes(s, b)[-1] == "confirmed_two_reads"
    status = s.guardian.status(row["operation"])
    assert status["allocation_uncertain"] and status["reason"] == "allocation_changed"
    assert "stop" in provider.calls
    # Later reads showing the same changed identity keep it flagged: no new pending change.
    for _ in range(3):
        clock[0] += 5
        s.loop()
        row = _row(s, b)
        assert row["allocation_uncertain"] == 1 and row["recovery"] == 1
        assert json.loads(row["allocation_pending"])["flagged"] == "confirmed_two_reads"
    assert _outcomes(s, b).count("unconfirmed") == 1


def test_confirming_read_returns_the_differing_identity(case):
    s, b, _, _, clock, provider, _, closed = case
    provider.machine = OTHER
    clock[0] += 5
    _read(s, b)
    clock[0] += ALLOCATION_CONFIRM_GAP_SECONDS
    _, _, _, machine = _read(s, b)
    assert machine == OTHER
    assert _row(s, b)["allocation_uncertain"] == 1 and len(closed) == 1
    assert _outcomes(s, b) == ["unconfirmed", "confirmed_two_reads"]


def test_two_differing_reads_under_the_gap_stay_unconfirmed(case):
    s, b, _, _, clock, provider, _, closed = case
    provider.machine = OTHER
    clock[0] += 5
    _read(s, b)
    clock[0] += ALLOCATION_CONFIRM_GAP_SECONDS - 1
    _read(s, b)
    row = _clean(s, b)
    assert json.loads(row["allocation_pending"])["reads"] == 2
    assert _outcomes(s, b) == ["unconfirmed"] and not closed


def test_inconsistent_differing_identities_do_not_confirm(case):
    s, b, _, _, clock, provider, _, closed = case
    provider.machine = OTHER
    clock[0] += 5
    _read(s, b)
    provider.machine = "f" * 32
    clock[0] += 11
    _read(s, b)
    row = _clean(s, b)
    assert json.loads(row["allocation_pending"])["machine"] == "f" * 32
    assert not closed


def test_bound_identity_again_reverts(case):
    """A revert clears the change only once the bound identity has held for a confirmation
    gap (review B3); until then the bound clock keeps running."""
    s, b, _, _, clock, provider, _, closed = case
    provider.machine = OTHER
    clock[0] += 5
    _read(s, b)
    provider.machine = MACHINE
    clock[0] += 20
    _read(s, b)
    row = _clean(s, b)
    reverting = json.loads(row["allocation_pending"])
    assert reverting["allocation"] is None and reverting["reverted_at"] is not None
    clock[0] += ALLOCATION_CONFIRM_GAP_SECONDS
    _read(s, b)
    row = _clean(s, b)
    assert row["allocation_pending"] is None
    assert [e["result"] for e in _events(s, b)] == ["differs", "bound", "bound"]
    assert _outcomes(s, b) == ["unconfirmed", "reverting", "reverted"]
    clock[0] += ALLOCATION_CONFIRM_SECONDS * 2
    _read(s, b)  # nothing left to expire
    _clean(s, b)
    assert not closed


@pytest.mark.parametrize("mode", ["error", "empty"])
def test_failing_or_empty_reads_past_the_window_fail_closed(case, mode):
    s, b, _, _, clock, provider, _, closed = case
    provider.machine = OTHER
    clock[0] += 5
    _read(s, b)
    first = clock[0]
    provider.state = "stopped" if mode == "empty" else "running"
    provider.fail = mode == "error"
    while clock[0] - first <= ALLOCATION_CONFIRM_SECONDS:
        clock[0] += 20
        if clock[0] - first > ALLOCATION_CONFIRM_SECONDS:
            break
        try:
            _read(s, b)
        except Exception:  # noqa: BLE001
            pass
        _clean(s, b)  # still pending, still not flagged
        assert _row(s, b)["allocation_pending"]
    kinds = {e["result"] for e in _events(s, b)}
    assert kinds >= {"differs", mode}
    if mode == "error":
        assert any(e.get("error_class") for e in _events(s, b))
    try:
        _read(s, b)  # past the window: ends, never hangs
    except Exception:  # noqa: BLE001
        pass
    row = _row(s, b)
    assert row["allocation_uncertain"] == 1 and row["recovery"] == 1
    assert json.loads(row["allocation_pending"])["flagged"] == "allocation_read_degraded"
    assert len(closed) == 1
    assert _outcomes(s, b)[-1] == "allocation_read_degraded"
    provider.fail = False
    provider.state = "running"  # the pending identity is still the differing one
    clock[0] += 5
    s.loop()
    status = s.guardian.status(row["operation"])
    assert status["allocation_uncertain"] and status["reason"] == "allocation_changed"
    # Idempotent: a further read does not flag or note again.
    try:
        _read(s, b)
    except Exception:  # noqa: BLE001
        pass
    assert _outcomes(s, b).count("allocation_read_degraded") == 1


def test_unconfirmed_change_does_not_refuse_the_bound_machine(case):
    s, b, request, token, clock, provider, key, closed = case
    provider.machine = OTHER
    clock[0] += 5
    s.loop()  # the loop's own read stores the pending change
    assert _row(s, b)["allocation_pending"]
    row = _clean(s, b)
    assert row["recovery"] == 0
    name = "acme-research-attempt-" + "a" * 32
    foreign = claims(clock[0])
    foreign["salad_machine_id"] = foreign["sub"] = OTHER
    foreign["salad_workload_name"] = name
    # A token naming another machine is refused (verified against the bound machine).
    with pytest.raises(ValueError):
        s.workload("/v1/workload/begin-once", dict(binding=request), signed(key, foreign))
    # The foreign token's refusal flags nothing: the frame is still unflagged.
    _clean(s, b)
    assert _row(s, b)["allocation_pending"] and not closed


@pytest.mark.parametrize("path", ["/v1/workload/begin-once", OUTPUT_PLAN_PATH, OUTPUT_CHUNK_PATH])
def test_a_write_while_unconfirmed_fails_the_change_closed(case, path):
    """Review B2: a write while a change is unconfirmed is never a lone refusal on a healthy
    looking frame (terminal in the runtime). It fails the change closed at once, so the frame
    stops as a moved one (``allocation_changed``) and the run is retried as a reallocation.
    The output cases use the real output routes, after the workload's begin-once."""
    s, b, request, token, clock, provider, key, closed = case
    name = "acme-research-attempt-" + "a" * 32
    payload = claims(clock[0])
    payload["salad_workload_name"] = name
    good = signed(key, payload)
    if path != "/v1/workload/begin-once":
        assert s.workload("/v1/workload/begin-once", dict(binding=request), good)["granted"]
    provider.machine = OTHER
    clock[0] += 5
    s.loop()
    assert _row(s, b)["allocation_pending"]
    with pytest.raises(ValueError, match="workload_rejected"):
        s.workload(path, dict(binding=request), good)
    row = _row(s, b)
    assert row["allocation_uncertain"] == 1 and row["recovery"] == 1 and closed
    assert json.loads(row["allocation_pending"])["flagged"] == "write_while_unconfirmed"
    assert _outcomes(s, b)[-1] == "write_while_unconfirmed"
    clock[0] += 5
    s.loop()
    status = s.guardian.status(row["operation"])
    assert status["allocation_uncertain"] and status["reason"] == "allocation_changed"


def test_rebind_before_custody_is_unchanged(tmp_path):
    tmp_path.chmod(0o700)
    clock = [100.0]
    provider = Provider()
    provider.state = "running"
    provider.instance_state = "allocating"
    provider.machine = OTHER
    s = make_service(tmp_path, lambda: clock[0], ec.generate_private_key(ec.SECP256R1()), provider)
    try:
        b = reservation()
        s.loop()
        s.admin(b)
        s.admin(
            dict(
                operation="bind",
                reservation=b["reservation"],
                provider_id=GROUP,
                allocation_id=None,
            )
        )
        provider.instance_state = "running"
        clock[0] += 5
        s.loop()
        assert _row(s, b)["machine"] == OTHER
        # Emulate "bound, but nothing ran yet": no run seen, no custody work.
        with s.db:
            s.db.execute(
                "UPDATE reservations SET seen_running=0, first_running_at=NULL WHERE reservation=?",
                (b["reservation"],),
            )
        assert not s._custody_started(_row(s, b)["operation"])
        provider.machine = MACHINE
        clock[0] += 5
        s.loop()
        row = _row(s, b)
        assert row["allocation_pending"] is None and row["allocation_uncertain"] == 0
        assert row["machine"] == MACHINE and _events(s, b) == [] and _outcomes(s, b) == []
        # (The guardian decides the rebind itself; its own first-run clock is not emulated here.)
    finally:
        s.close()


# -- review round 2 --------------------------------------------------------------------------


def test_a_bound_read_right_after_expiry_keeps_the_fail_closed_marker(case):
    """Review B1: the call that expires the change then reads the bound identity again. The
    failed-closed marker stays, no ``reverted`` note is written, the guardian is told the
    changed identity and stops with ``allocation_changed`` (so the reallocation retry rule
    still matches)."""
    s, b, _, _, clock, provider, _, closed = case
    provider.machine = OTHER
    clock[0] += 5
    _read(s, b)
    provider.fail = True
    clock[0] += ALLOCATION_CONFIRM_SECONDS / 2
    with pytest.raises(Exception):  # noqa: B017
        _read(s, b)
    provider.fail = False
    provider.machine = MACHINE  # reads recover, showing the bound machine
    clock[0] += ALLOCATION_CONFIRM_SECONDS
    _, _, allocation, machine = _read(s, b)  # this call expires, then reads "bound"
    row = _row(s, b)
    assert row["allocation_uncertain"] == 1 and row["recovery"] == 1 and len(closed) == 1
    assert json.loads(row["allocation_pending"])["flagged"] == "allocation_read_degraded"
    assert machine == OTHER  # the changed identity is still what the guardian is told
    assert "reverted" not in _outcomes(s, b) and "reverting" not in _outcomes(s, b)
    for _ in range(2):
        clock[0] += 5
        s.loop()
    status = s.guardian.status(row["operation"])
    assert status["allocation_uncertain"] and status["reason"] == "allocation_changed"
    assert json.loads(_row(s, b)["allocation_pending"])["flagged"] == "allocation_read_degraded"


@pytest.mark.parametrize(
    "sequence",
    [
        pytest.param([OTHER, "f" * 32], id="alternating_candidates"),
        pytest.param([OTHER, MACHINE], id="candidate_then_bound"),
    ],
)
def test_the_bound_runs_from_the_first_unconfirmed_sighting(case, sequence):
    """Review B3: alternating candidates, or a candidate with the bound identity read in
    between (a revert that never holds for a confirmation gap), never restart the clock: the
    change fails closed once the bound has passed since the first unconfirmed sighting."""
    s, b, _, _, clock, provider, _, closed = case
    step = ALLOCATION_CONFIRM_GAP_SECONDS - 5  # each candidate is gone before it can confirm
    first = None
    flagged_at = None
    for index in range(40):
        provider.machine = sequence[index % 2]
        clock[0] += step
        _read(s, b)
        row = _row(s, b)
        if first is None and row["allocation_pending"]:
            first = json.loads(row["allocation_pending"])["since"]
        if row["allocation_uncertain"]:
            flagged_at = clock[0]
            break
    assert first is not None and flagged_at is not None
    assert flagged_at - first <= ALLOCATION_CONFIRM_SECONDS + step
    assert json.loads(_row(s, b)["allocation_pending"])["flagged"] == "allocation_read_degraded"
    assert closed


def test_the_guardian_records_the_detail_with_matching_digests(case):
    """Review N1/N2: the guardian's ``allocation_change_detail:`` event names the basis, and
    its instance and machine digests equal the safety service's for the same read."""
    s, b, _, _, clock, provider, _, _ = case
    provider.machine = OTHER
    clock[0] += 5
    s.loop()
    clock[0] += ALLOCATION_CONFIRM_GAP_SECONDS
    s.loop()
    operation = _row(s, b)["operation"]
    kinds = [
        k
        for (k,) in s.guardian.db.execute(
            "SELECT kind FROM events WHERE operation=? ORDER BY sequence", (operation,)
        )
        if k.startswith("allocation_change_detail:")
    ]
    assert len(kinds) == 1
    detail = json.loads(kinds[0][len("allocation_change_detail:") :])
    assert detail["basis"] == "confirmed_two_reads"
    differs = [e for e in _events(s, b) if e["result"] == "differs"]
    assert detail["read"] == {
        "instance": differs[-1]["instance"],
        "machine": differs[-1]["machine"],
    }
    assert detail["bound"]["machine"] and detail["bound"]["machine"] != detail["read"]["machine"]
    assert HEX12.match(detail["read"]["machine"]) and HEX12.match(detail["bound"]["instance"])


@pytest.mark.parametrize("read", ["error", "empty"])
def test_a_write_whose_own_read_fails_still_fails_the_change_closed(case, read):
    """Review R1: with a change pending, a begin-once whose own provider read errors or comes
    back empty is checked against the bound machine and group first, then fails the change
    closed, so a later revert cannot leave a lone refused write on a healthy-looking frame."""
    s, b, request, token, clock, provider, key, closed = case
    provider.machine = OTHER
    clock[0] += 5
    s.loop()
    assert _row(s, b)["allocation_pending"]
    if read == "error":
        provider.fail = True
    else:
        provider.state = "stopped"  # the instance list comes back empty
    name = "acme-research-attempt-" + "a" * 32
    payload = claims(clock[0])
    payload["salad_workload_name"] = name
    with pytest.raises(ValueError, match="workload_rejected"):
        s.workload("/v1/workload/begin-once", dict(binding=request), signed(key, payload))
    row = _row(s, b)
    assert row["allocation_uncertain"] == 1 and row["recovery"] == 1 and closed
    assert json.loads(row["allocation_pending"])["flagged"] == "write_while_unconfirmed"
    # Reads recover and show the bound machine for longer than a confirmation gap: the change
    # stays failed closed (never ``reverted``).
    provider.fail = False
    provider.state = "running"
    provider.machine = MACHINE
    for _ in range(3):
        clock[0] += ALLOCATION_CONFIRM_GAP_SECONDS
        s.loop()
    assert "reverted" not in _outcomes(s, b)
    status = s.guardian.status(row["operation"])
    assert status["allocation_uncertain"] and status["reason"] == "allocation_changed"


def test_a_write_with_a_foreign_token_never_flags_while_pending(case):
    """R1 keeps the token check first: a token naming another machine is refused and flags
    nothing."""
    s, b, request, token, clock, provider, key, closed = case
    provider.machine = OTHER
    clock[0] += 5
    s.loop()
    provider.fail = True
    foreign = claims(clock[0])
    foreign["salad_machine_id"] = foreign["sub"] = OTHER
    foreign["salad_workload_name"] = "acme-research-attempt-" + "a" * 32
    with pytest.raises(ValueError):
        s.workload("/v1/workload/begin-once", dict(binding=request), signed(key, foreign))
    _clean(s, b)
    assert _row(s, b)["allocation_pending"] and not closed
