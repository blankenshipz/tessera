"""The domain modules of a project (schema 107): choosing them, creating a project with them,
the campaign admission rule and the upgrade of a server that already runs campaigns."""

from __future__ import annotations

import json
import sqlite3

import pytest
import research_module_plugin
from campaign_fixture import Env
from fastapi.testclient import TestClient
from synthetic_module_fixture import install_synthetic
from test_campaign_code_receipts import _grants_to, _spec, _stage

from tessera_control.api import create_app
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.migrations import LATEST_SCHEMA_VERSION, PROJECT_MODULES_SCHEMA_VERSION
from tessera_control.project_modules import ProjectModuleRefused, check_project_module
from tessera_control.research_modules import (
    ModulePinRefused,
    register_module,
    reset_modules,
    unregister_module,
)
from tessera_control.store import _connect, canonical_digest, initialize_state, migrate_state

SYNTHETIC = "tessera.synthetic"
REF = "rexp_" + "0" * 32 + "@" + "0" * 64


@pytest.fixture(autouse=True)
def _clean():
    reset_modules()
    reset_metric_categories()
    yield
    reset_modules()
    reset_metric_categories()


class Api:
    def __init__(self, tmp_path):
        self.env = Env(tmp_path)
        self.env.human("person")
        self.client = TestClient(create_app(self.env.state))
        self.project = self.env.project["id"]
        self.path = f"/projects/{self.project}/modules"
        self.count = 0

    def call(self, method, path, body=None, *, name="person", token=None, key=None):
        self.count += 1
        token = token or f"synthetic-{name}-token-" + "x" * 30
        headers = {
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": key or f"key-{self.count}",
        }
        return self.client.request(method, path, headers=headers, json=body)

    def activate(self, module_id=SYNTHETIC, body=None, **options):
        return self.call("POST", f"{self.path}/{module_id}/activate", body, **options)

    def remove(self, module_id=SYNTHETIC, **options):
        return self.call("DELETE", f"{self.path}/{module_id}", **options)

    def listed(self):
        answer = self.call("GET", self.path)
        assert answer.status_code == 200, answer.text
        return answer.json()["modules"]

    def audits(self, prefix="project_module."):
        return [
            (row["event_type"], json.loads(row["payload_json"]))
            for row in self.env.query(
                "SELECT event_type, payload_json FROM operator_audit_events ORDER BY rowid"
            )
            if row["event_type"].startswith(prefix)
        ]


@pytest.fixture
def api(tmp_path, monkeypatch):
    install_synthetic(monkeypatch)
    return Api(tmp_path)


# -- choosing modules -------------------------------------------------------------------------


def test_activate_list_and_remove(api):
    assert api.listed() == []
    created = api.activate(key="first")
    assert created.status_code == 201, created.text
    record = created.json()
    assert record["activated_by"] == api.env.human("person")["id"]
    # Chosen, installed, and not enabled on this server.
    assert record == {
        "project_id": api.project,
        "module_id": SYNTHETIC,
        "revision": 1,
        "activated_at": record["activated_at"],
        "activated_by": record["activated_by"],
        "config_json": None,
        "installed": True,
        "enabled": False,
    }
    assert api.listed() == [record]
    assert api.activate(key="first").json() == record  # a replay
    again = api.activate()
    assert (again.status_code, again.json()) == (200, record)
    assert api.audits() == [("project_module.activated", {"module_id": SYNTHETIC, "revision": 1})]
    assert api.call("GET", f"/projects/{api.project}").json()["modules"] == [SYNTHETIC]

    assert api.remove().json() == {
        "project_id": api.project,
        "module_id": SYNTHETIC,
        "activated": False,
    }
    assert api.listed() == []
    missing = api.remove()
    assert (missing.status_code, missing.json()["code"]) == (404, "not_found")
    assert [name for name, _ in api.audits()] == [
        "project_module.activated",
        "project_module.deactivated",
    ]


def test_enabled_reports_the_server_state(api):
    api.activate()
    api.env.execute(
        """INSERT INTO research_module_state (module_id, enabled, module_version, module_digest,
        config_json, config_digest, revision, updated_at, updated_by)
        VALUES (?, 1, '1', ?, '{}', ?, 1, 'now', 'test')""",
        SYNTHETIC,
        "a" * 64,
        "b" * 64,
    )
    assert api.listed()[0]["enabled"] is True


def test_unknown_and_malformed_modules_are_refused_unless_already_present(api):
    unknown = api.activate("tests.missing")
    assert (unknown.status_code, unknown.json()["code"]) == (400, "module_not_installed")
    assert api.activate("Not-A-Module").status_code == 422
    api.env.use_module("tests.missing")
    assert api.activate("tests.missing").status_code == 200
    (row,) = api.listed()
    assert (row["installed"], row["enabled"]) == (False, False)
    assert api.audits() == []


