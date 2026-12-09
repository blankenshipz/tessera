"""Route idempotency rows keep a digest, not the whole route state.

Synthetic proxy route only (fake transport, synthetic credential); no provider effects.
"""

import json
import os
import sqlite3

import pytest
from test_salad_proxy import dispatch, fixture, request

from tessera_control import remote_execution
from tessera_control.store import (
    IDEMPOTENCY_STUB_KEY,
    Conflict,
    _database_path,
    canonical_digest,
    idempotency_stub,
)

# A stub row holds a digest, a size and at most a route id and revision.
STUB_ROW_MAX_BYTES = 300


def _db(h):
    connection = sqlite3.connect(_database_path(h.journey.state))
    connection.row_factory = sqlite3.Row
    return connection


def _internal_rows(h):
    with _db(h) as db:
        return db.execute(
            "SELECT path, response_status, response_json FROM idempotency "
            "WHERE path LIKE '/internal/%' ORDER BY created_at"
        ).fetchall()


def _counts(h):
    with _db(h) as db:
        return (
            db.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            db.execute("SELECT COUNT(*) FROM idempotency").fetchone()[0],
        )


def _create_then_observe(h):
    """A create, then one observe through the proxy: begin, claim, recheck, receipt."""
    dispatch(h, "create")
    req, preflight = request(h, "read_group", action="observe")
    result = h.proxy.request_fake(req, preflight=preflight)
    assert result.status == "observed", result
    return req, result.observation


def test_every_internal_route_row_is_a_small_digest_stub(tmp_path):
    h = fixture(tmp_path)
    _create_then_observe(h)
    rows = _internal_rows(h)
    paths = {row["path"].rsplit("/", 1)[-1] for row in rows}
    # begin (create/observe), the proxy claim and its recheck all wrote rows.
    assert {"create", "observe", "claim"} <= paths
    assert sum(1 for row in rows if row["path"].endswith("/claim")) >= 2
    for row in rows:
        stored = json.loads(row["response_json"])
        assert stored[IDEMPOTENCY_STUB_KEY] == "digest_only", row["path"]
        assert "proposal" not in stored and "effects" not in stored
        assert len(row["response_json"]) <= STUB_ROW_MAX_BYTES


def test_retried_receipt_replays_the_exact_saved_state(tmp_path):
    h = fixture(tmp_path)
    req, observation = _create_then_observe(h)
    state = h.store.record(h.worker, h.route["id"], req.effect_id, observation)
    receipt_rows = [r for r in _internal_rows(h) if r["path"].endswith("/receipts")]
    stub = json.loads(receipt_rows[-1]["response_json"])
    assert stub["digest"] == canonical_digest(state)
    assert (stub["route_id"], stub["revision"]) == (state["id"], state["revision"])
    assert h.store.record(h.worker, h.route["id"], req.effect_id, observation) == state
    # The route moves on; a late retry of the older receipt still gets its own result,
    # exactly as the stored full response used to give it, and changes nothing.
    moved = dispatch(h, "observe")
    assert moved["revision"] > state["revision"]
    before = _counts(h)
    assert h.store.record(h.worker, h.route["id"], req.effect_id, observation) == state
    assert _counts(h) == before
    assert h.store.get(h.journey.actor, h.route["id"])["revision"] == moved["revision"]


def test_retried_receipt_with_a_different_body_is_refused(tmp_path):
    h = fixture(tmp_path)
    req, observation = _create_then_observe(h)
    h.store.record(h.worker, h.route["id"], req.effect_id, observation)
    before = _counts(h)
    changed = observation | {"cost_cents": (observation.get("cost_cents") or 0) + 1}
    with pytest.raises(Conflict, match="different request"):
        h.store.record(h.worker, h.route["id"], req.effect_id, changed)
    assert _counts(h) == before


def test_replay_fails_closed_when_the_saved_state_no_longer_matches(tmp_path):
    h = fixture(tmp_path)
    req, observation = _create_then_observe(h)
    state = h.store.record(h.worker, h.route["id"], req.effect_id, observation)
    with _db(h) as db:
        db.execute(
            "UPDATE events SET payload_json=json_set(payload_json,'$.cost_cents',999) "
            "WHERE event_type='remote_execution.state' AND resource_revision=? "
            "AND json_extract(payload_json,'$.id')=?",
            (state["revision"], state["id"]),
        )
    with pytest.raises(Conflict, match="no longer matches"):
        h.store.record(h.worker, h.route["id"], req.effect_id, observation)


