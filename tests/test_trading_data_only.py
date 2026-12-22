"""Onboarding vendor data before any plan is locked: the Trading module enabled ``data_only``.

Drives the real routes with the real module: enable, ingest a partial sample (no symbols.csv),
build the security master, and check that everything that reads a plan still refuses. Then the
switch to a locked plan. Synthetic data only.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from pydantic import ValidationError
from secmaster_fixture import write_library
from tessera_trading_historicaldata.archive import HistoricalDataArchiveConnector
from tessera_trading_securitymaster import VENDOR_CONNECTOR_ID, VendorLifecycleConnector
from tessera_trading_securitymaster.api import PREFIX, build_router
from test_campaign_code_receipts import _spec, _stage
from trading_package import insert_locked_trading_plan, install_trading, trading

from tessera_control import availability, trading_plugins
from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.availability import AvailabilityRefused, plan_first_test_day
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.plan_seals import plan_sealed_windows
from tessera_control.research_checks import RequiredCheckRefused
from tessera_control.research_data_config import write_private
from tessera_control.research_module_state import get_state, validate_module_config
from tessera_control.research_modules import InstanceConfigRefused, reset_modules
from tessera_control.score_terms import (
    ScoreTermsRefused,
    plan_pinned_inputs,
    plan_scoring_terms,
)
from tessera_control.store import _connect

MODULE = "tessera.trading"
ARCHIVE = "trading.historicaldata.archive"
DATA_ONLY = {"mode": "data_only"}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    reset_modules()
    reset_metric_categories()
    install_trading(monkeypatch)
    connectors = [
        SimpleNamespace(name=c.connector_id, value="test", load=lambda c=c: c)
        for c in (HistoricalDataArchiveConnector, VendorLifecycleConnector)
    ]
    table = {trading_plugins.CONNECTORS_GROUP: connectors}
    monkeypatch.setattr(trading_plugins, "_entry_points", lambda group: table.get(group, []))
    yield
    reset_modules()
    reset_metric_categories()


class World:
    def __init__(self, tmp_path):
        self.env = Env(tmp_path)
        self.lib = write_library(tmp_path / "lib")
        (self.lib / "symbols.csv").unlink()  # a partial vendor sample
        settings = {"settings": {"local_root": str(self.lib)}}
        config = {
            "data_root": str(tmp_path / "data"),
            "connectors": {ARCHIVE: settings, VENDOR_CONNECTOR_ID: settings},
        }
        write_private(self.env.state / "research-data.json", json.dumps(config))
        app = create_app(self.env.state)
        app.include_router(build_router())
        self.client = TestClient(app, raise_server_exceptions=False)
        name, value = (self.env.state / "owner.header").read_text().strip().split(": ", 1)
        self.owner = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
        self.keys = 0

    def post(self, path, body):
        self.keys += 1
        headers = self.owner | {"Idempotency-Key": f"k{self.keys}"}
        return self.client.post(path, headers=headers, json=body)

    def get(self, path, **params):
        return self.client.get(path, headers=self.owner, params=params)

    def set_module(self, action, config):
        proposed = self.post(f"/modules/{MODULE}/{action}", {"config": config})
        assert proposed.status_code in (200, 201), proposed.text
        row = proposed.json()
        body = {"expected_proposal_digest": row["proposal_digest"], "accept_impact": True}
        approved = self.post(f"/modules/proposals/{row['id']}/approve", body)
        assert approved.status_code == 200, approved.text
        return approved.json()

    def connection(self):
        return _connect(self.env.state / "tessera.sqlite3")

    def build(self, **vendor):
        row = self.post(PREFIX + "/builds", {"vendor": vendor}).json()
        ran = self.post(f"{PREFIX}/builds/{row['id']}/run", {"expected_digest": row["digest"]})
        assert ran.status_code == 200, ran.text
        return ran.json()


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_the_config_takes_a_plan_or_data_only_never_both_or_neither():
    model = trading().config_model()
    ref = "rexp_" + "0" * 32 + "@" + "0" * 64
    assert model.model_validate(DATA_ONLY).model_dump(mode="json") == DATA_ONLY
    # A plan config dumps exactly as before, so its digest does not move.
    assert model.model_validate({"experiment_ref": ref}).model_dump(mode="json") == {
        "experiment_ref": ref
    }
    assert (
        validate_module_config(model, {"experiment_ref": ref})[1]
        != (validate_module_config(model, DATA_ONLY)[1])
    )
    for bad in ({}, {"experiment_ref": ref, **DATA_ONLY}, {"mode": "live"}, {"mode": None}):
        with pytest.raises(ValidationError):
            model.model_validate(bad)


def test_every_plan_hook_refuses_data_only():
    module = trading()
    module.validate_instance_config(DATA_ONLY, resolve=None)
    for hook in (module.load_experiment, module.split_policy, module.gate_pinned_inputs):
        with pytest.raises(InstanceConfigRefused) as refused:
            hook(DATA_ONLY, resolve=lambda *_: pytest.fail("no plan is looked up"))
        assert refused.value.code == "plan_not_configured_data_only"


def test_a_partial_sample_is_ingested_and_built_with_no_locked_plan(world):
    assert world.get(PREFIX + "/status").json()["code"] == "trading_module_disabled"
    world.set_module("enable", DATA_ONLY)
    connection = world.connection()
    try:
        assert get_state(connection, MODULE)["config"] == DATA_ONLY
        locked = "SELECT COUNT(*) FROM experiment_definition_versions WHERE status='locked'"
        assert connection.execute(locked).fetchone()[0] == 0
    finally:
        connection.close()
    listed = world.get("/data/connectors").json()["connectors"]
    assert {ARCHIVE, VENDOR_CONNECTOR_ID} <= {c["connector_id"] for c in listed}
    body = {
        "connector_id": ARCHIVE,
        "request": {"paths": ["day_by_symbol/ACQR_day.csv"]},
        "window": {"start": "2004-01-02", "end": "2004-12-31"},
    }
    row = world.post("/data/ingests", body)
    assert row.status_code == 201, row.text
    digest = {"expected_request_digest": row.json()["request_digest"]}
    ran = world.post(f"/data/ingests/{row.json()['id']}/run", digest)
    assert ran.status_code == 200 and ran.json()["status"] == "succeeded", ran.text
    assert world.build(symbols="optional")["status"] == "succeeded"
    status = world.get(PREFIX + "/status")
    assert status.status_code == 200, status.text
    assert status.json()["coverage"]["securities"] == 11
    universe = world.get(PREFIX + "/universe", on="2010-01-04").json()
    assert universe["count"] > 0
    sid = universe["securities"][0]["security_id"]
    assert world.get(f"{PREFIX}/securities/{sid}").json()["vendor_confidence"] == "low"


def test_data_only_refuses_campaigns_scores_gate_inputs_and_fold_bounds(world, monkeypatch):
    enabled = world.set_module("enable", DATA_ONLY)
    connection = world.connection()
    try:
        state = get_state(connection, MODULE)
        with pytest.raises(ScoreTermsRefused) as refused:
            plan_scoring_terms(connection, MODULE)
        assert refused.value.code == "scoring_terms_missing"
        with pytest.raises(ScoreTermsRefused) as refused:
            plan_pinned_inputs(connection, MODULE)
        assert refused.value.code == "score_pinned_input_missing"
        with pytest.raises(AvailabilityRefused) as unbound:
            plan_first_test_day(connection, MODULE)
        assert unbound.value.code == "plan_unresolvable"
    finally:
        connection.close()
    assert enabled["status"] == "approved"
    # Old enough inputs, so only the missing plan can refuse.
    monkeypatch.setattr(
        availability, "snapshot_available_at", lambda connection, sid: "2004-06-01T00:00:00Z"
    )
    summary = {"name": "summary", "path": "summary.json", "kind": "other", "max_bytes": 1024}
    spec = _spec(world.env, _stage(world.env, key="summary", outputs=[summary])) | {
        "module_id": MODULE,
        "module_digest": state["module_digest"],
        "config_digest": state["config_digest"],
        "as_of": "2004-12-31T00:00:00Z",
    }
    with pytest.raises(RequiredCheckRefused) as blocked:
        world.env.submit(spec=spec)
    assert blocked.value.check == "purged_walk_forward"
    assert world.env.query("SELECT id FROM campaigns") == []


def test_data_only_keeps_the_windows_of_locked_plans_sealed(world):
    world.set_module("enable", DATA_ONLY)
    assert world.build(symbols="optional")["status"] == "succeeded"
    example = trading().example_experiment()["sealed_holdout"]
    holdout = {**example, "start": "2015-01-01", "end": "2015-12-31"}
    insert_locked_trading_plan(
        world.env.state / "tessera.sqlite3",
        sealed_holdout={**holdout, "connectors": [VENDOR_CONNECTOR_ID]},
    )
    connection = world.connection()
    try:
        (window,) = plan_sealed_windows(connection)
    finally:
        connection.close()
    assert (window.connector_id, window.start, window.end) == (
        VENDOR_CONNECTOR_ID,
        "2015-01-01",
        "2015-12-31",
    )
    refused = world.get(PREFIX + "/universe", on="2015-06-30")
    assert refused.status_code == 409 and refused.json()["code"] == "sealed_window_refused"


def test_switching_to_a_locked_plan_keeps_the_ordinary_checks(world):
    before = world.set_module("enable", DATA_ONLY)
    database = world.env.state / "tessera.sqlite3"
    example = trading().example_experiment()["sealed_holdout"]
    unsealed = insert_locked_trading_plan(database)
    refused = world.post(f"/modules/{MODULE}/configure", {"config": {"experiment_ref": unsealed}})
    assert refused.status_code == 409 and "plan_holdout_not_sealed" in refused.text
    holdout = {k: v for k, v in example.items() if k != "snapshot"}
    waived = {**holdout, "seal_waiver": "Synthetic test: nothing is sealed."}
    ref = insert_locked_trading_plan(database, sealed_holdout=waived)
    after = world.set_module("configure", {"experiment_ref": ref})
    assert before["id"] != after["id"]
    connection = world.connection()
    try:
        assert get_state(connection, MODULE)["config"] == {"experiment_ref": ref}
        assert plan_scoring_terms(connection, MODULE).plan_digest == ref.split("@")[1]
    finally:
        connection.close()
