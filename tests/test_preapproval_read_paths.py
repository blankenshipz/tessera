"""Pre-approval and runner reads do not stall other writers (v0.149.0).

In rollback-journal mode a read snapshot parks every writer at COMMIT, so the reads must be
short and pure reads must not take the write lock: the runner's ``_campaign``/``_rows``/``_one``
read a snapshot, the delegated review pre-approval (ADR 0150) is planned on a snapshot and
committed in a short write that re-reads its basis by primary key (no event scan), and three
event-payload scans whose answer can never change are memoised. Every use of a pre-approval
still runs the full ``evaluate`` (the total cap included) inside the resolving write.

Synthetic fixtures only: the real stores and runner, a test-driven executor; no provider call.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_campaign_salad_preapproval_lock import _writer_not_blocked
from test_owner_bound_review_delegation import Direct

from tessera_control import campaign_preapproval as pre
from tessera_control import sqlite_diagnostics
from tessera_control.campaign_store import CampaignStore

DIGESTS = {
    "source_assessment_digest": "a" * 64,
    "plan_digest": "b" * 64,
    "source_use_digest": "c" * 64,
}


@pytest.fixture(autouse=True)
def _fresh_memo():
    pre.clear_memo()
    yield
    pre._MEMO.clear()  # not through the lock: a test may have replaced it


@pytest.fixture
def world(tmp_path):
    return Direct(tmp_path)


def _bound(world: Direct) -> tuple[dict, str]:
    """A direct approval with the owner's own review delegation bound (ADR 0150 amendment)."""
    delegation = world.delegate()
    world.approve_direct(review_delegation_id=delegation["id"])
    approval_id = world.row("SELECT id FROM campaign_approvals")["id"]
    return delegation, approval_id


def _plan(world: Direct, approval_id: str) -> pre.DelegatedPlan:
    with world.env.store.runner_read() as connection:
        return pre.plan_delegated_preapproval(
            connection,
            campaign_id=world.campaign_id,
            approval_id=approval_id,
            stage_key="g1",
            digests=DIGESTS,
        )


def _count(world: Direct, sql: str) -> int:
    return len(world.env.query(sql))


@contextmanager
def _traced(connection: sqlite3.Connection):
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    try:
        yield statements
    finally:
        connection.set_trace_callback(None)


def _event_scans(statements: list[str]) -> list[str]:
    return [
        s for s in statements if s.lstrip().upper().startswith("SELECT") and "payload_json" in s
    ]


def test_runner_rows_and_campaign_take_no_write_lock(world, monkeypatch):
    world.approve_direct()
    path = world.env.store.database_path
    real_read = CampaignStore.runner_read
    entered: list[bool] = []

    @contextmanager
    def probed(self):
        with real_read(self) as connection:
            assert connection.in_transaction
            _writer_not_blocked(path)  # sqlite3.OperationalError ("locked") if held
            entered.append(True)
            yield connection

    @contextmanager
    def refused(self):
        raise AssertionError("a pure runner lookup opened the write lock")
        yield  # pragma: no cover

    monkeypatch.setattr(CampaignStore, "runner_read", probed)
    monkeypatch.setattr(CampaignStore, "runner_connection", refused)
    runner = world.runner
    assert runner._campaign(world.campaign_id)["id"] == world.campaign_id
    assert runner._rows("SELECT id FROM campaigns WHERE id=?", (world.campaign_id,)) == [
        {"id": world.campaign_id}
    ]
    assert runner._one("SELECT id FROM campaigns WHERE id=?", ("campaign_none",)) is None
    assert runner.one("SELECT id FROM campaigns WHERE id=?", (world.campaign_id,)) is not None
    assert len(entered) == 4
    # ``query_only``: a hidden write through the read helper fails loudly.
    monkeypatch.setattr(CampaignStore, "runner_read", real_read)
    with pytest.raises(sqlite3.OperationalError):
        runner._rows("UPDATE control_recovery SET state=state WHERE singleton=1")


def test_delegated_preapproval_write_holds_no_event_scan(world, monkeypatch):
    delegation, _ = _bound(world)
    writes: list[list[str]] = []
    reads: list[list[str]] = []
    real_write, real_read = CampaignStore.runner_connection, CampaignStore.runner_read

    def tracing(real, into):
        @contextmanager
        def traced(self):
            with real(self) as connection, _traced(connection) as statements:
                into.append(statements)
                yield connection

        return traced

    monkeypatch.setattr(CampaignStore, "runner_connection", tracing(real_write, writes))
    monkeypatch.setattr(CampaignStore, "runner_read", tracing(real_read, reads))
    world.to_review_stop()
    assert world.declined() == []
    assert world.events("campaign.stage_awaiting_human") == []
    (event,) = world.events(pre.DELEGATED_PREAPPROVAL_EVENT)
    assert event["delegation_id"] == delegation["id"]
    (insert,) = [
        s for s in writes if any("INSERT INTO campaign_review_preapprovals" in line for line in s)
    ]
    # The write re-reads its basis by primary key and inserts: no event payload scan.
    assert _event_scans(insert) == []
    assert any(pre.REVIEW_DELEGATION_EVENT in line for line in insert) is False
    # The scans ran on a read snapshot instead.
    assert any(any(pre.REVIEW_DELEGATION_EVENT in line for line in _event_scans(s)) for s in reads)


