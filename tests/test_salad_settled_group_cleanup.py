"""Automatic deletion of settled Salad container groups: control's eligibility and receipts.

Fakes only: a synthetic Salad campaign (real stores and runner) and a fake guardian reader that
answers the status read and the ``delete_settled_group`` admin call. No provider, network or
credential.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from salad_campaign_fixture import (  # noqa: F401
    HOLD,
    FakeGuardianReader,
    SaladWorld,
    salad_provider_reset,
)

from tessera_control import salad_settled_cleanup as cleanup
from tessera_control.campaign_provider_salad import (
    config_sections,
    register_from_config,
    register_provider_instance,
)
from tessera_control.campaign_providers import get_provider
from tessera_control.guardian_record_reader import (
    HttpsGuardianRecordReader,
    validate_delete_reply,
)
from tessera_control.store import canonical_digest

CLEAN = dict(
    status="stopped",
    reason="deadline",
    orphan=False,
    allocation_uncertain=False,
    escalation_pending=False,
    budget_fenced=False,
    rate_unknown=False,
    published_hourly_rate_usd="0.5",
    estimated_exposure_cents="3.5",
    actual_billed_cost_cents=None,
    observed_at="2026-11-19T00:00:00Z",
)
GROUP = "a" * 32


class CleanupGuardian(FakeGuardianReader):
    """The fixture's honest frame-record guardian plus its final status and the admin delete."""

    def __init__(self, world: SaladWorld) -> None:
        super().__init__(world)
        self.final_status: str | None = "stopped"
        self.final_flags: dict[str, bool] = {}
        self.refuse: str | None = None  # "raise" or "none"
        self.deletes: list[str] = []
        self.finals: list[str] = []

    def read_final(self, reservation: str):
        self.finals.append(reservation)
        if self.final_status is None:
            return None
        return {**CLEAN, "status": self.final_status, **self.final_flags}

    def delete_settled_group(self, reservation: str):
        self.deletes.append(reservation)
        if self.refuse == "raise":
            raise RuntimeError("group_cleanup_not_stopped")
        if self.refuse == "none":
            return None
        return {
            "reservation": reservation,
            "deleted": True,
            "already_deleted": len(self.deletes) > 1,
            "provider_id": GROUP,
            "event_sequence": 7,
            "event_digest": "d" * 64,
        }


def world_with_guardian(tmp_path, **register) -> tuple[SaladWorld, CleanupGuardian]:
    world = SaladWorld(tmp_path)
    guardian = CleanupGuardian(world)
    world.guardian = guardian
    register_provider_instance(world.profiles, guardian_reader=guardian, **register)
    return world, guardian


def settle(world: SaladWorld, *, charge: bool = True) -> None:
    """A clean stopped run that settles at the bounded hold and, with ``charge``, is
    confirmed as a human charge equal to the hold (nothing held, nothing owed)."""
    world.to_route_started()
    world.run_to_outcome(passed=True, guardian_final=CLEAN)
    world.tick_until(lambda: world.status() == "succeeded")
    assert world.phase() == "settled"
    if charge:
        world.record_charge(HOLD)
        world.tick_until(lambda: world.attempt()["settlement_basis"] == "human_charge")


def expire_leases(world: SaladWorld) -> None:
    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    world.env.execute("UPDATE execution_leases SET expires_at=?", past)


def frame_closed_at(world: SaladWorld) -> datetime:
    row = world.env.query("SELECT closed_at FROM execution_frames")[0]
    return datetime.fromisoformat(row["closed_at"].replace("Z", "+00:00"))


def advance(world: SaladWorld, extra: float = 0) -> datetime:
    """Move the runner clock to ``extra`` seconds past the guardian's minimum age after the
    execution frame closed, and return it."""
    min_age = cleanup.settled_group_min_age_seconds()
    when = frame_closed_at(world) + timedelta(seconds=min_age + 1 + extra)
    world.runner.now = lambda: when
    return when


def sweep(world: SaladWorld) -> None:
    get_provider("salad").sweep(world.runner)


def receipts(world: SaladWorld) -> list[dict]:
    return world.events(cleanup.EVENT_TYPE)


def eligible_world(tmp_path, **register):
    world, guardian = world_with_guardian(tmp_path, **register)
    settle(world)
    expire_leases(world)
    advance(world)
    return world, guardian


