"""as_of_cursor reads for agent tools (ADR 0201): the store clock, its coverage and fail-closed."""

from __future__ import annotations

import sqlite3

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from test_agent_authority import prepared  # noqa: F401
from test_agent_results_summary import world as research_fixture  # noqa: F401

from tessera_control import agent_tool_cursor as cursor_module
from tessera_control.agent_research_results import AgentResultStore
from tessera_control.api import create_app
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.store import Store, StoreError, migrate_state


class World:
    def __init__(self, tmp_path):
        self.env = Env(tmp_path)
        self.client = TestClient(create_app(self.env.state))
        self.headers = {
            "Authorization": (self.env.state / "owner.header").read_text().strip().split(": ", 1)[1]
        }
        self.project = self.env.project["id"]

    def read(self, name, arguments, cursor=None):
        body = {"arguments": arguments}
        if cursor is not None:
            body["as_of_cursor"] = cursor
        return self.client.post(
            f"/projects/{self.project}/agent-tools/{name}/read", json=body, headers=self.headers
        )

    def get_campaign(self, campaign_id, cursor=None):
        return self.read("tessera_get_campaign", {"campaign_id": campaign_id}, cursor)

    def touch(self, campaign_id):
        self.env.execute("UPDATE campaigns SET status = status WHERE id = ?", campaign_id)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def research_world(research_fixture):  # noqa: F811
    return research_fixture


def test_read_equals_ordinary_get_and_echoes_cursor(world):
    campaign = world.env.submit()
    first = world.get_campaign(campaign["id"])
    assert first.status_code == 200, first.text
    ordinary = world.client.get(f"/campaigns/{campaign['id']}", headers=world.headers)
    assert first.json()["output"] == ordinary.json()
    token = first.json()["as_of_cursor"]
    assert token.startswith("tc1.") and token[4:].isdigit()
    again = world.get_campaign(campaign["id"], token)
    assert again.status_code == 200
    assert again.json() == first.json()


def test_changed_campaign_refuses_old_cursor_and_head_advances(world):
    campaign = world.env.submit()
    old = world.get_campaign(campaign["id"]).json()["as_of_cursor"]
    world.touch(campaign["id"])
    stale = world.get_campaign(campaign["id"], old)
    assert stale.status_code == 409
    assert stale.json()["code"] == "cursor_unavailable"
    assert "detail" in stale.json()
    newer = world.get_campaign(campaign["id"])
    assert newer.status_code == 200
    assert int(newer.json()["as_of_cursor"][4:]) > int(old[4:])
    assert world.get_campaign(campaign["id"], newer.json()["as_of_cursor"]).status_code == 200


@pytest.mark.parametrize("token", ["tc1.999999999", "abc", "tc1.", "tc1.-1", "tc1.01", ""])
def test_ahead_or_malformed_cursor_is_unavailable(world, token):
    campaign = world.env.submit()
    response = world.get_campaign(campaign["id"], token)
    assert response.status_code == 409
    assert response.json()["code"] == "cursor_unavailable"


def test_change_to_another_campaign_keeps_old_cursor_valid(world):
    first = world.env.submit()
    second = world.env.submit(spec=world.env.spec(name="second campaign"))
    token = world.get_campaign(first["id"]).json()["as_of_cursor"]
    world.touch(second["id"])
    still = world.get_campaign(first["id"], token)
    assert still.status_code == 200, still.text
    assert still.json()["as_of_cursor"] == token


def test_unreadable_campaign_refuses_with_ordinary_detail(world):
    response = world.get_campaign("campaign_missing")
    ordinary = world.client.get("/campaigns/campaign_missing", headers=world.headers)
    assert response.status_code == ordinary.status_code == 404
    assert response.json()["code"] == "not_found"
    assert response.json()["detail"] == ordinary.json()["detail"]


