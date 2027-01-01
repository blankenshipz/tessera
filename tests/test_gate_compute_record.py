"""Gate-compute record (ADR 0344): every gate compute that passes auth and resolves its plan
appends one append-only row; a diagnostic compute writes nothing. Synthetic module, synthetic
returns and placeholder values only."""

from __future__ import annotations

import json
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient
from test_attempt_ledger_api import _agent, _post
from test_score_binding import (  # noqa: F401 - fixture
    LOSING,
    OFF_GATE,
    WINNING,
    Bound,
    _clean_modules,
    _connect,
)

from tessera_control import attempt_ledger_commands
from tessera_control.attempt_ledger_commands import _DIGESTED, AttemptLedgerStore
from tessera_control.score_terms import periods_digest
from tessera_control.store import Forbidden, canonical_digest


def _bound(tmp_path, monkeypatch) -> Bound:
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING), periods_digest(LOSING)]
    # An unplanned diagnostic may not read a gate stage's output (diagnostic_matches_gate_output),
    # so the diagnostics here score another stage's returns.
    bound.other_stages = [{"stage_key": "nulls", "outputs": [periods_digest(OFF_GATE)]}]
    return bound


def _rows(bound: Bound) -> list[dict]:
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        rows = connection.execute(
            "SELECT * FROM research_attempt_score_computes ORDER BY rowid"
        ).fetchall()
    finally:
        connection.close()
    return [dict(row) for row in rows]


def _computes(bound: Bound, **params) -> dict:
    listed = bound.client.get(
        f"/attempt-programs/{bound.program}/score-computes", headers=bound.proposer, params=params
    )
    return {"status": listed.status_code, **listed.json()}


