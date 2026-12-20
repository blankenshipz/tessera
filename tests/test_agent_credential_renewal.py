"""ADR 0337: the owner renews a host-bound agent credential in place.

Only an agent credential whose principal the owner bound to a live agent's name (ADR 0256) is
renewable, through the owner-only ``POST /credentials/{id}/renew``: same principal, credential
and token, at most 24 hours ahead, never past seven days after issue, never a revoked or expired
one. The renewed principal keeps operating the campaigns it submitted before the renewal.

Real control store and API, synthetic tokens; no network, no provider.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from campaign_runner_harness import World, stage_spec
from fastapi.testclient import TestClient

from tessera_control import agent_talk
from tessera_control.agent_talk_cli import run as run_agent_cli
from tessera_control.api import create_app
from tessera_control.store import AGENT_HOST_BOUND_EVENT, MAX_WORKER_CREDENTIAL_LIFETIME, Store

ACTIONS = ["loop:pause", "campaign:submit", "campaign:read", "campaign:cancel", "campaign:logs"]
AGENT = "chem-researcher"
DEST = {"X-Agent-Destination": "planner.local"}


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _token(name: str) -> str:
    return f"synthetic-{name}-token-" + "x" * 30


class Host:
    """A project, an agent-host credential that submitted (and had approved) one campaign."""

    def __init__(self, tmp_path):
        self.world = World(tmp_path)
        self.env = self.world.env
        self.agent = self.env.agent(ACTIONS, "host")
        spec = self.env.spec()
        spec["stages"] = [stage_spec(self.env, "a")]
        self.campaign = self.env.approve(self.env.submit(self.agent, spec))
        self.cid = self.campaign["id"]
        self.client = TestClient(create_app(self.env.state), raise_server_exceptions=False)
        header = (self.env.state / "owner.header").read_text().strip()
        self.owner = {"Authorization": header.split(": ", 1)[1]}
        self.base = f"/projects/{self.env.project['id']}"
        self.n = 0

    def post(self, path, headers, body):
        self.n += 1
        return self.client.post(
            path, headers={**headers, "Idempotency-Key": f"k-{self.n}"}, json=body
        )

    def bind(self, principal_id, agent=AGENT):
        body = {"host_principal_id": principal_id, "reason": "bind"}
        response = self.post(f"{self.base}/agents/{agent}/host", self.owner, body)
        assert response.status_code == 201, response.text

    def renew(self, credential_id, hours=24.0, headers=None):
        expires = datetime.now(UTC) + timedelta(hours=hours)
        return self.post(
            f"/credentials/{credential_id}/renew",
            self.owner if headers is None else headers,
            {"expires_at": expires.isoformat()},
        )

    def agent_headers(self, name="host"):
        return {"Authorization": f"Bearer {_token(name)}", **DEST}

    def revision(self):
        return self.world.row("SELECT revision FROM campaigns WHERE id=?", self.cid)["revision"]

    def op(self, verb, reason="three heartbeat give-ups in ten minutes"):
        body = {"expected_revision": self.revision(), "reason": reason}
        return self.post(f"/campaigns/{self.cid}/{verb}", self.agent_headers(), body)

    def rows(self, sql, *args):
        return self.env.query(sql, *args)


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def test_the_binding_event_is_the_agent_talk_one():
    assert AGENT_HOST_BOUND_EVENT == agent_talk.HOST_EVENT


def test_a_bound_host_renews_in_place_and_keeps_its_own_campaigns(host):
    credential_id = host.agent["credential_id"]
    # A day-old credential near its 24-hour end: without renewal it is about to lapse, and a
    # re-enrolled principal would no longer own the campaign it submitted.
    issued = datetime.now(UTC) - timedelta(hours=23)
    host.env.execute(
        "UPDATE credentials SET created_at=?, expires_at=? WHERE id=?",
        _stamp(issued),
        _stamp(issued + timedelta(hours=24)),
        credential_id,
    )
    before = Store(host.env.state).authenticate(_token("host"))
    host.bind(host.agent["id"])

    response = host.renew(credential_id, hours=24)
    assert response.status_code == 200, response.text
    renewed = response.json()
    assert renewed["credential_id"] == credential_id
    assert renewed["principal_id"] == host.agent["id"]
    assert renewed["kind"] == "agent"
    new_expiry = datetime.fromisoformat(renewed["expires_at"].replace("Z", "+00:00"))
    assert new_expiry > datetime.fromisoformat(before["expires_at"].replace("Z", "+00:00"))
    assert new_expiry <= datetime.now(UTC) + timedelta(hours=24)
    # Past issue + 24 h, the same token still authenticates as the same principal: the
    # renewal record moves the 24-hour window's start.
    assert new_expiry > issued + timedelta(hours=24)
    after = Store(host.env.state).authenticate(_token("host"))
    assert (after["id"], after["credential_id"]) == (before["id"], before["credential_id"])
    assert after["expires_at"] == renewed["expires_at"]

    # Audited: one renewal record and one event, ids and expiry only.
    records = host.rows(
        "SELECT expires_at, renewed_by FROM worker_credential_renewals WHERE credential_id=?",
        credential_id,
    )
    assert [(r["expires_at"], r["renewed_by"]) for r in records] == [
        (renewed["expires_at"], host.rows("SELECT id FROM principals WHERE role='human'")[0][0])
    ]
    events = _renewal_audit(host)
    assert events == [
        {"credential_id": credential_id, "expires_at": renewed["expires_at"], "kind": "agent"}
    ]
    assert _token("host") not in json.dumps(events)

    # Own-campaign operations on the campaign submitted before the renewal still pass _own().
    facts = host.client.get(f"/campaigns/{host.cid}/watch-facts", headers=host.agent_headers())
    assert facts.status_code == 200, facts.text
    paused = host.op("pause")
    assert paused.status_code == 200, paused.text
    host.env.execute(
        "UPDATE events SET created_at=? WHERE event_type='campaign.paused'",
        _stamp(datetime.now(UTC) - timedelta(seconds=301)),
    )
    resumed = host.op("resume")
    assert resumed.status_code == 200, resumed.text
    cancelled = host.op("cancel")
    assert cancelled.status_code == 200, cancelled.text
    assert {e["actor_principal_id"] for e in _campaign_events(host)} == {host.agent["id"]}

    # The contrast ADR 0337 removes: a re-enrolled principal does not own that campaign.
    other = host.env.agent(ACTIONS, "reenrolled")
    host.bind(other["id"])
    refused = host.client.get(
        f"/campaigns/{host.cid}/watch-facts", headers=host.agent_headers("reenrolled")
    )
    assert refused.status_code in (403, 404)


def _renewal_audit(host):
    """The operator audit records of renewals (the same table a worker renewal writes)."""
    rows = host.rows(
        "SELECT decision, payload_json FROM operator_audit_events "
        "WHERE event_type='credential.renewed' ORDER BY cursor"
    )
    assert {r["decision"] for r in rows} <= {"allowed"}
    return [json.loads(r["payload_json"]) for r in rows]


def _campaign_events(host):
    rows = host.rows(
        "SELECT actor_principal_id FROM events WHERE event_type IN "
        "('campaign.paused','campaign.resumed','campaign.cancel_requested') "
        "AND json_extract(payload_json,'$.campaign_id')=?",
        host.cid,
    )
    assert len(rows) == 3
    return [dict(r) for r in rows]


def test_an_unbound_agent_credential_is_refused(host):
    credential_id = host.agent["credential_id"]
    # Never bound (even after reporting for a name: holding by first report is not a binding).
    host.post(
        f"{host.base}/agents/{AGENT}/reports",
        host.agent_headers(),
        {"status": {"state": "idle", "inbox_cursor": 0, "open_runs": []}, "log": [],
         "proposals": []},
    )  # fmt: skip
    assert host.renew(credential_id).status_code == 403
    # Bound, then released by the owner.
    host.bind(host.agent["id"])
    host.bind(None)
    assert host.renew(credential_id).status_code == 403
    # The name rebound to another principal.
    host.bind(host.agent["id"])
    host.bind(host.env.agent(ACTIONS, "other")["id"])
    assert host.renew(credential_id).status_code == 403
    # Bound in its own project again: renewable.
    host.bind(host.agent["id"])
    assert host.renew(credential_id).status_code == 200
    assert len(host.rows("SELECT 1 FROM worker_credential_renewals")) == 1
    assert len(_renewal_audit(host)) == 1


def test_a_revoked_or_expired_agent_credential_is_never_revived(host):
    credential_id = host.agent["credential_id"]
    host.bind(host.agent["id"])
    host.env.execute(
        "UPDATE credentials SET expires_at=? WHERE id=?",
        _stamp(datetime.now(UTC) - timedelta(seconds=1)),
        credential_id,
    )
    assert host.renew(credential_id).status_code == 403
    host.env.execute(
        "UPDATE credentials SET expires_at=? WHERE id=?",
        _stamp(datetime.now(UTC) + timedelta(hours=1)),
        credential_id,
    )
    revoked = host.post(f"/credentials/{credential_id}/revoke", host.owner, None)
    assert revoked.status_code == 200, revoked.text
    assert host.renew(credential_id).status_code == 403
    assert host.rows("SELECT 1 FROM worker_credential_renewals") == []


def test_more_than_24_hours_or_past_seven_days_is_refused(host):
    credential_id = host.agent["credential_id"]
    host.bind(host.agent["id"])
    assert host.renew(credential_id, hours=24.5).status_code == 409
    assert host.renew(credential_id, hours=-1).status_code == 409
    assert host.renew(credential_id, hours=0.5).status_code == 409  # must extend expiry
    # not_after: issue + seven days, whoever renews.
    now = datetime.now(UTC)
    issued = now - MAX_WORKER_CREDENTIAL_LIFETIME + timedelta(hours=12)
    current = _stamp(now + timedelta(hours=6))
    host.env.execute(
        "UPDATE credentials SET created_at=?, expires_at=? WHERE id=?",
        _stamp(issued),
        current,
        credential_id,
    )
    # A recorded earlier renewal, as six days of renewals would have left it.
    host.env.execute(
        "INSERT INTO worker_credential_renewals VALUES (?,?,?,?,?)",
        "renewal_seed",
        credential_id,
        _stamp(now - timedelta(hours=18)),
        current,
        host.agent["id"],
    )
    assert Store(host.env.state).authenticate(_token("host"))["id"] == host.agent["id"]
    refused = host.renew(credential_id, hours=24)
    assert refused.status_code == 409
    assert "seven days" in refused.text
    assert host.renew(credential_id, hours=11).status_code == 200
    assert len(_renewal_audit(host)) == 1


def test_an_agent_credential_cannot_renew_itself(host):
    credential_id = host.agent["credential_id"]
    host.bind(host.agent["id"])
    response = host.renew(credential_id, headers=host.agent_headers())
    assert response.status_code == 403
    assert response.json()["code"] == "owner_route_denied"
    assert host.rows("SELECT 1 FROM worker_credential_renewals") == []


def test_people_and_the_owner_are_never_renewed_here(host):
    person = host.env.human("person")
    host.bind(host.agent["id"])
    assert host.renew(person["credential_id"]).status_code == 404
    owner = Store(host.env.state).authenticate(host.owner["Authorization"].split(" ", 1)[1])
    assert host.renew(owner["credential_id"]).status_code == 404
    # A person (not the root owner) cannot renew the agent either.
    bearer = {"Authorization": f"Bearer {_token('person')}"}
    assert host.renew(host.agent["credential_id"], headers=bearer).status_code == 403


def test_the_renew_host_command_renews_the_bound_credential_and_prints_no_token(host):
    def factory(_identity):
        def transport(method, path, body=None, key=None):
            headers = {**host.owner, **({"Idempotency-Key": key} if key else {})}
            response = host.client.request(method, path, headers=headers, json=body)
            return response.status_code, response.json()

        return transport

    arguments = argparse.Namespace(
        agent_action="renew-host",
        agent=AGENT,
        project_id=host.env.project["id"],
        hours=24.0,
        idempotency_key=None,
        automation_label="tessera-renew-agents",
        delegation_ref=None,
    )
    printed: list[str] = []
    assert run_agent_cli(arguments, transport_factory=factory, out=printed.append) == 1
    host.bind(host.agent["id"])
    assert run_agent_cli(arguments, transport_factory=factory, out=printed.append) == 0
    answer = json.loads(printed[-1])
    assert answer["credential_id"] == host.agent["credential_id"]
    assert answer["principal_id"] == host.agent["id"]
    assert set(answer) == {"agent", "principal_id", "credential_id", "expires_at"}
    assert _token("host") not in printed[-1]
    with sqlite3.connect(host.env.state / "tessera.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM worker_credential_renewals").fetchone()[0] == 1
    arguments.hours = 25.0
    assert run_agent_cli(arguments, transport_factory=factory, out=printed.append) == 1
