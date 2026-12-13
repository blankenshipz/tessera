"""Guardian side of releasing a billable frame that control holds no create or start claim for.

``release_unclaimed`` is a fence plus a request: a frame never admitted ``ready`` is released only
on the guardian's own exact-name 404 and complete project-list reads, a ready-admitted one waits
for route deadline + margin, and a frame that was ever bound is fenced and never released.
``close_frame`` closes a bound frame only on the provider's own exact stopped read. A fence
refusal names its blocking frames, and a locked service database never fails frames closed or
kills the guardian. Fake provider only; no network.
"""

# ruff: noqa: F811
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric import ec
from test_salad_safety_service import (  # noqa: F401
    GROUP,
    MACHINE,
    Provider,
    _absence_reads,
    _confirm,
    _next_reservation,
    _ready_reservation,
    make_service,
    reservation,
    service_case,
)

from tessera_control.salad_safety_service import (
    CREATE_REJECTED_SETTLE_SECONDS,
    DB_BUSY_PASS_LIMIT,
    FENCE_BLOCKERS_MAX,
    LOST_CREATE_MARGIN_SECONDS,
    GuardianDbBusyLimit,
    SaladSafetyService,
    is_db_busy,
    open_with_retry,
)

PROOF = {"proof": "no_create_or_start_claim", "reason": "reconcile_unclaimed"}


def _release(s, b, proof=PROOF):
    return s.admin(dict(operation="release_unclaimed", reservation=b["reservation"], proof=proof))


def _close(s, b):
    return s.admin(dict(operation="close_frame", reservation=b["reservation"]))


def _kinds(s):
    return [r[0] for r in s.db.execute("SELECT kind FROM events ORDER BY sequence")]


def _notes(s, kind):
    return [
        json.loads(detail)
        for (k, detail) in s.db.execute("SELECT kind, detail FROM frame_records ORDER BY sequence")
        if k == kind
    ]


def _never_ready(tmp_path):
    """Reserved only: no ``ready`` admission, so no create could have been sent."""
    tmp_path.chmod(0o700)
    clock = [100.0]
    key = ec.generate_private_key(ec.SECP256R1())
    provider = Provider()
    provider.group_missing = True
    s = make_service(tmp_path, lambda: clock[0], key, provider)
    s.resolver.expires_at = 100 + 86400
    b = reservation()
    s.loop()
    s.admin(b)
    assert s._row(b["reservation"])["last_ready_at"] is None
    return s, b, clock, provider


def _bound_running(tmp_path):
    tmp_path.chmod(0o700)
    clock = [100.0]
    key = ec.generate_private_key(ec.SECP256R1())
    provider = Provider()
    provider.state = "running"
    s = make_service(tmp_path, lambda: clock[0], key, provider)
    b = reservation()
    s.loop()
    s.admin(b)
    s.admin(
        dict(operation="bind", reservation=b["reservation"], provider_id=GROUP, allocation_id=None)
    )
    s.loop()
    return s, b, clock, provider


# -- release_unclaimed ----------------------------------------------------------------------


def test_a_never_ready_frame_is_released_on_request_on_the_guardians_own_reads(tmp_path):
    s, a, clock, provider = _never_ready(tmp_path)
    try:
        status = _release(s, a)
        assert clock[0] == 100.0 < a["deadline"]
        assert status["status"] == "reconciled"
        assert status["reason"] == "create_rejected_absent"
        record = status["lost_create"]
        assert record["name_read"] == "not_found" and record["list_read"] == "absent"
        assert record["rejection"]["source"] == "control_unclaimed"
        assert record["rejection"]["title"] == "no_create_or_start_claim"
        assert record["rejection"]["detail"] == "reconcile_unclaimed"
        assert _absence_reads(provider) == 1
        kinds = _kinds(s)
        assert kinds.index("unclaimed_release_requested") < kinds.index(
            "create_rejected_absent_reconciled"
        )
        assert _notes(s, "unclaimed_release_requested") == [{"reason": "reconcile_unclaimed"}]
        assert status["frame_record"]["verdict"] == "absent"
        # A later ready is refused: the frame is closed and in recovery.
        with pytest.raises(ValueError):
            s.admin(dict(operation="ready", reservation=a["reservation"]))
        # It frees its slot (and its hold) at once: nothing was ever created.
        s.admin(_next_reservation(s, clock))
    finally:
        s.close()