@pytest.mark.parametrize("change", ["revoke", "budget", "approval_expiry", "placed"])
def test_commit_refuses_when_basis_changed_and_writes_nothing(world, change):
    delegation, approval_id = _bound(world)
    plan = _plan(world, approval_id)
    assert plan.proposal is not None and plan.reasons == ()
    assert plan.basis["delegation"]["terms_digest"] == delegation["terms_digest"]
    if change == "revoke":
        world.revoke(delegation)
    elif change == "budget":
        world.env.execute(
            "UPDATE campaigns SET budget_cap_cents=budget_cap_cents-1 WHERE id=?",
            world.campaign_id,
        )
    elif change == "approval_expiry":
        world.env.execute(
            "UPDATE campaign_approvals SET expires_at='2000-01-01T00:00:00Z' WHERE id=?",
            approval_id,
        )
    else:
        plan = pre.DelegatedPlan(
            None, plan.proposal, {**plan.basis, "placed_provider": "elsewhere"}
        )
    events_before = _count(world, "SELECT 1 FROM events")
    with world.env.store.runner_connection() as connection:
        row, reasons = pre.commit_delegated_preapproval(connection, plan)
        assert connection.total_changes == 0
    assert (row, reasons) == (None, [pre.BASIS_CHANGED])
    assert _count(world, "SELECT 1 FROM campaign_review_preapprovals") == 0
    assert _count(world, "SELECT 1 FROM events") == events_before


def test_basis_changed_records_no_decline(world, monkeypatch):
    _bound(world)
    calls: list[int] = []

    def moved(connection, plan):
        calls.append(1)
        return None, [pre.BASIS_CHANGED]

    monkeypatch.setattr(pre, "commit_delegated_preapproval", moved)
    world.start()
    for _ in range(20):
        world.runner.tick()
        if len(calls) >= 4:
            break
    assert len(calls) >= 4  # planned once more on a moved basis, and again on a later pass
    assert world.declined() == []
    assert world.events(pre.DELEGATED_PREAPPROVAL_EVENT) == []
    assert _count(world, "SELECT 1 FROM campaign_review_preapprovals") == 0


def test_commit_is_idempotent_when_row_exists(world):
    _, approval_id = _bound(world)
    first, second = _plan(world, approval_id), _plan(world, approval_id)
    assert first.proposal["id"] != second.proposal["id"]
    with world.env.store.runner_connection() as connection:
        row, reasons = pre.commit_delegated_preapproval(connection, first)
    assert reasons == [] and row["id"] == first.proposal["id"]
    assert row["covered_kinds"] and row["max_attempt_cents"] >= 1
    with world.env.store.runner_connection() as connection:
        again, reasons = pre.commit_delegated_preapproval(connection, second)
        assert connection.total_changes == 0
    assert reasons == [] and again["id"] == first.proposal["id"]
    assert "covered_kinds" not in again  # the existing row: the caller records no event
    assert _count(world, "SELECT 1 FROM campaign_review_preapprovals") == 1
    later = _plan(world, approval_id)
    assert later.proposal is None and later.existing["id"] == first.proposal["id"]
    # The wrapper keeps its contract for any other caller.
    with world.env.store.runner_connection() as connection:
        kept, reasons = pre.record_delegated_preapproval(
            connection,
            campaign_id=world.campaign_id,
            approval_id=approval_id,
            stage_key="g1",
            digests=DIGESTS,
        )
    assert reasons == [] and kept["id"] == first.proposal["id"]


def _lookups(connection, approval, row):
    return (
        pre.bound_review_delegation(connection, approval),
        pre.covered_provider(connection, row, "fallback"),
        pre.recorded_profiles(connection, row),
    )


def test_memo_serves_immutable_event_facts_without_a_second_scan(world):
    delegation, approval_id = _bound(world)
    world.to_review_stop()
    row = dict(world.row("SELECT * FROM campaign_review_preapprovals"))
    approval = dict(world.row("SELECT * FROM campaign_approvals WHERE id=?", approval_id))
    pre.clear_memo()
    with world.env.store.runner_read() as connection, _traced(connection) as statements:
        first = _lookups(connection, approval, row)
        scanned = len(_event_scans(statements))
        second = _lookups(connection, approval, row)
        rescanned = len(_event_scans(statements)) - scanned
    assert first == second == (delegation["id"], "salad", None)
    assert scanned >= 3 and rescanned == 0
    # A fresh snapshot (another connection) is served from the memo too.
    with world.env.store.runner_read() as connection, _traced(connection) as statements:
        assert _lookups(connection, approval, row) == first
        assert _event_scans(statements) == []


