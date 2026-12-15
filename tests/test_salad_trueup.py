"""True-up commands of evidence-based Salad settlement. Synthetic ids, temporary state only."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from campaign_fixture import Env

from tessera_control import delegation_rules, program_budget, salad_settlement_policy
from tessera_control import salad_trueup_schema as trueup_schema
from tessera_control.campaign_settlement import (
    TrueupRefused,
    record_evidence,
    release_to_trueup,
)
from tessera_control.salad_trueup import SaladTrueupStore, TrueupRefusal, split_by_hold
from tessera_control.store import Conflict, Forbidden, NotFound, canonical_digest

NOW = datetime.now(UTC).replace(microsecond=0)
SCOPE = "synthetic-salad-org"
HOLD = 13
BOUND = 3
TABLES = (
    "campaigns",
    "campaign_stage_attempts",
    "campaign_salad_attempts",
    "events",
    "idempotency",
    trueup_schema.EVIDENCE_TABLE,
    trueup_schema.PERIODS_TABLE,
    trueup_schema.RELEASES_TABLE,
    trueup_schema.STATE_TABLE,
)


def _at(**delta) -> str:
    return (NOW - timedelta(**delta)).isoformat().replace("+00:00", "Z")


def _policy(mode: str) -> None:
    salad_settlement_policy.configure(
        salad_settlement_policy.SettlementPolicy.model_validate(
            {"schema": salad_settlement_policy.SETTLEMENT_POLICY_SCHEMA, "mode": mode}
        )
    )


@pytest.fixture(autouse=True)
def _reset():
    salad_settlement_policy.reset()
    program_budget.reset()
    yield
    salad_settlement_policy.reset()
    program_budget.reset()


class World:
    def __init__(self, tmp_path) -> None:
        self.env = Env(tmp_path)
        self.human = self.env.human()
        self.store = SaladTrueupStore(self.env.state)
        self.database = self.env.state / "tessera.sqlite3"
        self.keys = 0
        self.attempts = 0

    def sql(self, statement: str, *args) -> None:
        connection = sqlite3.connect(self.database, timeout=30)
        try:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute(statement, args)
            connection.commit()
        finally:
            connection.close()

    def rows(self, statement: str, *args) -> list[dict]:
        connection = sqlite3.connect(self.database, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in connection.execute(statement, args)]
        finally:
            connection.close()

    def dump(self) -> dict:
        return {
            table: self.rows(f"SELECT * FROM {table} ORDER BY 1")  # noqa: S608
            for table in TABLES
        }

    def campaign(self, count: int, *, status="succeeded", cap=1000, finished=None, **attempt):
        """A campaign with ``count`` Salad attempts settled at the full hold as bounded holds,
        each with an evidence bound and a cleanup receipt whose later read says stopped."""
        campaign_id = self.env.submit(spec=self.env.spec(budget_cap_cents=cap))["id"]
        self.sql(
            "UPDATE campaigns SET status=?, held_cents=0, settled_cents=0, updated_at=? WHERE id=?",
            status,
            finished or _at(days=3),
            campaign_id,
        )
        ids = [self.attempt(campaign_id, index + 1, **attempt) for index in range(count)]
        return campaign_id, ids

    def attempt(
        self,
        campaign_id: str,
        number: int,
        *,
        hold=HOLD,
        bound=BOUND,
        stopped=None,
        created=None,
        evidence=True,
        cleanup=True,
    ) -> str:
        self.attempts += 1
        attempt_id = f"attempt_{self.attempts:03d}"
        created = created or _at(days=4)
        stopped = stopped or _at(days=3)
        self.sql(
            """INSERT INTO campaign_stage_attempts (id, campaign_id, stage_key, attempt, status,
            hold_cents, settled_cents, settlement_basis, revision, created_at, updated_at,
            provider_id) VALUES (?,?,?,?, 'succeeded', ?, ?, 'guardian_bounded_hold', 1, ?, ?,
            'salad')""",
            attempt_id,
            campaign_id,
            f"stage_{self.attempts}",
            number,
            hold,
            hold,
            created,
            stopped,
        )
        self.sql("UPDATE campaigns SET settled_cents=settled_cents+? WHERE id=?", hold, campaign_id)
        self.sql(
            """INSERT INTO campaign_salad_attempts (attempt_id, phase, revision, updated_at)
            VALUES (?, 'settled', 1, ?)""",
            attempt_id,
            stopped,
        )
        if evidence:
            connection = sqlite3.connect(self.database, timeout=30)
            connection.row_factory = sqlite3.Row
            try:
                record_evidence(
                    connection,
                    attempt_id,
                    bound_cents=bound,
                    refusal_code=None,
                    estimate_cents=Decimal("1.0"),
                    rate_usd=Decimal("0.22"),
                    uplift_percent=25,
                    tail_seconds=120,
                    stop_observed_at=stopped,
                    billing_scope=SCOPE,
                    evidence_digest=canonical_digest([attempt_id, bound]),
                    now=stopped,
                )
                connection.commit()
            finally:
                connection.close()
        if cleanup:
            self.cleanup_receipt(attempt_id, {"read": {"state": "stopped"}})
        return attempt_id

    def cleanup_receipt(self, attempt_id: str, extra: dict) -> None:
        self.event("campaign.salad_group_deleted", {"attempt_id": attempt_id, **extra})

    def event(self, event_type: str, payload: dict) -> None:
        self.sql(
            """INSERT INTO events (org_id, project_id, event_type, resource_revision,
            actor_principal_id, created_at, payload_json) VALUES (?,?,?,1,?,?,?)""",
            self.human["org_id"],
            self.env.project["id"],
            event_type,
            self.human["id"],
            _at(days=2, hours=12),
            json.dumps(payload),
        )

    def body(self, gross=12, **overrides) -> dict:
        return {
            "billing_scope": SCOPE,
            "period_start": _at(days=5),
            "period_end": _at(days=2),
            "gross_usage_cents": gross,
            "source_reference": "synthetic invoice 1",
            "evidence_digest": "ef" * 32,
            **overrides,
        }

    def record(self, body=None, *, actor=None, key=None):
        body = body or self.body()
        self.keys += 1
        return self.store.record_period(
            actor or self.human, key or f"trueup-{self.keys}", canonical_digest(body), body
        )

    def enable(self, actor=None):
        body = {"project_id": self.env.project["id"], "reason": "synthetic sign-off"}
        self.keys += 1
        return self.store.enable_release(
            actor or self.human, f"enable-{self.keys}", canonical_digest(body), body
        )

    def ack(self, actor=None):
        body = {"project_id": self.env.project["id"], "reason": "synthetic review of the bill"}
        self.keys += 1
        return self.store.acknowledge_latch(
            actor or self.human, f"ack-{self.keys}", canonical_digest(body), body
        )

    def settled(self, attempt_id: str) -> int:
        return self.rows(
            "SELECT settled_cents FROM campaign_stage_attempts WHERE id=?", attempt_id
        )[0]["settled_cents"]

    def counted(self, campaign_id: str) -> int:
        row = self.rows("SELECT held_cents, settled_cents FROM campaigns WHERE id=?", campaign_id)
        return row[0]["held_cents"] + row[0]["settled_cents"]

    def project_settled(self) -> int:
        (row,) = self.rows(
            "SELECT settled_cents FROM execution_project_limits WHERE project_id=?",
            self.env.project["id"],
        )
        return row["settled_cents"]

    def events(self, event_type: str) -> list[dict]:
        return [
            json.loads(row["payload_json"])
            for row in self.rows(
                "SELECT payload_json FROM events WHERE event_type=? ORDER BY cursor", event_type
            )
        ]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def live(world):
    """Release mode with a recorded owner enablement."""
    _policy("release")
    assert world.enable()[0] == 201
    return world


def _refused(code: str, call) -> None:
    with pytest.raises(TrueupRefusal) as refusal:
        call()
    assert refusal.value.code == code


def test_trueup_refused_when_policy_off(world):
    _, attempts = world.campaign(2)
    before = world.dump()
    _refused("settlement_policy_off", world.record)
    _refused("settlement_policy_off", world.enable)
    _refused("settlement_policy_off", world.ack)
    _refused("settlement_policy_off", lambda: world.store.status(world.human))
    # Nothing at all changed: no ledger row, event, idempotency row or true-up row.
    assert world.dump() == before
    assert [world.settled(a) for a in attempts] == [HOLD, HOLD]


def test_trueup_refused_when_mode_record(world):
    world.campaign(2)
    _policy("record")
    before = world.dump()
    _refused("mode_not_release", world.record)
    _refused("mode_not_release", world.enable)
    assert world.dump() == before
    assert world.store.status(world.human)["release_enabled"] is False


def test_trueup_refused_without_owner_enablement(world):
    world.campaign(2)
    _policy("release")
    before = world.dump()
    _refused("release_not_enabled", world.record)
    assert world.dump() == before


def test_trueup_refused_by_agent_principal(live):
    live.campaign(2)
    agent = live.env.agent()
    before = live.dump()
    for call in (lambda: live.record(actor=agent), lambda: live.enable(actor=agent)):
        with pytest.raises(Forbidden):
            call()
    with pytest.raises(Forbidden):
        live.ack(actor=agent)
    with pytest.raises(Forbidden):
        live.store.status(agent)
    assert live.dump() == before


def test_trueup_refused_for_other_tenant(live):
    _, attempts = live.campaign(2)
    other = live.env.other_org_human()
    before = live.dump()
    # Another organization can never select this organization's attempts: with none of its
    # own, its bill has nothing to carry it, which is refused before the release gate (where
    # it would also lack an enablement, recorded by this organization only).
    _refused("no_attempt_to_carry_excess", lambda: live.record(actor=other))
    with pytest.raises(NotFound):
        live.ack(actor=other)
    assert live.dump() == before
    assert [live.settled(a) for a in attempts] == [HOLD, HOLD]
    assert live.store.status(other)["periods"] == []


def _other_org_campaign(world, count: int) -> tuple[dict, str, list[str]]:
    """A finished campaign of ANOTHER organization (its own project) with ``count`` settled
    attempts, their evidence and cleanup receipts, built with the same helpers."""
    other = world.env.other_org_human()
    campaign_id, _ = world.campaign(0)
    world.sql(
        "UPDATE campaigns SET org_id=?, project_id='project_other_org' WHERE id=?",
        other["org_id"],
        campaign_id,
    )
    attempts = [world.attempt(campaign_id, number + 1) for number in range(count)]
    world.sql(
        "UPDATE events SET org_id=?, project_id='project_other_org' "
        "WHERE event_type='campaign.salad_group_deleted'",
        other["org_id"],
    )
    return other, campaign_id, attempts


def test_trueup_refused_for_a_tenant_on_another_tenants_enablement(live):
    # The enablement is one singleton for the deployment; only the organization of the
    # principal who recorded it may lower counted spend with it.
    other, _, attempts = _other_org_campaign(live, 2)
    before = live.dump()
    _refused("release_not_enabled", lambda: live.record(live.body(gross=5), actor=other))
    assert live.dump() == before
    assert [live.settled(a) for a in attempts] == [HOLD, HOLD]


def test_trueup_passes_the_gate_on_the_tenants_own_enablement(world):
    _policy("release")
    other, _, attempts = _other_org_campaign(world, 2)
    _, own = world.campaign(2)
    body = {"project_id": "project_other_org", "reason": "synthetic sign-off"}
    assert world.store.enable_release(other, "enable-other", canonical_digest(body), body)[0] == 201
    status, result = world.record(world.body(gross=5), actor=other)
    assert status == 201 and result["outcome"] == "released"
    assert sorted(entry["attempt_id"] for entry in result["released"]) == attempts
    # The same enablement does not reach the organization that did not record it.
    before = world.dump()
    _refused("release_not_enabled", lambda: world.record(world.body(gross=5)))
    assert world.dump() == before
    assert [world.settled(a) for a in own] == [HOLD, HOLD]


def test_trueup_refused_for_period_younger_than_min_age(live):
    live.campaign(2)
    before = live.dump()
    body = live.body(period_end=_at(hours=23))
    _refused("period_too_young", lambda: live.record(body))
    _refused("period_invalid", lambda: live.record(live.body(period_end=_at(days=6))))
    assert live.dump() == before


def test_trueup_refused_for_overlapping_period(live):
    live.campaign(2)
    assert live.record(live.body(gross=5))[1]["outcome"] == "released"
    before = live.dump()
    body = live.body(period_start=_at(days=3), period_end=_at(days=1, hours=1))
    _refused("period_overlaps", lambda: live.record(body))
    assert live.dump() == before


def test_release_lowers_only_finished_campaigns(live):
    done, finished = live.campaign(2)
    running, open_attempts = live.campaign(2, status="running")
    status, result = live.record(live.body(gross=5))
    assert status == 201 and result["outcome"] == "released"
    assert sorted(entry["attempt_id"] for entry in result["released"]) == finished
    assert [live.settled(a) for a in open_attempts] == [HOLD, HOLD]
    assert live.counted(running) == 2 * HOLD
    # T = 5 + 1 + 2 = 8 over holds of 26 and bounds of 6.
    assert live.counted(done) == 8 and result["freed_cents"] == 18
    assert len(live.events("campaign.settlement_trueup")) == 2


def test_release_skips_attempt_stopped_inside_quiet_margin(live):
    campaign_id, early = live.campaign(2)
    late = live.attempt(campaign_id, 3, stopped=_at(days=2, minutes=30))
    before_period = live.attempt(campaign_id, 4, created=_at(days=6))
    no_cleanup = live.attempt(campaign_id, 5, cleanup=False)
    _, result = live.record()
    assert sorted(entry["attempt_id"] for entry in result["released"]) == early
    assert [live.settled(a) for a in (late, before_period, no_cleanup)] == [HOLD] * 3


def test_release_needs_the_cleanup_read_and_an_accrual_within_the_estimate(live):
    campaign_id, good = live.campaign(1)
    # A receipt of today's shape (no later read) is not evidence: the attempt keeps its hold.
    no_read = live.attempt(campaign_id, 2, cleanup=False)
    live.cleanup_receipt(no_read, {"already_deleted": False})
    above = live.attempt(campaign_id, 3, cleanup=False)
    live.cleanup_receipt(above, {"read": {"state": "gone"}, "accrued_cents": "1.5"})
    within = live.attempt(campaign_id, 4, cleanup=False)
    live.cleanup_receipt(within, {"read": {"state": "gone"}, "accrued_cents": "0.9"})
    _, result = live.record()
    assert sorted(e["attempt_id"] for e in result["released"]) == sorted([*good, within])
    assert [live.settled(a) for a in (no_read, above)] == [HOLD, HOLD]


def test_release_skips_attempt_with_human_charge(live):
    campaign_id, attempts = live.campaign(3)
    live.sql("UPDATE campaign_salad_attempts SET charged_cents=13 WHERE attempt_id=?", attempts[0])
    live.sql(
        "UPDATE campaign_salad_attempts SET settlement_confirmed_at=? WHERE attempt_id=?",
        _at(days=3),
        attempts[1],
    )
    _, result = live.record()
    assert [entry["attempt_id"] for entry in result["released"]] == [attempts[2]]
    assert [live.settled(a) for a in attempts[:2]] == [HOLD, HOLD]


def test_release_never_below_sum_of_bounds(live):
    first, a = live.campaign(5)
    second, b = live.campaign(5)
    # Billed 12 over ten attempts: T = 24 is below the bounds of 30, so the bounds hold.
    _, result = live.record(live.body(gross=12))
    assert result["outcome"] == "released" and result["latched"] is False
    assert live.counted(first) + live.counted(second) == 30 and result["freed_cents"] == 100
    assert [live.settled(x) for x in a + b] == [BOUND] * 10
    for entry in result["released"]:
        assert entry["bound_cents"] <= entry["released_to_cents"] <= entry["hold_cents"]


def test_release_counts_at_least_billed_plus_margin(live):
    first, a = live.campaign(5)
    second, b = live.campaign(5)
    _, result = live.record(live.body(gross=45))
    # T = 45 + ceil(4.5) + 10 = 60.
    assert result["target_cents"] == 60
    assert live.counted(first) + live.counted(second) == 60 and result["freed_cents"] == 70
    assert sum(live.settled(x) for x in a + b) == 60
    assert all(BOUND <= live.settled(x) <= HOLD for x in a + b)


def test_release_does_not_touch_campaign_updated_at_or_monthly_window(live):
    campaign_id, _ = live.campaign(2)
    before = live.rows("SELECT updated_at, revision, status FROM campaigns WHERE id=?", campaign_id)
    assert live.record()[1]["freed_cents"] == 10
    after = live.rows("SELECT updated_at, revision, status FROM campaigns WHERE id=?", campaign_id)
    assert after == before


def test_release_frees_program_and_delegation_room_by_exact_amount(live):
    campaign_id, _ = live.campaign(2)
    live.sql(
        """INSERT INTO campaign_approvals (id, campaign_id, spec_digest, approving_principal_id,
        decision_class, approved_at, expires_at, status, delegation_id)
        VALUES ('approval_1', ?, ?, ?, 'human', ?, ?, 'superseded', 'deleg_synthetic')""",
        campaign_id,
        "ab" * 32,
        live.human["id"],
        _at(days=4),
        _at(days=3),
    )
    program = program_budget.Program.model_validate({"id": "program-synthetic", "cap_cents": 500})

    def sums():
        connection = sqlite3.connect(live.database)
        connection.row_factory = sqlite3.Row
        try:
            return (
                program_budget._committed(connection, program),
                program_budget._committed_this_month(connection, program, _at(days=400)),
                delegation_rules.committed_cents(connection, "deleg_synthetic"),
            )
        finally:
            connection.close()

    before = sums()
    freed = live.record()[1]["freed_cents"]
    assert freed == 10
    assert sums() == tuple(value - freed for value in before)


def test_two_groups_each_carry_whole_billed_total(live):
    first, a = live.campaign(5)
    # A campaign finished in another month is another cap group.
    second, b = live.campaign(5, finished=_at(days=70))
    _, result = live.record(live.body(gross=12))
    # T = 24 for each group, not a share of it: 24 + 24 = 48, 82 freed.
    assert live.counted(first) == 24 and live.counted(second) == 24
    assert result["freed_cents"] == 82 and result["outcome"] == "released"


def test_billed_above_bounds_releases_and_latches(live):
    campaign_id, attempts = live.campaign(5)
    second, _ = live.campaign(5)
    status, result = live.record(live.body(gross=45))
    assert status == 201 and result["outcome"] == "released_mismatch" and result["latched"]
    assert live.counted(campaign_id) + live.counted(second) == 60
    state = live.store.status(live.human)
    assert state["latched"] and state["latched_reason"] == "billed_above_bounds"
    assert state["latched_period_id"] == result["period_id"]


def test_latch_blocks_next_release_until_acknowledged(live):
    live.campaign(5)
    live.campaign(5)
    live.record(live.body(gross=45))
    _, later = live.campaign(2, created=_at(days=1, hours=20), stopped=_at(days=1, hours=18))
    next_body = live.body(period_start=_at(days=2), period_end=_at(days=1, hours=1), gross=2)
    before = live.dump()
    _refused("trueup_latched", lambda: live.record(next_body))
    assert live.dump() == before
    assert live.ack()[0] == 200
    _refused("not_latched", live.ack)
    assert live.store.status(live.human)["latched"] is False
    assert len(live.events("salad_settlement.latch_acknowledged")) == 1
    _, result = live.record(next_body)
    assert sorted(entry["attempt_id"] for entry in result["released"]) == later


def test_billed_above_all_holds_adds_excess_lowers_nothing_and_latches(live):
    first, a = live.campaign(5, cap=70)
    second, b = live.campaign(5)
    status, result = live.record(live.body(gross=150))
    # T = 150 + 15 + 10 = 175 against 130 known: 45 excess, nothing lowered.
    assert status == 201 and result["outcome"] == "excess" and result["excess_cents"] == 45
    assert result["released"] == [] and result["freed_cents"] == 0
    assert live.counted(first) + live.counted(second) == 175
    assert all(live.settled(x) >= HOLD for x in a + b)
    assert live.rows(f"SELECT * FROM {trueup_schema.RELEASES_TABLE}") == []
    assert sum(e["delta_cents"] for e in live.events("campaign.trueup_excess")) == 45
    # The finished campaign now above its own cap gets the late-overrun event.
    assert [e["campaign_id"] for e in live.events("campaign.late_overrun")] == [first]
    assert live.store.status(live.human)["latched_reason"] == "billed_above_known"


def test_higher_correction_adds_excess_lower_correction_refused(live):
    first, _ = live.campaign(5)
    second, _ = live.campaign(5, finished=_at(days=70))
    assert live.record(live.body(gross=12))[1]["latched"] is False
    before = live.dump()
    _refused("correction_not_higher", lambda: live.record(live.body(gross=11)))
    _refused(
        "correction_not_higher", lambda: live.record(live.body(gross=12, source_reference="b"))
    )
    assert live.dump() == before
    status, result = live.record(live.body(gross=40))
    # T rises from 24 to 54; each group carries the whole difference of 30.
    assert status == 201 and result["outcome"] == "excess" and result["latched"]
    assert live.counted(first) == 54 and live.counted(second) == 54
    assert live.rows(f"SELECT COUNT(*) AS n FROM {trueup_schema.RELEASES_TABLE}")[0]["n"] == 10


def test_replay_same_key_writes_nothing_different_body_conflicts(live):
    live.campaign(2)
    body = live.body()
    first = live.record(body, key="same-key")
    after = live.dump()
    assert live.record(body, key="same-key") == first
    assert live.dump() == after
    with pytest.raises(Conflict):
        live.record(live.body(gross=13), key="same-key")
    assert live.dump() == after


def test_release_rolls_back_whole_period_on_mid_transaction_failure(live, monkeypatch):
    live.campaign(3)
    before = live.dump()
    original = SaladTrueupStore._event
    seen = []

    def failing(connection, principal, project_id, task_id, event_type, revision, payload):
        if event_type == "campaign.settlement_trueup":
            seen.append(payload["attempt_id"])
            if len(seen) == 2:
                raise RuntimeError("synthetic failure in the middle of the release")
        return original(connection, principal, project_id, task_id, event_type, revision, payload)

    monkeypatch.setattr(SaladTrueupStore, "_event", staticmethod(failing))
    with pytest.raises(RuntimeError):
        live.record(live.body(gross=5))
    assert seen and live.dump() == before
    monkeypatch.undo()
    assert live.record(live.body(gross=5))[1]["outcome"] == "released"


def test_an_addition_needs_no_mode_no_enablement_and_no_clear_latch(world):
    # Policy off, nothing enabled: a bill above everything known is still counted.
    campaign_id, attempts = world.campaign(2)
    status, first = world.record(world.body(gross=150))
    # T = 150 + 15 + 2 = 167 against 26 known.
    assert status == 201 and first["outcome"] == "excess" and first["latched"]
    assert world.counted(campaign_id) == 167
    # Mode record, still latched, still no enablement: a higher correction adds again.
    _policy("record")
    status, second = world.record(world.body(gross=200))
    assert status == 201 and second["outcome"] == "excess"
    assert second["corrects_gross_usage_cents"] == 150
    # T rises from 167 to 220.
    assert world.counted(campaign_id) == 220
    # Mode release without an enablement, latched by the correction: the same.
    _policy("release")
    assert world.record(world.body(gross=210))[0] == 201
    assert world.counted(campaign_id) == 231
    assert all(world.settled(a) >= HOLD for a in attempts)
    assert world.rows(f"SELECT * FROM {trueup_schema.RELEASES_TABLE}") == []
    # What would lower an amount still needs all of R4.
    world.campaign(2, created=_at(days=1, hours=20), stopped=_at(days=1, hours=18))
    lower = world.body(period_start=_at(days=2), period_end=_at(days=1, hours=1), gross=2)
    before = world.dump()
    _refused("release_not_enabled", lambda: world.record(lower))
    assert world.dump() == before


def test_excess_nothing_settled_can_carry_is_refused_before_the_release_gate(world):
    # No attempt in the period: the bill is above everything known and no group can carry it.
    # The refusal names that, whatever the gate would say; nothing is written either way.
    before = world.dump()
    _refused("no_attempt_to_carry_excess", lambda: world.record(world.body(gross=5)))
    _policy("record")
    _refused("no_attempt_to_carry_excess", lambda: world.record(world.body(gross=5)))
    assert world.dump() == before
    _policy("release")
    assert world.enable()[0] == 201
    # Latched directly: an excess that latches would leave its attempts known to later periods.
    connection = sqlite3.connect(world.database, timeout=30)
    try:
        trueup_schema.set_latch(connection, reason="billed_above_bounds", period_id="period_x")
        connection.commit()
    finally:
        connection.close()
    assert world.store.status(world.human)["latched"] is True
    before = world.dump()
    _refused("no_attempt_to_carry_excess", lambda: world.record(world.body(gross=5)))
    assert world.dump() == before


def test_a_higher_bill_after_a_release_is_counted_with_the_policy_back_off(live):
    campaign_id, _ = live.campaign(5)
    assert live.record(live.body(gross=12))[1]["outcome"] == "released"
    # T = 12 + 2 + 5 = 19.
    assert live.counted(campaign_id) == 19
    salad_settlement_policy.reset()
    status, result = live.record(live.body(gross=40))
    # T rises from 19 to 40 + 4 + 5 = 49 although nothing may be released any more.
    assert status == 201 and result["outcome"] == "excess"
    assert live.counted(campaign_id) == 49
    _refused("settlement_policy_off", lambda: live.store.status(live.human))


def test_excess_makes_every_cap_group_carry_the_whole_billed_total(live):
    first, a = live.campaign(5)
    # A campaign finished in another month is another cap group.
    second, b = live.campaign(5, finished=_at(days=70))
    limit = live.project_settled()
    status, result = live.record(live.body(gross=150))
    # T = 150 + 15 + 10 = 175 against 130 known. Each group alone must count 175, as each
    # group of a release carries the whole target: 110 + 110 added, not 45 shared.
    assert status == 201 and result["outcome"] == "excess"
    assert live.counted(first) == 175 and live.counted(second) == 175
    assert result["excess_cents"] == 220
    assert sum(e["delta_cents"] for e in live.events("campaign.trueup_excess")) == 220
    # The project's spend limit ledger rises by the same amount.
    assert live.project_settled() == limit + 220
    assert all(live.settled(x) >= HOLD for x in a + b)


def test_excess_over_the_cap_blocks_a_running_campaign(live):
    running, _ = live.campaign(5, status="running", cap=70)
    finished, _ = live.campaign(5, cap=70, finished=_at(days=70))
    status, result = live.record(live.body(gross=150))
    # No attempt of a running campaign is in the release set: T = 150 + 15 + 5 = 170.
    assert status == 201 and result["outcome"] == "excess"
    assert live.counted(running) == 170 and live.counted(finished) == 170
    row = live.rows("SELECT status, stop_reason FROM campaigns WHERE id=?", running)[0]
    assert (row["status"], row["stop_reason"]) == ("blocked", "budget_overrun")
    blocked = live.events("campaign.blocked")
    assert [(e["campaign_id"], e["reason"]) for e in blocked] == [(running, "budget_overrun")]
    # The finished one is not blocked: it gets the late-overrun event, as for a late charge.
    assert [e["campaign_id"] for e in live.events("campaign.late_overrun")] == [finished]
    assert live.rows("SELECT status FROM campaigns WHERE id=?", finished)[0]["status"] == (
        "succeeded"
    )


def test_release_leaves_out_a_campaign_a_remeasure_reopened_or_still_can(live):
    plain, a = live.campaign(2)
    reopened, b = live.campaign(2)
    live.event("campaign.remeasure_requested", {"campaign_id": reopened})
    can_reopen, c = live.campaign(2, status="failed")
    live.sql(
        "UPDATE campaigns SET stop_reason='stage_failed:s1:metrics_incomplete' WHERE id=?",
        can_reopen,
    )
    _, result = live.record(live.body(gross=1))
    assert sorted(entry["attempt_id"] for entry in result["released"]) == a
    assert [live.settled(x) for x in b + c] == [HOLD] * 4
    assert live.counted(reopened) == 2 * HOLD and live.counted(can_reopen) == 2 * HOLD
    # The ledger refuses it too, whatever release set a caller hands over.
    connection = sqlite3.connect(live.database, isolation_level=None)
    connection.row_factory = sqlite3.Row
    period = {
        "period_id": "stp_synthetic",
        "org_id": live.human["org_id"],
        "billing_scope": SCOPE,
        "period_start": _at(days=1, hours=23),
        "period_end": _at(days=1, hours=22),
        "gross_usage_cents": 1,
        "target_cents": 4,
        "outcome": "released",
        "request_digest": "ab" * 32,
        "source_reference": "synthetic invoice 2",
        "evidence_digest": "ef" * 32,
        "actor": live.human["id"],
    }
    try:
        for attempt_id in (b[0], c[0]):
            connection.execute("BEGIN IMMEDIATE")
            with pytest.raises(TrueupRefused, match="re-measure"):
                release_to_trueup(
                    connection,
                    period,
                    [{"attempt_id": attempt_id, "released_to_cents": BOUND}],
                    _at(hours=1),
                )
            connection.execute("ROLLBACK")
    finally:
        connection.close()
    assert [live.settled(x) for x in b + c] == [HOLD] * 4


def test_enablement_is_recorded_once_with_an_event(live):
    assert live.events("salad_settlement.release_enabled")[0]["reason"] == "synthetic sign-off"
    _refused("already_enabled", live.enable)
    status = live.store.status(live.human)
    assert status["mode"] == "release" and status["release_enabled"] is True


def test_split_by_hold_is_exact_and_deterministic():
    parts = split_by_hold(45, [("b", 13), ("a", 13), ("c", 13)])
    assert parts == {"a": 15, "b": 15, "c": 15}
    assert split_by_hold(2, [("b", 1), ("a", 1), ("c", 1)]) == {"a": 1, "b": 1, "c": 0}
    assert sum(split_by_hold(7, [("a", 5), ("b", 3)]).values()) == 7


def test_cli_builds_the_requests_and_relays_the_answer(capsys):
    import argparse

    from tessera_control import salad_trueup, salad_trueup_cli

    parser = argparse.ArgumentParser()
    salad_trueup_cli.add_commands(parser.add_subparsers(dest="command"))
    common = ["--owner-header", "/nonexistent/synthetic-header"]
    record = parser.parse_args(
        ["salad-trueup", "record", "--billing-scope", SCOPE, "--period-start", _at(days=5)]
        + ["--period-end", _at(days=2), "--gross-usage-cents", "12"]
        + ["--source-reference", "synthetic invoice 1", "--evidence-digest", "ef" * 32]
        + common
    )
    method, path, body = salad_trueup_cli.build_request(record)
    assert (method, path) == ("POST", salad_trueup.TRUEUPS_PATH)
    # The request the CLI builds is exactly what the command accepts.
    assert salad_trueup.RecordTrueupPeriod.model_validate(body).gross_usage_cents == 12
    sent = []

    def transport(method, path, body, key):
        sent.append((method, path, body, key))
        return 409, {"detail": "settlement_policy_off: refused"}

    assert salad_trueup_cli.run(record, transport) == 1
    assert sent[0][3].startswith("salad-trueup-")
    assert "settlement_policy_off" in capsys.readouterr().out
    for action, expected in (
        ("enable", salad_trueup.ENABLEMENT_PATH),
        ("ack", salad_trueup.LATCH_ACK_PATH),
    ):
        parsed = parser.parse_args(
            ["salad-trueup", action, "--project-id", "project_synthetic", "--reason", "r"] + common
        )
        assert salad_trueup_cli.build_request(parsed)[:2] == ("POST", expected)
    status = parser.parse_args(["salad-trueup", "status", *common])
    assert salad_trueup_cli.build_request(status) == ("GET", salad_trueup.STATUS_PATH, None)
    assert salad_trueup_cli.run(status, lambda *a: (200, {"mode": "record"})) == 0
