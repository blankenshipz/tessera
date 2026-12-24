"""Shared synthetic setup for the owner inbox tests: the real app, one owner session, one host."""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime, timedelta

from campaign_fixture import Env
from fastapi.testclient import TestClient

from tessera_control import campaign_stuck
from tessera_control.api import create_app
from tessera_control.store import _connected

AGENT = "chem-researcher"
STAMP = "2026-01-01T00:00:00Z"


def ahead(hours: float = 2) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


class InboxClient:
    """The inbox as one principal's ``headers`` see it, for any test app."""

    def __init__(self, client, headers):
        self.client, self.headers = client, headers

    def call(self, method, path, body=None, *, headers=None, key=None):
        sent = {**(headers or self.headers), "Idempotency-Key": key or secrets.token_hex(8)}
        return self.client.request(method, path, headers=sent, json=body)

    def post(self, path, body, **options):
        response = self.call("POST", path, body, **options)
        assert response.status_code in (200, 201), response.text
        return response.json()

    def listed(self, path="/inbox", **filters):
        response = self.client.get(path, params=filters, headers=self.headers)
        assert response.status_code == 200, response.text
        return response.json()

    def items(self, kind=None, **filters):
        return self.listed(**({"kind": kind} if kind else {}), **filters)["items"]

    def one(self, kind):
        (item,) = self.items(kind)
        return item

    def decide(self, item, action, *, key=None, headers=None, **over):
        body = {
            "action": action,
            "subject_digest": item["subject_digest"],
            "expected_revision": item["revision"],
            **over,
        }
        path = f"/inbox/{item['item_id']}/decide"
        return self.call("POST", path, body, key=key, headers=headers)


class InboxWorld(InboxClient):
    def __init__(self, tmp_path):
        self.env = Env(tmp_path)
        self.env.execute("UPDATE execution_project_limits SET max_concurrency=6")
        self.env.agent(["loop:pause"], "host")
        self.env.human("person")
        self.app = create_app(self.env.state)
        super().__init__(TestClient(self.app, raise_server_exceptions=False), self.bearer("person"))
        self.host = {**self.bearer("host"), "X-Agent-Destination": "planner.local"}
        self.project = self.env.project["id"]
        self.base = f"/projects/{self.project}"

    @staticmethod
    def bearer(name):
        return {"Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30}

    def campaign(self, name="synthetic campaign", cap=10):
        return self.env.submit(spec=self.env.spec(name=name, budget_cap_cents=cap))

    def report(self, *runs):
        body = {"status": {"state": "running", "open_runs": list(runs)}}
        self.post(f"{self.base}/agents/{AGENT}/reports", body, headers=self.host)

    def ask(self, run_id="r-1", question_id="q1"):
        body = {"question_id": question_id, "question": "Which seed?"}
        self.post(f"{self.base}/agent-runs/{run_id}/questions", body, headers=self.host)

    def request(self, name="one", headers=None, **over):
        body = {
            "subject_kind": "note",
            "subject_id": name,
            "subject_digest": "digest-" + name,
            "title": name,
            "question": "Proceed?",
            "risk": "low",
            **over,
        }
        return self.post(f"{self.base}/owner-decision-requests", body, headers=headers)

    def direction(self, name="one"):
        body = {
            "project_id": self.project,
            "kind": "direction",
            "scope": {"choice": name},
            "expires_at": ahead(),
        }
        return self.post("/interaction/decisions", body)

    def stuck(self, campaign):
        self.env.execute(
            "INSERT INTO campaign_stuck_findings (id, org_id, project_id, campaign_id, code, "
            "subject, suggested_action, status, occurrences, first_seen_at, last_seen_at, "
            "evidence_json, receipt_sha256) SELECT 'finding_' || id, org_id, project_id, id, "
            "'no_progress', 's1', 'look at the stage', 'open', 1, ?, ?, '{}', ? "
            "FROM campaigns WHERE id=?",
            STAMP, STAMP, "0" * 64, campaign["id"],
        )  # fmt: skip

    def scan(self, campaign, *codes):
        """One real detection pass that finds exactly these problems on the campaign."""
        planned = [
            {
                "id": campaign_stuck.finding_id(campaign["id"], code, "s1"),
                "campaign_id": campaign["id"],
                "stage_key": None,
                "code": code,
                "subject": "s1",
                "suggested_action": f"look at {code}",
                "evidence": {},
            }
            for code in codes
        ]
        owner = self.env.owner
        with _connected(self.env.state / "tessera.sqlite3") as connection:
            campaign_stuck.scan_project(
                connection,
                owner["org_id"],
                self.project,
                datetime.now(UTC),
                lambda _campaign_id: owner["id"],
                planned=planned,
            )

    def head(self):
        return self.env.query("SELECT COALESCE(MAX(cursor), 0) FROM events")[0][0]

    def events_after(self, cursor):
        """What was recorded, without the ids and digests that differ between two records."""
        rows = self.env.query(
            "SELECT event_type, actor_principal_id, payload_json FROM events WHERE cursor>? "
            "ORDER BY cursor",
            cursor,
        )
        found = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            found.append(
                (
                    row["event_type"],
                    row["actor_principal_id"],
                    sorted(payload),
                    payload.get("decision_class"),
                )
            )
        return found


__all__ = ["AGENT", "InboxClient", "InboxWorld", "ahead"]