def test_an_unclaimed_report_blocks_a_later_ready(tmp_path):
    s, a, clock, provider = _never_ready(tmp_path)
    provider.absence = "unknown"  # the release cannot be proven yet
    try:
        assert _release(s, a)["status"] == "reserved"
        with pytest.raises(ValueError, match="custody_unready|stop_only"):
            s.admin(dict(operation="ready", reservation=a["reservation"]))
        assert s._row(a["reservation"])["last_ready_at"] is None
    finally:
        s.close()


@pytest.mark.parametrize(
    "absence,list_read,reason",
    [
        ("unknown", "absent", "lost_create_absence_unconfirmed"),
        ("raise", "absent", "lost_create_absence_unconfirmed"),
        ("present", "absent", "lost_create_absence_unconfirmed"),
        ("not_found", "unavailable", "lost_create_absence_unconfirmed"),
        ("not_found", "absent_partial", "lost_create_absence_unconfirmed"),
        ("not_found", "present", "lost_create_group_listed"),
    ],
)
def test_a_never_ready_frame_stays_open_without_both_reads_and_receipts_the_refusal(
    tmp_path, absence, list_read, reason
):
    s, a, clock, provider = _never_ready(tmp_path)
    provider.absence, provider.list_read = absence, list_read
    try:
        assert _release(s, a)["status"] == "reserved"
        assert s._row(a["reservation"])["lost_create_resolution"] is None
        clock[0] += 60
        s.loop()
        assert s._status(s._row(a["reservation"]))["status"] == "reserved"
        assert _notes(s, "release_refused") == [{"reason": reason}]  # once per reason
        with pytest.raises(ValueError, match="single_operation_orphan_exposure"):
            s.admin(_next_reservation(s, clock))
    finally:
        s.close()


def test_a_ready_admitted_unclaimed_frame_stays_open_until_deadline_plus_margin(tmp_path):
    # ``ready`` was admitted, so a create may have been sent: control's "no claim" is a
    # request, never Salad's rejection, and it buys no early release.
    s, b, clock, provider = _ready_reservation(tmp_path)
    try:
        status = _release(s, b)
        assert status["status"] == "reserved"
        assert status["create_rejection"]["source"] == "control_unclaimed"
        assert status["create_rejected_eligible_at"] is None
        # ADR 0288: recovery refuses any later ``ready``, so the last one anchors the margin
        # when it is earlier than the route deadline.
        anchor = min(b["deadline"], s._row(b["reservation"])["last_ready_at"])
        assert status["lost_create_eligible_at"] == anchor + LOST_CREATE_MARGIN_SECONDS
        assert s._row(b["reservation"])["recovery"] == 1  # fenced at once
        assert _absence_reads(provider) == 0
        for at in (
            100 + CREATE_REJECTED_SETTLE_SECONDS,
            anchor + LOST_CREATE_MARGIN_SECONDS - 1,
        ):
            clock[0] = at
            s.loop()
            assert _absence_reads(provider) == 0
            assert s._status(s._row(b["reservation"]))["status"] == "reserved"
            with pytest.raises(ValueError, match="single_operation_orphan_exposure"):
                s.admin(_next_reservation(s, clock))
        refusal = s.db.execute(
            "SELECT blockers FROM fence_refusals ORDER BY sequence DESC LIMIT 1"
        ).fetchone()[0]
        assert json.loads(refusal)[0]["reason"] == "unclaimed_waiting_margin"
        clock[0] = anchor + LOST_CREATE_MARGIN_SECONDS
        s.loop()
        assert _absence_reads(provider) == 1
        done = s.admin(dict(operation="status", reservation=b["reservation"]))
        assert done["status"] == "reconciled" and done["reason"] == "lost_create_absent"
        assert done["lost_create"]["kind"] == "automatic"
        assert done["lost_create"]["margin_seconds"] == LOST_CREATE_MARGIN_SECONDS
        assert Decimal(done["estimated_exposure_cents"]) == 0
        assert "lost_create_absent_reconciled" in _kinds(s)
    finally:
        s.close()


