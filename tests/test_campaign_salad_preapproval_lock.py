"""The runner's review pre-approval lookups (ADR 0310) read without the write lock.

``_preapproval``, ``_delegate_source`` and ``_delegate_reviews`` used to read inside
``runner_connection()`` (BEGIN IMMEDIATE), so a slow lookup refused every concurrent writer.
Each lookup here runs while a second connection takes the write lock with no wait at all.

Synthetic fixtures only: the real stores and runner, a test-driven executor; no provider call.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_campaign_salad_preapproval import PreWorld, _short

from tessera_control import campaign_preapproval as pre
from tessera_control.campaign_store import CampaignStore
from tessera_control.store import Forbidden


def _writer_not_blocked(path) -> None:
    """A second connection takes the write lock at once (no busy wait) and releases it."""
    other = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        if other.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
            other.execute("CREATE TEMP TABLE IF NOT EXISTS probe (x)")
            other.execute("UPDATE control_recovery SET state=state WHERE singleton=1")
            other.execute("COMMIT")
        else:
            other.execute("ROLLBACK")
    finally:
        other.close()


def test_review_lookups_leave_the_write_lock_free(tmp_path, monkeypatch):
    world = PreWorld(tmp_path, stages=_short, preapprove_reviews=True)
    world.start_pre()
    path = world.env.store.database_path
    seen: dict[str, int] = {"stage_preapproval": 0, "evaluate": 0}
    reads: set[int] = set()
    real_read = CampaignStore.runner_read

    @contextmanager
    def traced(self):
        with real_read(self) as connection:
            reads.add(id(connection))
            try:
                yield connection
            finally:
                reads.discard(id(connection))

    monkeypatch.setattr(CampaignStore, "runner_read", traced)

    def wrap(name, real):
        def probe(connection, *args, **kwargs):
            if id(connection) not in reads:  # the step's own write re-check
                return real(connection, *args, **kwargs)
            assert connection.in_transaction
            _writer_not_blocked(path)  # sqlite3.OperationalError ("locked") if held
            seen[name] += 1
            return real(connection, *args, **kwargs)

        return probe

    monkeypatch.setattr(pre, "stage_preapproval", wrap("stage_preapproval", pre.stage_preapproval))
    monkeypatch.setattr(pre, "evaluate", wrap("evaluate", pre.evaluate))
    world.to_leased()
    world.tick_until_phase("route_started")
    # The behaviour is unchanged: every review resolved under the pre-approval.
    assert world.events("campaign.stage_awaiting_human") == []
    assert world.events("campaign.preapproval_declined") == []
    assert sorted(u["kind"] for u in world.uses()) == ["plan", "source_assessment", "source_use"]
    assert seen["stage_preapproval"] >= 1
    assert seen["evaluate"] >= 3  # the source assessment and both reviews


def test_runner_read_refuses_a_write(tmp_path):
    world = PreWorld(tmp_path, stages=_short, preapprove_reviews=True)
    with world.env.store.runner_read() as connection:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("UPDATE control_recovery SET state=state WHERE singleton=1")
    # The lock was never taken: a writer still proceeds at once.
    _writer_not_blocked(world.env.store.database_path)


def test_runner_read_refuses_while_restore_state_is_held(tmp_path):
    world = PreWorld(tmp_path, stages=_short, preapprove_reviews=True)
    path = world.env.store.database_path
    other = sqlite3.connect(path, isolation_level=None)
    try:
        other.execute("UPDATE control_recovery SET state='held_restore' WHERE singleton=1")
    finally:
        other.close()
    with pytest.raises(Forbidden), world.env.store.runner_read():
        pass
