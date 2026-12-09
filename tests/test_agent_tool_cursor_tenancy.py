"""as_of_cursor isolation (ADR 0201): the store clock is per organization and research rows are
keyed per project, so one tenant's writes never move, reveal or invalidate another's cursor."""

from __future__ import annotations

import sqlite3

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from test_agent_authority import prepared  # noqa: F401
from test_agent_results_summary import world as research_fixture  # noqa: F401

from tessera_control.api import create_app

OTHER_ORG = "org_other_agents"
OTHER_PROJECT = "project_other_org"


def _db(path):
    return sqlite3.connect(path, isolation_level=None)


def _clone(db, table, match, overrides):
    """Insert a copy of one ``table`` row (``match`` = ``(column, value)``) with ``overrides``."""
    columns = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
    row = db.execute(f"SELECT * FROM {table} WHERE {match[0]} = ?", (match[1],)).fetchone()
    assert row is not None, table
    values = [overrides.get(column, row[index]) for index, column in enumerate(columns)]
    db.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
        values,
    )


def _resources(db):
    return set(db.execute("SELECT org_id, resource FROM agent_state_versions").fetchall())


class CampaignWorld:
    def __init__(self, tmp_path):
        self.env = Env(tmp_path)
        self.client = TestClient(create_app(self.env.state))
        self.headers = {
            "Authorization": (self.env.state / "owner.header").read_text().strip().split(": ", 1)[1]
        }
        self.project = self.env.project["id"]
        self.path = self.env.state / "tessera.sqlite3"
        self.org = self.env.owner["org_id"]

    def get_campaign(self, campaign_id, cursor=None):
        body = {"arguments": {"campaign_id": campaign_id}}
        if cursor is not None:
            body["as_of_cursor"] = cursor
        return self.client.post(
            f"/projects/{self.project}/agent-tools/tessera_get_campaign/read",
            json=body,
            headers=self.headers,
        )

    def other_tenant_campaign_writes(self, campaign_id):
        """Another organization's campaign rows appear and change (synthetic copies)."""
        self.env._other_org_owner()
        db = _db(self.path)
        try:
            _clone(
                db,
                "campaigns",
                ("id", campaign_id),
                {"id": "campaign_other_org", "org_id": OTHER_ORG, "project_id": OTHER_PROJECT},
            )
            for _ in range(3):
                db.execute("UPDATE campaigns SET status = status WHERE id = 'campaign_other_org'")
            db.execute(
                "INSERT INTO events (org_id, project_id, event_type, resource_revision, "
                "actor_principal_id, created_at, payload_json) SELECT ?, ?, event_type, "
                "resource_revision, 'principal_other_org_owner', created_at, "
                "json_set(payload_json, '$.campaign_id', 'campaign_other_org') "
                "FROM events WHERE json_extract(payload_json, '$.campaign_id') = ? LIMIT 1",
                (OTHER_ORG, OTHER_PROJECT, campaign_id),
            )
        finally:
            db.close()


@pytest.fixture
def campaigns(tmp_path):
    return CampaignWorld(tmp_path)


def test_another_tenants_writes_do_not_move_or_invalidate_a_cursor(campaigns):
    campaign = campaigns.env.submit()
    first = campaigns.get_campaign(campaign["id"])
    assert first.status_code == 200, first.text
    cursor = first.json()["as_of_cursor"]
    db = _db(campaigns.path)
    try:
        heads = dict(db.execute("SELECT org_id, seq FROM agent_state_clocks").fetchall())
    finally:
        db.close()
    assert cursor == f"tc1.{heads[campaigns.org]}"
    campaigns.other_tenant_campaign_writes(campaign["id"])
    db = _db(campaigns.path)
    try:
        after = dict(db.execute("SELECT org_id, seq FROM agent_state_clocks").fetchall())
        resources = _resources(db)
    finally:
        db.close()
    assert after[campaigns.org] == heads[campaigns.org]  # this tenant's clock did not move
    assert after[OTHER_ORG] >= 4  # the other tenant's own clock did
    assert (OTHER_ORG, "campaign:campaign_other_org") in resources
    assert not any(org == campaigns.org and "other" in res for org, res in resources)
    again = campaigns.get_campaign(campaign["id"])
    assert again.json()["as_of_cursor"] == cursor  # the echo reveals nothing of the other tenant
    pinned = campaigns.get_campaign(campaign["id"], cursor)
    assert pinned.status_code == 200, pinned.text
    assert pinned.json()["output"] == first.json()["output"]


def test_a_cursor_ahead_of_ones_own_clock_is_refused_even_if_another_clock_is_there(campaigns):
    campaign = campaigns.env.submit()
    own = int(campaigns.get_campaign(campaign["id"]).json()["as_of_cursor"][4:])
    campaigns.other_tenant_campaign_writes(campaign["id"])
    db = _db(campaigns.path)
    try:
        for _ in range(own + 5):
            db.execute("UPDATE campaigns SET status = status WHERE id = 'campaign_other_org'")
        other = db.execute(
            "SELECT seq FROM agent_state_clocks WHERE org_id = ?", (OTHER_ORG,)
        ).fetchone()[0]
    finally:
        db.close()
    assert other > own
    refused = campaigns.get_campaign(campaign["id"], f"tc1.{other}")
    assert refused.status_code == 409 and refused.json()["code"] == "cursor_unavailable"


