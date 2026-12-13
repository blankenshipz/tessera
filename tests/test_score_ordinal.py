"""Score ordinal (review F4): each stored gate score carries its ordinal among gate scores
under the same plan digest, and a flag when it is not the first. Diagnostics do not count,
and the ordinal stays out of ``result_digest``. Synthetic plans and placeholder values only."""

from __future__ import annotations

import json

from test_score_binding import (  # noqa: F401 - fixture
    LOSING,
    WINNING,
    Bound,
    _clean_modules,
    _connect,
)

from tessera_control.score_terms import periods_digest


def _bound(tmp_path, monkeypatch) -> Bound:
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING), periods_digest(LOSING)]
    return bound


def _listed(bound: Bound) -> list[dict]:
    listed = bound.client.get(f"/attempt-programs/{bound.program}/scores", headers=bound.proposer)
    assert listed.status_code == 200, listed.text
    return listed.json()["scores"]


def test_second_gate_score_under_one_plan_digest_is_flagged(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    first = bound.score(WINNING, key="g1")
    assert first.status_code == 201, first.text
    assert first.json()["plan_ordinal"] == 1
    assert first.json()["plan_not_first"] is False
    second = bound.score(LOSING, key="g2")
    assert second.status_code == 201, second.text
    assert second.json()["binding"]["plan_digest"] == first.json()["binding"]["plan_digest"]
    assert second.json()["plan_ordinal"] == 2
    assert second.json()["plan_not_first"] is True
    listed = _listed(bound)
    assert [(s["plan_ordinal"], s["plan_not_first"]) for s in listed] == [(1, False), (2, True)]
    read = bound.client.get(
        f"/attempt-programs/{bound.program}/scores/{second.json()['id']}", headers=bound.proposer
    )
    assert read.status_code == 200, read.text
    assert read.json()["plan_ordinal"] == 2 and read.json()["plan_not_first"] is True
    # The ordinal is fixed at propose time and is not part of the digested result.
    assert "plan_ordinal" not in second.json()["result"]
    assert "plan_ordinal" not in second.json()["binding"]


def test_diagnostics_do_not_count(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    for key in ("d1", "d2"):
        diagnostic = bound.score(LOSING, key=key, role="diagnostic", bps_per_turn=0.0)
        assert diagnostic.status_code == 201, diagnostic.text
        assert diagnostic.json()["plan_ordinal"] is None
        assert diagnostic.json()["plan_not_first"] is False
    gate = bound.score(WINNING, key="g1")
    assert gate.status_code == 201, gate.text
    assert gate.json()["plan_ordinal"] == 1
    assert gate.json()["plan_not_first"] is False


def test_result_digest_unchanged_for_a_first_score(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    computed = bound.score(WINNING, key="c", compute=True)
    assert computed.status_code == 200, computed.text
    digest = computed.json()["result_digest"]
    recorded = bound.score(WINNING, key="g1", expected_result_digest=digest)
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["result_digest"] == digest
    assert recorded.json()["plan_ordinal"] == 1
    # A second compute of unchanged inputs names the same digest, and a second record of it
    # is accepted with that digest even though its ordinal is now 2.
    again = bound.score(WINNING, key="c2", compute=True)
    assert again.json()["result_digest"] == digest
    rerun = bound.score(WINNING, key="g2", expected_result_digest=digest)
    assert rerun.status_code == 201, rerun.text
    assert rerun.json()["result_digest"] == digest
    assert rerun.json()["plan_ordinal"] == 2
    listed = _listed(bound)
    assert [s["result_digest"] for s in listed] == [digest, digest]
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        row = connection.execute(
            "SELECT result_json FROM research_attempt_program_scores WHERE id=?",
            (recorded.json()["id"],),
        ).fetchone()
    finally:
        connection.close()
    assert json.loads(row["result_json"])["binding"] == recorded.json()["binding"]
