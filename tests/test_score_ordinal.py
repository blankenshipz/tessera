"""Score ordinal (review F4): each stored gate score carries its ordinal among gate scores
under the same plan digest, and a flag when it is not the first. Diagnostics do not count,
and the ordinal stays out of ``result_digest``. Synthetic plans and placeholder values only."""

from __future__ import annotations

import json

from test_score_binding import (  # noqa: F401 - fixture
    LOSING,
    OFF_GATE,
    WINNING,
    Bound,
    _clean_modules,
    _connect,
)

from tessera_control.score_terms import periods_digest


def _bound(tmp_path, monkeypatch) -> Bound:
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING), periods_digest(LOSING)]
    # An unplanned diagnostic may not read a gate stage's output (diagnostic_matches_gate_output),
    # so the diagnostics here score another stage's returns.
    bound.other_stages = [{"stage_key": "nulls", "outputs": [periods_digest(OFF_GATE)]}]
    return bound


def _listed(bound: Bound) -> list[dict]:
    listed = bound.client.get(f"/attempt-programs/{bound.program}/scores", headers=bound.proposer)
    assert listed.status_code == 200, listed.text
    return listed.json()["scores"]


def test_second_gate_score_under_one_plan_digest_is_flagged(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    bound.proposer = bound.owner  # only the instance owner is shown a private plan's reference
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
    # No gate compute was made, so each score came after none (ADR 0344).
    assert [s["plan_computes_before"] for s in listed] == [0, 0]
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
        diagnostic = bound.score(OFF_GATE, key=key, role="diagnostic", bps_per_turn=0.0)
        assert diagnostic.status_code == 201, diagnostic.text
        assert diagnostic.json()["plan_ordinal"] is None
        assert diagnostic.json()["plan_not_first"] is False
        assert diagnostic.json()["plan_computes_before"] is None
    gate = bound.score(WINNING, key="g1")
    assert gate.status_code == 201, gate.text
    assert gate.json()["plan_ordinal"] == 1
    assert gate.json()["plan_not_first"] is False


def test_result_digest_unchanged_for_a_first_score(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    bound.proposer = bound.owner  # only the instance owner is shown a private plan's reference
    computed = bound.score(WINNING, key="c", compute=True)
    assert computed.status_code == 200, computed.text
    digest = computed.json()["result_digest"]
    recorded = bound.score(WINNING, key="g1", expected_result_digest=digest)
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["result_digest"] == digest
    assert recorded.json()["plan_ordinal"] == 1
    assert recorded.json()["plan_computes_before"] == 1
    # A second compute of unchanged inputs names the same digest, and a second record of it
    # is accepted with that digest even though its ordinal is now 2.
    again = bound.score(WINNING, key="c2", compute=True)
    assert again.json()["result_digest"] == digest
    rerun = bound.score(WINNING, key="g2", expected_result_digest=digest)
    assert rerun.status_code == 201, rerun.text
    assert rerun.json()["result_digest"] == digest
    assert rerun.json()["plan_ordinal"] == 2
    assert rerun.json()["plan_computes_before"] == 2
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
    # Stored beside the result, outside it, like plan_ordinal.
    assert json.loads(row["result_json"])["plan_computes_before"] == 1
    assert "plan_computes_before" not in recorded.json()["result"]


def test_a_row_stored_before_the_ordinal_derives_it(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    stored = [bound.score(body, key=key) for body, key in ((WINNING, "g1"), (LOSING, "g2"))]
    diagnostic = bound.score(OFF_GATE, key="d1", role="diagnostic", bps_per_turn=0.0)
    assert [r.status_code for r in (*stored, diagnostic)] == [201, 201, 201]
    # Rewrite the stored gate rows as a pre-ordinal release wrote them: no plan_ordinal key.
    # The rows are append-only, so the test lifts the update trigger and restores it after.
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        (trigger,) = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='research_attempt_program_scores_no_update'"
        ).fetchone()
        connection.execute("DROP TRIGGER research_attempt_program_scores_no_update")
        for response in stored:
            row = connection.execute(
                "SELECT result_json FROM research_attempt_program_scores WHERE id=?",
                (response.json()["id"],),
            ).fetchone()
            result = json.loads(row["result_json"])
            assert result.pop("plan_ordinal") in (1, 2)
            connection.execute(
                "UPDATE research_attempt_program_scores SET result_json=? WHERE id=?",
                (json.dumps(result), response.json()["id"]),
            )
        connection.execute(trigger)
        connection.commit()
    finally:
        connection.close()
    assert [(s["plan_ordinal"], s["plan_not_first"]) for s in _listed(bound)] == [
        (1, False),
        (2, True),
        (None, False),
    ]
    read = bound.client.get(
        f"/attempt-programs/{bound.program}/scores/{stored[1].json()['id']}",
        headers=bound.proposer,
    )
    assert (read.json()["plan_ordinal"], read.json()["plan_not_first"]) == (2, True)
    third = bound.score(WINNING, key="g3")
    assert third.status_code == 201, third.text
    assert (third.json()["plan_ordinal"], third.json()["plan_not_first"]) == (3, True)


def test_a_gate_row_stored_before_the_compute_record_reads_null(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    assert bound.score(WINNING, compute=True).status_code == 200
    stored = bound.score(WINNING, key="g1")
    assert stored.status_code == 201, stored.text
    assert (stored.json()["plan_ordinal"], stored.json()["plan_computes_before"]) == (1, 1)
    # Rewrite the row as a release before the compute record wrote it: no
    # plan_computes_before key. It must read null (never recorded), not 0.
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        (trigger,) = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='research_attempt_program_scores_no_update'"
        ).fetchone()
        connection.execute("DROP TRIGGER research_attempt_program_scores_no_update")
        row = connection.execute(
            "SELECT result_json FROM research_attempt_program_scores WHERE id=?",
            (stored.json()["id"],),
        ).fetchone()
        result = json.loads(row["result_json"])
        assert result.pop("plan_computes_before") == 1
        connection.execute(
            "UPDATE research_attempt_program_scores SET result_json=? WHERE id=?",
            (json.dumps(result), stored.json()["id"]),
        )
        connection.execute(trigger)
        connection.commit()
    finally:
        connection.close()
    (listed,) = _listed(bound)
    assert (listed["plan_ordinal"], listed["plan_computes_before"]) == (1, None)
    read = bound.client.get(
        f"/attempt-programs/{bound.program}/scores/{stored.json()['id']}",
        headers=bound.proposer,
    )
    assert (read.json()["plan_ordinal"], read.json()["plan_computes_before"]) == (1, None)


def test_row_score_requires_the_connection():
    import inspect

    from tessera_control.attempt_ledger import _row_score

    # Without it a pre-ordinal gate row would silently read as the first under its plan.
    assert inspect.signature(_row_score).parameters["connection"].default is inspect.Parameter.empty
