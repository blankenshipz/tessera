"""Unchanged consecutive route polls fold into one effect and receipt.

Synthetic proxy route only (fake transport, synthetic credential); no provider effects.
"""

import json
import os
import sqlite3

import pytest
from test_salad_proxy import dispatch, fixture

from tessera_control import remote_execution
from tessera_control.remote_execution import effect_budget, effects_spent
from tessera_control.store import Conflict, _database_path


def _db(h):
    connection = sqlite3.connect(_database_path(h.journey.state))
    connection.row_factory = sqlite3.Row
    return connection


def _route(h):
    return h.store.get(h.journey.actor, h.route["id"])


def _observes(h, count):
    for _ in range(count):
        dispatch(h, "observe")
    return _route(h)


def _actions(state):
    return [e["action"] for e in state["effects"]]


def test_unchanged_observes_fold_into_one_effect_and_receipt(tmp_path):
    h = fixture(tmp_path)
    dispatch(h, "create")
    first = dispatch(h, "observe")["receipts"][-1]
    state = _observes(h, 19)
    assert _actions(state) == ["create", "observe"]
    assert len(state["receipts"]) == 2
    survivor = state["receipts"][-1]
    assert survivor["effect_id"] == state["effects"][-1]["id"]
    assert survivor["polls"] == 20
    assert survivor["first_observed_at"] == first["observed_at"]
    assert state["effects_collapsed"] == 19
    assert effects_spent(state) == 21
    # The route's own fields are exactly what the newest answer says.
    assert state["state"] == survivor["state"] == "stopped"
    assert state["provider_id"] == survivor["provider_id"]


def test_a_changed_answer_starts_a_new_entry_and_create_start_stay(tmp_path):
    h = fixture(tmp_path)
    dispatch(h, "create")
    _observes(h, 3)
    dispatch(h, "start")
    state = _observes(h, 4)
    assert _actions(state) == ["create", "observe", "start", "observe"]
    assert [r.get("polls", 1) for r in state["receipts"]] == [1, 3, 1, 4]
    assert state["receipts"][-1]["state"] == "running"
    # A provider-side change between polls is kept as its own entry.
    h.transport.state = "stopped"
    state = _observes(h, 2)
    assert _actions(state)[-2:] == ["observe", "observe"]
    assert [r["state"] for r in state["receipts"][-2:]] == ["running", "stopped"]
    assert [r.get("polls", 1) for r in state["receipts"][-2:]] == [4, 2]
    assert effects_spent(state) == 2 + 3 + 4 + 2


def test_earlier_state_events_keep_every_folded_poll(tmp_path):
    h = fixture(tmp_path)
    dispatch(h, "create")
    ids = [dispatch(h, "observe")["effects"][-1]["id"] for _ in range(5)]
    with _db(h) as db:
        rows = db.execute(
            "SELECT payload_json FROM events WHERE event_type='remote_execution.state' "
            "AND json_extract(payload_json,'$.id')=? ORDER BY cursor",
            (h.route["id"],),
        ).fetchall()
    seen = {e["id"] for row in rows for e in json.loads(row[0])["effects"]}
    receipted = {r["effect_id"] for row in rows for r in json.loads(row[0])["receipts"]}
    assert set(ids) <= seen and set(ids) <= receipted


def test_evidence_and_unanswered_observes_are_never_folded(tmp_path):
    h = fixture(tmp_path)
    dispatch(h, "create")
    dispatch(h, "observe")
    # An observe whose answer never arrived stays, unresolved, and blocks the fold.
    h.store.begin(h.worker, h.route["id"], "observe", preflight_digest="a" * 64)
    state = _observes(h, 2)
    assert _actions(state) == ["create", "observe", "observe", "observe"]
    assert len(state["receipts"]) == 3
    assert state["receipts"][-1]["polls"] == 2
    # Two receipts that are equal but carry evidence stay separate.
    receipt = dict(state["receipts"][-1], effect_id="e2", evidence=[{"kind": "artifact"}])
    copy = {k: v for k, v in state["receipts"][-1].items() if k not in {"polls"}}
    fold = {
        "effects": [{"id": "e1", "action": "observe"}, {"id": "e2", "action": "observe"}],
        "receipts": [dict(copy, effect_id="e1", evidence=[{"kind": "artifact"}])],
    }
    assert remote_execution._collapse_unchanged_poll(fold, receipt) is receipt
    assert len(fold["effects"]) == 2 and len(fold["receipts"]) == 1