def test_a_bound_frame_is_fenced_and_never_released(service_case):
    s, b, request, token, clock, provider, *_ = service_case
    assert s._row(b["reservation"])["provider_id"]
    with pytest.raises(ValueError, match="release_unclaimed_not_applicable"):
        _release(s, b)
    row = s._row(b["reservation"])
    assert row["create_rejection"] is None and row["recovery"] == 1  # fenced, still open
    clock[0] += 10
    s.loop()
    assert "stop" in provider.calls  # stop-only, driven by the guardian
    s.resolver.expires_at = 100 + 86400
    clock[0] = b["deadline"] + 10 * LOST_CREATE_MARGIN_SECONDS
    s.loop()
    assert s._row(b["reservation"])["lost_create_resolution"] is None
    assert s.guardian.status(b["proposal"]["operation_id"])["status"] != "reconciled"
    assert _absence_reads(provider) == 0


def test_a_voided_fast_release_is_refused(tmp_path):
    s, a, clock, provider = _never_ready(tmp_path)
    try:
        with s.db:
            s.db.execute(
                "UPDATE reservations SET create_rejection_voided=1 WHERE reservation=?",
                (a["reservation"],),
            )
        with pytest.raises(ValueError, match="release_unclaimed_not_applicable"):
            _release(s, a)
        row = s._row(a["reservation"])
        assert row["recovery"] == 1 and row["create_rejection"] is None
        assert _absence_reads(provider) == 0
    finally:
        s.close()


def test_a_second_release_is_idempotent_and_a_released_frame_answers_its_status(tmp_path):
    s, b, clock, provider = _ready_reservation(tmp_path)
    try:
        first = _release(s, b)
        second = _release(s, b)
        assert first["create_rejection"] == second["create_rejection"]
        assert _kinds(s).count("unclaimed_release_requested") == 1
        clock[0] = b["deadline"] + LOST_CREATE_MARGIN_SECONDS
        s.loop()
        released = _release(s, b)
        assert released["status"] == "reconciled"
        assert _kinds(s).count("unclaimed_release_requested") == 1
        assert _absence_reads(provider) == 1
    finally:
        s.close()


@pytest.mark.parametrize(
    "proof",
    [
        None,
        "no_create_or_start_claim",
        {"proof": "no_create_or_start_claim"},
        {"proof": "something_else", "reason": "reconcile_unclaimed"},
        {"proof": "no_create_or_start_claim", "reason": "free text"},
        {"proof": "no_create_or_start_claim", "reason": ["reconcile_unclaimed"]},
        dict(PROOF, extra=1),
    ],
)
def test_a_proof_outside_the_closed_shape_is_refused(tmp_path, proof):
    s, b, clock, provider = _never_ready(tmp_path)
    try:
        with pytest.raises(ValueError, match="invalid_admin_request"):
            _release(s, b, proof)
        assert s._row(b["reservation"])["create_rejection"] is None
        with pytest.raises(ValueError, match="invalid_admin_request"):
            s.admin(dict(operation="release_unclaimed", reservation=b["reservation"]))
    finally:
        s.close()


def test_release_and_close_are_not_gated_on_loop_readiness(tmp_path):
    s, a, clock, provider = _never_ready(tmp_path)
    try:
        s.loop_at = None  # a stale loop: admission is closed, the fence requests are not
        assert _release(s, a)["status"] == "reconciled"
    finally:
        s.close()


def test_the_release_request_survives_a_restart(tmp_path):
    s, b, clock, provider = _ready_reservation(tmp_path)
    _release(s, b)
    s.close()
    restarted = make_service(
        tmp_path, lambda: clock[0], ec.generate_private_key(ec.SECP256R1()), provider
    )
    try:
        restarted.resolver.expires_at = 100 + 86400
        restarted.loop()
        assert restarted._row(b["reservation"])["recovery"] == 1
        clock[0] = 100 + CREATE_REJECTED_SETTLE_SECONDS
        restarted.loop()
        assert _absence_reads(provider) == 0
        clock[0] = b["deadline"] + LOST_CREATE_MARGIN_SECONDS
        restarted.loop()
        status = restarted.admin(dict(operation="status", reservation=b["reservation"]))
        assert status["status"] == "reconciled"
        assert _absence_reads(provider) == 1
    finally:
        restarted.close()


# -- close_frame -----------------------------------------------------------------------------