def test_a_campaign_child_row_is_keyed_to_its_campaign_and_org(campaigns):
    campaign = campaigns.env.submit()
    db = _db(campaigns.path)
    try:
        db.execute(
            "UPDATE campaign_stages SET stage_key = stage_key WHERE campaign_id = ?",
            (campaign["id"],),
        )
        resources = _resources(db)
    finally:
        db.close()
    assert (campaigns.org, f"campaign:{campaign['id']}") in resources
    assert not any(resource.endswith(":*") for _, resource in resources)


# -- research rows: keyed per project ----------------------------------------------------------


@pytest.fixture
def research(research_fixture):  # noqa: F811
    client, owner, project, experiment, _, _, state = research_fixture
    return client, owner, project, experiment, state / "tessera.sqlite3"


def _experiment_read(client, owner, project, experiment, cursor=None):
    body = {"arguments": {"experiment_id": experiment}}
    if cursor is not None:
        body["as_of_cursor"] = cursor
    return client.post(
        f"/projects/{project}/agent-tools/tessera_experiment_results/read", json=body, headers=owner
    )


def test_every_research_write_in_the_fixture_derived_its_project(research):
    _, _, project, _, path = research
    db = _db(path)
    try:
        resources = _resources(db)
    finally:
        db.close()
    assert any(resource == f"research:{project}" for _, resource in resources)
    assert not any(resource.endswith(":*") for _, resource in resources), resources


def test_research_writes_of_another_project_or_tenant_keep_a_cursor(research):
    client, owner, project, experiment, path = research
    first = _experiment_read(client, owner, project, experiment)
    assert first.status_code == 200, first.text
    cursor = first.json()["as_of_cursor"]
    db = _db(path)
    try:
        org = db.execute("SELECT org_id FROM projects WHERE id = ?", (project,)).fetchone()[0]
        stamp = "2026-01-01T00:00:00Z"
        db.execute(
            "INSERT INTO organizations (id, name, created_at) VALUES (?, 'Other tenant', ?)",
            (OTHER_ORG, stamp),
        )
        for project_id, owner_org in (("project_same_org", org), (OTHER_PROJECT, OTHER_ORG)):
            db.execute(
                "INSERT INTO projects (id, org_id, name, created_at) VALUES (?, ?, ?, ?)",
                (project_id, owner_org, project_id, stamp),
            )
            _clone(
                db,
                "research_experiments",
                ("id", experiment),
                {"id": f"experiment_{project_id}", "project_id": project_id},
            )
            _clone(
                db,
                "research_experiment_designs",
                ("experiment_id", experiment),
                {"experiment_id": f"experiment_{project_id}"},
            )
        resources = _resources(db)
    finally:
        db.close()
    assert (org, "research:project_same_org") in resources
    assert (OTHER_ORG, f"research:{OTHER_PROJECT}") in resources
    again = _experiment_read(client, owner, project, experiment, cursor)
    assert again.status_code == 200, again.text  # neither write touched this project's key
    assert again.json()["output"] == first.json()["output"]


def test_a_research_child_row_change_reaches_its_project_through_its_parents(research):
    client, owner, project, experiment, path = research
    cursor = _experiment_read(client, owner, project, experiment).json()["as_of_cursor"]
    db = _db(path)
    try:
        # research_attempt_measurements -> attempts -> variants -> experiments -> project
        changed = db.execute("UPDATE research_attempt_measurements SET name = name").rowcount
    finally:
        db.close()
    assert changed >= 1
    refused = _experiment_read(client, owner, project, experiment, cursor)
    assert refused.status_code == 409 and refused.json()["code"] == "cursor_unavailable"


def test_an_underivable_row_fails_closed_in_every_organization(research):
    client, owner, project, experiment, path = research
    cursor = _experiment_read(client, owner, project, experiment).json()["as_of_cursor"]
    db = _db(path)
    try:
        org = db.execute("SELECT org_id FROM projects WHERE id = ?", (project,)).fetchone()[0]
        db.execute(
            "INSERT INTO organizations (id, name, created_at) VALUES (?, 'Other', '2026-01-01')",
            (OTHER_ORG,),
        )
        db.execute("PRAGMA foreign_keys = OFF")
        _clone(
            db,
            "research_experiment_designs",
            ("experiment_id", experiment),
            {"experiment_id": "experiment_that_does_not_exist"},
        )
        resources = _resources(db)
    finally:
        db.close()
    assert {(org, "research:*"), (OTHER_ORG, "research:*")} <= resources
    refused = _experiment_read(client, owner, project, experiment, cursor)
    assert refused.status_code == 409 and refused.json()["code"] == "cursor_unavailable"
