"""The read-only policy and change history diagnostic. Everything is synthetic."""

from __future__ import annotations

import json
import sqlite3

import pytest
from tessera_trading import policy_history as history
from tessera_trading import risk_regime, summary
from tessera_trading.policy_history_surfaces import POLICY_HISTORY_PATH as PATH
from tessera_trading.risk_limits_surfaces import RISK_LIMITS_PATH
from test_trading_promotion_readiness import PLAN_REF, _configure
from test_trading_risk_regime import PLAN, _owner
from test_trading_summary import _agent, _dump, _files, _instance, trading

__all__ = ["trading"]  # the shared fixture

IDENT, DIGEST = PLAN_REF["experiment_ref"].split("@")
SECRET = "synthetic-private-text"
MODULE = "tessera.trading"
LOCAL, OTHER = "org_local", "org_other"
READER = ("data:read", "modules:read")


def _read(client, headers, **params):
    answer = client.get(PATH, headers=headers, params=params)
    assert answer.status_code == 200, answer.text
    history.PolicyHistoryOut.model_validate(answer.json())
    return answer.json()


def _at(minute):
    return f"2026-02-01T00:{minute:02}:00Z"


def _insert(env, table, row):
    marks = ",".join("?" for _ in row)
    env.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({marks})", *row.values())


def _principal(env, role="human", org=LOCAL):
    return env.query("SELECT id FROM principals WHERE role=? AND org_id=?", role, org)[0]["id"]


def _decided(status, minute, by, closed_as):
    if status == "proposed":
        return {}
    return {
        "decided_at": _at(minute),
        "decided_by": by,
        "rationale": SECRET,
        "approval_class": closed_as,
    }


def _proposal(env, name, minute, action="configure", status="approved", config=None, **changes):
    """The row that the module commands leave, proposed one minute before its decision."""
    by = changes.pop("by", None) or _principal(env)
    row = {
        "id": f"modprop_{name}",
        "module_id": MODULE,
        "action": action,
        "status": status,
        "config_json": json.dumps(config or {"mode": "data_only"}),
        "config_digest": "c" * 64,
        "module_version": "0.1.0",
        "module_digest": "d" * 64,
        "proposal_digest": "e" * 64,
        "expected_revision": 0,
        "created_at": _at(minute - 1),
        "created_by": by,
        "created_credential_id": "credential_private",
        "created_org_id": LOCAL,
        **_decided(status, minute, by, changes.pop("closed_as", "human_session")),
        **changes,
    }
    _insert(env, "research_module_proposals", row)


def _plan(
    env, ident, minute, version=1, status="locked", org=LOCAL, extension="trading", **changes
):
    if version == 1:
        row = {
            "id": ident,
            "kind": "plan",
            "title": SECRET,
            "org_id": org,
            "created_at": _at(0),
            "created_by": _principal(env),
        }
        _insert(env, "experiment_definitions", row)
    by = _principal(env)
    row = {
        "id": f"rexver_{ident[5:]}_{version}",
        "experiment_id": ident,
        "version": version,
        "status": status,
        "content_json": json.dumps({"title": SECRET, "extensions": {extension: {"cap": SECRET}}}),
        "content_digest": DIGEST,
        "proposal_digest": "e" * 64,
        "created_at": _at(minute - 1),
        "created_by": by,
        "created_org_id": org,
        **_decided(status, minute, by, "human_session"),
        **changes,
    }
    _insert(env, "experiment_definition_versions", row)


def _lock(env, monkeypatch):
    _configure(env, PLAN_REF)
    for module in (summary, risk_regime):
        monkeypatch.setattr(module, "locked_plan_extension", lambda _path: PLAN)


def _ids(body):
    return [change["id"] for change in body["history"]["changes"]]


# -- the policy in force -------------------------------------------------------------------


def test_the_policy_is_that_of_the_risk_limits_and_its_digest_is_the_owners(
    tmp_path, trading, monkeypatch
):
    env, client = _instance(tmp_path)
    _lock(env, monkeypatch)
    owner, agent = _read(client, _owner(env), mode="dry_run"), _read(client, _agent(env))
    assert (owner["mode"], agent["mode"]) == ("dry_run", "paper")
    assert (owner["policy"]["experiment_id"], owner["policy"]["digest"]) == (IDENT, DIGEST)
    assert agent["policy"]["state"] == "owner_only"
    assert IDENT not in json.dumps(agent) and DIGEST not in json.dumps(agent)
    for body, headers in ((owner, _owner(env)), (agent, _agent(env, name="second"))):
        limits = client.get(RISK_LIMITS_PATH, headers=headers).json()
        assert body["policy"] == limits["policy"] and body["posture"] == limits["posture"]
        assert body["kill_switch"] == limits["guardrails"]["kill_switch"]
        assert body["live_execution"]["status"] == "disabled"
    assert owner["module"] == {
        "state": "recorded",
        "enabled": True,
        "revision": 1,
        "module_version": "0.1.0",
        "updated_at": "2026-01-01T00:00:00Z",
    }


