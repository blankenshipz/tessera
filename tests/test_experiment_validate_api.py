"""Dry-run plan validation and the experiment schema read (synthetic module, placeholders).

Both are read-only: the tests compare a hash of every experiment table and the event and
idempotency rows before and after.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from synthetic_module_fixture import install_synthetic, synthetic, synthetic_plan_content

from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.research_experiment_validate_api import VALIDATION_NOTE as NOTE
from tessera_control.research_experiments import validate_experiment_content
from tessera_control.research_modules import reset_modules

VALIDATE = "/experiment-definitions/validate"
SCHEMA = "/experiment-schema"


@pytest.fixture(autouse=True)
def _clean_modules(monkeypatch):
    reset_modules()
    reset_metric_categories()
    install_synthetic(monkeypatch)
    yield
    reset_modules()
    reset_metric_categories()


def plan(**overrides):
    value = {
        "kind": "plan",
        "title": "Example plan title",
        "question": "Does example variant B beat example baseline A?",
        "universe": "Example universe of placeholder items.",
        "dates": {
            "start": "2026-01-05",
            "end": "2026-01-30",
            "test_dates": ["2026-01-05", "2026-01-06"],
            "look_dates": ["2026-01-30"],
        },
        "comparison": "B against A on the same days only.",
        "statistic": "Example daily difference, B minus A.",
        "test": "Example one-sided paired test over days.",
        "mid_test_event_rules": "An example outage voids the day for both arms.",
        "void_day_rules": "A void day is dropped from both arms.",
        "evidence_class": "exploratory",
        "what_a_pass_would_not_show": "That B helps outside this example.",
        "extensions": {"synthetic": synthetic_plan_content()},
    }
    value.update(overrides)
    return value


def _world(tmp_path):
    env = Env(tmp_path)
    client = TestClient(create_app(env.state), raise_server_exceptions=False)
    name, value = (env.state / "owner.header").read_text().strip().split(": ", 1)
    owner = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
    return env, client, owner


def _agent(env, scopes, name):
    env.agent(scopes, name=name)
    return {
        "Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }


def _state(env) -> str:
    """A hash of every experiment table's rows plus the event and idempotency rows."""
    digest = hashlib.sha256()
    with sqlite3.connect(env.state / "tessera.sqlite3") as connection:
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND (name LIKE 'experiment%'"
                " OR name LIKE '%idempotency%' OR name='events') ORDER BY name"
            )
        ]
        assert "experiment_definitions" in tables and "events" in tables
        for table in tables:
            rows = connection.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall()  # noqa: S608
            digest.update(json.dumps([table, rows], default=str).encode())
    return digest.hexdigest()


def test_invalid_plan_returns_field_errors_and_writes_nothing(tmp_path):
    env, client, owner = _world(tmp_path)
    before = _state(env)
    bad_base = plan(title="", dates={"start": "2026-01-05"})
    response = client.post(VALIDATE, json={"content": bad_base}, headers=owner)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["valid"] is False and body["digest"] is None
    paths = {error["path"] for error in body["errors"]}
    assert {"title", "dates.end"} <= paths
    assert all(error["message"] for error in body["errors"])

    extension = synthetic_plan_content(embargo_sessions="not a number")
    bad_extension = plan(extensions={"synthetic": extension, "unknown_example": {}})
    response = client.post(VALIDATE, json={"content": bad_extension}, headers=owner)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["valid"] is False and body["digest"] is None
    paths = {error["path"] for error in body["errors"]}
    assert paths == {"extensions.synthetic.embargo_sessions", "extensions.unknown_example"}
    assert _state(env) == before


def test_valid_placeholder_plan_returns_its_digest(tmp_path):
    env, client, owner = _world(tmp_path)
    before = _state(env)
    content = plan()
    response = client.post(VALIDATE, json={"content": content}, headers=owner)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "valid": True,
        "errors": [],
        "digest": validate_experiment_content(content)[1],
        "note": NOTE,
    }
    assert _state(env) == before


def test_a_valid_dry_run_says_it_does_not_promise_a_lock(tmp_path):
    env, client, owner = _world(tmp_path)
    for content in (plan(), plan(title="")):
        response = client.post(VALIDATE, json={"content": content}, headers=owner)
        assert response.status_code == 200, response.text
        assert response.json()["note"] == NOTE
    assert "will lock" not in NOTE and "further checks" in NOTE


class _Raises:
    @classmethod
    def model_validate(cls, data):
        raise RuntimeError("secret")


def _raising_hook():
    raise RuntimeError("secret")