def test_close_frame_on_a_running_group_fences_and_stays_open(tmp_path):
    s, b, clock, provider = _bound_running(tmp_path)
    try:
        op = b["proposal"]["operation_id"]
        status = _close(s, b)
        row = s._row(b["reservation"])
        assert row["recovery"] == 1 and row["stop_cause"] == "control_cancel"
        assert status["status"] not in {"stopped", "reconciled"}
        assert s.guardian.status(op)["status"] not in {"stopped", "reconciled"}
        assert "stop" in provider.calls
        assert _notes(s, "release_refused") == [{"reason": "reconcile_not_applicable"}]
        _close(s, b)
        assert len(_notes(s, "release_refused")) == 1  # receipted once per reason
        with pytest.raises(ValueError, match="single_operation_orphan_exposure"):
            s.admin(_next_reservation(s, clock))
    finally:
        s.close()


def test_close_frame_closes_an_uncertain_group_on_the_exact_stopped_read(tmp_path):
    s, b, clock, provider = _bound_running(tmp_path)
    try:
        provider.machine = "e" * 32  # Salad moved the instance: allocation uncertain
        clock[0] += 5
        s.loop()
        _confirm(s, clock)
        status = s.admin(dict(operation="status", reservation=b["reservation"]))
        assert status["allocation_uncertain"]
        # Still running somewhere: the provider's own read refuses, the frame stays open.
        _close(s, b)
        assert s._status(s._row(b["reservation"]))["status"] not in {"stopped", "reconciled"}
        assert {"reason": "reconcile_requires_exact_stopped_group"} in _notes(s, "release_refused")
        # Exact stopped group, zero instances: the same call closes it, idempotently.
        provider.machine = MACHINE
        provider.state = "stopped"
        clock[0] += 5
        first = _close(s, b)
        assert first["status"] == "reconciled"
        assert first["reason"] == "provider_confirmed_exact_group_stopped"
        again = _close(s, b)
        assert again["status"] == "reconciled"
        s.admin(_next_reservation(s, clock))  # the slot is free
    finally:
        s.close()


def test_close_frame_on_a_stopped_group_answers_its_status(tmp_path):
    s, b, clock, provider = _bound_running(tmp_path)
    try:
        s.admin(dict(operation="cancel", reservation=b["reservation"]))
        provider.state = "stopped"
        clock[0] += 10
        s.loop()
        op = b["proposal"]["operation_id"]
        assert s.guardian.status(op)["status"] == "stopped"
        assert _close(s, b)["status"] == "stopped"
    finally:
        s.close()


def test_close_frame_refuses_a_never_bound_frame(tmp_path):
    s, a, clock, provider = _never_ready(tmp_path)
    try:
        with pytest.raises(ValueError, match="close_frame_not_applicable"):
            _close(s, a)
        assert s._row(a["reservation"])["recovery"] == 0
    finally:
        s.close()


# -- fence-refusal blockers ------------------------------------------------------------------


def test_smoke18_never_ready_frame_names_itself_as_blocker_then_release_admits_the_next(
    tmp_path,
):
    s, a, clock, provider = _never_ready(tmp_path)
    try:
        s.admin(dict(operation="cancel", reservation=a["reservation"]))  # settled by control
        with pytest.raises(ValueError, match="single_operation_orphan_exposure"):
            s.admin(_next_reservation(s, clock))
        ((opened, limit, blockers),) = s.db.execute(
            "SELECT open_frames, frame_limit, blockers FROM fence_refusals"
        ).fetchall()
        assert (opened, limit) == (1, 1)
        assert json.loads(blockers) == [
            {
                "frame": a["reservation"],
                "attempt": a["proposal"]["operation_id"],
                "status": "reserved",
                "reason": "never_ready_pending",
            }
        ]
        assert clock[0] < a["deadline"] + LOST_CREATE_MARGIN_SECONDS
        assert _release(s, a)["status"] == "reconciled"
        second = _next_reservation(s, clock)
        s.admin(second)  # B is admitted inside A's deadline
        assert s._row(second["reservation"])["operation"] == "b" * 32
    finally:
        s.close()


