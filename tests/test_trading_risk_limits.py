"""The read-only active risk limits diagnostic. Everything is synthetic."""

from __future__ import annotations

import json

import pytest
from tessera_trading import risk_limits as limits
from tessera_trading import risk_regime, summary
from tessera_trading.risk_limits_surfaces import RISK_LIMITS_PATH as PATH
from tessera_trading.risk_regime_surfaces import RISK_REGIME_PATH
from tessera_trading.summary import KillSwitchOut
from test_trading_promotion_readiness import PLAN_REF, _configure
from test_trading_risk_regime import LIMITS, PLAN, UNSET, _owner
from test_trading_summary import _agent, _dump, _files, _instance, trading

__all__ = ["trading"]  # the shared fixture

NO_POLICY = {"state": "not_configured", "experiment_id": None, "digest": None, "source": None}


def _read(client, headers, **params):
    answer = client.get(PATH, headers=headers, params=params)
    assert answer.status_code == 200, answer.text
    limits.RiskLimitsOut.model_validate(answer.json())
    return answer.json()


def _locked(env, monkeypatch, extension=PLAN):
    """A locked plan: its reference in the config, and a readable Trading extension."""
    _configure(env, PLAN_REF)
    for module in (summary, risk_regime):
        monkeypatch.setattr(module, "locked_plan_extension", lambda _path: extension)


def _switch(monkeypatch, state):
    found = KillSwitchOut(state=state, source="operator_config", detail=f"Switch: {state}.")
    monkeypatch.setattr(risk_regime, "kill_switch", lambda: found)


def _notices(body):
    return {notice["code"]: notice for notice in body["notices"]}


# -- mode, limits and policy ---------------------------------------------------------------


def test_data_only_has_no_limits_and_is_a_block(tmp_path, trading):
    env, client = _instance(tmp_path)
    _configure(env, {"mode": "data_only"})
    body = _read(client, _owner(env), mode="dry_run")
    rails = body["guardrails"]
    assert body["mode"] == "dry_run"
    assert (body["posture"]["state"], body["posture"]["plan"]) == ("data_only", "none")
    assert body["posture"]["execution"] == rails["execution"] == "paper_only"
    assert body["live_execution"]["status"] == rails["live_execution"]["status"] == "disabled"
    assert all(rails[name] == UNSET for name in LIMITS)
    assert body["policy"] == NO_POLICY
    assert _notices(body)["data_only"]["severity"] == "block"
    assert "no_locked_plan" not in _notices(body)  # one fact, one notice


def test_paper_mode_shows_plan_values_and_digest_to_the_owner_only(tmp_path, trading, monkeypatch):
    env, client = _instance(tmp_path)
    _locked(env, monkeypatch)
    owner, agent = _read(client, _owner(env)), _read(client, _agent(env))
    for body in (owner, agent):
        assert (body["posture"]["state"], body["guardrails"]["plan"]) == ("paper", "locked")
        assert not [n for n in body["notices"] if n["subject"] == "posture"]
    rails = owner["guardrails"]
    assert rails["max_gross_exposure"] == {
        "state": "configured",
        "value": 0.8,
        "source": "locked_plan",
    }
    assert rails["max_position_weight"]["value"] == 0.05
    for name in ("drawdown_cap", "max_net_exposure", "max_daily_turnover"):
        assert rails[name] == UNSET
    ident, digest = PLAN_REF["experiment_ref"].split("@")
    assert owner["policy"] == {
        "state": "configured",
        "experiment_id": ident,
        "digest": digest,
        "source": "module_config",
    }
    for name in ("max_gross_exposure", "max_position_weight"):
        hidden = agent["guardrails"][name]
        assert (hidden["state"], hidden["value"]) == ("owner_only", None)
    assert agent["policy"] == {**NO_POLICY, "state": "owner_only", "source": "module_config"}
    text = json.dumps(agent)
    assert ident not in text and digest not in text


def test_the_limits_are_those_of_the_risk_regime_route(tmp_path, trading, monkeypatch):
    env, client = _instance(tmp_path)
    _locked(env, monkeypatch)
    for headers in (_owner(env), _agent(env)):
        other = client.get(RISK_REGIME_PATH, headers=headers).json()
        assert _read(client, headers)["guardrails"] == other["guardrails"]


def test_a_plan_that_cannot_be_used_is_a_block_and_gives_no_value(tmp_path, trading, monkeypatch):
    env, client = _instance(tmp_path)
    headers = _owner(env)
    _configure(env, PLAN_REF)  # names a plan that this instance does not have
    body = _read(client, headers)
    assert body["posture"]["state"] == "not_determined"
    assert _notices(body)["plan_unreadable"]["severity"] == "block"
    assert body["policy"] == {**NO_POLICY, "state": "unreadable", "source": "module_config"}
    limit = body["guardrails"]["max_position_weight"]
    assert (limit["state"], limit["value"]) == ("unreadable", None)

    _locked(env, monkeypatch, {})
    body = _read(client, headers)
    assert _notices(body)["plan_without_trading"]["severity"] == "block"
    assert body["policy"] == NO_POLICY