def test_an_eligible_settled_attempt_is_deleted_once_with_a_receipt(tmp_path):
    world, guardian = eligible_world(tmp_path)
    sweep(world)
    salad = world.salad()
    reservation = canonical_digest([salad["route_id"], salad["proposal_digest"]])
    assert guardian.deletes == [reservation]
    [receipt] = receipts(world)
    assert receipt == {
        "campaign_id": world.campaign_id,
        "attempt_id": salad["attempt_id"],
        "stage_key": "g1",
        "provider_id": salad["provider_id"],
        "guardian_provider_id": GROUP,
        "provider_id_matches": False,
        "reservation": reservation,
        "already_deleted": False,
        "guardian_event_sequence": 7,
        "guardian_event_digest": "d" * 64,
    }
    sweep(world)
    world.tick(2)
    assert guardian.deletes == [reservation]
    assert len(receipts(world)) == 1


def test_the_group_is_kept_until_the_minimum_age_after_the_frame_closed(tmp_path):
    world, guardian = eligible_world(tmp_path)
    min_age = cleanup.settled_group_min_age_seconds()
    closed = frame_closed_at(world)
    just_before = closed + timedelta(seconds=min_age - 1)
    world.runner.now = lambda: just_before
    sweep(world)
    assert guardian.deletes == [] and guardian.finals == [] and receipts(world) == []
    just_after = closed + timedelta(seconds=min_age + 1)
    world.runner.now = lambda: just_after
    sweep(world)
    assert len(guardian.deletes) == 1 and len(receipts(world)) == 1


def test_the_minimum_age_is_the_guardians_constant():
    from tessera_control.salad_safety_service import SETTLED_GROUP_MIN_AGE_SECONDS

    assert cleanup.settled_group_min_age_seconds() == SETTLED_GROUP_MIN_AGE_SECONDS == 3600


def real_reply(reservation: str, **change) -> dict:
    """The reply shape the guardian returns, receipt fields included."""
    return {
        "reservation": reservation,
        "deleted": True,
        "already_deleted": False,
        "provider_id": "1234567890abcdef" * 2,
        "event_sequence": 7,
        "event_digest": "d" * 64,
        "group": "attempt-" + "1234567890abcdef" * 2,
        "response_status": 202,
        "already_gone": False,
        "deleted_at": 1234.5,
        "read": {"state": "stopped", "instances": 0, "pending_change": False},
        "accrued_cents": "3",
        **change,
    }


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"response_status": 404, "already_gone": True, "read": {"state": "gone"}},
    ],
    ids=["deleted", "already_gone"],
)
def test_a_real_shaped_guardian_reply_is_accepted_end_to_end(tmp_path, change):
    world, guardian = eligible_world(tmp_path)
    salad = world.salad()
    reservation = canonical_digest([salad["route_id"], salad["proposal_digest"]])
    reply = real_reply(reservation, **change)
    assert validate_delete_reply(reply, reservation) == reply
    guardian.delete_settled_group = lambda r: guardian.deletes.append(r) or dict(reply)
    sweep(world)
    assert guardian.deletes == [reservation] and len(receipts(world)) == 1
    sweep(world)
    advance(world, cleanup.RETRY_AFTER_SECONDS + 1)
    sweep(world)
    world.tick(2)
    assert guardian.deletes == [reservation] and len(receipts(world)) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"unknown": 1},
        {"response_status": 500},
        {"read": {"state": "running"}},
        {"already_gone": "yes"},
    ],
    ids=["extra_key", "status_500", "read_running", "already_gone_str"],
)
def test_the_validator_still_refuses_a_bad_receipt_field(change):
    assert validate_delete_reply(real_reply(RESERVATION, **change), RESERVATION) is None


def test_an_unconfirmed_bounded_hold_is_kept(tmp_path):
    world, guardian = world_with_guardian(tmp_path)
    settle(world, charge=False)
    expire_leases(world)
    advance(world)
    assert world.attempt()["settlement_basis"] == "guardian_bounded_hold"
    sweep(world)
    assert guardian.deletes == [] and receipts(world) == []


def test_a_partially_confirmed_bounded_hold_is_kept(tmp_path):
    world, guardian = world_with_guardian(tmp_path)
    settle(world, charge=False)
    world.record_charge(HOLD - 5)
    world.tick_until(lambda: world.salad()["settlement_confirmed_at"] is not None)
    assert world.attempt()["settlement_basis"] == "guardian_bounded_hold"
    expire_leases(world)
    advance(world)
    sweep(world)
    assert guardian.deletes == []