def test_a_live_frame_is_named_with_a_closed_reason_and_no_other_value(tmp_path):
    s, b, clock, provider = _ready_reservation(tmp_path)
    try:
        with pytest.raises(ValueError, match="single_operation_orphan_exposure"):
            s.admin(_next_reservation(s, clock))
        (blockers,) = s.db.execute("SELECT blockers FROM fence_refusals").fetchone()
        (entry,) = json.loads(blockers)
        assert set(entry) == {"frame", "attempt", "status", "reason"}
        assert entry["reason"] == "create_admitted"
        assert "acme" not in blockers and "localhost" not in blockers
        assert FENCE_BLOCKERS_MAX == 8
    finally:
        s.close()


def test_a_bound_frame_is_named_with_the_guardians_status(service_case):
    s, b, request, token, clock, provider, *_ = service_case
    with pytest.raises(ValueError, match="single_operation_orphan_exposure"):
        s.admin(_next_reservation(s, clock))
    (blockers,) = s.db.execute("SELECT blockers FROM fence_refusals").fetchone()
    (entry,) = json.loads(blockers)
    assert entry["frame"] == b["reservation"]
    assert entry["status"] == s.guardian.status(b["proposal"]["operation_id"])["status"]
    assert type(entry["reason"]) is str and entry["reason"]


def test_a_database_without_the_blockers_column_is_upgraded_in_place(tmp_path):
    s, a, clock, provider = _never_ready(tmp_path)
    s.close()
    old = sqlite3.connect(tmp_path / "service.db")
    with old:
        old.execute("DROP TABLE fence_refusals")
        old.execute(
            "CREATE TABLE fence_refusals (sequence INTEGER PRIMARY KEY, reservation TEXT, "
            "operation TEXT, at REAL, open_frames INTEGER, frame_limit INTEGER)"
        )
        old.execute(
            "INSERT INTO fence_refusals(reservation,operation,at,open_frames,frame_limit) "
            "VALUES('old','old-op',50,1,1)"
        )
    old.close()
    restarted = make_service(
        tmp_path, lambda: clock[0], ec.generate_private_key(ec.SECP256R1()), provider
    )
    try:
        restarted.resolver.expires_at = 100 + 86400
        columns = {r[1] for r in restarted.db.execute("PRAGMA table_info(fence_refusals)")}
        assert "blockers" in columns
        with pytest.raises(ValueError, match="single_operation_orphan_exposure"):
            restarted.admin(_next_reservation(restarted, clock))
        rows = restarted.db.execute(
            "SELECT reservation, blockers FROM fence_refusals ORDER BY sequence"
        ).fetchall()
        assert len(rows) == 2 and tuple(rows[0]) == ("old", None)
        assert json.loads(rows[1][1])[0]["frame"] == a["reservation"]
    finally:
        restarted.close()


# -- a locked service database ---------------------------------------------------------------


def _locked_service(tmp_path):
    tmp_path.chmod(0o700)
    clock = [100.0]
    provider = Provider()
    s = make_service(
        tmp_path,
        lambda: clock[0],
        ec.generate_private_key(ec.SECP256R1()),
        provider,
        busy_timeout_seconds=0.05,
    )
    s.resolver.expires_at = 100 + 86400
    s.busy_sleep = lambda seconds: None
    return s, clock, provider