# -- the history ---------------------------------------------------------------------------


def test_without_records_the_history_is_empty(tmp_path, trading):
    env, client = _instance(tmp_path)
    body = _read(client, _owner(env))
    assert body["history"] == {
        "state": "none_recorded",
        "plan_changes": "included",
        "total": 0,
        "truncated": False,
        "changes": [],
    }
    assert body["module"]["state"] == "not_recorded" and body["module"]["enabled"] is None
    assert body["policy"]["state"] == "not_configured"


def test_changes_are_newest_first_with_their_outcome(tmp_path, trading):
    env, client = _instance(tmp_path)
    _proposal(env, "enable", 10, "enable")
    _plan(env, IDENT, 20)
    _proposal(env, "plan", 30, config=PLAN_REF)
    _proposal(env, "closed", 30, status="rejected", closed_as="superseded", decided_by="system")
    _proposal(env, "back", 40, status="rejected", closed_as="withdrawn")
    _proposal(env, "no", 45, status="rejected")
    _proposal(env, "off", 50, "disable")
    _proposal(env, "open", 56, "enable", status="proposed")
    found = _read(client, _owner(env))["history"]
    assert (found["state"], found["total"], found["truncated"]) == ("recorded", 8, False)
    seen = [(c["at"], c["kind"], c["status"], c["actor"]) for c in found["changes"]]
    assert seen == [
        (_at(55), "module_enable", "proposed", "human"),
        (_at(50), "module_disable", "approved", "human"),
        (_at(45), "module_configure", "rejected", "human"),
        (_at(40), "module_configure", "withdrawn", "human"),
        (_at(30), "module_configure", "superseded", "system"),
        (_at(30), "module_configure", "approved", "human"),
        (_at(20), "plan_lock", "locked", "human"),
        (_at(10), "module_enable", "approved", "human"),
    ]
    by_id = {change["id"]: change for change in found["changes"]}
    applied, lock = by_id["modprop_plan"], by_id[f"rexver_{IDENT[5:]}_1"]
    assert applied["configured_mode"] == "plan" and applied["proposed_at"] == _at(29)
    assert applied["actor_id"] == _principal(env)
    assert (applied["experiment_id"], applied["digest"]) == (IDENT, DIGEST)
    assert (lock["experiment_id"], lock["version"], lock["digest"]) == (IDENT, 1, DIGEST)
    assert by_id["modprop_enable"]["configured_mode"] == "data_only"
    assert by_id["modprop_off"]["configured_mode"] is None  # it repeats the stored one
    assert by_id["modprop_closed"]["actor_id"] is None


def test_the_history_is_bounded_and_keeps_the_newest_of_both_kinds(tmp_path, trading):
    env, client = _instance(tmp_path)
    for minute in range(1, 25):
        _proposal(env, f"m{minute}", minute)
    _plan(env, IDENT, 30)
    found = _read(client, _owner(env))
    assert (found["history"]["total"], found["history"]["truncated"]) == (25, True)
    assert _ids(found) == [f"rexver_{IDENT[5:]}_1", *(f"modprop_m{n}" for n in range(24, 5, -1))]
    assert len(_ids(found)) == history.MAX_CHANGES == 20


def test_a_reader_gets_no_plan_reference_or_account_and_no_sign_of_a_plan(tmp_path, trading):
    env, client = _instance(tmp_path)
    _proposal(env, "plan", 10, config=PLAN_REF)
    _plan(env, IDENT, 20)
    answer = _read(client, _agent(env, READER))
    [change] = answer["history"]["changes"]
    assert (answer["history"]["total"], answer["history"]["plan_changes"]) == (1, "owner_only")
    assert (change["kind"], change["actor"]) == ("module_configure", "human")
    for name in ("actor_id", "experiment_id", "version", "digest"):
        assert change[name] is None
    text = json.dumps(answer)
    for private in (IDENT, IDENT[5:], DIGEST, _principal(env)):
        assert private not in text


def test_module_changes_need_modules_read(tmp_path, trading):
    env, client = _instance(tmp_path)
    _configure(env, {"mode": "data_only"})
    _proposal(env, "m", 10)
    body = _read(client, _agent(env))
    assert body["module"]["state"] == body["history"]["state"] == "restricted"
    assert body["module"]["enabled"] is None and body["module"]["revision"] is None
    assert body["history"]["changes"] == [] and body["history"]["total"] is None
    assert body["posture"]["state"] == "data_only"  # as every diagnostic says


