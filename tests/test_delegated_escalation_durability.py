"""ADR 0122: an escalation keeps its gate rule, and one that was not written is not claimed."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from test_delegated_decisions import GateHarness, World, _terms
from test_delegation_rules import _rule

from tessera_control import delegated_decisions as dd
from tessera_control.api import create_app
from tessera_control.delegated_decisions import DelegationRefused


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.setattr(dd, "ESCALATION_RETRY_SECONDS", 0)
    return World(tmp_path)


@pytest.fixture
def gate(tmp_path):
    return GateHarness(tmp_path)


def _refused_pair(w):
    return w.campaign(cap=10), w.create(terms=_terms(per_run=5))


def _failing_writes(monkeypatch, failures):
    """The first ``failures`` escalation writes fail; returns the list of attempts."""
    real, attempts = dd.record_decision, []

    def record(connection, **kw):
        attempts.append(kw["outcome"])
        if len(attempts) <= failures:
            raise sqlite3.OperationalError("database is locked")
        return real(connection, **kw)

    monkeypatch.setattr(dd, "record_decision", record)
    return attempts


# -- the gate rule -----------------------------------------------------------------------------


def _refuse_gate(gate, delegation, rule):
    with pytest.raises(DelegationRefused) as refused:
        gate.decide(delegation, rule=rule)
    assert refused.value.escalation_recorded is True


def _gate_rows(gate):
    with closing(gate.world.db()) as connection:
        return [
            (r["rule_name"], r["reason"])
            for r in connection.execute("SELECT * FROM delegated_decisions ORDER BY rowid")
        ]


def test_a_gate_escalation_names_its_rule_everywhere_it_is_read(gate):
    delegation = gate.delegation(_rule(gate.world, gate.lock, on_pass=None))
    _refuse_gate(gate, delegation, "improves")
    assert _gate_rows(gate) == [("improves", "outcome_pass_unmapped")]
    project = gate.world.project["id"]
    listed = gate.store.list_delegation_escalations(gate.world.owner, project)["escalations"]
    assert [e["rule"] for e in listed] == ["improves"]
    with closing(gate.world.db()) as connection:
        payload = connection.execute(
            "SELECT payload_json FROM events WHERE event_type='campaign.delegation_escalated'"
        ).fetchone()[0]
    assert '"rule":"improves"' in payload


def test_two_rules_refused_for_the_same_reason_are_two_escalations_each_recorded_once(gate):
    delegation = gate.delegation(_rule(gate.world, gate.lock))
    for rule in ("first-rule", "second-rule", "first-rule", "second-rule", "second-rule"):
        _refuse_gate(gate, delegation, rule)
    assert _gate_rows(gate) == [("first-rule", "rule_unknown"), ("second-rule", "rule_unknown")]


def test_an_approval_escalation_has_no_rule(w):
    campaign, delegation = _refused_pair(w)
    with pytest.raises(DelegationRefused):
        w.approve(campaign, delegation)
    assert w.decisions(delegation["id"])[0]["rule_name"] is None
    (asked,) = w.store.list_delegation_escalations(w.env.human(), w.project)["escalations"]
    assert "rule" not in asked


# -- the write ---------------------------------------------------------------------------------


def test_a_write_that_keeps_failing_is_bounded_logged_and_not_claimed(w, monkeypatch, caplog):
    campaign, delegation = _refused_pair(w)
    attempts = _failing_writes(monkeypatch, failures=99)
    with (
        caplog.at_level(logging.WARNING, logger=dd.__name__),
        pytest.raises(DelegationRefused) as refused,
    ):
        w.approve(campaign, delegation)
    assert attempts == ["escalated"] * dd.ESCALATION_ATTEMPTS
    assert refused.value.escalation_recorded is False
    assert "per_run_cap_exceeded" in refused.value.reasons  # still the original refusal
    assert "has been asked" not in str(refused.value)
    warnings = [r for r in caplog.records if r.name == dd.__name__]
    assert len(warnings) == dd.ESCALATION_ATTEMPTS
    assert delegation["id"] in warnings[-1].getMessage()
    assert w.decisions(delegation["id"]) == []
    assert w.env.events("campaign.delegation_escalated") == []


def test_a_write_that_recovers_on_a_retry_is_recorded_once(w, monkeypatch):
    campaign, delegation = _refused_pair(w)
    attempts = _failing_writes(monkeypatch, failures=dd.ESCALATION_ATTEMPTS - 1)
    with pytest.raises(DelegationRefused) as refused:
        w.approve(campaign, delegation)
    assert len(attempts) == dd.ESCALATION_ATTEMPTS
    assert refused.value.escalation_recorded is True
    assert "the owner has been asked" in str(refused.value)
    assert len(w.decisions(delegation["id"])) == 1
    assert len(w.env.events("campaign.delegation_escalated")) == 1


def test_a_failed_event_rolls_the_row_back_too(w):
    campaign, delegation = _refused_pair(w)
    w.env.execute(
        "CREATE TRIGGER synthetic_event_failure BEFORE INSERT ON events "
        "WHEN NEW.event_type='campaign.delegation_escalated' "
        "BEGIN SELECT RAISE(ABORT,'synthetic'); END"
    )
    with pytest.raises(DelegationRefused) as refused:
        w.approve(campaign, delegation)
    assert refused.value.escalation_recorded is False
    assert w.decisions(delegation["id"]) == []


def test_a_held_write_lock_ends_in_false_within_the_shared_wait(w, monkeypatch):
    campaign, delegation = _refused_pair(w)
    monkeypatch.setattr(dd, "CONTROL_BUSY_TIMEOUT_SECONDS", 0.3)
    refusal = DelegationRefused(
        "approval", ["per_run_cap_exceeded"], delegation["id"], campaign["id"], w.agent()
    )
    path = w.env.state / "tessera.sqlite3"
    with closing(sqlite3.connect(path, isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        assert w.store._record_escalation(refusal) is False
        holder.execute("ROLLBACK")
    assert w.store._record_escalation(refusal) is True
    assert w.store._record_escalation(refusal) is True  # already on the owner's list
    assert len(w.decisions(delegation["id"])) == 1


def test_the_409_body_says_whether_the_owner_was_asked(w, monkeypatch):
    campaign, delegation = _refused_pair(w)
    w.agent()
    client = TestClient(create_app(w.env.state))

    def ask(key):
        answer = client.post(
            f"/campaigns/{campaign['id']}/delegated-approval",
            json={
                "delegation_id": delegation["id"],
                "expected_revision": campaign["revision"],
                "expected_spec_digest": campaign["spec_digest"],
            },
            headers={
                "Authorization": "Bearer synthetic-decider-token-" + "x" * 30,
                "X-Agent-Destination": "planner.local",
                "Idempotency-Key": key,
            },
        )
        assert answer.status_code == 409, answer.text
        return answer.json()

    with monkeypatch.context() as broken:
        _failing_writes(broken, failures=99)
        lost = ask("lost")
    kept = ask("kept")
    assert lost["escalation_recorded"] is False and "was not asked" in lost["detail"]
    assert kept["escalation_recorded"] is True and "has been asked" in kept["detail"]
    for body in (lost, kept):
        assert body["outside_delegation"] is True and body["escalated_to"] == "owner"
        assert body["reasons"] == ["per_run_cap_exceeded"]
