"""Re-running a campaign that does not exist, or that the caller may not read, is a plain 404: the
campaign is looked up before the idempotency key, and nothing is recorded."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from test_campaign_rerun import (
    ACTIONS,
    _failed_after_one_success,
    _local_docker_worker,  # noqa: F401 - autouse fixture
    _rerun,
)

from tessera_control import agent_campaign_ops
from tessera_control.api import create_app
from tessera_control.approval_trust import CAMPAIGN_DELEGATION_KEY
from tessera_control.store import NotFound, canonical_digest

MISSING = "campaign_does_not_exist"


def _counts(env):
    return [
        env.query(f"SELECT count(*) AS n FROM {table}")[0]["n"]
        for table in ("idempotency", "campaigns")
    ]


def test_the_route_answers_404_whatever_the_key_was_used_for(tmp_path):
    world, cid = _failed_after_one_success(tmp_path)
    env = world.env
    client = TestClient(create_app(env.state))
    token = (env.state / "owner.header").read_text().split("Bearer ", 1)[1].strip()

    def post(campaign_id, key, body):
        return client.post(
            f"/campaigns/{campaign_id}/rerun",
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": key},
            json=body,
        )

    used = {"budget_cap_cents": 4}
    first = post(cid, "used-key", used)
    assert first.status_code == 201
    before = _counts(env)
    for key, body in [
        ("fresh-key", {}),
        ("used-key", used),
        ("used-key", {"budget_cap_cents": 3}),
        ("used-key", {"mode": "identical"}),
    ]:
        refused = post(MISSING, key, body)
        assert (refused.status_code, refused.json()["code"]) == (404, "not_found"), (key, body)
    assert _counts(env) == before
    # The refusals did not take the key away from the request that owns it.
    assert post(cid, "used-key", used).json() == first.json()


def test_an_agent_and_a_delegated_caller_get_not_found_for_a_missing_or_unreadable_one(tmp_path):
    world, cid = _failed_after_one_success(tmp_path)
    env = world.env
    agent = env.agent(ACTIONS, "steerer")
    _rerun(world, agent, cid, "used-key", budget_cap_cents=4)
    delegated = {**agent, CAMPAIGN_DELEGATION_KEY: {"campaign_id": cid, "intent_id": "intent_no"}}
    # Another principal's campaign answers like a missing one.
    env.execute("UPDATE campaigns SET submitted_by_principal_id=? WHERE id=?", env.owner["id"], cid)
    before = _counts(env)
    for actor in (agent, delegated):
        for target in (MISSING, cid):
            for key, body in [
                ("fresh-key", {}),
                ("used-key", {"budget_cap_cents": 4}),
                ("used-key", {"budget_cap_cents": 3}),
            ]:
                with pytest.raises(NotFound, match="Campaign was not found"):
                    env.store.rerun_campaign(actor, target, key, canonical_digest(body), body)
    assert _counts(env) == before


def test_a_campaign_unreadable_by_the_time_of_the_write_is_not_found(tmp_path, monkeypatch):
    """The re-check under the write lock answers 404 too, not a 409."""
    world, cid = _failed_after_one_success(tmp_path)
    env = world.env
    agent = env.agent(ACTIONS, "steerer")
    env.execute("UPDATE campaigns SET submitted_by_principal_id=? WHERE id=?", agent["id"], cid)
    monkeypatch.setattr(agent_campaign_ops, "check_retry", lambda *a, **k: "infrastructure")
    submit = env.store.submit_campaign

    def lose_access(*args, **kwargs):
        env.execute(
            "UPDATE campaigns SET submitted_by_principal_id=? WHERE id=?", env.owner["id"], cid
        )
        return submit(*args, **kwargs)

    monkeypatch.setattr(env.store, "submit_campaign", lose_access)
    before = _counts(env)
    with pytest.raises(NotFound, match="Campaign was not found"):
        body = {"budget_cap_cents": 4}
        env.store.rerun_campaign(agent, cid, "late", canonical_digest(body), body)
    assert _counts(env) == before