def test_fold_needs_two_observes_with_the_previous_one_answered():
    base = {"state": "running", "provenance": "synthetic", "evidence": []}
    old = dict(base, effect_id="e1", observed_at="t1", request_id="r1")
    new = dict(base, effect_id="e2", observed_at="t2", request_id="r2")
    for actions in (("start", "observe"), ("observe", "stop")):
        state = {
            "effects": [{"id": "e1", "action": actions[0]}, {"id": "e2", "action": actions[1]}],
            "receipts": [dict(old)],
        }
        assert remote_execution._collapse_unchanged_poll(state, new) is new
    state = {
        "effects": [{"id": "e1", "action": "observe"}, {"id": "e2", "action": "observe"}],
        "receipts": [dict(old)],
    }
    folded = remote_execution._collapse_unchanged_poll(state, new)
    assert folded == dict(new, polls=2, first_observed_at="t1")
    assert state == {
        "effects": [{"id": "e2", "action": "observe"}],
        "receipts": [],
        "effects_collapsed": 1,
    }
    # Any other field differing (cost, status, a diagnostic) keeps both.
    for field, value in (("cost_cents", 1), ("state", "stopped"), ("proxy_detail", "timeout")):
        state = {
            "effects": [{"id": "e1", "action": "observe"}, {"id": "e2", "action": "observe"}],
            "receipts": [dict(old)],
        }
        changed = dict(new, **{field: value})
        assert remote_execution._collapse_unchanged_poll(state, changed) is changed


def test_effect_budget_counts_folded_observes(tmp_path):
    h = fixture(tmp_path)
    bound = effect_budget(h.route["proposal"]["selection"]["resources"]["max_seconds"])
    dispatch(h, "create")
    state = _observes(h, bound - 1)
    assert effects_spent(state) == bound
    assert len(state["effects"]) == 2
    with pytest.raises(Conflict, match="budget exhausted"):
        dispatch(h, "observe")


def test_retried_receipt_after_a_fold_returns_the_same_state(tmp_path):
    from test_salad_proxy import request

    h = fixture(tmp_path)
    dispatch(h, "create")

    def poll():
        req, preflight = request(h, "read_group", action="observe")
        result = h.proxy.request_fake(req, preflight=preflight)
        return (
            req,
            result.observation,
            h.store.record(h.worker, h.route["id"], req.effect_id, result.observation),
        )

    poll()
    poll()
    req, observation, state = poll()
    assert state["receipts"][-1]["polls"] == 3
    assert h.store.record(h.worker, h.route["id"], req.effect_id, observation) == state
    # Still the same answer once a later poll has folded this receipt away.
    later = poll()[2]
    assert later["receipts"][-1]["polls"] == 4
    assert h.store.record(h.worker, h.route["id"], req.effect_id, observation) == state


def test_allocation_instability_times_use_the_first_folded_poll():
    from tessera_control.campaign_allocation_instability import _reallocated_at, _started

    state = {
        "effects": [],
        "receipts": [
            dict(state="running", allocation_id="a", observed_at="2026-12-07T10:00:00+00:00"),
            dict(
                state="running",
                allocation_id="b",
                observed_at="2026-12-07T10:30:00+00:00",
                first_observed_at="2026-12-07T10:05:00+00:00",
                polls=26,
            ),
        ],
    }
    assert _started(state).isoformat() == "2026-12-07T10:00:00+00:00"
    assert _reallocated_at(state).isoformat() == "2026-12-07T10:05:00+00:00"
    state["receipts"][0] |= dict(
        first_observed_at="2026-12-07T09:00:00+00:00", observed_at="2026-12-07T09:59:00+00:00"
    )
    assert _started(state).isoformat() == "2026-12-07T09:00:00+00:00"


def test_state_event_bytes_per_poll_stay_flat_on_a_300_poll_route(tmp_path, monkeypatch):
    polls = int(os.environ.get("ROUTE_POLL_COLLAPSE_POLLS", "300"))
    monkeypatch.setattr(remote_execution, "effect_budget", lambda _seconds: 1024)
    h = fixture(tmp_path)
    dispatch(h, "create")
    dispatch(h, "start")

    def state_bytes():
        with _db(h) as db:
            return db.execute(
                "SELECT COALESCE(SUM(LENGTH(payload_json)), 0) FROM events "
                "WHERE event_type='remote_execution.state'"
            ).fetchone()[0]

    per_poll = []
    for _ in range(polls):
        start = state_bytes()
        dispatch(h, "observe")
        per_poll.append(state_bytes() - start)
    with _db(h) as db:
        final = db.execute(
            "SELECT LENGTH(payload_json) FROM events WHERE event_type='remote_execution.state' "
            "ORDER BY cursor DESC LIMIT 1"
        ).fetchone()[0]
    # Polls 11-20: past the first few, while the state still had room to grow before.
    first, last = per_poll[10:20], per_poll[-10:]
    print(
        f"\nroute state history: polls={polls} final_state_bytes={final} "
        f"total_state_event_bytes={state_bytes()} "
        f"bytes_per_poll_11_20={sum(first) / len(first):.0f} "
        f"bytes_per_poll_last10={sum(last) / len(last):.0f}"
    )
    # Two state saves per poll (intent and receipt) of a state that no longer grows.
    assert max(last) - min(first) <= 64
    assert final < 16_000