def test_an_unabsorbed_charge_is_still_held(tmp_path):
    world, guardian = eligible_world(tmp_path)
    world.record_charge(3)  # beyond the settled amount, not yet a late charge
    # The cleanup alone (the provider sweep would absorb the late charge first).
    assert cleanup.sweep_settled_groups(world.runner, guardian) == []
    assert guardian.deletes == [] and receipts(world) == []
    sweep(world)  # absorbs the charge, then nothing is owed
    assert world.attempt()["settled_cents"] == HOLD + 3
    assert len(guardian.deletes) == 1 and len(receipts(world)) == 1


def test_a_live_lease_keeps_the_group(tmp_path):
    world, guardian = world_with_guardian(tmp_path)
    settle(world)
    future = (advance(world) + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    world.env.execute("UPDATE execution_leases SET expires_at=?", future)
    sweep(world)
    assert guardian.deletes == []


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE campaign_salad_attempts SET phase='awaiting_charge'",
        "UPDATE campaign_salad_attempts SET provider_id=NULL",
        "UPDATE campaign_salad_attempts SET provider_id=''",
        "UPDATE campaign_stage_attempts SET salad_verdict=NULL",
        "UPDATE campaign_stage_attempts SET salad_evidence_digest=NULL",
        "UPDATE campaign_stage_attempts SET manifest_digest=NULL",
        "UPDATE campaign_stage_attempts SET status='exited'",
        "UPDATE execution_grants SET status='cancel_requested'",
    ],
)
def test_each_ineligible_record_keeps_the_group(tmp_path, change):
    world, guardian = eligible_world(tmp_path)
    world.env.execute(change)
    sweep(world)
    assert guardian.deletes == [] and receipts(world) == []


def test_an_unconfirmed_route_end_keeps_the_group(tmp_path):
    world, guardian = eligible_world(tmp_path)
    state = world.route_state()
    state.update(termination_confirmed=False, provider_status="running", state="running")
    state["revision"] += 1
    world._append("remote_execution.state", state, state["revision"])
    sweep(world)
    assert guardian.deletes == []


def test_a_failed_run_with_declared_outputs_and_no_manifest_is_kept(tmp_path):
    world, guardian = world_with_guardian(tmp_path)
    world.to_route_started()
    world.run_to_outcome(passed=False, outputs=False, guardian_final=CLEAN)
    world.tick_until(lambda: world.phase() == "settled")
    world.record_charge(HOLD)
    world.tick(4)
    expire_leases(world)
    advance(world)
    attempt = world.attempt()
    # Terminal with a recorded verdict and no manifest, but the plan declares an output: kept.
    assert attempt["salad_verdict"] == "failed" and attempt["salad_evidence_digest"]
    assert attempt["manifest_id"] is None and attempt["settlement_basis"] != "guardian_bounded_hold"
    sweep(world)
    assert guardian.deletes == []


@pytest.mark.parametrize(
    "status, flags",
    [
        ("reconciled", {}),
        ("armed", {}),
        (None, {}),
        ("stopped", {"allocation_uncertain": True}),
        ("stopped", {"orphan": True}),
        ("stopped", {"escalation_pending": True}),
    ],
)
def test_a_guardian_that_does_not_say_stopped_keeps_the_group(tmp_path, status, flags):
    world, guardian = eligible_world(tmp_path)
    guardian.final_status, guardian.final_flags = status, flags
    sweep(world)
    assert guardian.finals and guardian.deletes == [] and receipts(world) == []


def test_without_read_final_the_frame_record_verdict_must_be_stopped(tmp_path):
    world, guardian = eligible_world(tmp_path)
    guardian.read_final = None  # an older reader: the frame record decides
    guardian.verdict = "open"
    sweep(world)
    assert guardian.deletes == []
    guardian.verdict = "stopped"
    advance(world, cleanup.RETRY_AFTER_SECONDS)
    sweep(world)
    assert len(guardian.deletes) == 1 and len(receipts(world)) == 1


@pytest.mark.parametrize("refusal", ["raise", "none"])
def test_a_refusal_keeps_the_group_and_retries_only_after_the_throttle(tmp_path, refusal):
    world, guardian = eligible_world(tmp_path)
    guardian.refuse = refusal
    sweep(world)
    assert len(guardian.deletes) == 1 and receipts(world) == []
    sweep(world)
    sweep(world)
    assert len(guardian.deletes) == 1
    guardian.refuse = None
    advance(world, cleanup.RETRY_AFTER_SECONDS + 1)
    sweep(world)
    assert len(guardian.deletes) == 2
    [receipt] = receipts(world)
    assert receipt["already_deleted"] is True


