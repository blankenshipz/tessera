"""Preview/commit for mutating agent tools over HTTP (ADR 0201); synthetic data only."""

from __future__ import annotations

import hashlib
import re
import sqlite3

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient

from tessera_control import agent_tool_preview as ap
from tessera_control.agent_tools_api import mount_note_sink
from tessera_control.api import create_app
from tessera_control.store import Store

SUBMIT = "tessera_submit_campaign"
HEX64 = re.compile(r"^[0-9a-f]{64}$")


class World:
    def __init__(self, tmp_path):
        self.env = Env(tmp_path)
        self.app = create_app(self.env.state)
        self.client = TestClient(self.app)
        self.headers = {
            "Authorization": (self.env.state / "owner.header").read_text().strip().split(": ", 1)[1]
        }
        self.project = self.env.project["id"]
        self.db = self.env.state / "tessera.sqlite3"

    def _path(self, name, verb):
        return f"/projects/{self.project}/agent-tools/{name}/{verb}"

    def preview(self, arguments, name=SUBMIT, **extra):
        return self.client.post(
            self._path(name, "preview"),
            json={"arguments": arguments, **extra},
            headers=self.headers,
        )

    def commit(self, arguments, digest, key="commit-1", name=SUBMIT, **extra):
        headers = dict(self.headers)
        if key is not None:
            headers["Idempotency-Key"] = key
        body = {"arguments": arguments, **extra}
        if digest is not None:
            body["preview_digest"] = digest
        return self.client.post(self._path(name, "commit"), json=body, headers=headers)

    def args(self, **spec_overrides):
        return {"spec": self.env.spec(**spec_overrides)}

    def rows(self, sql, *params):
        db = sqlite3.connect(self.db)
        try:
            return db.execute(sql, params).fetchall()
        finally:
            db.close()

    def set_limit(self, cents):
        db = sqlite3.connect(self.db, isolation_level=None)
        try:
            db.execute("UPDATE execution_project_limits SET monetary_limit_cents=?", (cents,))
        finally:
            db.close()

    def state_digest(self):
        """Hash of every table's rows except the preview table."""
        db = sqlite3.connect(self.db)
        try:
            tables = [
                r[0]
                for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' AND name != 'agent_tool_previews' ORDER BY name"
                )
            ]
            digest = hashlib.sha256()
            for table in tables:
                try:
                    rows = db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                except sqlite3.OperationalError:
                    rows = sorted(db.execute(f"SELECT * FROM {table}").fetchall(), key=repr)
                digest.update(repr((table, rows)).encode())
            return digest.hexdigest()
        finally:
            db.close()


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_preview_writes_only_the_preview_row(world):
    before = world.state_digest()
    response = world.preview(world.args())
    assert response.status_code == 200, response.text
    body = response.json()
    assert world.state_digest() == before
    assert len(world.rows("SELECT * FROM agent_tool_previews")) == 1
    assert HEX64.match(body["preview_digest"])
    assert body["refusal"] is None
    assert re.search(r"spec digest [0-9a-f]{64}", body["effect_summary"])
    assert body["as_of_cursor"].startswith("tc1.")
    assert body["expires_at"]
    assert world.rows("SELECT count(*) FROM campaigns") == [(0,)]


def test_commit_requires_matching_live_preview_and_key(world):
    args = world.args()
    digest = world.preview(args).json()["preview_digest"]
    missing = world.commit(args, None)
    assert missing.status_code == 409
    assert missing.json()["code"] == "preview_required" and "detail" in missing.json()
    unknown = world.commit(args, "ab" * 32)
    assert unknown.status_code == 409 and unknown.json()["code"] == "preview_required"
    changed = world.commit(world.args(budget_cap_cents=9), digest)
    assert changed.status_code == 409 and changed.json()["code"] == "preview_mismatch"
    no_key = world.commit(args, digest, key=None)
    assert no_key.json()["code"] == "invalid_request"
    assert world.rows("SELECT count(*) FROM campaigns") == [(0,)]


def test_commit_submits_once_and_replays_same_result(world):
    args = world.args()
    preview = world.preview(args).json()
    first = world.commit(args, preview["preview_digest"], key="k-one")
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["result"]["status"] == "submitted" and body["replayed"] is False
    campaign_id = body["result"]["id"]
    assert world.rows("SELECT count(*) FROM campaigns") == [(1,)]
    summary = re.search(r"spec digest ([0-9a-f]{64})", preview["effect_summary"]).group(1)
    assert body["result"]["spec_digest"] == summary
    again = world.commit(args, preview["preview_digest"], key="k-one")
    assert again.status_code == 201
    assert again.json()["replayed"] is True and again.json()["result"]["id"] == campaign_id
    assert world.rows("SELECT count(*) FROM campaigns") == [(1,)]
    # Nothing was approved by committing.
    assert world.rows("SELECT count(*) FROM campaign_approvals") == [(0,)]


def test_guardrail_lowered_between_preview_and_commit_refuses(world):
    args = world.args()
    world.set_limit(100)
    digest = world.preview(args).json()["preview_digest"]
    world.set_limit(5)
    refused = world.commit(args, digest)
    assert refused.status_code >= 400
    assert refused.json()["code"] == "budget_exceeded"
    assert world.rows("SELECT count(*) FROM campaigns") == [(0,)]


