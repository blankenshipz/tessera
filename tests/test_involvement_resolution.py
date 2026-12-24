"""The involvement level that applies, and every reason it falls back to the owner deciding."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from test_delegated_decisions import World, _expire, _terms

from tessera_control import involvement
from tessera_control.api import create_app
from tessera_control.route_access import access_table
from tessera_control.store import _connect


class Levels(World):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.env.human("person")
        self.app = create_app(self.env.state)
        self.client = TestClient(self.app, raise_server_exceptions=False)

    def get(self, who="person", **query):
        headers = {"Authorization": f"Bearer synthetic-{who}-token-" + "x" * 30}
        if who != "person":
            headers["X-Agent-Destination"] = "planner.local"
        return self.client.get(
            f"/projects/{self.project}/involvement", params=query, headers=headers
        )

    def read(self, **query):
        response = self.get(**query)
        assert response.status_code == 200, response.text
        return response.json()

    def set(self, level, kind="project", scope_id=None, revision=1):
        connection = _connect(self.env.state / "tessera.sqlite3")
        try:
            # Lets a test store a level this version does not know.
            connection.execute("PRAGMA ignore_check_constraints=ON")
            connection.execute(
                "INSERT INTO involvement_settings (setting_id, org_id, project_id, scope_kind, "
                "scope_id, level, revision, set_by, set_by_kind, reason, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex, self.env.owner["org_id"], self.project, kind,
                    scope_id or self.project, level, revision, self.env.owner["id"], "human",
                    "synthetic", "2026-01-01T00:00:00Z",
                ),
            )  # fmt: skip
        finally:
            connection.close()

    def rewrite(self, delegation, column, value):
        """Synthetic only: change a term that the record's trigger keeps fixed."""
        for row in self.env.query(
            "SELECT name FROM sqlite_master WHERE type='trigger' "
            "AND tbl_name='approval_delegations'"
        ):
            self.env.execute(f"DROP TRIGGER {row['name']}")
        self.env.execute(
            f"UPDATE approval_delegations SET {column}=? WHERE id=?", value, delegation["id"]
        )


@pytest.fixture
def w(tmp_path):
    return Levels(tmp_path)


def _levels(found):
    return found["configured_level"], found["effective_level"], found["downgrades"]


def test_unset_follows_whether_a_delegation_is_usable(w):
    assert _levels(w.read()) == (None, "hands_on", [])
    delegation = w.create()
    found = w.read()
    assert _levels(found) == (None, "escalation", [])
    assert found["set_by_scope"] is None and found["delegation"]["usable"] is True
    w.revoke(delegation)
    assert _levels(w.read()) == (None, "hands_on", [])


def test_the_lowest_scope_that_is_set_wins(w):
    w.create()
    campaign = w.campaign()["id"]
    w.set("autonomous")
    assert _levels(w.read(campaign_id=campaign, agent="chem")) == ("autonomous", "autonomous", [])
    w.set("escalation", "campaign", campaign)
    found = w.read(campaign_id=campaign, agent="chem")
    assert _levels(found) == ("escalation", "escalation", [])
    assert found["set_by_scope"] == {
        "scope_kind": "campaign", "scope_id": campaign, "revision": 1,
    }  # fmt: skip
    w.set("hands_on", "agent", "chem")
    found = w.read(campaign_id=campaign, agent="chem")
    assert _levels(found) == ("hands_on", "hands_on", [])
    assert found["set_by_scope"]["scope_kind"] == "agent"
    assert w.read(agent="other")["effective_level"] == "autonomous"
    assert w.read()["effective_level"] == "autonomous"


def test_a_narrower_scope_cannot_raise_the_projects_level(w):
    w.create()
    w.set("hands_on")
    w.set("autonomous", "agent", "chem")
    assert w.read(agent="chem")["effective_level"] == "hands_on"


def test_the_newest_revision_of_a_scope_applies(w):
    w.create()
    w.set("autonomous", revision=2)
    w.set("hands_on", revision=1)
    found = w.read()
    assert found["effective_level"] == "autonomous" and found["set_by_scope"]["revision"] == 2
    (scope,) = found["scopes"]
    assert (scope["set_by"], scope["set_by_kind"]) == (w.env.owner["id"], "human")


@pytest.mark.parametrize("level", ["escalation", "autonomous"])
@pytest.mark.parametrize("how", ["never", "revoked", "expired"])
def test_without_a_valid_delegation_the_owner_decides(w, level, how):
    w.set(level)
    if how == "revoked":
        w.revoke(w.create())
    elif how == "expired":
        _expire(w, w.create())
    assert _levels(w.read()) == (level, "hands_on", ["no_valid_delegation"])


def test_a_changed_signer_credential_lowers_the_level(w):
    delegation = w.create()
    w.set("autonomous")
    w.rewrite(delegation, "created_credential_id", w.env.owner["credential_id"])
    assert _levels(w.read()) == ("autonomous", "hands_on", ["creator_credential_changed"])


@pytest.mark.parametrize("limit", ["ceiling", "count"])
def test_a_reached_limit_lowers_the_level(w, limit):
    terms = _terms(ceiling=10, per_run=10) if limit == "ceiling" else _terms()
    delegation = w.create(terms={**terms, "max_approvals": 1 if limit == "count" else 5})
    w.set("escalation")
    assert w.read()["effective_level"] == "escalation"
    assert w.approve(w.campaign(cap=10), delegation)[0] == 200
    assert _levels(w.read()) == ("escalation", "hands_on", ["delegation_budget_reached"])
    w.create()  # another usable delegation is enough
    assert _levels(w.read()) == ("escalation", "escalation", [])


def test_an_unknown_level_means_the_owner_decides(w):
    w.create()
    w.set("autonomous")
    w.set("fully_automatic", "agent", "chem")
    found = w.read(agent="chem")
    assert _levels(found) == (None, "hands_on", ["involvement_unknown"])
    assert w.read()["effective_level"] == "autonomous"


def test_an_unreadable_delegation_means_the_owner_decides(w):
    delegation = w.create()
    w.rewrite(delegation, "terms_json", "not json")
    assert _levels(w.read()) == (None, "hands_on", ["involvement_unknown"])
    w.set("autonomous")
    assert _levels(w.read()) == ("autonomous", "hands_on", ["involvement_unknown"])


def test_unreadable_settings_mean_the_owner_decides(w):
    w.create()
    w.env.execute("DROP TABLE involvement_settings")
    assert _levels(w.read()) == (None, "hands_on", ["involvement_unknown"])


def test_only_the_owner_reads_it(w):
    w.env.agent(["campaign:read"], "reader")
    assert w.get("reader").status_code == 403
    token = w.env.other_org_human()["token"]
    other = w.client.get(
        f"/projects/{w.project}/involvement", headers={"Authorization": f"Bearer {token}"}
    )
    assert other.status_code == 404
    assert w.get(campaign_id="campaign_missing").status_code == 404


def test_nothing_sets_a_level(w):
    routes = [key for key in access_table(w.app) if "involvement" in key[1]]
    assert routes == [("GET", "/projects/{project_id}/involvement")]
    assert set(involvement.__all__) == {"LEVELS", "read_involvement", "resolve_involvement"}
    path = f"/projects/{w.project}/involvement"
    headers = {
        "Authorization": "Bearer synthetic-person-token-" + "x" * 30,
        "Idempotency-Key": "k",
    }
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        sent = w.client.request(method, path, headers=headers, json={"level": "autonomous"})
        assert sent.status_code == 405, method
    assert w.env.query("SELECT * FROM involvement_settings") == []
