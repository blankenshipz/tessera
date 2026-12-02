""" on platform: the lock preview lists the attempt-ledger entries a lock would
append, the preview digest covers them, and an agent's committed lock of an enrolled
experiment is recorded on the ledger (the lock was authorized by experiment governance)."""

from __future__ import annotations

from test_research_experiments import _agent, _created, _lock, _post, _world, content
from test_research_lock_two_step import _commit, _preview


def _amendment(client, experiment, human):
    response = _post(
        client,
        f"/experiments/{experiment['id']}/versions",
        {"content": content(title="Revised"), "reason": "tightened the wording"},
        human,
        "v2",
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_preview_lists_ledger_writes_and_an_agent_commit_is_recorded(tmp_path):
    env, client, owner, human = _world(tmp_path)
    locker = _agent(env, ["experiments:propose", "experiments:read"], "locker")
    experiment = _created(client, human, "c1")
    assert _lock(client, experiment["version"], owner, "l1").status_code == 200
    v2 = _amendment(client, experiment, human)
    before = _preview(client, v2, locker)
    assert before["ledger_writes"] == []

    program = _post(client, "/attempt-programs", {"name": "alpha"}, owner, "p1").json()
    enrolled = _post(
        client,
        f"/attempt-programs/{program['id']}/experiments",
        {"experiment_id": experiment["id"]},
        owner,
        "e1",
    )
    assert enrolled.status_code == 201, enrolled.text
    preview = _preview(client, v2, locker)
    assert preview["ledger_writes"] == [
        {
            "program_id": program["id"],
            "kind": "experiment_lock",
            "experiment_id": experiment["id"],
            "version_id": v2["id"],
            "version": 2,
            "content_digest": v2["content_digest"],
            "counts_toward_n": False,
        }
    ]
    assert preview["preview_digest"] != before["preview_digest"]
    # The preview taken before enrollment no longer describes the lock.
    stale = _commit(client, v2, before, locker, "k0")
    assert (stale.status_code, stale.json()["code"]) == (409, "preview_stale")

    attempts = f"/attempt-programs/{program['id']}/attempts"
    entries = client.get(attempts, headers=owner).json()["attempts"]
    committed = _commit(client, v2, preview, locker, "k1")
    assert committed.status_code == 200, committed.text
    after = client.get(attempts, headers=owner).json()["attempts"]
    added = after[len(entries) :]
    assert [(e["kind"], e["payload"]["version_id"]) for e in added] == [
        ("experiment_lock", v2["id"])
    ]
    assert added[0]["counts_toward_n"] is False
    assert _preview(client, v2, locker)["ledger_writes"] == []
