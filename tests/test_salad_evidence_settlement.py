"""Evidence beside a Salad bounded-hold settlement (Salad settlement policy; default off).

The settlement itself never changes: an attempt settles at its full hold in every mode. With
the policy off nothing else is written; with ``record`` the evidence row and one event are
stored in the settle transaction. All ids, rates and amounts are synthetic.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from salad_campaign_fixture import HOLD, SaladWorld, salad_provider_reset  # noqa: F401

from tessera_control import campaign_provider_salad, program_budget, salad_settlement_policy
from tessera_control.campaign_salad import EVIDENCE_EVENT
from tessera_control.delegation_rules import committed_cents
from tessera_control.salad_settlement_policy import SETTLEMENT_POLICY_SCHEMA, SettlementPolicy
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
# ceil(3.5 * 1.25 + 0.5 * 100 / 3600 * 120) + 1 = ceil(4.375 + 1.667) + 1
BOUND = 8
EVIDENCE = "SELECT * FROM salad_settlement_evidence ORDER BY attempt_id"


@pytest.fixture(autouse=True)
def policy_reset():
    salad_settlement_policy.reset()
    yield
    salad_settlement_policy.reset()


def set_mode(mode: str | None) -> None:
    if mode is None:
        salad_settlement_policy.configure(None)
        return
    salad_settlement_policy.configure(
        SettlementPolicy.model_validate({"schema": SETTLEMENT_POLICY_SCHEMA, "mode": mode})
    )


def settled(tmp_path, mode: str | None, final=CLEAN) -> SaladWorld:
    set_mode(mode)
    tmp_path.mkdir(parents=True, exist_ok=True)
    world = SaladWorld(tmp_path)
    world.to_route_started()
    world.run_to_outcome(guardian_final=final)
    world.tick_until(lambda: world.status() == "succeeded")
    return world


_PLAIN: dict[str | None, SaladWorld] = {}


@pytest.fixture
def plain(tmp_path_factory):
    """A cleanly settled run per mode, built once for the module: these tests only read it
    (each run takes many runner ticks, and the file must stay well inside its time limit)."""

    def build(mode: str | None) -> SaladWorld:
        if mode not in _PLAIN:
            _PLAIN[mode] = settled(tmp_path_factory.mktemp(f"plain-{mode}") / "w", mode)
        return _PLAIN[mode]

    return build


def money(world: SaladWorld) -> dict:
    """Every ledger figure of the run, without ids, digests or timestamps."""
    attempt = world.attempt()
    campaign = world.row("SELECT * FROM campaigns WHERE id=?", world.campaign_id)
    salad = world.salad()
    grant = world.row("SELECT * FROM execution_grants WHERE id=?", attempt["grant_id"])
    return {
        "attempt": [
            attempt[key]
            for key in (
                "hold_cents",
                "settled_cents",
                "settlement_basis",
                "status",
                "salad_verdict",
            )
        ],
        "campaign": [
            campaign[key]
            for key in ("held_cents", "settled_cents", "budget_cap_cents", "status", "stop_reason")
        ],
        "salad": [salad[key] for key in ("charged_cents", "settlement_confirmed_at", "phase")],
        "grant": [grant["status"], grant["settlement_cents"]],
        "reservations": [
            tuple(row)
            for row in world.env.query(
                "SELECT original_cents, held_cents, settled_cents "
                "FROM experiment_budget_reservations ORDER BY 1, 2, 3"
            )
        ],
        "entries": world.row("SELECT count(*) AS n FROM experiment_budget_entries")["n"],
    }


def event_types(world: SaladWorld) -> list[str]:
    return [row["event_type"] for row in world.env.query("SELECT event_type FROM events")]


def cap_sums(world: SaladWorld) -> dict:
    """The four cap sums a Salad settlement feeds: campaign, program, monthly, delegation."""
    campaign = world.row("SELECT * FROM campaigns WHERE id=?", world.campaign_id)
    program = program_budget.Program(id="synthetic-program", cap_cents=100_000)
    month = datetime.now(UTC).strftime("%Y-%m-01T00:00:00Z")
    delegations = [
        row[0] for row in world.env.query("SELECT DISTINCT delegation_id FROM campaign_approvals")
    ]
    from tessera_control.store import _connect

    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        return {
            "campaign": campaign["held_cents"] + campaign["settled_cents"],
            "program": program_budget._committed(connection, program),
            "monthly": program_budget._committed_this_month(connection, program, month),
            "delegation": [
                committed_cents(connection, delegation or "synthetic-delegation")
                for delegation in delegations or [None]
            ],
        }
    finally:
        connection.close()


def test_mode_off_writes_no_evidence_row_event_or_report_field(plain):
    for mode in (None, "off"):
        world = plain(mode)
        assert world.attempt()["settled_cents"] == HOLD
        assert world.env.query(EVIDENCE) == []
        assert world.events(EVIDENCE_EVENT) == []
        receipt = world.row("SELECT receipt_json FROM campaign_receipts")
        text = json.dumps(
            [row["payload_json"] for row in world.env.query("SELECT payload_json FROM events")]
        ) + (receipt["receipt_json"] if receipt is not None else "")
        for word in ("evidence_bound", "bound_cents", "estimated_spend", "trueup"):
            assert word not in text


def test_mode_off_ledger_rows_equal_baseline(plain):
    baseline, off, record = plain(None), plain("off"), plain("record")
    assert money(off) == money(baseline) == money(record)
    assert money(baseline)["attempt"][:3] == [HOLD, HOLD, "guardian_bounded_hold"]
    # Off is today's event stream exactly; record adds the one evidence event and nothing else.
    assert event_types(off) == event_types(baseline)
    extra = list(event_types(record))
    extra.remove(EVIDENCE_EVENT)
    assert sorted(extra) == sorted(event_types(baseline))


def test_mode_record_settles_full_hold_and_stores_bound(plain):
    world = plain("record")
    attempt = world.attempt()
    assert (attempt["settled_cents"], attempt["settlement_basis"]) == (
        HOLD,
        "guardian_bounded_hold",
    )
    assert world.salad()["charged_cents"] == HOLD and world.phase() == "settled"
    (row,) = world.env.query(EVIDENCE)
    assert row["attempt_id"] == attempt["id"]
    assert (row["hold_cents"], row["bound_cents"], row["refusal_code"]) == (HOLD, BOUND, None)
    assert (row["estimate_cents"], row["rate_usd"]) == ("3.5", "0.5")
    assert (row["uplift_percent"], row["tail_seconds"]) == (25, 120)
    assert row["billing_scope"] == "example-org"
    assert row["stop_observed_at"] is not None and row["stop_observed_at"] <= row["created_at"]
    (event,) = world.events(EVIDENCE_EVENT)
    assert event["attempt_id"] == attempt["id"] and event["mode"] == "record"
    assert (event["hold_cents"], event["settled_cents"], event["bound_cents"]) == (
        HOLD,
        HOLD,
        BOUND,
    )
    assert event["refusal_code"] is None and event["evidence_digest"] == row["evidence_digest"]


def test_mode_record_cap_sums_unchanged(plain):
    baseline = cap_sums(plain(None))
    record_world = plain("record")
    assert len(record_world.env.query(EVIDENCE)) == 1
    record = cap_sums(record_world)
    assert record == baseline
    assert record["campaign"] == HOLD
    assert record["program"] >= HOLD and record["monthly"] >= HOLD


def test_evidence_row_and_settlement_commit_together(tmp_path, monkeypatch):
    set_mode("record")
    world = SaladWorld(tmp_path)
    world.to_route_started()
    world.run_to_outcome(guardian_final=CLEAN)
    real = campaign_provider_salad.record_settlement_evidence
    state = {"armed": True, "written": 0}

    def crashing(connection, attempt_id, cents, stamp):
        real(connection, attempt_id, cents, stamp)
        if state["armed"]:
            # The evidence row and its event exist inside the transaction about to fail.
            state["written"] = connection.execute(
                "SELECT count(*) FROM salad_settlement_evidence"
            ).fetchone()[0]
            state["armed"] = False
            raise RuntimeError("synthetic crash")

    monkeypatch.setattr(campaign_provider_salad, "record_settlement_evidence", crashing)
    world.tick_until(lambda: not state["armed"])
    assert state["written"] == 1
    campaign = world.row("SELECT * FROM campaigns WHERE id=?", world.campaign_id)
    assert world.attempt()["settled_cents"] is None
    assert (campaign["held_cents"], campaign["settled_cents"]) == (HOLD, 0)
    assert world.env.query(EVIDENCE) == [] and world.events(EVIDENCE_EVENT) == []
    assert world.salad()["charged_cents"] is None
    world.tick_until(lambda: world.status() == "succeeded")
    assert world.attempt()["settled_cents"] == HOLD
    assert len(world.env.query(EVIDENCE)) == 1 and len(world.events(EVIDENCE_EVENT)) == 1


def test_settle_replay_writes_one_evidence_row(tmp_path):
    world = settled(tmp_path, "record")
    (before,) = world.env.query(EVIDENCE)
    attempt = world.attempt()
    with world.env.store.runner_connection() as connection:
        world.runner._settle(connection, attempt["id"], HOLD, "guardian_bounded_hold")
    world.tick(3)
    (after,) = world.env.query(EVIDENCE)
    assert tuple(after) == tuple(before)
    assert len(world.events(EVIDENCE_EVENT)) == 1
    assert world.attempt()["settled_cents"] == HOLD
    campaign = world.row("SELECT * FROM campaigns WHERE id=?", world.campaign_id)
    assert (campaign["held_cents"], campaign["settled_cents"]) == (0, HOLD)


def test_ineligible_attempt_records_refusal_code_and_keeps_hold(tmp_path):
    # A stop on an allocation change is not a plain stop: it settles at the hold as today,
    # and the evidence row carries the closed code instead of a bound.
    world = settled(tmp_path, "record", dict(CLEAN, reason="allocation_changed"))
    attempt = world.attempt()
    assert (attempt["settled_cents"], attempt["settlement_basis"]) == (
        HOLD,
        "guardian_bounded_hold",
    )
    campaign = world.row("SELECT * FROM campaigns WHERE id=?", world.campaign_id)
    assert (campaign["held_cents"], campaign["settled_cents"]) == (0, HOLD)
    (row,) = world.env.query(EVIDENCE)
    assert (row["bound_cents"], row["refusal_code"]) == (None, "not_plain_stop")
    assert row["hold_cents"] == HOLD
    (event,) = world.events(EVIDENCE_EVENT)
    assert (event["bound_cents"], event["refusal_code"]) == (None, "not_plain_stop")


def test_a_settlement_without_a_stored_control_verdict_is_refused(tmp_path, monkeypatch):
    # The hook never reads the guardian itself: with no stored ``stopped`` read on the frame
    # the attempt is refused (it keeps its hold), whatever the recorded final says.
    from tessera_control import campaign_salad

    monkeypatch.setattr(
        campaign_salad, "_control_verdict_stopped", lambda *args, **kwargs: (False, None)
    )
    world = settled(tmp_path, "record")
    assert world.attempt()["settled_cents"] == HOLD
    (row,) = world.env.query(EVIDENCE)
    assert (row["bound_cents"], row["refusal_code"]) == (None, "no_control_verdict")


def test_a_human_charge_settlement_gets_no_evidence_row(tmp_path):
    set_mode("record")
    world = SaladWorld(tmp_path)
    world.to_route_started()
    world.run_to_outcome(guardian_final=None)
    world.tick_until_phase("awaiting_charge")
    world.record_charge(5)
    world.tick_until(lambda: world.status() == "succeeded")
    assert world.attempt()["settlement_basis"] == "human_charge"
    assert world.env.query(EVIDENCE) == [] and world.events(EVIDENCE_EVENT) == []


# -- review fixes: the hook never fails a settlement; late charges and a true-up release -----


@pytest.mark.parametrize("receipts", [5, "not-a-list", [7, None], {"provenance": "provider"}])
def test_malformed_receipts_become_a_refusal_row_and_the_settlement_commits(
    tmp_path, monkeypatch, receipts
):
    # Stored route receipts the hook cannot read must not stall the settlement: the attempt
    # settles at its hold as in every mode and the evidence row carries a closed code.
    from tessera_control import campaign_salad

    real = campaign_salad._route_state_on

    def malformed(connection, route_id):
        return {**(real(connection, route_id) or {}), "receipts": receipts}

    monkeypatch.setattr(campaign_salad, "_route_state_on", malformed)
    world = settled(tmp_path, "record")
    attempt = world.attempt()
    assert (attempt["settled_cents"], attempt["settlement_basis"]) == (
        HOLD,
        "guardian_bounded_hold",
    )
    campaign = world.row("SELECT * FROM campaigns WHERE id=?", world.campaign_id)
    assert (campaign["held_cents"], campaign["settled_cents"]) == (0, HOLD)
    (row,) = world.env.query(EVIDENCE)
    assert row["bound_cents"] is None and row["refusal_code"] is not None
    (event,) = world.events(EVIDENCE_EVENT)
    assert event["refusal_code"] == row["refusal_code"] and event["settled_cents"] == HOLD


def test_a_hook_that_cannot_even_store_a_refusal_leaves_the_settlement_alone(tmp_path, monkeypatch):
    from tessera_control import campaign_salad

    def broken(*args, **kwargs):
        raise sqlite3.DatabaseError("synthetic unreadable evidence table")

    monkeypatch.setattr(campaign_salad, "record_evidence", broken)
    world = settled(tmp_path, "record")
    assert world.attempt()["settled_cents"] == HOLD and world.salad()["charged_cents"] == HOLD
    assert world.env.query(EVIDENCE) == [] and world.events(EVIDENCE_EVENT) == []


class Released:
    """A driver-settled attempt (release mode, real evidence row) and the true-up store.

    Production cannot release it yet: every settlement initialises ``charged_cents`` and no
    cleanup read is stored for a bounded hold (ADR 0325, decision D3). ``open_gates`` sets
    exactly those two records by hand, as D3 would; everything else is the real path: the
    driver's settlement and evidence, the true-up command, recorded charges and runner ticks.
    """

    def __init__(self, tmp_path, monkeypatch) -> None:
        from tessera_control.salad_trueup import SaladTrueupStore

        # A stop time the hook cannot place before the settlement falls back to the
        # settlement's own stamp, which is after the reservation.
        self.world = settled(tmp_path, "release", dict(CLEAN, observed_at="2999-01-01T00:00:00Z"))
        self.monkeypatch = monkeypatch
        self.store = SaladTrueupStore(self.world.env.state)
        self.keys = 0
        (self.evidence,) = self.world.env.query(EVIDENCE)
        assert self.evidence["bound_cents"] == BOUND
        body = {"project_id": self.world.env.project["id"], "reason": "synthetic sign-off"}
        self.store.enable_release(self.world.human, "enable-1", canonical_digest(body), body)

    def open_gates(self) -> None:
        world = self.world
        world.env.execute(
            "UPDATE campaign_salad_attempts SET charged_cents=NULL WHERE attempt_id=?",
            world.attempt()["id"],
        )
        world._append(
            "campaign.salad_group_deleted",
            {"attempt_id": world.attempt()["id"], "read": {"state": "stopped"}},
        )

    def record(self, gross: int = 5):
        """Record a billed total for a period around the run, three days from now."""
        from tessera_control import salad_trueup

        now = datetime.now(UTC).replace(microsecond=0)

        def stamp(moment):
            return moment.isoformat().replace("+00:00", "Z")

        body = {
            "billing_scope": self.evidence["billing_scope"],
            "period_start": stamp(now - timedelta(days=1)),
            "period_end": stamp(now + timedelta(days=1)),
            "gross_usage_cents": gross,
            "source_reference": "synthetic invoice 1",
            "evidence_digest": "ef" * 32,
        }
        self.keys += 1
        with self.monkeypatch.context() as patch:
            patch.setattr(salad_trueup, "utc_now", lambda: stamp(now + timedelta(days=3)))
            return self.store.record_period(
                self.world.human, f"trueup-{self.keys}", canonical_digest(body), body
            )

    def counted(self) -> int:
        row = self.world.row("SELECT * FROM campaigns WHERE id=?", self.world.campaign_id)
        return row["held_cents"] + row["settled_cents"]


def test_a_charge_after_a_release_adds_everything_above_the_released_amount(tmp_path, monkeypatch):
    run = Released(tmp_path, monkeypatch)
    world = run.world
    run.open_gates()
    status, result = run.record(gross=5)
    # T = 5 + 1 + 1 = 7, below the bound of 8: the attempt counts its bound.
    assert status == 201 and result["outcome"] == "released"
    assert world.attempt()["settled_cents"] == BOUND and run.counted() == BOUND
    # A charge at or below the released amount confirms and adds nothing.
    world.record_charge(BOUND - 2)
    world.tick_until(lambda: world.events("campaign.settlement_confirmed") != [])
    assert world.attempt()["settled_cents"] == BOUND and run.counted() == BOUND
    assert world.events("campaign.late_charge") == []
    # Charges between the released amount and the hold add the whole excess over what is
    # counted, not over the hold the attempt was settled at: 6 + 6 = 12 against 8.
    world.record_charge(6)
    world.tick_until(lambda: world.events("campaign.late_charge") != [])
    assert [e["delta_cents"] for e in world.events("campaign.late_charge")] == [12 - BOUND]
    assert world.attempt()["settled_cents"] == 12 and run.counted() == 12
    assert world.attempt()["settlement_basis"] == "human_charge"
    assert 12 < HOLD
    world.tick(3)
    assert len(world.events("campaign.late_charge")) == 1 and run.counted() == 12


def test_a_release_landing_inside_a_late_charge_pass_cannot_hide_the_charge(tmp_path, monkeypatch):
    run = Released(tmp_path, monkeypatch)
    world = run.world
    run.open_gates()
    driver = world.driver
    real = type(driver).charges
    raced = []

    def racing(self, attempt):
        # The pass has read the attempt at its hold with no charge. Now the release lands
        # and a charge of 12 is recorded, before the pass counts the charges and writes.
        if not raced:
            raced.append(run.record(gross=5)[1]["outcome"])
            world.record_charge(12)
        return real(self, attempt)

    monkeypatch.setattr(type(driver), "charges", racing)
    driver._late_charges_for(world.campaign_id)
    assert raced == ["released"]
    # The stale pass (12 against a hold of 20: "covered") lost its write.
    assert world.events("campaign.settlement_confirmed") == []
    assert world.salad()["settlement_confirmed_at"] is None
    assert world.attempt()["settled_cents"] == BOUND
    # The next pass measures from the released amount: 12 - 8 is added, once.
    world.tick_until(lambda: world.events("campaign.late_charge") != [])
    assert [e["delta_cents"] for e in world.events("campaign.late_charge")] == [12 - BOUND]
    assert world.attempt()["settled_cents"] == 12 and run.counted() == 12
    world.tick(3)
    assert run.counted() == 12


def test_a_recorded_charge_not_yet_absorbed_refuses_the_release(tmp_path, monkeypatch):
    from tessera_control.campaign_settlement import TrueupRefused, release_to_trueup
    from tessera_control.salad_trueup import TrueupRefusal
    from tessera_control.store import _connect

    run = Released(tmp_path, monkeypatch)
    world = run.world
    run.open_gates()
    # The charge is in the ledger, but no late-charge pass has run: the Salad row still
    # shows no charge and no confirmation.
    world.record_charge(12)
    assert world.salad()["settlement_confirmed_at"] is None
    with pytest.raises(TrueupRefusal) as refusal:
        run.record(gross=5)
    assert refusal.value.code == "no_eligible_attempt"
    assert world.attempt()["settled_cents"] == HOLD and run.counted() == HOLD
    # The ledger's own check, whatever release set a caller hands over.
    period = {
        "period_id": "stp_synthetic",
        "org_id": world.human["org_id"],
        "billing_scope": run.evidence["billing_scope"],
        "period_start": "2026-01-01T00:00:00Z",
        "period_end": "2026-01-02T00:00:00Z",
        "gross_usage_cents": 5,
        "target_cents": 7,
        "outcome": "released",
        "request_digest": "ab" * 32,
        "source_reference": "synthetic invoice 2",
        "evidence_digest": "ef" * 32,
        "actor": world.human["id"],
    }
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        connection.execute("BEGIN IMMEDIATE")
        with pytest.raises(TrueupRefused, match="recorded compute charge"):
            release_to_trueup(
                connection,
                period,
                [{"attempt_id": world.attempt()["id"], "released_to_cents": BOUND}],
                "2026-01-03T00:00:00Z",
            )
        connection.execute("ROLLBACK")
    finally:
        connection.close()
    # The charge is then absorbed as today: 12 is within the hold, nothing is added.
    world.tick_until(lambda: world.events("campaign.settlement_confirmed") != [])
    assert world.attempt()["settled_cents"] == HOLD and run.counted() == HOLD
