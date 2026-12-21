"""data API refusals carry a machine-readable ``code`` for agent-loop tools."""

from __future__ import annotations

import pytest
from test_research_data_api import _agent, _ingest, _post, _world


def test_data_refusals_carry_codes(tmp_path):
    env, client, owner = _world(tmp_path)
    reader = _agent(env, ["data:read"], "reader")
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    denied = _ingest(client, reader)
    assert (denied.status_code, denied.json()["code"]) == (403, "forbidden")
    unknown = _ingest(client, proposer, "p1", connector_id="vendor.nope")
    assert (unknown.status_code, unknown.json()["code"]) == (409, "connector_unknown")
    assert unknown.json()["detail"].startswith("connector_unknown: ")
    row = _ingest(client, proposer, "p2").json()
    stale = _post(
        client, f"/data/ingests/{row['id']}/run", {"expected_request_digest": "0" * 64}, owner, "r"
    )
    assert (stale.status_code, stale.json()["code"]) == (409, "data_request_digest_stale")
    missing = client.get("/data/requests/dreq_" + "0" * 32, headers=reader)
    assert missing.status_code == 404 and missing.json()["code"] == "not_found"
    bad = _post(client, "/data/ingests", {"connector_id": "local.files"}, proposer, "p3")
    assert bad.json() == {"detail": "Invalid request.", "code": "invalid_request"}


@pytest.fixture
def fold_world(tmp_path, monkeypatch):
    from test_fold_cut_builder import make_world

    return make_world(tmp_path, monkeypatch)


def test_fold_cut_refusals_carry_codes(fold_world):
    world = fold_world
    """One case per fold-cut code (ADR 0342), through the dry-run route."""
    from test_fold_cut_builder import SEALED, SUMMER, WINTER, body, dry_run, make_lock

    from tessera_control.fold_cut_builder import sessions_sha256
    from tessera_control.research_data_api import DATA_CONFLICT_CODES

    lock = make_lock(world, WINTER)

    def code(payload):
        response = dry_run(world, payload)
        assert response.status_code == 409, response.text
        assert response.json()["detail"].startswith(response.json()["code"] + ": ")
        return response.json()["code"]

    assert code(body([lock], connector_id="vendor.nope")) == "connector_unknown"
    world.plan.broken = True
    assert code(body([lock])) == "plan_unresolvable"
    world.plan.broken = False
    world.plan.tail = 20
    assert code(body([lock])) == "fold_cut_lock_not_policy_fold"
    world.plan.tail = 30
    short = [day for day in body([lock])["sessions"] if day != "2031-12-17"]
    assert code(body([lock], sessions=short)) == "fold_cut_sessions_unpinned"
    world.plan.pins["short"] = sessions_sha256(short)
    assert code(body([lock], sessions=short, sessions_pin="short")) == (
        "fold_cut_sessions_mismatch"
    )
    early = body([lock], roles=["sealed"], sealed_as_of=f"{SEALED[1]}T12:00:00Z")
    assert code(early) == "fold_cut_sealed_incomplete"
    pre = body([lock], roles=["pre_test"], pre_test_last="2031-01-02")
    assert code(pre) == "fold_cut_pre_test_reaches_test"
    world.plan.sealed = ("2031-06-20", SEALED[1])
    summer = make_lock(world, SUMMER, sealed_keys=("2031-07-02", SEALED[1]))
    assert code(body([summer], roles=["train", "test"])) == "fold_cut_reaches_sealed_window"
    for name in (
        "plan_unresolvable",
        "fold_cut_lock_not_policy_fold",
        "fold_cut_sessions_mismatch",
        "fold_cut_sessions_unpinned",
        "fold_cut_reaches_sealed_window",
        "fold_cut_sealed_incomplete",
        "fold_cut_pre_test_reaches_test",
    ):
        assert name in DATA_CONFLICT_CODES


def test_sealed_window_refusals_carry_codes(tmp_path, monkeypatch):
    """ADR 0345: ``sealed_window_refused`` and ``plan_seal_unreadable`` are data conflict
    codes, documented on every route that raises them, and carried as the response code."""
    from synthetic_module_fixture import install_synthetic
    from test_sealed_window_by_date import lock, propose

    from tessera_control import research_modules
    from tessera_control.research_data_api import DATA_CONFLICT_CODES, router

    install_synthetic(monkeypatch)
    try:
        env, client, owner = _world(tmp_path)
        proposer = _agent(env, ["data:read", "data:propose"], "proposer")
        lock(env)
        sealed = propose(client, proposer)
        assert (sealed.status_code, sealed.json()["code"]) == (409, "sealed_window_refused")
        assert sealed.json()["detail"].startswith("sealed_window_refused: ")
        module = __import__("synthetic_research_module")
        monkeypatch.setattr(module, "plan_sealed_windows", lambda extension: None)
        unreadable = propose(client, proposer)
        assert (unreadable.status_code, unreadable.json()["code"]) == (409, "plan_seal_unreadable")
    finally:
        research_modules._DISCOVERY.clear()
    for name in ("sealed_window_refused", "plan_seal_unreadable", "cut_not_ready"):
        assert name in DATA_CONFLICT_CODES
    documented = {
        f"{method} {route.path}": route.responses[409]["description"]
        for route in router.routes
        for method in route.methods
        if 409 in route.responses
    }
    for key in (
        "POST /data/cuts",
        "POST /data/cuts/{request_id}/execute",
        "GET /data/cuts/{request_id}/export",
        "GET /data/cuts/{request_id}/availability",
        "POST /data/fold-cuts",
        "POST /data/fold-cuts/plan",
    ):
        assert "`sealed_window_refused`" in documented[key], key
        assert "`plan_seal_unreadable`" in documented[key], key