def test_preview_under_exhausted_limit_is_refused_without_digest(world):
    world.set_limit(5)
    body = world.preview(world.args()).json()
    assert body["preview_digest"] is None
    assert body["refusal"]["code"] == "budget_exceeded"
    assert world.rows("SELECT count(*) FROM agent_tool_previews") == [(0,)]


def test_invalid_spec_preview_is_a_refusal(world):
    body = world.preview({"spec": {**world.env.spec(), "stages": []}}).json()
    assert body["preview_digest"] is None and body["refusal"]["code"]


def test_expired_preview_is_refused(world):
    args = world.args()
    digest = world.preview(args).json()["preview_digest"]
    db = sqlite3.connect(world.db, isolation_level=None)
    db.execute("UPDATE agent_tool_previews SET expires_at='2000-01-01T00:00:00Z'")
    db.close()
    response = world.commit(args, digest)
    assert response.status_code == 409 and response.json()["code"] == "preview_expired"


def test_stale_effect_refuses_commit(world, monkeypatch):
    env = world.env
    owner = Store(env.state).authenticate(world.headers["Authorization"].split(" ", 1)[1])
    ctx = ap.CallContext(owner, world.project, env.state / "tessera.sqlite3")
    adapter = ap.SubmitCampaignAdapter(env.store)
    args = world.args()
    shown = ap.preview(adapter, ctx, args)
    real = adapter.evaluate

    def moved(call_ctx, arguments):
        evaluation = real(call_ctx, arguments)
        return ap.Evaluation({**evaluation.effect, "moved": True}, evaluation.summary)

    monkeypatch.setattr(adapter, "evaluate", moved)
    with pytest.raises(ap.ToolRefused) as refused:
        ap.commit(adapter, ctx, args, shown["preview_digest"], "stale-key")
    assert refused.value.code == "preview_stale"
    assert world.rows("SELECT count(*) FROM campaigns") == [(0,)]


def test_tool_guards(world):
    for name in ("tessera_approve_campaign", "tessera_get_campaign"):
        response = world.preview({"campaign_id": "x"}, name=name)
        assert response.status_code == 409, (name, response.text)
        assert response.json()["code"] in {"tool_not_allowed", "invalid_request"}
    owner_tool = world.preview({"campaign_id": "x"}, name="tessera_approve_campaign")
    assert owner_tool.json()["code"] == "tool_not_allowed"
    committed = world.commit({"campaign_id": "x"}, "ab" * 32, name="tessera_approve_campaign")
    assert committed.json()["code"] == "tool_not_allowed"
    unavailable = world.preview({"scope": "program", "text": "n"}, name="write_note")
    assert unavailable.status_code == 409 and unavailable.json()["code"] == "tool_unavailable"


class InMemorySink:
    def __init__(self):
        self.notes = []
        self.keys = {}

    def head(self, ctx, scope):
        return f"v{len([n for n in self.notes if n['scope'] == scope])}"

    def committed(self, ctx, key):
        return key in self.keys

    def append(self, ctx, note, key):
        if key not in self.keys:
            self.notes.append(note)
            self.keys[key] = {"version": f"v{len(self.notes)}", "scope": note["scope"]}
        return 201, self.keys[key]


def test_write_note_preview_commit_and_stale_after_foreign_note(world):
    sink = InMemorySink()
    mount_note_sink(world.app, sink)
    note = {"scope": "program", "text": "a finding", "cites": ["b" * 64]}
    shown = world.preview(note, name="write_note").json()
    assert shown["refusal"] is None and "after version v0" in shown["effect_summary"]
    done = world.commit(note, shown["preview_digest"], key="n1", name="write_note")
    assert done.status_code == 201, done.text
    assert done.json()["replayed"] is False and len(sink.notes) == 1
    replay = world.commit(note, shown["preview_digest"], key="n1", name="write_note")
    assert replay.json()["replayed"] is True and len(sink.notes) == 1
    second = world.preview({**note, "text": "next"}, name="write_note").json()
    sink.append(None, {"scope": "program", "text": "someone else", "cites": []}, "other")
    stale = world.commit({**note, "text": "next"}, second["preview_digest"], "n2", "write_note")
    assert stale.status_code == 409 and stale.json()["code"] == "preview_stale"
    assert len(sink.notes) == 2
    bad = world.preview({"scope": "nowhere", "text": "x"}, name="write_note").json()
    assert bad["preview_digest"] is None and bad["refusal"]["code"] == "invalid_request"


def test_registry_wrapped_refusal_keeps_ordinary_detail_and_adds_code(world):
    path = f"/projects/{world.project}/agent-tools/tessera_get_campaign/read"
    wrapped = world.client.post(
        path, json={"arguments": {"campaign_id": "campaign_missing"}}, headers=world.headers
    )
    ordinary = world.client.get("/campaigns/campaign_missing", headers=world.headers)
    assert wrapped.status_code == ordinary.status_code == 404
    assert wrapped.json()["code"] == "not_found"
    assert wrapped.json()["detail"] == ordinary.json()["detail"]