def test_other_organizations_and_other_modules_are_left_out(tmp_path, trading):
    env, client = _instance(tmp_path)
    env.execute("INSERT INTO organizations VALUES (?,?,?)", OTHER, "Other", _at(0))
    env.execute(
        "INSERT INTO principals (id, org_id, role, token_hash, created_at) VALUES (?,?,?,?,?)",
        "principal_other",
        OTHER,
        "human",
        "f" * 64,
        _at(0),
    )
    _proposal(env, "ours", 10, by="principal_other")
    _proposal(env, "theirs", 11, created_org_id=OTHER)
    _proposal(env, "robotics", 12, module_id="tessera.robotics")
    _plan(env, "rexp_theirs", 13, org=OTHER)
    _plan(env, "rexp_robotics", 14, extension="robotics")
    body = _read(client, _owner(env))
    assert _ids(body) == ["modprop_ours"] and body["history"]["total"] == 1
    [change] = body["history"]["changes"]
    assert (change["actor"], change["actor_id"]) == ("unknown", None)
    assert "principal_other" not in json.dumps(body)


def test_a_version_that_drops_the_trading_part_still_belongs_to_the_plan(tmp_path, trading):
    env, client = _instance(tmp_path)
    _plan(env, IDENT, 10)
    _plan(env, IDENT, 20, version=2, extension="robotics")
    versions = [c["version"] for c in _read(client, _owner(env))["history"]["changes"]]
    assert versions == [2, 1]


def test_no_configuration_rationale_credential_or_path_is_returned(tmp_path, trading):
    env, client = _instance(tmp_path)
    _proposal(env, "odd", 10, config={"mode": "data_only", "token": SECRET})
    _proposal(env, "plain", 11)
    _plan(env, IDENT, 12)
    body = _read(client, _owner(env))
    assert {c["id"]: c["configured_mode"] for c in body["history"]["changes"]}[
        "modprop_odd"
    ] is None
    text = json.dumps(body)
    hidden = (SECRET, "credential_private", str(tmp_path), "c" * 64, "d" * 64, "e" * 64, "token")
    for private in hidden:
        assert private not in text, private


# -- storage -------------------------------------------------------------------------------


def test_unreadable_records_are_a_state_and_not_an_error(tmp_path, trading, monkeypatch):
    env, client = _instance(tmp_path)

    def locked(*_args, **_kwargs):
        raise sqlite3.OperationalError(f"{SECRET} at {tmp_path}")

    with monkeypatch.context() as patch:
        patch.setattr(history, "module_change_records", locked)
        body = _read(client, _owner(env))
        assert body["module"]["state"] == body["history"]["state"] == "unreadable"
        assert body["history"]["changes"] == [] and body["history"]["total"] is None
    with monkeypatch.context() as patch:
        patch.setattr(history, "posture", locked)
        found = _read(client, _owner(env))
        assert found["posture"]["state"] == "not_determined"
        assert found["policy"]["state"] == "unreadable"
        assert found["history"]["state"] == "none_recorded"
    assert SECRET not in json.dumps([body, found])


def test_a_stored_configuration_that_is_not_json_is_a_state(tmp_path, trading):
    env, client = _instance(tmp_path)
    _configure(env, {"mode": "data_only"})
    env.execute("UPDATE research_module_state SET config_json='{'")
    _proposal(env, "bad", 10, config_json="{")
    body = _read(client, _owner(env))
    assert body["posture"]["plan"] == body["policy"]["state"] == "unreadable"
    assert body["module"]["enabled"] is True
    assert body["history"]["changes"][0]["configured_mode"] is None


def test_nothing_is_written(tmp_path, trading, monkeypatch):
    env, client = _instance(tmp_path)
    _lock(env, monkeypatch)
    _proposal(env, "m", 10)
    _plan(env, IDENT, 20)
    for headers in (_owner(env), _agent(env, READER)):
        _read(client, headers)  # the first call of a credential may record its use
        before = _files(tmp_path), _dump(env)
        _read(client, headers)
        assert (_files(tmp_path), _dump(env)) == before


# -- the route -----------------------------------------------------------------------------


def test_credentials_then_live_refusal_then_the_module_gate(tmp_path, trading):
    env, client = _instance(tmp_path)
    reader = _agent(env)
    stranger = _agent(env, ("modules:read",), "stranger")
    trading["on"] = False
    live = {"mode": "live"}
    for params in ({}, live):
        assert client.get(PATH, params=params).status_code == 401
        assert client.get(PATH, params=params, headers=stranger).status_code == 403
    for params in (live, {"execute": "true"}, {"place_orders": "1"}, {"live": "yes"}):
        refused = client.get(PATH, params=params, headers=reader)
        assert refused.status_code == 409, params
        assert refused.json()["code"] == "live_execution_refused", params
    for headers in (reader, _owner(env)):
        disabled = client.get(PATH, headers=headers)
        assert disabled.status_code == 409
        assert disabled.json()["code"] == "trading_module_disabled"


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_the_route_only_reads(tmp_path, trading, method):
    env, client = _instance(tmp_path)
    assert getattr(client, method)(PATH, headers=_owner(env)).status_code == 405