def _writer_lock(tmp_path):
    blocker = sqlite3.connect(tmp_path / "service.db", isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    return blocker


def test_a_locked_database_closes_admission_and_keeps_frames_failed_closed(tmp_path):
    s, clock, provider = _locked_service(tmp_path)
    try:
        s.loop()
        hb = reservation()
        s.admin(hb)
        s.loop()
        assert s.loop_at is not None
        blocker = _writer_lock(tmp_path)
        try:
            clock[0] += 10
            s.loop()  # no exception: journaled, the loop reads unready
            assert s.loop_at is None and s.db_busy_streak == 1
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()
        # A lock inside a frame keeps main's per-frame fail-closed fence (ADR 0287 changes
        # nothing there); the pass additionally reads unready, so admission stays closed.
        # Under the lock the fence's own write cannot land either (as on main); it was tried.
        assert s.diagnostic_write_failures >= 1
        # Lock released but no pass has completed yet: admission is still closed.
        with pytest.raises(ValueError, match="guardian_loop_unready"):
            s.admin(dict(operation="heartbeat", reservation=hb["reservation"]))
        s.loop()
        assert s.loop_at is not None and s.db_busy_streak == 0
        details = [
            r[0] for r in s.db.execute("SELECT detail FROM events WHERE kind='guardian_db_busy'")
        ]
        assert details == ["OperationalError"]
    finally:
        s.close()


def test_a_lock_that_persists_raises_after_the_pass_limit(tmp_path):
    s, clock, provider = _locked_service(tmp_path)
    try:
        s.loop()
        s.admin(reservation())
        blocker = _writer_lock(tmp_path)
        try:
            with pytest.raises(GuardianDbBusyLimit):
                for _ in range(DB_BUSY_PASS_LIMIT + 1):
                    clock[0] += 10
                    s.loop()
            assert s.db_busy_streak == DB_BUSY_PASS_LIMIT
            assert len(s.busy_unjournaled) <= DB_BUSY_PASS_LIMIT
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()
    finally:
        s.close()


def test_the_busy_pass_limit_exits_with_the_runtime_failure_code(monkeypatch):
    # ADR 0287: main's generic handler turns the limit into RUNTIME_FAILURE (1), never 2
    from tessera_control import salad_safety_service as service_module
    from tessera_control.exit_codes import CONFIG_REFUSED, RUNTIME_FAILURE

    def busy(_path):
        raise GuardianDbBusyLimit(service_module.DB_BUSY_REASON)

    monkeypatch.setattr(service_module, "prepare_guardian_startup", busy)
    code = service_module.main(["--run", "--config", "ignored.json"])
    assert code == RUNTIME_FAILURE == 1
    assert code != CONFIG_REFUSED


def test_only_a_busy_or_locked_error_is_absorbed(tmp_path):
    assert is_db_busy(sqlite3.OperationalError("database is locked"))
    assert is_db_busy(sqlite3.OperationalError("database table is locked"))
    assert not is_db_busy(sqlite3.OperationalError("no such table: reservations"))
    assert not is_db_busy(sqlite3.IntegrityError("database is locked"))
    assert not is_db_busy(ValueError("database is locked"))
    s, clock, provider = _locked_service(tmp_path)
    try:

        def other():
            raise sqlite3.OperationalError("no such table: x")

        s._loop_pass = other
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            s.loop()
        assert s.db_busy_streak == 0
    finally:
        s.close()


def test_a_failed_startup_attempt_closes_its_connections_and_retries(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    clock = [100.0]
    provider = Provider()
    key = ec.generate_private_key(ec.SECP256R1())
    prepare = SaladSafetyService._prepare_database
    attempts = []

    def locked_twice(self):
        attempts.append((self.db, self.custody.db))
        if len(attempts) <= 2:
            raise sqlite3.OperationalError("database is locked")
        return prepare(self)

    monkeypatch.setattr(SaladSafetyService, "_prepare_database", locked_twice)
    slept = []
    opened = open_with_retry(
        lambda: make_service(tmp_path, lambda: clock[0], key, provider), sleep=slept.append
    )
    try:
        assert len(attempts) == 3 and len(slept) == 2
        for db, custody in attempts[:2]:
            for connection in (db, custody):
                with pytest.raises(sqlite3.ProgrammingError):
                    connection.execute("SELECT 1")
        assert attempts[2][0] is opened.db
        opened.db.execute("SELECT 1")
    finally:
        opened.close()


def test_startup_gives_up_on_a_lock_that_never_clears_but_not_on_other_errors():
    calls = []

    def busy():
        calls.append(1)
        raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError):
        open_with_retry(busy, attempts=3, sleep=lambda s: None)
    assert len(calls) == 3
    calls.clear()

    def broken():
        calls.append(1)
        raise ValueError("unsafe_socket")

    with pytest.raises(ValueError, match="unsafe_socket"):
        open_with_retry(broken, attempts=3, sleep=lambda s: None)
    assert len(calls) == 1


@pytest.mark.parametrize("value", [0, -1, 61, float("nan"), "5", True])
def test_the_busy_timeout_is_bounded(tmp_path, value):
    tmp_path.chmod(0o700)
    with pytest.raises(ValueError, match="busy_timeout_seconds"):
        make_service(
            tmp_path,
            lambda: 100.0,
            ec.generate_private_key(ec.SECP256R1()),
            Provider(),
            busy_timeout_seconds=value,
        )