def test_gate_compute_writes_one_row_and_returns_compute_id(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    bound.proposer = bound.owner  # only the instance owner is shown a private plan's reference
    first = bound.score(WINNING, compute=True)
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["compute_id"].startswith("rcompute_")
    assert body["plan_compute_ordinal"] == 1
    (row,) = _rows(bound)
    assert row["id"] == body["compute_id"]
    assert row["outcome"] == "computed" and row["refusal_code"] is None
    assert row["result_digest"] == body["result_digest"]
    assert row["input_digest"] == body["input_digest"]
    assert row["plan_digest"] == body["binding"]["plan_digest"]
    assert row["program_id"] == bound.program and row["campaign_id"] == bound.campaign
    assert row["n_trials"] == body["n_trials"] and row["created_credential_id"]
    second = bound.score(WINNING, compute=True)
    assert second.json()["plan_compute_ordinal"] == 2
    assert second.json()["compute_id"] != body["compute_id"]
    assert len(_rows(bound)) == 2


def test_diagnostic_compute_writes_nothing(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    diagnostic = bound.score(OFF_GATE, compute=True, role="diagnostic", bps_per_turn=0.0)
    assert diagnostic.status_code == 200, diagnostic.text
    assert diagnostic.json()["compute_id"] is None
    assert diagnostic.json()["plan_compute_ordinal"] is None
    recorded = bound.score(OFF_GATE, key="d1", role="diagnostic", bps_per_turn=0.0)
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["plan_computes_before"] is None
    assert _rows(bound) == []


def test_two_computes_then_record_shows_plan_computes_before_2_and_plan_ordinal_1(
    tmp_path, monkeypatch
):
    bound = _bound(tmp_path, monkeypatch)
    digests = {bound.score(WINNING, compute=True).json()["result_digest"] for _ in range(2)}
    (digest,) = digests
    recorded = bound.score(WINNING, key="g1", expected_result_digest=digest)
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["plan_computes_before"] == 2
    assert recorded.json()["plan_ordinal"] == 1
    # The recompute inside the record is the score, not a compute row.
    assert len(_rows(bound)) == 2
    # Later computes never move a stored score's count.
    later = bound.score(LOSING, compute=True)
    assert later.json()["plan_compute_ordinal"] == 3
    score_id = recorded.json()["id"]
    read = bound.client.get(
        f"/attempt-programs/{bound.program}/scores/{score_id}", headers=bound.proposer
    )
    assert read.json()["plan_computes_before"] == 2
    second = bound.score(LOSING, key="g2")
    assert second.status_code == 201, second.text
    assert (second.json()["plan_computes_before"], second.json()["plan_ordinal"]) == (3, 2)
    listed = bound.client.get(f"/attempt-programs/{bound.program}/scores", headers=bound.proposer)
    assert [s["plan_computes_before"] for s in listed.json()["scores"]] == [2, 3]


def test_result_digest_unchanged_by_the_record(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    bound.proposer = bound.owner  # only the instance owner is shown a private plan's reference
    computed = bound.score(WINNING, compute=True).json()
    assert computed["result_digest"] == canonical_digest({k: computed[k] for k in _DIGESTED})
    for name in ("compute_id", "plan_compute_ordinal"):
        assert name not in _DIGESTED and name not in computed["result"]
    assert "plan_computes_before" not in _DIGESTED
    recorded = bound.score(WINNING, key="g1", expected_result_digest=computed["result_digest"])
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["result_digest"] == computed["result_digest"]
    assert "plan_computes_before" not in recorded.json()["result"]
    again = bound.score(WINNING, compute=True).json()
    assert again["result_digest"] == computed["result_digest"]
    assert again["plan_compute_ordinal"] == 2


def test_refused_gate_compute_is_recorded_without_result(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    # Refused after the plan resolved: the returns are not an output of the receipt (409).
    bound.receipt_outputs = [periods_digest(LOSING)]
    refused = bound.score(WINNING, compute=True)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "score_output_unbound"
    (row,) = _rows(bound)
    assert row["outcome"] == "refused" and row["refusal_code"] == "score_output_unbound"
    assert row["result_digest"] is None and row["plan_compute_ordinal"] is None
    request = {"periods": WINNING, "campaign_id": bound.campaign, "role": "gate"}
    assert row["input_digest"] == canonical_digest(request)
    # A 400 from the harness after the plan resolved is recorded too.
    bound.receipt_outputs = [periods_digest(WINNING), periods_digest(LOSING)]

    def harness_refuses(*_args, **_kwargs):
        raise ValueError("synthetic harness refusal")

    with monkeypatch.context() as patch:
        patch.setattr(attempt_ledger_commands, "score_period_returns", harness_refuses)
        invalid = bound.score(WINNING, compute=True)
    assert invalid.status_code == 400, invalid.text
    assert invalid.json()["code"] == "score_input_invalid"
    assert [r["refusal_code"] for r in _rows(bound)] == [
        "score_output_unbound",
        "score_input_invalid",
    ]
    # A refusal before the plan resolves records nothing: no verified receipt.
    bound.receipt_outputs = None
    missing = bound.score(WINNING, compute=True)
    assert missing.status_code == 409 and missing.json()["code"] == "receipt_missing"
    assert len(_rows(bound)) == 2
    # Refused rows never count.
    bound.receipt_outputs = [periods_digest(WINNING)]
    computed = bound.score(WINNING, compute=True)
    assert computed.status_code == 200, computed.text
    assert computed.json()["plan_compute_ordinal"] == 1
    recorded = bound.score(WINNING, key="g1")
    assert recorded.json()["plan_computes_before"] == 1
    # A refused record writes no compute row either.
    bound.receipt_outputs = [periods_digest(LOSING)]
    assert bound.score(WINNING, key="g2").status_code == 409
    assert len(_rows(bound)) == 3


def test_rows_cannot_be_updated_or_deleted(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    assert bound.score(WINNING, compute=True).status_code == 200
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute("UPDATE research_attempt_score_computes SET outcome='refused'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute("DELETE FROM research_attempt_score_computes")
    finally:
        connection.close()
    assert len(_rows(bound)) == 1


def test_reader_may_compute_and_worker_gets_403_before_409(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    reader = _agent(bound.env, ["experiments:read"], "reader")
    path = f"/attempt-programs/{bound.program}/scores/compute"
    body = {"periods": WINNING, "campaign_id": bound.campaign}
    looked = bound.client.post(path, headers=reader, json=body)
    assert looked.status_code == 200, looked.text
    assert looked.json()["plan_compute_ordinal"] == 1
    # Neither forbidden caller reaches the 409 this compute would get, and neither is recorded.
    bound.receipt_outputs = [periods_digest(LOSING)]
    stranger = _agent(bound.env, ["data:read"], "stranger")
    forbidden = bound.client.post(path, headers=stranger, json=body)
    assert (forbidden.status_code, forbidden.json()["code"]) == (403, "forbidden")
    store: AttemptLedgerStore = bound.client.app.state.attempt_ledger
    worker = {"id": "w", "kind": "worker", "role": "worker", "org_id": "org_local"}
    monkeypatch.setattr(AttemptLedgerStore, "_actor", lambda self, _c, _p: dict(worker))
    with pytest.raises(Forbidden, match="Workers"):
        store.compute_score({"id": "w"}, bound.program, body)
    assert len(_rows(bound)) == 1


def test_a_gate_compute_during_a_restore_hold_is_refused(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    bound.env.execute("UPDATE control_recovery SET state='held_restore' WHERE singleton=1")
    held = bound.score(WINNING, compute=True)
    assert held.status_code == 403, held.text
    assert _rows(bound) == []
    # A diagnostic compute writes nothing, so the hold does not refuse it.
    diagnostic = bound.score(OFF_GATE, compute=True, role="diagnostic", bps_per_turn=0.0)
    assert diagnostic.status_code == 200, diagnostic.text


def test_list_is_pinned_by_cursor(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    bound.proposer = bound.owner  # only the instance owner is shown a private plan's reference
    assert bound.score(WINNING, compute=True).status_code == 200
    bound.receipt_outputs = [periods_digest(LOSING)]
    assert bound.score(WINNING, compute=True).status_code == 409
    listed = _computes(bound)
    assert listed["status"] == 200
    assert "never recorded" in listed["note"]
    assert [(c["outcome"], c["plan_compute_ordinal"]) for c in listed["computes"]] == [
        ("computed", 1),
        ("refused", None),
    ]
    assert set(listed["computes"][0]) == {
        "id",
        "program_id",
        "campaign_id",
        "plan_digest",
        "input_digest",
        "result_digest",
        "outcome",
        "refusal_code",
        "n_trials",
        "plan_compute_ordinal",
        "created_at",
        "created_by",
    }
    pinned = _computes(bound, as_of_cursor=listed["cursor"])
    assert pinned["status"] == 200 and pinned["computes"] == listed["computes"]
    bound.receipt_outputs = [periods_digest(WINNING)]
    assert bound.score(WINNING, compute=True).status_code == 200
    moved = _computes(bound, as_of_cursor=listed["cursor"])
    assert (moved["status"], moved["code"]) == (409, "cursor_moved")
    # The list filters by program but shows each row's ordinal under its plan in any program.
    other = bound.client.post(
        "/attempt-programs",
        headers=bound.owner | {"Idempotency-Key": "p2"},
        json={"name": "beta", "module_id": "tessera.synthetic"},
    )
    assert other.status_code == 201, other.text
    empty = bound.client.get(
        f"/attempt-programs/{other.json()['id']}/score-computes", headers=bound.proposer
    )
    assert empty.status_code == 200 and empty.json()["computes"] == []


def test_a_schema_100_database_migrates_to_the_fresh_shape(tmp_path):
    from tessera_control.migrations import (
        GATE_COMPUTE_RECORD_SCHEMA_VERSION,
        LATEST_SCHEMA_VERSION,
        migrate_gate_compute_record_schema,
    )
    from tessera_control.recovery import _table_shapes
    from tessera_control.store import initialize_state, migrate_state

    # Later versions follow; the chain runs to the end.
    assert GATE_COMPUTE_RECORD_SCHEMA_VERSION == 102 and LATEST_SCHEMA_VERSION == 107
    fresh, migrated = tmp_path / "fresh", tmp_path / "migrated"
    initialize_state(fresh)
    initialize_state(migrated)

    def objects(path):
        with sqlite3.connect(path / "tessera.sqlite3") as connection:
            rows = connection.execute(
                "SELECT type, name, sql FROM sqlite_schema "
                "WHERE tbl_name='research_attempt_score_computes' ORDER BY type, name"
            ).fetchall()
            return rows, _table_shapes(connection)

    with sqlite3.connect(migrated / "tessera.sqlite3") as connection:
        connection.execute("DROP TABLE research_attempt_score_computes")
        # Schema 101 (holdout statistic typing, ADR 0343) precedes; this runs 101 -> latest.
        connection.execute("UPDATE schema_meta SET schema_version=101")
    assert migrate_state(migrated) == LATEST_SCHEMA_VERSION
    assert objects(migrated) == objects(fresh)
    # The table, its TEXT PRIMARY KEY autoindex, its by-plan and by-program indexes and two
    # triggers.
    assert [(kind, name) for kind, name, _ in objects(fresh)[0]] == [
        ("index", "research_attempt_score_computes_by_plan"),
        ("index", "research_attempt_score_computes_by_program"),
        ("index", "sqlite_autoindex_research_attempt_score_computes_1"),
        ("table", "research_attempt_score_computes"),
        ("trigger", "research_attempt_score_computes_no_delete"),
        ("trigger", "research_attempt_score_computes_no_update"),
    ]
    with sqlite3.connect(migrated / "tessera.sqlite3") as connection:
        migrate_gate_compute_record_schema(connection)
    assert objects(migrated) == objects(fresh)


def _second_program(bound: Bound, key: str = "p2") -> str:
    """A second program on the same module; the campaign is counted on it too, so the same
    run can be scored there under the same plan digest."""
    other = bound.client.post(
        "/attempt-programs",
        headers=bound.owner | {"Idempotency-Key": key},
        json={"name": "beta", "module_id": "tessera.synthetic"},
    )
    assert other.status_code == 201, other.text
    bound.count_run()
    return other.json()["id"]


def test_ordinal_is_global_across_programs_under_one_plan(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    bound.proposer = bound.owner  # only the instance owner is shown a private plan's reference
    first_program = bound.program
    for expected in (1, 2):
        looked = bound.score(WINNING, compute=True)
        assert looked.status_code == 200, looked.text
        assert looked.json()["plan_compute_ordinal"] == expected
    plan_digest = looked.json()["binding"]["plan_digest"]
    # Opening a new program does not reset the count.
    bound.program = _second_program(bound)
    in_b = bound.score(WINNING, compute=True)
    assert in_b.status_code == 200, in_b.text
    assert in_b.json()["binding"]["plan_digest"] == plan_digest
    assert in_b.json()["plan_compute_ordinal"] == 3
    listed = _computes(bound)
    assert [(c["program_id"], c["plan_compute_ordinal"]) for c in listed["computes"]] == [
        (bound.program, 3)
    ]
    # A score recorded in B counts A's computes too.
    recorded = bound.score(WINNING, key="gb1")
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["plan_computes_before"] == 3
    assert recorded.json()["plan_ordinal"] == 1
    bound.program = first_program
    assert [c["plan_compute_ordinal"] for c in _computes(bound)["computes"]] == [1, 2]


def test_a_smoke_approver_gate_compute_is_refused_and_records_nothing(tmp_path, monkeypatch):
    from tessera_control import smoke_credentials

    bound = _bound(tmp_path, monkeypatch)
    smoke = smoke_credentials.issue(bound.env.state, bound.env.project["id"], "planner.local")
    approver = {"Authorization": f"Bearer {smoke['approver_token']}"}
    path = f"/attempt-programs/{bound.program}/scores/compute"
    gate_body = {"periods": WINNING, "campaign_id": bound.campaign}
    diagnostic_body = {
        "periods": OFF_GATE,
        "campaign_id": bound.campaign,
        "role": "diagnostic",
        "bps_per_turn": 0.0,
    }
    # Over HTTP the credential's route check (api.principal) refuses every POST but campaign
    # approval before the handler runs: the gate and the diagnostic compute alike.
    for body in (gate_body, diagnostic_body):
        refused = bound.client.post(path, headers=approver, json=body)
        assert refused.status_code == 403, refused.text
        assert refused.json()["code"] == smoke_credentials.ROUTE_REFUSAL
    assert _rows(bound) == []
    # The store applies the same route check to a gate compute itself (it writes a row), so a
    # caller that bypasses the HTTP layer is refused too and records nothing; a diagnostic
    # compute writes nothing and is not route-checked there.
    store: AttemptLedgerStore = bound.client.app.state.attempt_ledger
    actor = bound.client.app.state.store.authenticate(smoke["approver_token"])
    with pytest.raises(Forbidden, match=smoke_credentials.ROUTE_REFUSAL):
        store.compute_score(actor, bound.program, gate_body)
    assert _rows(bound) == []
    diagnostic = store.compute_score(actor, bound.program, diagnostic_body)
    assert diagnostic["compute_id"] is None and diagnostic["plan_compute_ordinal"] is None
    assert _rows(bound) == []


def test_an_unknown_program_answers_404_and_records_nothing(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    bound.program = "rprog_" + "0" * 32
    missing = bound.score(WINNING, compute=True)
    assert missing.status_code == 404, missing.text
    assert _rows(bound) == []
    assert _computes(bound)["status"] == 404


def _overlapping_scores(monkeypatch) -> list[tuple[float, float]]:
    """Make two concurrent calls contend: neither goes on to its write transaction until both
    have scored, and each then holds the write lock long enough that the other must wait for
    it. Returns the (start, end) of each write, measured while its lock is held."""
    scored = threading.Barrier(2)
    writes: list[tuple[float, float]] = []
    real_score = attempt_ledger_commands.score_period_returns

    def score(*args, **kwargs):
        result = real_score(*args, **kwargs)
        scored.wait(timeout=30)
        return result

    def held(real):
        def write(*args, **kwargs):
            start = time.monotonic()
            time.sleep(0.3)
            result = real(*args, **kwargs)
            writes.append((start, time.monotonic()))
            return result

        return write

    monkeypatch.setattr(attempt_ledger_commands, "score_period_returns", score)
    for name in ("record_score", "record_score_compute"):
        monkeypatch.setattr(
            attempt_ledger_commands, name, held(getattr(attempt_ledger_commands, name))
        )
    return writes


def _assert_writes_serialized(writes: list[tuple[float, float]]) -> None:
    (a_start, a_end), (b_start, _b_end) = sorted(writes)
    assert b_start >= a_end > a_start


def _concurrently(*calls):
    results: list = [None] * len(calls)
    barrier = threading.Barrier(len(calls))

    def run(index, call):
        barrier.wait()
        results[index] = call()

    threads = [threading.Thread(target=run, args=item) for item in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads)
    return results


def test_concurrent_gate_computes_take_distinct_ordinals(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    writes = _overlapping_scores(monkeypatch)
    path = f"/attempt-programs/{bound.program}/scores/compute"
    body = {"periods": WINNING, "campaign_id": bound.campaign}

    def compute():
        client = TestClient(bound.client.app, raise_server_exceptions=False)
        return client.post(path, headers=bound.proposer, json=body)

    responses = _concurrently(compute, compute)
    assert [r.status_code for r in responses] == [200, 200], [r.text for r in responses]
    assert sorted(r.json()["plan_compute_ordinal"] for r in responses) == [1, 2]
    # Scoring runs outside the write lock (P2-23) and here overlaps; ordinals are still
    # assigned under BEGIN IMMEDIATE, one write after the other, and stay distinct.
    _assert_writes_serialized(writes)
    assert sorted(row["plan_compute_ordinal"] for row in _rows(bound)) == [1, 2]


def test_a_compute_racing_a_record_is_counted_consistently(tmp_path, monkeypatch):
    bound = _bound(tmp_path, monkeypatch)
    writes = _overlapping_scores(monkeypatch)
    base = f"/attempt-programs/{bound.program}/scores"
    body = {"periods": WINNING, "campaign_id": bound.campaign}

    def compute():
        client = TestClient(bound.client.app, raise_server_exceptions=False)
        response = client.post(base + "/compute", headers=bound.proposer, json=body)
        return time.monotonic(), response

    def record():
        client = TestClient(bound.client.app, raise_server_exceptions=False)
        response = _post(client, base, body, bound.proposer, "race")
        return time.monotonic(), response

    (compute_done, computed), (record_done, recorded) = _concurrently(compute, record)
    assert computed.status_code == 200, computed.text
    assert recorded.status_code == 201, recorded.text
    assert computed.json()["plan_compute_ordinal"] == 1
    # Scoring runs outside the write lock (P2-23) and here overlaps; ordinals are still
    # assigned under BEGIN IMMEDIATE, and the score counts the compute iff it committed first.
    _assert_writes_serialized(writes)
    expected = 1 if compute_done < record_done else 0
    assert recorded.json()["plan_computes_before"] == expected


def test_ledger_score_computes_cli_prints_the_list(tmp_path, monkeypatch, capsys):
    from tessera_control.agent_research_review import LocalTransport
    from tessera_control.cli import parser
    from tessera_control.research_owner_cli import _READS, run_research_owner

    assert ("ledger", "score-computes") in _READS
    bound = _bound(tmp_path, monkeypatch)
    assert bound.score(WINNING, compute=True).status_code == 200
    seen: list[tuple[str, str]] = []
    client = bound.client

    class Through(LocalTransport):
        def __call__(self, method, path, body=None, key=None):
            assert method == "GET" and body is None and key is None
            seen.append((method, path))
            response = client.request(method, path, headers=bound.owner)
            return response.status_code, response.json()

    header = str(bound.env.state / "owner.header")
    argv = ["ledger", "score-computes", bound.program, "--owner-header", header]
    code = run_research_owner(parser().parse_args(argv), transport_factory=Through)
    printed = json.loads(capsys.readouterr().out)
    path = f"/attempt-programs/{bound.program}/score-computes"
    assert code == 0 and seen == [("GET", path)]
    assert printed == client.get(path, headers=bound.owner).json()
    assert [c["plan_compute_ordinal"] for c in printed["computes"]] == [1]