def test_a_malformed_delete_reply_is_never_a_deletion(tmp_path):
    world, guardian = eligible_world(tmp_path)
    guardian.delete_settled_group = lambda reservation: {"reservation": reservation}
    sweep(world)
    assert receipts(world) == []


def test_the_off_switch_makes_no_calls(tmp_path):
    world, guardian = eligible_world(tmp_path, settled_group_cleanup=False)
    sweep(world)
    world.tick(2)
    assert guardian.deletes == [] and guardian.finals == []


def test_the_switch_defaults_on_and_refuses_a_non_boolean():
    register_from_config(None)
    assert get_provider("salad").settled_group_cleanup is True
    register_from_config({})
    assert get_provider("salad").settled_group_cleanup is True
    register_from_config({"salad_settled_group_cleanup": False})
    assert get_provider("salad").settled_group_cleanup is False
    register_from_config({"salad_settled_group_cleanup": True})
    assert get_provider("salad").settled_group_cleanup is True
    [section] = config_sections()
    for bad in ("false", 0, 1, [], {}):
        with pytest.raises(ValueError, match="salad_settled_group_cleanup"):
            register_from_config({"salad_settled_group_cleanup": bad})
        with pytest.raises(ValueError, match="salad_settled_group_cleanup"):
            section.validate({"salad_settled_group_cleanup": bad})
    section.validate({"salad_settled_group_cleanup": False})


def test_the_providers_file_accepts_the_boolean_and_refuses_a_misspelt_key():
    from pydantic import ValidationError

    from tessera_control.campaign_provider_worker import ProvidersFile

    assert ProvidersFile.model_validate({}).salad_settled_group_cleanup is None
    assert (
        ProvidersFile.model_validate(
            {"salad_settled_group_cleanup": False}
        ).salad_settled_group_cleanup
        is False
    )
    for document in (
        {"salad_settled_group_cleanup": "no"},
        {"salad_settled_group_cleanup": 0},
        {"salad_settled_groups_cleanup": False},
        {"settled_group_cleanup": False},
    ):
        with pytest.raises(ValidationError):
            ProvidersFile.model_validate(document)


class _Rt:
    """A minimal runner facade for the per-sweep bound."""

    def __init__(self) -> None:
        self.provider_state: dict = {}

    def now(self):
        return datetime.now(UTC)


class _CountingReader:
    def __init__(self) -> None:
        self.deletes: list[str] = []

    def read_final(self, reservation):
        return dict(CLEAN)

    def delete_settled_group(self, reservation):
        self.deletes.append(reservation)
        return {
            "reservation": reservation,
            "deleted": True,
            "already_deleted": False,
            "provider_id": GROUP,
            "event_sequence": len(self.deletes),
            "event_digest": "e" * 64,
        }


def test_at_most_n_deletions_per_sweep_and_one_failure_never_stops_it(monkeypatch):
    rows = [
        {"attempt_id": f"att-{n}", "route_id": f"route-{n}", "proposal_digest": "p" * 64}
        for n in range(7)
    ]
    done: set[str] = set()
    monkeypatch.setattr(
        cleanup, "_candidates", lambda rt: [r for r in rows if r["attempt_id"] not in done]
    )

    def check(rt, row, now, *args):
        if row["attempt_id"] == "att-0":
            raise RuntimeError("a broken record")
        return True

    def receipt(rt, row, reply):
        done.add(row["attempt_id"])
        return True

    monkeypatch.setattr(cleanup, "_check_records", check)
    monkeypatch.setattr(cleanup, "_record_receipt", receipt)
    rt, reader = _Rt(), _CountingReader()
    first = cleanup.sweep_settled_groups(rt, reader)
    assert first == ["att-1", "att-2", "att-3", "att-4"]
    assert len(reader.deletes) == cleanup.MAX_DELETIONS_PER_SWEEP == 4
    second = cleanup.sweep_settled_groups(rt, reader)
    assert second == ["att-5", "att-6"]
    # The broken attempt is throttled, not retried every sweep.
    assert "att-0" in rt.provider_state[cleanup.STATE_KEY]


def test_a_reader_without_the_admin_call_does_nothing(monkeypatch):
    monkeypatch.setattr(cleanup, "_candidates", lambda rt: pytest.fail("no candidates read"))
    assert cleanup.sweep_settled_groups(_Rt(), object()) == []


# -- the HTTPS reader's admin call ----------------------------------------------------------

RESERVATION = "c" * 64
GOOD = {
    "reservation": RESERVATION,
    "deleted": True,
    "already_deleted": False,
    "provider_id": GROUP,
    "event_sequence": 3,
    "event_digest": "f" * 64,
}