@pytest.mark.parametrize(
    ("hook", "name"),
    [(_raising_hook, "the hook raises"), (lambda: _Raises, "validation raises")],
)
def test_a_failing_module_hook_is_an_error_entry_not_a_500(
    tmp_path, monkeypatch, caplog, hook, name
):
    env, client, owner = _world(tmp_path)
    monkeypatch.setattr(synthetic(), "experiment_extension_model", hook)
    before = _state(env)
    response = client.post(VALIDATE, json={"content": plan()}, headers=owner)
    assert response.status_code == 200, (name, response.text)
    body = response.json()
    assert body["valid"] is False and body["digest"] is None
    assert body["errors"] == [
        {
            "path": "extensions.synthetic",
            "message": "the module's validation failed (RuntimeError)",
        }
    ]
    assert "secret" not in response.text
    assert _state(env) == before
    _logged(caplog, "'synthetic'")


def _logged(caplog, where):
    """The server keeps the failure: one error record naming the class, with its traceback."""
    records = [
        record
        for record in caplog.records
        if record.name == "tessera_control.research_experiment_validate_api"
    ]
    assert len(records) == 1
    message = records[0].getMessage()
    assert where in message and "RuntimeError" in message
    assert records[0].exc_info is not None and "secret" in str(records[0].exc_info[1])


def test_a_failing_final_content_check_is_an_error_entry_not_a_500(tmp_path, monkeypatch, caplog):
    from tessera_control import research_experiment_validate_api as api

    def failing(content):
        raise RuntimeError("secret")

    env, client, owner = _world(tmp_path)
    monkeypatch.setattr(api, "validate_experiment_content", failing)
    response = client.post(VALIDATE, json={"content": plan()}, headers=owner)
    assert response.status_code == 200, response.text
    assert response.json()["errors"] == [
        {"path": "", "message": "validation failed (RuntimeError)"}
    ]
    assert "secret" not in response.text
    _logged(caplog, "dry-run plan validation")


def test_validation_needs_the_read_scope_not_propose(tmp_path):
    env, client, _owner = _world(tmp_path)
    reader = _agent(env, ["experiments:read"], "reader")
    proposer = _agent(env, ["experiments:propose"], "proposer")
    before = _state(env)
    assert client.post(VALIDATE, json={"content": plan()}, headers=reader).status_code == 200
    assert client.post(VALIDATE, json={"content": plan()}, headers=proposer).status_code == 403
    assert client.get(SCHEMA, headers=proposer).status_code == 403
    assert _state(env) == before


def test_schema_read_lists_the_experiment_and_extension_schemas(tmp_path):
    env, client, owner = _world(tmp_path)
    before = _state(env)
    response = client.get(SCHEMA, headers=owner)
    assert response.status_code == 200, response.text
    body = response.json()
    assert "dates" in body["experiment"]["properties"]
    synthetic = next(item for item in body["extensions"] if item["namespace"] == "synthetic")
    assert synthetic["module_id"] == "tessera.synthetic" and synthetic["registered"] is False
    assert "embargo_sessions" in synthetic["json_schema"]["properties"]

    one = client.get(SCHEMA, params={"namespace": "synthetic"}, headers=owner)
    assert one.status_code == 200 and [e["namespace"] for e in one.json()["extensions"]] == [
        "synthetic"
    ]
    missing = client.get(SCHEMA, params={"namespace": "unknown_example"}, headers=owner)
    assert missing.status_code == 404
    assert _state(env) == before


def test_a_trading_plan_with_gate_output_alone_is_refused_with_its_code(tmp_path, monkeypatch):
    """``plan_gate_output_without_stage`` reaches the caller in the validation message: the
    dry run's field error on ``extensions.trading.scoring``, and the create route's 400
    ``invalid`` detail (neither route has a per-error code field)."""
    from trading_package import install_trading, trading_plan_content

    install_trading(monkeypatch)
    reset_modules()
    env, client, owner = _world(tmp_path)
    before = _state(env)
    extension = trading_plan_content()
    extension["scoring"] = dict(extension["scoring"], gate_output="out/returns.json")
    content = plan(extensions={"trading": extension})
    response = client.post(VALIDATE, json={"content": content}, headers=owner)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["valid"] is False and body["digest"] is None
    [error] = body["errors"]
    assert error["path"] == "extensions.trading.scoring"
    assert "plan_gate_output_without_stage: scoring.gate_output requires" in error["message"]
    created = client.post(
        "/experiment-definitions",
        json={"content": content},
        headers=owner | {"Idempotency-Key": "create-gate-output-alone"},
    )
    assert created.status_code == 400, created.text
    assert created.json()["code"] == "invalid"
    assert "plan_gate_output_without_stage" in created.json()["detail"]
    assert _state(env) == before
