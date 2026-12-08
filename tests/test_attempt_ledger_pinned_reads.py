"""Split scoring, pinned ledger reads, enrollment-proposal reads, and the
read-only lock plan of the attempt ledger."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from test_attempt_ledger import _insert_experiment, _owner_connection, _seed_agent
from test_attempt_ledger_api import _agent, _clean_modules, _periods, _post, _world  # noqa: F401

from tessera_control.attempt_ledger import (
    create_program,
    enroll_experiment,
    list_entries,
    planned_lock_entries,
    record_enrolled_experiment_lock,
)
from tessera_control.store import Forbidden, canonical_digest
from tessera_mcp.client import ControlClient, ControlRefusal
from tessera_mcp.config import Config

SCORE = {
    "evidence_class": "replay",
    "bps_per_turn": 10.0,
    "role": "diagnostic",
    "n_resamples": 40,
    "seed": 1,
}


def _program(client, owner):
    return _post(client, "/attempt-programs", {"name": "alpha"}, owner, "p1").json()["id"]


def test_compute_is_deterministic_records_nothing_and_record_verifies_its_digest(tmp_path):
    env, client, owner, human = _world(tmp_path)
    program_id = _program(client, owner)
    reader = _agent(env, ["experiments:read"], "reader")
    proposer = _agent(env, ["experiments:propose", "experiments:read"], "scorer")
    body = {"periods": _periods(), **SCORE}
    before = client.get(f"/attempt-programs/{program_id}/attempts", headers=human).content
    first = client.post(f"/attempt-programs/{program_id}/scores/compute", headers=reader, json=body)
    second = client.post(
        f"/attempt-programs/{program_id}/scores/compute", headers=reader, json=body
    )
    assert first.status_code == 200, first.text
    assert first.content == second.content
    computed = first.json()
    assert computed["result_digest"] == canonical_digest(
        {name: value for name, value in computed.items() if name != "result_digest"}
    )
    assert (
        client.get(f"/attempt-programs/{program_id}/scores", headers=human).json()["scores"] == []
    )
    assert client.get(f"/attempt-programs/{program_id}/attempts", headers=human).content == before

    refused = _post(client, f"/attempt-programs/{program_id}/scores", body, reader, "sc0")
    assert refused.status_code == 403
    stale = _post(
        client,
        f"/attempt-programs/{program_id}/scores",
        {**body, "expected_result_digest": "0" * 64},
        proposer,
        "sc1",
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "score_result_changed"
    assert (
        client.get(f"/attempt-programs/{program_id}/scores", headers=human).json()["scores"] == []
    )

    recorded = _post(
        client,
        f"/attempt-programs/{program_id}/scores",
        {**body, "expected_result_digest": computed["result_digest"]},
        proposer,
        "sc2",
    )
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["result_digest"] == computed["result_digest"]
    assert recorded.json()["result"] == computed["result"]
    read = client.get(
        f"/attempt-programs/{program_id}/scores/{recorded.json()['id']}", headers=human
    ).json()
    assert read["result_digest"] == computed["result_digest"]

    # N moves (the owner spends slices; N counts at least one trial): the same inputs now
    # compute differently, and a record pinned to the old computation is refused.
    for key in ("s1", "s2"):
        spent = _post(client, f"/attempt-programs/{program_id}/spend", {}, owner, key)
        assert spent.status_code == 201, spent.text
    moved = client.post(f"/attempt-programs/{program_id}/scores/compute", headers=reader, json=body)
    assert moved.json()["n_trials"] > computed["n_trials"]
    assert moved.json()["result_digest"] != computed["result_digest"]
    late = _post(
        client,
        f"/attempt-programs/{program_id}/scores",
        {**body, "expected_result_digest": computed["result_digest"]},
        proposer,
        "sc3",
    )
    assert late.status_code == 409
    assert late.json()["code"] == "score_result_changed"


def test_ledger_reads_echo_a_cursor_and_are_stable_under_it(tmp_path):
    env, client, owner, human = _world(tmp_path)
    program_id = _program(client, owner)
    experiment_id = _post(client, "/experiments", {"content": _content()}, owner, "e1").json()["id"]
    proposer = _agent(env, ["experiments:propose", "experiments:read"], "proposer")
    proposal = _post(
        client,
        f"/attempt-programs/{program_id}/enrollment-proposals",
        {"experiment_id": experiment_id},
        proposer,
        "pr1",
    ).json()
    base = f"/attempt-programs/{program_id}"
    paths = [
        "/attempt-programs",
        base,
        base + "/budget",
        base + "/attempts",
        base + "/scores",
        base + "/enrollment-proposals",
        base + "/enrollment-proposals?status=proposed",
        base + f"/enrollment-proposals/{proposal['id']}",
    ]
    cursors = set()
    for path in paths:
        plain = client.get(path, headers=proposer)
        assert plain.status_code == 200, (path, plain.text)
        cursor = plain.json()["cursor"]
        assert cursor.startswith("rev_")
        cursors.add(cursor)
        joiner = "&" if "?" in path else "?"
        pinned = [
            client.get(path + f"{joiner}as_of_cursor={cursor}", headers=proposer) for _ in range(2)
        ]
        assert pinned[0].status_code == 200
        assert pinned[0].content == pinned[1].content == plain.content
    assert len(cursors) == 1
    (cursor,) = cursors
    assert client.get(base + "?as_of_cursor=rev_nothex", headers=proposer).status_code == 422

    _post(client, base + "/spend", {}, owner, "s1")
    moved = client.get(base + f"/budget?as_of_cursor={cursor}", headers=proposer)
    assert moved.status_code == 409
    assert moved.json()["code"] == "cursor_moved"
    fresh = client.get(base + "/budget", headers=proposer).json()
    assert fresh["cursor"] != cursor
    attempts = client.get(base + "/attempts", headers=proposer).json()
    entry = attempts["attempts"][0]
    detail = client.get(
        base + f"/attempts/{entry['id']}?as_of_cursor={attempts['cursor']}", headers=proposer
    )
    assert detail.status_code == 200
    assert detail.json()["cursor"] == attempts["cursor"]


def _content():
    from test_attempt_ledger_api import _content as content

    return content()


def test_planned_lock_entries_lists_what_a_lock_would_record_and_writes_nothing():
    connection, owner = _owner_connection()
    try:
        program = create_program(connection, owner, name="alpha")
        experiment_id = _insert_experiment(connection, "a1", locks=1)
        enroll_experiment(connection, program.id, experiment_id, actor=owner)
        digest = canonical_digest({"experiment": experiment_id, "version": 2})
        connection.execute(
            """INSERT INTO experiment_definition_versions (
                   id, experiment_id, version, status, content_json, content_digest,
                   proposal_digest, amends_version, reason, created_at, created_by,
                   created_org_id
               ) VALUES ('rexver_a102', ?, 2, 'proposed', '{}', ?, ?, 1, 'amend',
                         '2026-01-02T00:00:00Z', 'owner', ?)""",
            (experiment_id, digest, digest, program.org_id),
        )
        version = {"id": "rexver_a102", "experiment_id": experiment_id}
        before = list_entries(connection, program.id)
        planned = planned_lock_entries(connection, version)
        assert planned == [
            {
                "program_id": program.id,
                "kind": "experiment_lock",
                "experiment_id": experiment_id,
                "version_id": "rexver_a102",
                "version": 2,
                "content_digest": digest,
                "counts_toward_n": False,
            }
        ]
        assert list_entries(connection, program.id) == before
        unenrolled = _insert_experiment(connection, "b1", locks=0)
        assert (
            planned_lock_entries(connection, {"id": "rexver_none", "experiment_id": unenrolled})
            == []
        )

        # The lock hook: an agent's lock is recorded only when experiment governance
        # already authorized it (authorized_lock); otherwise the ledger owner check holds.
        agent = _seed_agent(connection, name="locker", actions=["experiments:propose"])
        connection.execute(
            "UPDATE experiment_definition_versions SET status='locked', "
            "decided_at='2026-01-02T00:00:01Z', decided_by='locker' WHERE id='rexver_a102'"
        )
        with pytest.raises(Forbidden):
            record_enrolled_experiment_lock(connection, version, actor=agent)
        written = record_enrolled_experiment_lock(
            connection, version, actor=agent, authorized_lock=True
        )
        assert [entry.payload["version_id"] for entry in written] == ["rexver_a102"]
        assert planned_lock_entries(connection, version) == []
    finally:
        connection.close()


def test_mcp_client_pins_reads_and_relays_stable_refusal_codes(tmp_path):
    seen = []
    reference = tmp_path / "token"
    reference.write_text("synthetic-agent-token")
    reference.chmod(0o600)

    def handler(request):
        seen.append(str(request.url))
        if request.url.path.endswith("/scores"):
            return httpx.Response(
                409, json={"detail": "the recomputed score differs", "code": "score_result_changed"}
            )
        if "as_of_cursor=rev_" + "1" * 32 in str(request.url) and "budget" in str(request.url):
            return httpx.Response(409, json={"detail": "moved", "code": "cursor_moved"})
        return httpx.Response(200, json={"cursor": "rev_" + "0" * 32})

    client = ControlClient(
        Config("http://127.0.0.1:8765", reference, "proj1", "dest"), httpx.MockTransport(handler)
    )
    program = "rprog_" + "a" * 32
    asyncio.run(
        client.list_attempt_enrollment_proposals(
            program, status="proposed", as_of_cursor="rev_" + "0" * 32
        )
    )
    asyncio.run(client.attempt_enrollment_proposal(program, "renroll_" + "b" * 32))
    asyncio.run(client.compute_attempt_score(program, [], "replay", 1.0, "gate", None, 40, 0, 0.0))
    with pytest.raises(ControlRefusal, match="cursor_moved"):
        asyncio.run(client.attempt_budget(program, as_of_cursor="rev_" + "1" * 32))
    with pytest.raises(ControlRefusal, match="score_result_changed"):
        asyncio.run(
            client.propose_attempt_score(
                program,
                [],
                "replay",
                1.0,
                "gate",
                None,
                40,
                0,
                0.0,
                "k1",
                expected_result_digest="0" * 64,
            )
        )
    assert seen[0].endswith(
        f"/attempt-programs/{program}/enrollment-proposals?status=proposed&as_of_cursor=rev_"
        + "0" * 32
    )
    assert seen[1].endswith(f"/attempt-programs/{program}/enrollment-proposals/renroll_" + "b" * 32)
    assert seen[2].endswith(f"/attempt-programs/{program}/scores/compute")


def _score_client(tmp_path, handler):
    reference = tmp_path / "token"
    reference.write_text("synthetic-agent-token")
    reference.chmod(0o600)
    return ControlClient(
        Config("http://127.0.0.1:8765", reference, "proj1", "dest"), httpx.MockTransport(handler)
    )


def test_the_score_body_omits_absent_evidence_and_declarations(tmp_path):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={})

    client = _score_client(tmp_path, handler)
    program = "rprog_" + "a" * 32
    asyncio.run(
        client.compute_attempt_score(program, [], None, None, "gate", "c1", None, None, None)
    )
    series = {"example_statistic": [{"period": "p1", "value": 0.5}]}
    declaration = {"name": "example_exclusion", "stage_key": "fold0"}
    asyncio.run(
        client.compute_attempt_score(
            program,
            [],
            None,
            None,
            "gate",
            "c1",
            None,
            None,
            None,
            evidence_series=series,
            declarations=[declaration],
        )
    )
    asyncio.run(
        client.propose_attempt_score(
            program,
            [],
            None,
            1.0,
            "diagnostic",
            None,
            None,
            None,
            None,
            "k1",
            label="example_label",
        )
    )
    assert bodies[0] == {"periods": [], "role": "gate", "campaign_id": "c1"}
    assert bodies[1]["evidence_series"] == series
    assert bodies[1]["declarations"] == [declaration]
    assert "label" not in bodies[1]
    assert bodies[2] == {
        "periods": [],
        "role": "diagnostic",
        "bps_per_turn": 1.0,
        "label": "example_label",
    }


@pytest.mark.parametrize(
    "code", ["score_evidence_unbound", "score_declaration_missing", "score_series_incomplete"]
)
def test_a_new_score_refusal_code_is_relayed(tmp_path, code):
    def handler(request):
        return httpx.Response(409, json={"detail": code + ": synthetic prose", "code": code})

    client = _score_client(tmp_path, handler)
    with pytest.raises(ControlRefusal) as refused:
        asyncio.run(
            client.compute_attempt_score(
                "rprog_" + "a" * 32, [], None, None, "gate", "c1", None, None, None
            )
        )
    assert refused.value.reason == code
    assert "synthetic prose" not in str(refused.value)
