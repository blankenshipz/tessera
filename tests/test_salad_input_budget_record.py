"""Input budgets survive a guardian restart as a token-free record (ADR 0297, persistence half).

Pure unit tests of ``GuardianInputs``: no service, no network."""

from __future__ import annotations

import json

import pytest

from tessera_control.salad_input_delivery import BUDGET_RECORD_SCHEMA, GuardianInputs

NOW = 1_800_000_000.0
DIGEST = "sha256:" + "d" * 64
TOKEN = "ticket-A-" + "a" * 40


def inputs():
    return GuardianInputs("http://127.0.0.1:8765", opener=lambda *a, **k: None, clock=lambda: NOW)


def ticket(snapshot="snap_1", token=TOKEN):
    return {
        "token": token,
        "expires_at": "2030-01-01T00:00:00Z",
        "snapshot_id": snapshot,
        "snapshot_digest": DIGEST,
    }


def install(guardian, snapshot="snap_1", token=TOKEN):
    guardian.install(
        "op1", ticket(snapshot, token), expected_digest=DIGEST, max_bytes=10**6, deadline=NOW + 600
    )


def spend(guardian):
    session = guardian._sessions["op1"]
    session.chunks_served, session.bytes_served, session.refunds = 3, 4096, 2
    session.failures = {"ticket": 1, 5: 2}


def test_the_record_carries_budgets_and_never_the_token():
    old = inputs()
    assert old.budget_record("op1") is None
    install(old)
    spend(old)
    record = old.budget_record("op1")
    text = json.dumps(record)
    assert TOKEN not in text and "token" not in text
    assert record["schema"] == BUDGET_RECORD_SCHEMA
    assert (record["chunks_served"], record["bytes_served"], record["refunds"]) == (3, 4096, 2)


def test_a_restored_record_continues_the_budgets_on_reinstall():
    old = inputs()
    install(old)
    spend(old)
    record = json.loads(json.dumps(old.budget_record("op1")))
    new = inputs()
    new.restore_budget("op1", record)
    assert "op1" not in new._sessions  # no ticket held: nothing is served until a re-install
    install(new, token="ticket-B-" + "b" * 40)
    session = new._sessions["op1"]
    assert (session.chunks_served, session.bytes_served, session.refunds) == (3, 4096, 2)
    assert session.failures == {"ticket": 1, 5: 2}


def test_a_dropped_operation_still_has_a_record():
    old = inputs()
    install(old)
    spend(old)
    old.drop("op1")
    assert old.budget_record("op1")["bytes_served"] == 4096


def test_a_different_snapshot_starts_fresh():
    old = inputs()
    install(old)
    spend(old)
    new = inputs()
    new.restore_budget("op1", old.budget_record("op1"))
    install(new, snapshot="snap_2")
    assert new._sessions["op1"].bytes_served == 0


@pytest.mark.parametrize(
    "change",
    [
        {"schema": "other"},
        {"bytes_served": -1},
        {"chunks_served": "3"},
        {"refunds": True},
        {"snapshot_id": ""},
        {"failures": [["k", 1], ["k", 2]]},
        {"failures": [[1.5, 1]]},
        {"token": TOKEN},
    ],
)
def test_a_malformed_record_is_refused_and_changes_nothing(change):
    old = inputs()
    install(old)
    spend(old)
    record = old.budget_record("op1") | change
    new = inputs()
    with pytest.raises(ValueError, match="invalid_budget_record"):
        new.restore_budget("op1", record)
    assert new.budget_record("op1") is None


def test_a_record_never_lowers_counters_or_replaces_a_held_ticket():
    old = inputs()
    install(old)
    spend(old)
    high = old.budget_record("op1")
    new = inputs()
    new.restore_budget("op1", high)
    with pytest.raises(ValueError):
        new.restore_budget("op1", high | {"bytes_served": 10})
    install(new)
    with pytest.raises(ValueError):
        new.restore_budget("op1", high)


@pytest.mark.parametrize(
    "failures",
    [
        [["ticket", 0], [5, 2]],  # one counter lowered
        [[5, 2]],  # a carried counter dropped from the record
        [],  # every failure counter dropped
    ],
)
def test_a_record_never_lowers_a_failure_counter(failures):
    old = inputs()
    install(old)
    spend(old)
    high = old.budget_record("op1")
    new = inputs()
    new.restore_budget("op1", high)
    with pytest.raises(ValueError, match="invalid_budget_record"):
        new.restore_budget("op1", high | {"failures": failures})
    assert new.budget_record("op1") == high


def test_a_record_may_raise_a_failure_counter_or_add_one():
    old = inputs()
    install(old)
    spend(old)
    high = old.budget_record("op1")
    new = inputs()
    new.restore_budget("op1", high)
    higher = high | {"failures": sorted([["ticket", 3], [5, 2], ["digest", 1]], key=repr)}
    new.restore_budget("op1", higher)
    assert new.budget_record("op1") == higher