def test_config_is_checked_and_a_change_moves_the_revision(api):
    refused = api.activate(body={"config": {"api_key": "raw"}})
    assert (refused.status_code, refused.json()["code"]) == (400, "module_config_invalid")
    assert api.listed() == []
    assert api.activate().json()["revision"] == 1
    changed = api.activate(body={"config": {"experiment_ref": REF}})
    assert changed.status_code == 200
    assert changed.json()["revision"] == 2
    assert json.loads(changed.json()["config_json"]) == {"experiment_ref": REF}
    # The same config, or none, changes nothing.
    assert api.activate(body={"config": {"experiment_ref": REF}}).json()["revision"] == 2
    assert api.activate().json() == changed.json()


def test_only_the_owner_changes_modules_and_only_the_project_reads_them(api):
    api.activate()
    api.env.agent(name="plain")
    for answer in (api.activate(name="plain"), api.remove(name="plain")):
        assert (answer.status_code, answer.json()["code"]) == (403, "owner_route_denied")
    assert api.call("GET", api.path, name="plain").status_code == 200
    other = api.env.other_org_human()["token"]
    for answer in (
        api.call("GET", api.path, token=other),
        api.activate(token=other),
        api.remove(token=other),
    ):
        assert (answer.status_code, answer.json()["code"]) == (404, "not_found")
    assert [row["module_id"] for row in api.listed()] == [SYNTHETIC]


# -- creating a project -----------------------------------------------------------------------


def test_create_project_without_options_is_unchanged(api):
    created = api.call("POST", "/projects", {"name": "plain"}, key="same")
    assert created.status_code == 201
    project = created.json()
    assert project["modules"] == []
    # The request digest is the one an earlier release recorded, so its retries still replay.
    row = api.env.query("SELECT request_digest FROM idempotency WHERE idempotency_key='same'")[0]
    assert row["request_digest"] == canonical_digest({"name": "plain"})
    assert api.env.query("SELECT * FROM involvement_settings") == []
    listed = {p["id"]: p for p in api.call("GET", "/projects").json()["projects"]}
    assert listed[project["id"]] == project
    assert listed[api.project]["modules"] == []


def test_create_project_with_modules_and_involvement(api):
    body = {"name": "both", "modules": [SYNTHETIC], "involvement_level": "hands_on"}
    created = api.call("POST", "/projects", body)
    assert created.status_code == 201, created.text
    project = created.json()
    assert project["modules"] == [SYNTHETIC]
    level = api.call("GET", f"/projects/{project['id']}/involvement").json()
    assert (level["configured_level"], level["effective_level"]) == ("hands_on", "hands_on")
    assert level["scopes"][0]["set_by"] == api.env.human("person")["id"]
    assert [name for name, _ in api.audits("involvement.")] == ["involvement.set"]


def test_a_refused_option_creates_no_project(api):
    before = [tuple(row) for row in api.env.query("SELECT * FROM projects")]
    unknown = api.call("POST", "/projects", {"name": "n", "modules": [SYNTHETIC, "tests.missing"]})
    assert (unknown.status_code, unknown.json()["code"]) == (400, "module_not_installed")
    for bad in (
        {"modules": ["Not-A-Module"]},
        {"modules": [SYNTHETIC, SYNTHETIC]},
        {"involvement_level": "sometimes"},
    ):
        assert api.call("POST", "/projects", {"name": "n", **bad}).status_code == 422
    assert [tuple(row) for row in api.env.query("SELECT * FROM projects")] == before
    assert api.env.query("SELECT * FROM project_modules") == []


# -- campaign admission -----------------------------------------------------------------------


def _pinned_spec(api):
    env = api.env
    _grants_to(api)
    recorded = register_module(research_module_plugin)
    return _spec(env, _stage(env)) | {
        "module_id": "tests.example",
        "module_digest": recorded.digest,
    }


@pytest.fixture
def unconfigured(monkeypatch):
    """The example module without its config model, so a spec pins no config digest."""
    monkeypatch.delattr(research_module_plugin, "config_model")


def test_a_campaign_needs_its_module_activated_on_the_project(api, unconfigured):
    spec = _pinned_spec(api)
    campaigns = f"/projects/{api.project}/campaigns"
    validate = f"/projects/{api.project}/campaign-specs/validate"
    for path in (campaigns, validate):
        refused = api.call("POST", path, {"spec": spec})
        assert refused.status_code == 409, refused.text
        body = refused.json()
        assert body["code"] == "module_not_activated_on_project"
        assert [(p["code"], p["path"]) for p in body["problems"]] == [
            ("module_not_activated_on_project", "module_id")
        ]
    assert api.env.query("SELECT * FROM campaigns") == []
    api.env.use_module("tests.example")
    assert api.call("POST", validate, {"spec": spec}).status_code == 200
    assert api.call("POST", campaigns, {"spec": spec}).status_code == 201
    # The server's own check still applies on an activated project.
    unregister_module("tests.example")
    with pytest.raises(ModulePinRefused):
        api.env.submit(spec=spec)
    # A campaign without a module needs none.
    assert api.call("POST", campaigns, {"spec": api.env.spec()}).status_code == 201