class _Recorder:
    """Records every table SQLite reads while a block runs, across all new connections."""

    def __init__(self, monkeypatch):
        self.tables: set[str] = set()
        self.on = False
        real = sqlite3.connect

        def connect(*args, **kwargs):
            connection = real(*args, **kwargs)

            def authorizer(action, arg1, arg2, db, source):
                if self.on and action == sqlite3.SQLITE_READ and arg1:
                    self.tables.add(arg1)
                return sqlite3.SQLITE_OK

            connection.set_authorizer(authorizer)
            return connection

        monkeypatch.setattr(sqlite3, "connect", connect)


# Connection-open bookkeeping (schema/recovery checks, the SQLite runtime probe), not content.
_SCHEMA_TABLES = {
    "sqlite_master",
    "sqlite_schema",
    "sqlite_temp_master",
    "sqlite_temp_schema",
    "schema_meta",
    "control_recovery",
    "runtime_probe",
    "pragma_function_list",
}


def _assert_covered(read_tables, allowed, what):
    missing = sorted(read_tables - allowed - _SCHEMA_TABLES)
    assert not missing, f"{what} reads tables the cursor triggers do not cover: {missing}"


def test_campaign_read_tables_are_covered_by_cursor(world, monkeypatch):
    campaign = world.env.submit()
    recorder = _Recorder(monkeypatch)
    recorder.on = True
    type(world.env.store)(world.env.state).get_campaign(world.env.owner, campaign["id"])
    recorder.on = False
    assert "campaigns" in recorder.tables
    # A research table the read joins is covered only because the campaign read also carries
    # its project's research key, and only when the research triggers watch that table.
    assert set(cursor_module.CAMPAIGN_RESEARCH_TABLES) <= set(cursor_module.RESEARCH_TABLES)
    resources = cursor_module.campaign_resources(campaign["id"], world.project)
    assert f"research:{world.project}" in resources and "research:*" in resources
    allowed = (
        set(cursor_module.CAMPAIGN_TABLES)
        | set(cursor_module.CAMPAIGN_RESEARCH_TABLES)
        | set(cursor_module.ACCESS_TABLES)
        | {"events"}
    )
    _assert_covered(recorder.tables, allowed, "get_campaign")


def test_salad_stage_row_change_refuses_old_campaign_cursor(world):
    campaign = world.env.submit()
    with sqlite3.connect(world.env.state / "tessera.sqlite3") as db:
        stage = db.execute(
            "SELECT stage_key FROM campaign_stages WHERE campaign_id = ? LIMIT 1",
            (campaign["id"],),
        ).fetchone()[0]
    old = world.get_campaign(campaign["id"]).json()["as_of_cursor"]
    world.env.execute(
        "INSERT INTO campaign_salad_stages (campaign_id, stage_key, profile, revision, updated_at)"
        " VALUES (?, ?, 'p', 1, 't')",
        campaign["id"],
        stage,
    )
    stale = world.get_campaign(campaign["id"], old)
    assert stale.status_code == 409 and stale.json()["code"] == "cursor_unavailable"
    assert world.get_campaign(campaign["id"]).status_code == 200


def test_project_research_change_refuses_old_campaign_cursor(world):
    campaign = world.env.submit()
    old = world.get_campaign(campaign["id"]).json()["as_of_cursor"]
    with sqlite3.connect(world.env.state / "tessera.sqlite3") as db:
        org = db.execute("SELECT org_id FROM campaigns WHERE id = ?", (campaign["id"],)).fetchone()
        # What the research triggers do when a study source of this project changes.
        db.execute("INSERT OR IGNORE INTO agent_state_clocks (org_id, seq) VALUES (?, 0)", org)
        db.execute("UPDATE agent_state_clocks SET seq = seq + 1 WHERE org_id = ?", org)
        db.execute(
            "INSERT OR REPLACE INTO agent_state_versions (org_id, resource, seq) "
            "SELECT org_id, ?, seq FROM agent_state_clocks WHERE org_id = ?",
            (f"research:{world.project}", org[0]),
        )
    stale = world.get_campaign(campaign["id"], old)
    assert stale.status_code == 409 and stale.json()["code"] == "cursor_unavailable"