class _Client:
    def __init__(self, reply=None, error: Exception | None = None) -> None:
        self.reply, self.error, self.calls = reply, error, []

    def _call(self, request):
        self.calls.append(request)
        if self.error is not None:
            raise self.error
        return self.reply


def test_the_reader_sends_the_admin_operation_and_returns_the_validated_reply():
    client = _Client(dict(GOOD))
    assert HttpsGuardianRecordReader(client).delete_settled_group(RESERVATION) == GOOD
    assert client.calls == [{"operation": "delete_settled_group", "reservation": RESERVATION}]
    again = dict(GOOD, already_deleted=True)
    assert HttpsGuardianRecordReader(_Client(again)).delete_settled_group(RESERVATION) == again


@pytest.mark.parametrize(
    "reply",
    [
        None,
        [],
        "deleted",
        {},
        {**GOOD, "extra": 1},
        {k: v for k, v in GOOD.items() if k != "event_digest"},
        {**GOOD, "reservation": "d" * 64},
        {**GOOD, "deleted": False},
        {**GOOD, "deleted": 1},
        {**GOOD, "already_deleted": None},
        {**GOOD, "already_deleted": 0},
        {**GOOD, "provider_id": "A" * 32},
        {**GOOD, "provider_id": "a" * 31},
        {**GOOD, "provider_id": None},
        {**GOOD, "event_sequence": -1},
        {**GOOD, "event_sequence": True},
        {**GOOD, "event_sequence": "3"},
        {**GOOD, "event_digest": "f" * 63},
        {**GOOD, "event_digest": "g" * 64},
    ],
)
def test_the_reader_rejects_a_malformed_reply(reply):
    assert HttpsGuardianRecordReader(_Client(reply)).delete_settled_group(RESERVATION) is None


def test_the_reader_never_raises_and_checks_the_reservation():
    error = RuntimeError("group_cleanup_has_instances")
    assert HttpsGuardianRecordReader(_Client(error=error)).delete_settled_group(RESERVATION) is None
    client = _Client(dict(GOOD))
    assert HttpsGuardianRecordReader(client).delete_settled_group("not-hex") is None
    assert client.calls == []


def test_the_candidate_scan_rotates_past_records_that_stay_ineligible(monkeypatch):
    """Ineligible settled records at the head of the scan never starve later eligible ones."""
    import sqlite3
    from contextlib import contextmanager

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(
        """CREATE TABLE campaigns (id TEXT, org_id TEXT, project_id TEXT);
        CREATE TABLE campaign_stage_attempts (id TEXT, campaign_id TEXT, stage_key TEXT,
          status TEXT, grant_id TEXT, admitted_attempt_id TEXT, settled_cents INTEGER,
          settlement_basis TEXT, salad_verdict TEXT, salad_evidence_digest TEXT,
          manifest_id TEXT, manifest_digest TEXT, updated_at TEXT);
        CREATE TABLE campaign_salad_attempts (attempt_id TEXT, phase TEXT, provider_id TEXT,
          route_id TEXT, proposal_digest TEXT, charged_cents INTEGER, manifest_id TEXT,
          salad_evidence_digest TEXT);
        CREATE TABLE events (event_type TEXT, org_id TEXT, project_id TEXT, payload_json TEXT);
        INSERT INTO campaigns VALUES ('c', 'o', 'p');"""
    )
    for n in range(7):
        db.execute(
            "INSERT INTO campaign_stage_attempts VALUES (?,'c','g1','failed_permanent','g',"
            "'aa',1,'human_charge','failed','e',NULL,NULL,?)",
            (f"att-{n}", f"2026-01-01T00:00:0{n}Z"),
        )
        db.execute(
            "INSERT INTO campaign_salad_attempts VALUES (?,'settled','grp','r','d',1,NULL,'e')",
            (f"att-{n}",),
        )

    class Rt(_Rt):
        @contextmanager
        def connection(self):
            yield db

    monkeypatch.setattr(cleanup, "CANDIDATE_SCAN_LIMIT", 3)
    # Only the last record is eligible; the first six never become eligible.
    monkeypatch.setattr(
        cleanup, "_check_records", lambda rt, row, now, *args: row["attempt_id"] == "att-6"
    )
    monkeypatch.setattr(cleanup, "_record_receipt", lambda rt, row, reply: True)
    rt, reader = Rt(), _CountingReader()
    seen = []
    for _ in range(3):
        seen += cleanup.sweep_settled_groups(rt, reader)
    assert seen == ["att-6"]