def test_without_a_config_nothing_is_guessed(tmp_path, trading, monkeypatch):
    env, client = _instance(tmp_path)
    headers = _owner(env)
    body = _read(client, headers)
    assert body["posture"]["state"] == "not_determined" and body["policy"] == NO_POLICY
    assert _notices(body)["no_locked_plan"]["severity"] == "block"
    # A readable plan whose reference the config does not give: no digest is made up.
    _locked(env, monkeypatch)
    _configure(env, {"mode": "live"})
    body = _read(client, headers)
    assert body["policy"] == {**NO_POLICY, "state": "not_recorded"}
    assert _notices(body)["mode_not_determined"]["severity"] == "warning"


# -- blocks and warnings -------------------------------------------------------------------


def test_a_kill_switch_that_no_setting_names_is_said_to_be_unknown_here(tmp_path, trading):
    env, client = _instance(tmp_path)
    body = _read(client, _agent(env))
    switch = body["guardrails"]["kill_switch"]
    assert (switch["state"], switch["source"]) == ("not_configured", None)
    notice = _notices(body)["kill_switch_not_configured"]
    assert (notice["severity"], notice["detail"]) == ("info", switch["detail"])


@pytest.mark.parametrize(
    ("state", "severity"), [("engaged", "block"), ("unknown", "warning"), ("disengaged", None)]
)
def test_each_kill_switch_state(tmp_path, trading, monkeypatch, state, severity):
    env, client = _instance(tmp_path)
    _locked(env, monkeypatch)
    _switch(monkeypatch, state)
    body = _read(client, _agent(env))
    assert body["guardrails"]["kill_switch"]["state"] == state
    found = [n for n in body["notices"] if n["subject"] == "kill_switch"]
    assert [(n["code"], n["severity"]) for n in found] == (
        [(f"kill_switch_{state}", severity)] if severity else []
    )


def test_the_summarys_issues_are_listed_after_the_blocks(tmp_path, trading):
    env, client = _instance(tmp_path, local_root=str(tmp_path / "gone"))
    headers = _agent(env)
    body = _read(client, headers)
    notice = _notices(body)["archive_missing"]
    assert notice["severity"] == "warning" and notice["subject"] == "trading.synthetic.archive"
    assert str(tmp_path) not in json.dumps(body)
    ranks = [("block", "warning", "info").index(n["severity"]) for n in body["notices"]]
    assert ranks == sorted(ranks) and set(ranks) == {0, 1, 2}
    issues = client.get("/trading/summary", headers=headers).json()["issues"]
    expected = {issue["code"] for issue in issues if issue["subject"] != "posture"}
    assert expected == set(_notices(body)) - {"no_locked_plan"}


def test_a_refused_source_is_a_block_though_the_summary_calls_it_a_warning(tmp_path, trading):
    env, client = _instance(tmp_path, data_class="public")  # the licence label is a licensed one
    headers = _agent(env)
    body = _read(client, headers)
    notice = _notices(body)["custody_tier_mismatch"]
    assert (notice["severity"], notice["subject"]) == ("block", "trading.synthetic.archive")
    assert "refused" in notice["detail"]
    ranks = [("block", "warning", "info").index(n["severity"]) for n in body["notices"]]
    assert ranks == sorted(ranks)
    issues = client.get("/trading/summary", headers=headers).json()["issues"]
    assert {i["code"]: i["severity"] for i in issues}["custody_tier_mismatch"] == "warning"


# -- the route -----------------------------------------------------------------------------


def test_no_season_is_read_and_nothing_is_written(tmp_path, trading, monkeypatch):
    env, client = _instance(tmp_path)
    _locked(env, monkeypatch)

    def refuse(*_args, **_kwargs):
        raise AssertionError("a season was read")

    monkeypatch.setattr(risk_regime, "latest_season", refuse)
    for headers in (_owner(env), _agent(env)):
        _read(client, headers)  # the first call of a credential may record its use
        before = _files(tmp_path), _dump(env)
        _read(client, headers)
        assert (_files(tmp_path), _dump(env)) == before


def test_credentials_then_live_refusal_then_the_module_gate(tmp_path, trading):
    env, client = _instance(tmp_path)
    reader = _agent(env)
    stranger = _agent(env, ("data:propose",), "stranger")
    trading["on"] = False
    live = {"mode": "live"}
    for params in ({}, live):
        assert client.get(PATH, params=params).status_code == 401
        assert client.get(PATH, params=params, headers=stranger).status_code == 403
    for params in (live, {"execute": "true"}, {"place_orders": "1"}, {"live": "yes"}):
        refused = client.get(PATH, params=params, headers=reader)
        assert refused.status_code == 409, params
        assert refused.json()["code"] == "live_execution_refused", params
    disabled = client.get(PATH, headers=reader)
    assert disabled.status_code == 409
    assert disabled.json()["code"] == "trading_module_disabled"
    assert client.post(PATH, headers=reader, json={}).status_code == 405
