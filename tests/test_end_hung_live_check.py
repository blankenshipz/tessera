"""ADR 0269: the sanctioned "end a hung live check" operation.

The gate is control's own ``hang_gate`` (its boundary terms are tested in
``test_attempt_facts``); here: the route at, just under and just over the time boundary, the
refusals that write nothing, own-campaign only, idempotency, and that the effect is one event
and nothing else (no stop confirmation, no settlement, no status write by the route)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from test_agent_campaign_ops import _attempted, _host
from test_attempt_facts import FIRST, _running
from test_campaign_steering_controls import Steer

from tessera_control import agent_campaign_ops as ops
from tessera_control.store import NotFound, canonical_digest

OPEN = datetime(2026, 12, 5, 1, 0, tzinfo=UTC) + timedelta(seconds=7200 + 1800)
FENCED = {"fenced": True, "first_issued_at": FIRST, "grant_status": "cancel_requested"}


def _world(tmp_path, monkeypatch, fence=FENCED, now=OPEN):
    s = Steer(tmp_path, stages=("a",))
    _host(s, s.agent)
    _attempted(s)
    _running(s)
    monkeypatch.setattr(ops, "fence_state", lambda _c, _g: dict(fence))
    monkeypatch.setattr(ops, "_now", lambda: now)
    return s


def _end(s, actor=None, *, key=None, attempt=1, reason="live check outlived its window"):
    s.n += 1
    body = {"attempt": attempt, "reason": reason}
    return s.env.store.end_hung_live_check(
        actor or s.agent, s.cid, "a", key or f"end-{s.n}", canonical_digest(body), body
    )


def _ended(s):
    return s.events(ops.HUNG_END_EVENT)


def _attempt(s):
    return s.world.row(
        "SELECT a.status, a.settled_cents, sa.phase, sa.live_receipt_json FROM "
        "campaign_stage_attempts a JOIN campaign_salad_attempts sa ON sa.attempt_id=a.id "
        "WHERE a.id='att_a'"
    )


@pytest.mark.parametrize(
    "offset, allowed",
    [(timedelta(0), True), (timedelta(seconds=-1), False), (timedelta(seconds=1), True)],
)
def test_route_time_boundary(tmp_path, monkeypatch, offset, allowed):
    s = _world(tmp_path, monkeypatch, now=OPEN + offset)
    if allowed:
        status, body = _end(s)
        assert status == 200 and body["end_requested"] is True
        assert body["attempt_id"] == "att_a"
        assert body["predicted_clear_at"] == "2026-12-05T03:00:00.000000Z"
        assert len(_ended(s)) == 1
    else:
        with pytest.raises(Exception) as refused:
            _end(s)
        assert getattr(refused.value, "code", None) == "hang_too_early"
        assert _ended(s) == []


def test_the_effect_is_one_audited_event_and_nothing_else(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch)
    before = _attempt(s)
    _end(s)
    (event,) = _ended(s)
    payload = event["payload"]
    assert payload["attempt_id"] == "att_a" and payload["stage_key"] == "a"
    assert payload["reason"] == "live check outlived its window"
    assert payload["requested_by_role"] == s.agent["role"]
    # The route writes no attempt state: no stop confirmation, no settlement, no receipt. The
    # runner's silent-executor path moves the attempt to unknown; the reconcile settles it.
    assert _attempt(s) == before
    assert before["status"] == "running" and before["settled_cents"] is None
    assert before["live_receipt_json"] is None


def test_second_request_answers_the_first(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch)
    _end(s)
    status, again = _end(s)
    assert status == 200 and again["already_requested"] is True
    assert len(_ended(s)) == 1


def test_same_idempotency_key_replays(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch)
    first = _end(s, key="same")
    assert _end(s, key="same") == first
    assert len(_ended(s)) == 1


@pytest.mark.parametrize(
    "fence, code",
    [
        ({"fenced": False, "first_issued_at": FIRST}, "hang_not_fenced"),
        ({"fenced": None, "first_issued_at": FIRST}, "hang_fence_unknown"),
        ({"fenced": True, "first_issued_at": None}, "hang_timestamp_unknown"),
    ],
)
def test_uncertainty_refuses_and_writes_nothing(tmp_path, monkeypatch, fence, code):
    s = _world(tmp_path, monkeypatch, fence=fence)
    with pytest.raises(Exception) as refused:
        _end(s)
    assert getattr(refused.value, "code", None) == code
    assert _ended(s) == []


def test_not_the_running_attempt_refuses(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch)
    with pytest.raises(Exception) as refused:
        _end(s, attempt=2)
    assert getattr(refused.value, "code", None) == "hang_not_running"
    s.env.execute("UPDATE campaign_stage_attempts SET status='unknown' WHERE id='att_a'")
    with pytest.raises(Exception) as refused:
        _end(s)
    assert getattr(refused.value, "code", None) == "hang_not_running"
    assert _ended(s) == []


def test_a_reason_is_required_for_an_agent(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch)
    with pytest.raises(Exception) as refused:
        _end(s, reason="rm -rf $HOME; echo")
    assert getattr(refused.value, "code", None) == "agent_ops_reason", repr(refused.value)
    assert _ended(s) == []


def test_another_agents_campaign_is_not_found(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch)
    other = s.env.agent(["campaign:read", "campaign:cancel", "campaign:submit"], "other")
    with pytest.raises((NotFound, Exception)) as refused:
        _end(s, other)
    assert isinstance(refused.value, NotFound) or getattr(refused.value, "code", None) == (
        "not_own_campaign"
    )
    assert _ended(s) == []


def test_a_person_may_end_it_through_the_same_gate(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch, now=OPEN - timedelta(seconds=1))
    with pytest.raises(Exception) as refused:
        _end(s, s.env.human())
    assert getattr(refused.value, "code", None) == "hang_too_early"
    monkeypatch.setattr(ops, "_now", lambda: OPEN)
    status, body = _end(s, s.env.human())
    assert status == 200 and body["end_requested"] is True
    assert _ended(s)[0]["payload"]["requested_by_role"] == "human"


def test_an_external_credential_needs_the_cancel_scope(tmp_path, monkeypatch):
    """Review round 1: like the other steering commands, an external-scoped credential needs
    ``campaign:cancel`` (the tool's declared scope), even on its own campaign."""
    import test_campaign_steering_controls as steering

    from tessera_control.store import Forbidden

    monkeypatch.setattr(
        steering, "ACTIONS", [a for a in steering.ACTIONS if a != "campaign:cancel"]
    )
    s = _world(tmp_path, monkeypatch)
    with pytest.raises(Forbidden):
        _end(s)
    assert _ended(s) == []
