"""lock an experiment in two steps (read-only preview, propose-level commit)."""

from __future__ import annotations

from test_research_experiments import (
    _agent,
    _connection,
    _created,
    _delegation,
    _lock,
    _post,
    _world,
    content,
)

from tessera_control import research_experiment_commands as commands
from tessera_control.research_experiment_api import LockPreviewOut


def _preview(client, version, headers):
    response = client.get(f"/experiments/versions/{version['id']}/lock-preview", headers=headers)
    assert response.status_code == 200, response.text
    return LockPreviewOut.model_validate(response.json()).model_dump()


def _commit(client, version, preview, headers, key, **extra):
    body = {
        "preview_digest": preview["preview_digest"],
        "expected_content_digest": version["content_digest"],
        **extra,
    }
    return _post(client, f"/experiments/versions/{version['id']}/lock-commit", body, headers, key)


def _escalations(env):
    connection = _connection(env)
    try:
        return [
            row[0]
            for row in connection.execute(
                "SELECT payload_json FROM operator_audit_events "
                "WHERE event_type='research_experiment.lock_escalated'"
            )
        ]
    finally:
        connection.close()


def test_preview_is_read_only_and_a_proposer_commits_another_agents_version(tmp_path):
    env, client, owner, human = _world(tmp_path)
    author = _agent(env, ["experiments:propose", "experiments:read"], "author")
    locker = _agent(env, ["experiments:propose", "experiments:read"], "locker")
    reader = _agent(env, ["experiments:read"], "reader")
    experiment = _created(client, author, "c1")
    version = experiment["version"]
    preview = _preview(client, version, reader)
    assert preview == _preview(client, version, reader)  # nothing changed, same digest
    assert preview["requires"] == "propose" and preview["blockers"] == []
    assert preview["escalations"] == [] and preview["ledger_writes"] == []
    assert preview["stops"]["stops_campaigns"] == 0 and preview["self_approval"] is False
    assert _preview(client, version, author)["self_approval"] is True
    assert client.get(f"/experiments/{experiment['id']}", headers=reader).json()["state"] == "draft"
    # A reader may not commit; the author's own version escalates; another proposer locks.
    assert _commit(client, version, preview, reader, "k0").status_code == 403
    own = _commit(client, version, preview, author, "k1")
    assert (own.status_code, own.json()["code"]) == (409, "lock_escalated")
    assert own.json()["reasons"] == ["self_approval"] and len(_escalations(env)) == 1
    locked = _commit(client, version, preview, locker, "k2")
    assert locked.status_code == 200, locked.text
    assert locked.json()["status"] == "locked"
    assert locked.json()["approval_class"] == "other_credential"
    assert _preview(client, version, reader)["blockers"] == ["experiment_version_not_pending"]


def test_a_changed_world_makes_the_preview_stale(tmp_path):
    env, client, owner, human = _world(tmp_path)
    locker = _agent(env, ["experiments:propose", "experiments:read"], "locker")
    experiment = _created(client, human, "c1")
    v1 = experiment["version"]
    assert _lock(client, v1, owner, "l1").status_code == 200
    v2 = _post(
        client,
        f"/experiments/{experiment['id']}/versions",
        {"content": content(title="Revised"), "reason": "tightened the wording"},
        human,
        "v2",
    ).json()
    preview = _preview(client, v2, locker)
    assert preview["current_version"] == 1 and preview["amends_version"] == 1
    stale = _commit(client, v2, {"preview_digest": "0" * 64}, locker, "s0")
    assert (stale.status_code, stale.json()["code"]) == (409, "preview_stale")
    # The world moves (the version is withdrawn and proposed again): the old digest is stale.
    withdrawn = _post(
        client,
        f"/experiments/versions/{v2['id']}/withdraw",
        {"expected_content_digest": v2["content_digest"]},
        human,
        "w",
    )
    assert withdrawn.status_code == 200, withdrawn.text
    moved = _commit(client, v2, preview, locker, "s1")
    assert (moved.status_code, moved.json()["code"]) == (409, "preview_stale")


def test_amending_a_plan_campaigns_rely_on_escalates(tmp_path, monkeypatch):
    env, client, owner, human = _world(tmp_path)
    locker = _agent(env, ["experiments:propose", "experiments:read"], "locker")
    experiment = _created(client, human, "c1")
    assert _lock(client, experiment["version"], owner, "l1").status_code == 200
    v2 = _post(
        client,
        f"/experiments/{experiment['id']}/versions",
        {"content": content(title="Revised"), "reason": "tightened the wording"},
        human,
        "v2",
    ).json()
    monkeypatch.setattr(commands, "_bound_by_campaign", lambda connection, eid: True)
    preview = _preview(client, v2, locker)
    assert preview["escalations"] == ["experiment_in_use"]
    refused = _commit(client, v2, preview, locker, "u1")
    assert (refused.status_code, refused.json()["code"]) == (409, "lock_escalated")
    assert refused.json()["reasons"] == ["experiment_in_use"]
    # The owner may commit it (M-10: the owner's decision).
    assert _commit(client, v2, preview, owner, "u2").status_code == 200


def test_a_lock_that_stops_campaigns_needs_decide_delegated_under_d3(tmp_path, monkeypatch):
    env, client, owner, human = _world(tmp_path)
    record = _delegation(env, "d-ok", experiment_rule={"kinds": ["plan"]})
    proposer = _agent(env, ["experiments:propose", "experiments:read"], "proposer")
    decider = _agent(
        env, ["experiments:propose", "experiments:read", "experiments:decide_delegated"], "dec"
    )
    experiment = _created(client, human, "c1")
    version = experiment["version"]
    monkeypatch.setattr(commands, "_lock_impact", lambda connection, version: ([], 2))
    preview = _preview(client, version, proposer)
    assert preview["requires"] == "decide_delegated"
    assert _commit(client, version, preview, proposer, "x0").status_code == 403
    missing = _commit(client, version, preview, decider, "x1")
    assert missing.status_code == 400 and missing.json()["code"] == "invalid"
    delegated = _commit(client, version, preview, decider, "x2", delegation_id=record["id"])
    assert (delegated.status_code, delegated.json()["code"]) == (409, "outside_delegation")
    assert delegated.json()["reasons"] == ["stops_pinned_campaigns"]
    # The owner commits with the impact; the preview is the acknowledgement.
    assert _commit(client, version, preview, owner, "x3").status_code == 200


def test_the_owner_lock_route_is_unchanged(tmp_path):
    env, client, owner, human = _world(tmp_path)
    experiment = _created(client, human, "c1")
    assert _lock(client, experiment["version"], owner, "l1").status_code == 200


def test_openapi_documents_the_two_step_lock():
    from fastapi import FastAPI

    from tessera_control.research_experiment_api import router

    app = FastAPI()
    app.include_router(router)
    spec = app.openapi()
    commit = spec["paths"]["/experiments/versions/{version_id}/lock-commit"]["post"]
    text = commit["responses"]["409"]["description"]
    assert "`preview_stale`" in text and "`lock_escalated`" in text
    preview = spec["paths"]["/experiments/versions/{version_id}/lock-preview"]["get"]
    assert preview["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/LockPreviewOut"
    }