def test_memo_miss_or_error_falls_back_to_database(world, monkeypatch):
    delegation, approval_id = _bound(world)
    approval = dict(world.row("SELECT * FROM campaign_approvals WHERE id=?", approval_id))
    unbound = {"id": "approval_unbound", "campaign_id": world.campaign_id}

    # An absence seen inside a writing transaction is not memoised (the event may follow).
    with world.env.store.runner_connection() as connection:
        connection.execute("UPDATE control_recovery SET state=state WHERE singleton=1")
        assert pre.bound_review_delegation(connection, unbound) is None
    with world.env.store.runner_read() as connection, _traced(connection) as statements:
        assert pre.bound_review_delegation(connection, unbound) is None
        assert len(_event_scans(statements)) == 1  # a miss reads the database
        assert pre.bound_review_delegation(connection, unbound) is None
        assert len(_event_scans(statements)) == 1  # a committed absence is final

    class Broken:
        def __enter__(self):
            raise RuntimeError("memo unavailable")

        def __exit__(self, *exc):
            return False

    pre.clear_memo()
    monkeypatch.setattr(pre, "_MEMO_LOCK", Broken())
    with world.env.store.runner_read() as connection, _traced(connection) as statements:
        assert pre.bound_review_delegation(connection, approval) == delegation["id"]
        assert pre.bound_review_delegation(connection, approval) == delegation["id"]
        assert len(_event_scans(statements)) == 2  # every call reads the database


def test_use_time_total_cap_still_enforced_in_write_transaction(world, monkeypatch):
    _bound(world)
    real = pre.evaluate
    seen: list[tuple[str | None, bool, bool]] = []

    def exhausted(connection, **kwargs):
        query_only = connection.execute("PRAGMA query_only").fetchone()[0] == 1
        if kwargs["kind"] == "plan" and not query_only:
            # A concurrent use committed just before this write: the ceiling is consumed.
            row = connection.execute(
                "SELECT * FROM campaign_review_preapprovals WHERE campaign_id=?",
                (kwargs["campaign_id"],),
            ).fetchone()
            connection.execute(
                "INSERT INTO campaign_review_preapproval_uses (id, preapproval_id, campaign_id,"
                " stage_key, kind, subject_id, attempt, review_digest, cents, intent_id,"
                " decision_class, created_at) VALUES ('preuse_concurrent', ?, ?, 'g1', 'plan',"
                " 'other', 9, ?, ?, NULL, 'campaign_delegated', 'now')",
                (row["id"], row["campaign_id"], "2" * 64, row["max_total_cents"]),
            )
        verdict = real(connection, **kwargs)
        if kwargs["kind"] == "plan":
            seen.append((verdict.reason, query_only, connection.in_transaction))
        return verdict

    monkeypatch.setattr(pre, "evaluate", exhausted)
    world.start()
    world.tick_until_phase("awaiting_lease")
    world.lease_and_package()
    world.tick_until(lambda: any(reason == pre.TOTAL_CAP for reason, _, _ in seen), 30)
    # The read-time check passed; the resolving write refused on the total cap.
    assert (None, True, True) in seen
    assert (pre.TOTAL_CAP, False, True) in seen
    assert all(reason is None for reason, query_only, _ in seen if query_only)
    plan_uses = world.env.query("SELECT * FROM campaign_review_preapproval_uses WHERE kind='plan'")
    assert plan_uses == []  # the refused write rolled back; nothing was resolved under it
    plan = world.row(
        "SELECT status FROM decision_requests WHERE id=?", world.salad()["plan_decision_id"]
    )
    assert plan["status"] != "approved"


def test_slow_log_names_lock_kind(world, monkeypatch, caplog):
    monkeypatch.setattr(sqlite_diagnostics, "SLOW_WRITE_THRESHOLD_MS", -1.0)
    caplog.set_level(logging.WARNING)
    with world.env.store.runner_read():
        pass
    with world.env.store.runner_connection():
        pass
    lines = [r.getMessage() for r in caplog.records if "slow_write_transaction" in r.getMessage()]
    (shared,) = [line for line in lines if "op=runner_read " in line]
    (write,) = [line for line in lines if "op=runner_connection " in line]
    assert shared.startswith("slow_write_transaction ") and "lock=shared" in shared
    assert write.startswith("slow_write_transaction ") and "lock=write" in write
    assert "lock=write" not in shared and "lock=shared" not in write