def test_stub_write_shares_the_receipt_transaction(tmp_path, monkeypatch):
    h = fixture(tmp_path)
    req, observation = _create_then_observe(h)
    revision = h.store.get(h.journey.actor, h.route["id"])["revision"]
    before = _counts(h)

    def broken(*_args, **_kwargs):
        raise RuntimeError("stub write failed")

    monkeypatch.setattr(remote_execution, "idempotency_stub", broken)
    with pytest.raises(RuntimeError, match="stub write failed"):
        h.store.record(h.worker, h.route["id"], req.effect_id, observation)
    # The state event, the receipt and the idempotency row roll back together.
    assert _counts(h) == before
    assert h.store.get(h.journey.actor, h.route["id"])["revision"] == revision
    monkeypatch.undo()
    state = h.store.record(h.worker, h.route["id"], req.effect_id, observation)
    assert state["revision"] == revision + 1
    assert state["receipts"][-1]["effect_id"] == req.effect_id


def test_a_digest_only_row_is_never_replayed(tmp_path):
    h = fixture(tmp_path)
    calls = []

    def command(_db, _live):
        calls.append(1)
        return 201, {"large": "x" * 4096}

    args = (h.worker, "fixed-key", "POST", "/internal/remote/fixture/observe", "d" * 64, command)
    status, response = h.store._mutate(
        *args, audience="worker", stub_response=remote_execution.digest_only
    )
    assert (status, response) == (201, {"large": "x" * 4096})
    with pytest.raises(Conflict, match="no replayable response"):
        h.store._mutate(*args, audience="worker", stub_response=remote_execution.digest_only)
    assert calls == [1]
    # A full row written before this change (no stub) still replays as it did.
    legacy = (h.worker, "legacy-key", "POST", "/internal/remote/fixture/receipts", "e" * 64)
    first = h.store._mutate(*legacy, command, audience="worker")
    assert (
        h.store._mutate(
            *legacy, command, audience="worker", stub_response=remote_execution.digest_only
        )
        == first
    )
    assert calls == [1, 1]


def test_stub_digest_matches_canonical_digest():
    response = {"b": [1, 2], "a": "é"}
    stub = idempotency_stub(response, route_id="r", revision=3)
    assert stub["digest"] == canonical_digest(response)
    assert (stub["route_id"], stub["revision"], stub[IDEMPOTENCY_STUB_KEY]) == (
        "r",
        3,
        "digest_only",
    )


def test_idempotency_bytes_per_poll_stay_flat_on_a_300_poll_route(tmp_path, monkeypatch):
    polls = int(os.environ.get("ROUTE_IDEMPOTENCY_POLLS", "300"))
    monkeypatch.setattr(remote_execution, "effect_budget", lambda _seconds: 1024)
    h = fixture(tmp_path)
    dispatch(h, "create")

    def idempotency_bytes():
        with _db(h) as db:
            return db.execute(
                "SELECT COALESCE(SUM(LENGTH(response_json)), 0) FROM idempotency "
                "WHERE path LIKE '/internal/%'"
            ).fetchone()[0]

    per_poll = []
    for _ in range(polls):
        start = idempotency_bytes()
        dispatch(h, "observe")
        per_poll.append(idempotency_bytes() - start)
    with _db(h) as db:
        state_bytes = db.execute(
            "SELECT LENGTH(payload_json) FROM events WHERE event_type='remote_execution.state' "
            "ORDER BY cursor DESC LIMIT 1"
        ).fetchone()[0]
    first, last = per_poll[:10], per_poll[-10:]
    print(
        f"\nroute idempotency: polls={polls} final_state_bytes={state_bytes} "
        f"total_internal_idempotency_bytes={idempotency_bytes()} "
        f"bytes_per_poll_first10={sum(first) / len(first):.0f} "
        f"bytes_per_poll_last10={sum(last) / len(last):.0f}"
    )
    # Four small rows per poll (begin, claim, recheck, receipt), whatever the state size.
    # Unchanged polls now fold (ADR 0274), so the state stays small; the rows stay smaller.
    assert state_bytes > 4 * max(per_poll)
    assert max(per_poll) <= 4 * STUB_ROW_MAX_BYTES
    assert max(last) - min(first) <= 16
