"""data API refusals carry a machine-readable ``code`` for agent-loop tools."""

from __future__ import annotations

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
