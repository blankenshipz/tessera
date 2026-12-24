"""The owner alerts of the operator health view: when each stands, clears, and what it carries."""

from __future__ import annotations

import dataclasses
import json

import pytest
from owner_inbox_world import AGENT, InboxWorld, ahead
from test_approval_delegations import Del, later

from tessera_control import owner_alerts, owner_inbox
from tessera_control.alert_delivery import current_alerts
from tessera_control.observability import OperatorObservabilityStore

CODES = {
    "owner_decision_waiting",
    "owner_decision_overdue",
    "agent_unhealthy",
    "delegation_expiring",
}


def standing(env, code=None):
    health = OperatorObservabilityStore(env.state).health(env.owner)
    current_alerts(health)  # the delivery job can read the whole list
    return [
        alert
        for alert in health["alerts"]
        if (alert["code"] in CODES if code is None else alert["code"] == code)
    ]


@pytest.fixture
def w(tmp_path):
    return InboxWorld(tmp_path)


def test_waiting_stands_while_an_item_is_open_and_clears_when_it_settles(w):
    assert standing(w.env, "owner_decision_waiting") == []
    w.request("one")
    w.request("two")
    assert standing(w.env, "owner_decision_waiting") == [
        {
            "code": "owner_decision_waiting",
            "severity": "warning",
            "subject": w.project,
            "count": 2,
            "path": f"/projects/{w.project}/inbox",
        }
    ]
    for item in w.items("decision_request"):
        assert w.decide(item, "reject").status_code == 200
    assert standing(w.env) == []


def test_overdue_outlasts_a_snooze_and_clears_when_the_item_settles(w):
    made = w.request("late", deadline=ahead())
    assert standing(w.env, "owner_decision_overdue") == []
    w.env.execute("UPDATE owner_decision_requests SET deadline='2026-01-01T00:00:00Z'")
    (alert,) = standing(w.env, "owner_decision_overdue")
    assert (alert["subject"], alert["count"]) == (w.project, 1)

    w.post(f"/inbox/{made['item_id']}/snooze", {"snoozed_until": ahead()})
    assert [alert["code"] for alert in standing(w.env)] == ["owner_decision_overdue"]

    (item,) = w.items("decision_request", include_snoozed=True)
    assert w.decide(item, "approve").status_code == 200
    assert standing(w.env) == []


def test_a_silent_host_is_one_alert_however_often_health_is_read(w, monkeypatch):
    w.report()
    assert standing(w.env) == []
    monkeypatch.setattr(owner_alerts, "STALE_SECONDS", -1)  # every report is now too old
    first = standing(w.env)
    assert first == [
        {
            "code": "agent_unhealthy",
            "severity": "warning",
            "subject": f"{w.project}/{AGENT}",
            "reason": "host_silent",
            "path": f"/projects/{w.project}/inbox",
        }
    ]
    assert standing(w.env) == first and standing(w.env) == first
    released = {"host_principal_id": None, "reason": "retired"}
    w.post(f"{w.base}/agents/{AGENT}/host", released)
    assert standing(w.env) == []


def test_a_parked_or_failing_agent_stands_until_a_healthy_report(w):
    path = f"{w.base}/agents/{AGENT}/reports"
    status = {"status": {"state": "idle", "open_runs": []}}
    for code, reason in (("parked_provider", "parked"), ("tick_failed", "tick_failed")):
        w.post(path, {**status, "code": code}, headers=w.host)
        (alert,) = standing(w.env)
        assert (alert["code"], alert["reason"]) == ("agent_unhealthy", reason)
    w.post(path, status, headers=w.host)
    assert standing(w.env) == []


def test_a_delegation_is_announced_only_near_its_end(tmp_path):
    dele = Del(tmp_path)
    dele.create(expires_at=later(10))
    soon = dele.create(expires_at=later(1))
    (alert,) = standing(dele.env, "delegation_expiring")
    assert alert["subject"] == soon["id"]


def test_no_alert_repeats_what_an_agent_wrote(w):
    run = "zebra-run"
    w.report(run)
    w.ask(run, "zebra-question")
    w.request("zebra-subject", headers=w.host, question="zebra asks?", cost_cents=98765)
    unknown = {"status": {"state": "zebra"}, "code": "parked_zebra"}
    w.post(f"{w.base}/agents/{AGENT}/reports", unknown, headers=w.host)
    alerts = standing(w.env)
    assert {alert["code"] for alert in alerts} == {"owner_decision_waiting", "agent_unhealthy"}
    text = json.dumps(alerts)
    assert "zebra" not in text and "98765" not in text and "Which seed?" not in text
    allowed = {"code", "severity", "subject", "count", "reason", "path"}
    assert all(set(alert) <= allowed for alert in alerts)


def unavailable(name):
    return {
        "code": "owner_inbox_unavailable",
        "severity": "warning",
        "subject": name,
        "path": "/inbox",
    }


def test_a_source_that_cannot_be_read_is_an_alert_until_it_works_again(w, monkeypatch):
    w.campaign()
    w.request()

    def fail(query, ident):
        raise RuntimeError("private detail")

    broken = tuple(
        dataclasses.replace(source, find=fail) if source.name == "campaigns" else source
        for source in owner_inbox.SOURCES
    )
    assert unavailable("campaigns") not in standing(w.env, "owner_inbox_unavailable")
    with monkeypatch.context() as patched:
        patched.setattr(owner_inbox, "SOURCES", broken)
        found = standing(w.env, "owner_inbox_unavailable")
        assert found.count(unavailable("campaigns")) == 1
        assert "private detail" not in json.dumps(found)
        (waiting,) = standing(w.env, "owner_decision_waiting")
        assert waiting["count"] == 1  # the other sources still count
    assert unavailable("campaigns") not in standing(w.env, "owner_inbox_unavailable")


def test_a_failing_check_hides_neither_health_nor_the_other_alerts(w, monkeypatch):
    w.request()
    w.post(
        f"{w.base}/agents/{AGENT}/reports",
        {"status": {"state": "idle"}, "code": "parked_provider"},
        headers=w.host,
    )

    def broken(*args, **kwargs):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(owner_inbox, "list_inbox", broken)
    assert [alert["code"] for alert in standing(w.env)] == ["agent_unhealthy"]
    assert standing(w.env, "owner_inbox_unavailable") == [unavailable("inbox")]
    monkeypatch.setattr(owner_alerts, "_agent_alerts", broken)
    assert standing(w.env) == []
    assert standing(w.env, "owner_inbox_unavailable") == [
        unavailable("inbox"),
        unavailable("agents"),
    ]
    monkeypatch.setattr(owner_alerts, "alerts", broken)
    assert standing(w.env) == []