def test_activation_on_another_project_does_not_count(api):
    other = api.call("POST", "/projects", {"name": "other", "modules": [SYNTHETIC]}).json()["id"]

    class Spec:
        module_id = SYNTHETIC

    connection = _connect(api.env.state / "tessera.sqlite3")
    try:
        check_project_module(connection, other, Spec)
        with pytest.raises(ProjectModuleRefused):
            check_project_module(connection, api.project, Spec)
    finally:
        connection.close()


def test_removal_waits_for_unfinished_campaigns_and_keeps_them(api, unconfigured):
    campaign = api.env.submit(spec=_pinned_spec(api))["id"]
    refused = api.remove("tests.example")
    assert refused.status_code == 409
    assert refused.json()["code"] == "module_in_use_by_active_campaigns"
    assert campaign in refused.json()["detail"]
    assert [row["module_id"] for row in api.listed()] == ["tests.example"]
    api.env.execute("UPDATE campaigns SET status='cancelled' WHERE id=?", campaign)
    assert api.remove("tests.example").status_code == 200
    assert [row["id"] for row in api.env.query("SELECT id FROM campaigns")] == [campaign]


# -- the migration ----------------------------------------------------------------------------


def _objects(path):
    with sqlite3.connect(path) as db:
        return db.execute(
            "SELECT type, name, sql FROM sqlite_schema ORDER BY type, name"
        ).fetchall()


def _to_106(path):
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE project_modules")
        db.execute("UPDATE schema_meta SET schema_version=106")


def test_upgrade_from_106_equals_a_fresh_database(tmp_path):
    assert PROJECT_MODULES_SCHEMA_VERSION == LATEST_SCHEMA_VERSION == 107
    for name in ("fresh", "old"):
        initialize_state(tmp_path / name)
    fresh, old = (tmp_path / name / "tessera.sqlite3" for name in ("fresh", "old"))
    _to_106(old)
    assert _objects(old) != _objects(fresh)
    assert migrate_state(tmp_path / "old") == 107
    assert _objects(old) == _objects(fresh)


def test_upgrade_activates_the_modules_existing_campaigns_use(tmp_path):
    env = Env(tmp_path)
    ids = [env.submit()["id"] for _ in range(5)]
    path = env.state / "tessera.sqlite3"
    _to_106(path)
    specs = [
        ({"module_id": "tests.a"}, "2026-03-01T00:00:00Z", "running"),
        ({"module_id": "tests.a"}, "2026-02-01T00:00:00Z", "succeeded"),
        ({"module_id": "tests.b"}, "2026-04-01T00:00:00Z", "cancelled"),
        ({"module_id": None}, "2026-01-01T00:00:00Z", "running"),
        (None, "2026-01-01T00:00:00Z", "failed"),
    ]
    with sqlite3.connect(path) as db:
        for ident, (spec, created, status) in zip(ids, specs, strict=True):
            text = "not json" if spec is None else json.dumps(spec)
            db.execute(
                "UPDATE campaigns SET spec_json=?, created_at=?, status=? WHERE id=?",
                (text, created, status, ident),
            )
        # Approvals name a module before their first campaign exists. Only the columns the
        # backfill reads matter here.
        db.execute("PRAGMA ignore_check_constraints=ON")
        for table, module in (
            ("campaign_standing_approvals", "tests.standing"),
            ("campaign_submission_approvals", "tests.submission"),
        ):
            _fill(db, table, env.project["id"], module)
    before = [tuple(row) for row in env.query("SELECT * FROM campaigns ORDER BY id")]
    assert migrate_state(env.state) == 107
    rows = env.query("SELECT * FROM project_modules ORDER BY module_id")
    assert [(r["project_id"], r["module_id"], r["activated_at"]) for r in rows] == [
        (env.project["id"], "tests.a", "2026-02-01T00:00:00Z"),
        (env.project["id"], "tests.b", "2026-04-01T00:00:00Z"),
        (env.project["id"], "tests.standing", "2026-05-01T00:00:00Z"),
        (env.project["id"], "tests.submission", "2026-05-01T00:00:00Z"),
    ]
    assert {(r["revision"], r["activated_by"], r["config_json"]) for r in rows} == {(1, None, None)}
    assert [tuple(row) for row in env.query("SELECT * FROM campaigns ORDER BY id")] == before


def _fill(db, table, project_id, module_id):
    """One row with a placeholder in every other required column."""
    known = {
        "project_id": project_id,
        "spec_json": json.dumps({"module_id": module_id}),
        "created_at": "2026-05-01T00:00:00Z",
    }
    values = {
        name: known.get(name, 0 if kind == "INTEGER" else "x")
        for _, name, kind, required, _, key in db.execute(f"PRAGMA table_info({table})")
        if required or key
    }
    columns = ", ".join(f'"{name}"' for name in values)
    marks = ", ".join("?" for _ in values)
    db.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(values.values()))
