"""An escalation leaves the owner's list once its campaign or gate is settled by any route."""

from __future__ import annotations

import pytest
from test_delegated_decisions import GateHarness, World, _finish, _terms
from test_delegation_rules import _rule

from tessera_control.delegated_decisions import DelegationRefused


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


@pytest.fixture
def gate(tmp_path):
    return GateHarness(tmp_path)


def _asked(w, **page):
    listed = w.store.list_delegation_escalations(w.env.human(), w.project, **page)
    return [item["campaign_id"] for item in listed["escalations"]]


def _escalated(w, delegation, name):
    campaign = w.campaign(cap=10, name=name)
    with pytest.raises(DelegationRefused):
        w.approve(campaign, delegation)
    return campaign


def test_an_approval_escalation_ends_with_its_campaign(w):
    small = w.create(terms=_terms(per_run=5))
    approved, cancelled, waiting = (_escalated(w, small, n) for n in ("one", "two", "three"))
    assert set(_asked(w)) == {c["id"] for c in (approved, cancelled, waiting)}
    assert w.approve(approved, w.create(terms=_terms(per_run=10)))[0] == 200
    _finish(w, cancelled, "cancelled")
    assert _asked(w) == [waiting["id"]]
    # Settled rows are left out before the page is cut, and the ledger keeps every one.
    assert _asked(w, limit=1) == [waiting["id"]]
    assert len(w.decisions(small["id"])) == 3


def test_a_lapsed_approval_asks_again_only_for_a_later_escalation(w):
    small = w.create(terms=_terms(per_run=5))
    campaign = _escalated(w, small, "one")
    assert w.approve(campaign, w.create(terms=_terms(per_run=10)))[0] == 200
    _finish(w, campaign, "paused_delegation_lapsed")
    assert _asked(w) == []  # that question was answered by the approval
    w.env.execute(
        "UPDATE campaign_approvals SET approved_at='2026-01-01T00:00:00Z' WHERE campaign_id=?",
        campaign["id"],
    )
    assert _asked(w) == [campaign["id"]]


def test_a_gate_escalation_ends_with_a_later_gate_decision(gate):
    unmapped = gate.delegation(_rule(gate.world, gate.lock, on_pass=None))
    with pytest.raises(DelegationRefused):
        gate.decide(unmapped, rule="improves")
    project = gate.world.project["id"]

    def asked():
        listed = gate.store.list_delegation_escalations(gate.world.owner, project)
        return [item["kind"] for item in listed["escalations"]]

    assert asked() == ["gate"]
    gate.decide(gate.delegation(_rule(gate.world, gate.lock)), rule="improves")
    assert asked() == []
    # A refusal after that decision asks something new, which only a later decision answers.
    with pytest.raises(DelegationRefused):
        gate.decide(gate.delegation(_rule(gate.world, gate.lock, on_pass=None)), rule="improves")
    assert asked() == ["gate"]
    gate.decide(gate.delegation(_rule(gate.world, gate.lock)), rule="improves")
    assert asked() == []