def test_research_read_tables_are_covered_by_cursor(research_world, monkeypatch):
    _, owner, project, experiment, _, _, state = research_world
    token = owner["Authorization"].split(" ", 1)[1]
    actor = Store(state).authenticate(token)
    results = AgentResultStore(state)
    recorder = _Recorder(monkeypatch)
    recorder.on = True
    summary = results.experiment_summary(actor, project, experiment)
    recorder.on = False
    assert summary["sections"]
    assert "research_experiments" in recorder.tables
    allowed = set(cursor_module.RESEARCH_TABLES) | set(cursor_module.ACCESS_TABLES) | {"events"}
    _assert_covered(recorder.tables, allowed, "experiment_summary")
    with sqlite3.connect(state / "tessera.sqlite3") as db:
        found = db.execute("SELECT id FROM research_studies LIMIT 1").fetchone()
    study_id = found[0] if found else "study_missing"
    recorder.tables.clear()
    recorder.on = True
    try:
        results.program_summary(actor, project, study_id)
    except StoreError:
        pass  # an absent study still reads the research tables it looked in
    recorder.on = False
    assert "research_studies" in recorder.tables
    _assert_covered(recorder.tables, allowed, "program_summary")


def test_dropped_trigger_fails_closed(world):
    campaign = world.env.submit()
    token = world.get_campaign(campaign["id"]).json()["as_of_cursor"]
    world.env.execute("DROP TRIGGER agent_clock_campaign_stages_update")
    for cursor in (None, token):
        response = world.get_campaign(campaign["id"], cursor)
        assert response.status_code == 409
        assert response.json()["code"] == "cursor_unavailable"


def _trigger_count(state):
    with sqlite3.connect(state / "tessera.sqlite3") as db:
        return db.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name LIKE 'agent_clock_%'"
        ).fetchone()[0]


def test_fresh_database_has_clock_and_all_triggers(world):
    state = world.env.state
    with sqlite3.connect(state / "tessera.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM agent_state_clocks").fetchone()
        assert db.execute("SELECT count(*) FROM agent_tool_previews").fetchone()[0] == 0
    assert _trigger_count(state) == cursor_module.EXPECTED_TRIGGERS


def test_schema_92_database_migrates_to_93_with_triggers(tmp_path):
    env = Env(tmp_path)
    state = env.state
    db = sqlite3.connect(state / "tessera.sqlite3", isolation_level=None)
    try:
        names = [
            r[0]
            for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'agent_clock_%'"
            )
        ]
        for name in names:
            db.execute(f"DROP TRIGGER {name}")
        for table in ("agent_state_clocks", "agent_state_versions", "agent_tool_previews"):
            db.execute(f"DROP TABLE {table}")
        db.execute("UPDATE schema_meta SET schema_version=95")
    finally:
        db.close()
    assert _trigger_count(state) == 0
    # Salad true-up (97), the Salad claim nonce index (98), research modules (99), platform
    # storage (100), holdout statistic typing (101), the gate-compute record (102) and the
    # holdout lifecycle (103) follow; the chain runs to the end.
    assert migrate_state(state) == LATEST_SCHEMA_VERSION
    assert _trigger_count(state) == cursor_module.EXPECTED_TRIGGERS
    with sqlite3.connect(state / "tessera.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM agent_state_clocks").fetchone() == (0,)
        assert db.execute("SELECT schema_version FROM schema_meta").fetchone() == (
            LATEST_SCHEMA_VERSION,
        )
    # Fresh-versus-upgraded parity for every table, index and trigger schema 96 adds.
    from tessera_control.recovery import _table_shapes
    from tessera_control.store import _create_schema

    fresh = sqlite3.connect(":memory:")
    try:
        _create_schema(fresh)
        fresh_shapes = _table_shapes(fresh)
    finally:
        fresh.close()
    with sqlite3.connect(state / "tessera.sqlite3") as db:
        upgraded_shapes = _table_shapes(db)
    added = ("agent_state_clocks", "agent_state_versions", "agent_tool_previews")
    for table in added:
        assert upgraded_shapes[0][table] == fresh_shapes[0][table], table
    assert sorted(t for t in upgraded_shapes[1] if "agent_clock_" in str(t)) == sorted(
        t for t in fresh_shapes[1] if "agent_clock_" in str(t)
    )
