"""Credentials, then a live-execution request, then the module gate, even when a later
parameter (`limit`, `offset` or `season_id`) is malformed: a malformed page is a 422 only for a
caller that passed every earlier check."""

from __future__ import annotations

from tessera_trading.inspection_surfaces import VIEWS
from tessera_trading.preview_surfaces import PREVIEW_PATH
from test_trading_summary import _agent, _instance, trading

__all__ = ["trading"]  # the shared fixture

PATHS = [view.path.format(season_id="s1") for view in VIEWS] + [PREVIEW_PATH]
RANKINGS = next(view.path for view in VIEWS if "{season_id}" in view.path)
MALFORMED = ["limit=0", "limit=x", "limit=101", "offset=-1", "offset=y"]


def _code(answer):
    return answer.status_code, answer.json().get("code")


def test_a_malformed_page_never_precedes_credentials_or_the_live_refusal(tmp_path, trading):
    env, client = _instance(tmp_path)
    reader, other = _agent(env), _agent(env, ["experiments:read"], "other")
    for path in PATHS:
        for bad in MALFORMED:
            assert client.get(f"{path}?{bad}").status_code in {401, 403}, (path, bad)
            assert client.get(f"{path}?{bad}&mode=live", headers=other).status_code == 403
            assert _code(client.get(f"{path}?{bad}&mode=live", headers=reader)) == (
                409,
                "live_execution_refused",
            ), (path, bad)
            assert _code(client.get(f"{path}?{bad}", headers=reader)) == (422, "invalid_request")


def test_a_malformed_page_never_precedes_the_module_gate(tmp_path, trading):
    env, client = _instance(tmp_path)
    reader = _agent(env)
    trading["on"] = False
    for path in PATHS:
        assert _code(client.get(f"{path}?limit=0", headers=reader)) == (
            409,
            "trading_module_disabled",
        ), path


def test_a_malformed_season_id_never_precedes_credentials_or_the_live_refusal(tmp_path, trading):
    env, client = _instance(tmp_path)
    reader, other = _agent(env), _agent(env, ["experiments:read"], "other")
    for bad in ("S1", "a" * 65, "s1%0A"):
        path = RANKINGS.format(season_id=bad)
        assert client.get(path, params={"mode": "live"}).status_code in {401, 403}, bad
        assert client.get(path, headers=other, params={"mode": "live"}).status_code == 403, bad
        assert _code(client.get(path, headers=reader, params={"mode": "live"})) == (
            409,
            "live_execution_refused",
        ), bad
        assert _code(client.get(path, headers=reader)) == (422, "invalid_request"), bad


def test_the_page_and_season_schema_keep_their_bounds(tmp_path, trading):
    env, client = _instance(tmp_path)
    schema = client.app.openapi()["paths"]
    for path in ("/trading/inspect/stress", RANKINGS, PREVIEW_PATH):
        params = {p["name"]: p["schema"] for p in schema[path]["get"]["parameters"]}
        assert params["limit"]["type"] == "integer" and params["limit"]["minimum"] == 1
        assert params["offset"]["type"] == "integer" and params["offset"]["minimum"] == 0
    season = {p["name"]: p["schema"] for p in schema[RANKINGS]["get"]["parameters"]}
    assert "pattern" in season["season_id"]


def test_valid_pages_are_still_served(tmp_path, trading):
    env, client = _instance(tmp_path)
    reader = _agent(env)
    for path in PATHS:
        answer = client.get(path, headers=reader, params={"limit": "2", "offset": "0"})
        assert answer.status_code == 200, (path, answer.text)
        assert answer.json()["page"]["limit"] == 2
