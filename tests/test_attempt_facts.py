"""ADR 0281: one server-side read of per-attempt facts (``attempt_facts``) shared by the
watchdog read, the exit-1 retry check and the hung-check gate; ``fence_state`` and
``hang_gate`` get real tests here."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from test_agent_campaign_ops import _attempted, _crash, _exit1_world, _host
from test_campaign_steering_controls import Steer

from tessera_control import agent_campaign_ops as ops
from tessera_control.store import _connect
from tessera_control.tool_registry import ToolRefused

FIRST = "2026-12-05T01:00:00.000000Z"


def _fence_db(grant_status, grant_epoch, lease_epochs, first=FIRST):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE execution_grants (id TEXT, status TEXT, epoch INTEGER)")
    db.execute("CREATE TABLE execution_leases (grant_id TEXT, epoch INTEGER, issued_at TEXT)")
    if grant_status is not None:
        db.execute("INSERT INTO execution_grants VALUES ('g', ?, ?)", (grant_status, grant_epoch))
    for n, epoch in enumerate(lease_epochs):
        issued_at = first if n == 0 else "2026-12-05T02:00:00.000000Z"
        db.execute("INSERT INTO execution_leases VALUES ('g', ?, ?)", (epoch, issued_at))
    return db


@pytest.mark.parametrize(
    "status, epoch, leases, fenced",
    [
        ("cancel_requested", 2, [1], True),  # the route's own stop bumped the epoch
        ("active", 1, [1], False),  # lease current
        ("cancel_requested", 1, [1], None),  # stop asked, epoch not past the lease: unknown
        ("reconciled", 3, [1, 2], None),  # a pattern the gate does not reason about
        ("active", 1, [], None),  # no lease at all
        (None, None, [1], None),  # grant row missing
    ],
)
def test_fence_state(status, epoch, leases, fenced):
    got = ops.fence_state(_fence_db(status, epoch, leases), "g")
    assert got["fenced"] is fenced
    if leases:
        assert got["first_issued_at"] == FIRST


def test_fence_state_without_a_grant_is_unknown():
    assert ops.fence_state(_fence_db("active", 1, [1]), None)["fenced"] is None


def test_predicted_clear_is_first_lease_plus_route_window():
    assert ops.predicted_clear(FIRST) == datetime(2026, 12, 5, 3, 0, tzinfo=UTC)
    assert ops.predicted_clear(None) is None
    assert ops.predicted_clear("not a time") is None
    assert ops.predicted_clear("2026-12-05T01:00:00") is None  # no zone: unknown


def _running(s, *, phase="executing"):
    s.env.execute("UPDATE campaign_stage_attempts SET status='running' WHERE id='att_a'")
    s.env.execute(
        "INSERT INTO campaign_salad_attempts (attempt_id, phase, live_receipt_json, revision, "
        "updated_at) VALUES ('att_a', ?, NULL, 1, '2026-12-05T00:00:00Z')",
        phase,
    )


def _world(tmp_path, monkeypatch, fence):
    s = Steer(tmp_path, stages=("a",))
    _host(s, s.agent)
    _attempted(s)
    _running(s)
    monkeypatch.setattr(ops, "fence_state", lambda _c, _g: dict(fence))
    return s


def _facts(s):
    connection = _connect(s.env.state / "tessera.sqlite3")
    try:
        campaign = connection.execute("SELECT * FROM campaigns WHERE id=?", (s.cid,)).fetchone()
        return ops.attempt_facts(connection, campaign, org_id=campaign["org_id"]), connection
    except Exception:
        connection.close()
        raise


def test_a_fenced_running_live_check_reads_as_hung(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch, {"fenced": True, "first_issued_at": FIRST})
    facts, connection = _facts(s)
    connection.close()
    (attempt,) = facts["attempts"]
    assert attempt["hung"] is True and attempt["lease_fenced"] is True
    assert attempt["live_check_running"] is True and attempt["outcome_recorded"] is False
    assert attempt["predicted_clear_at"] == "2026-12-05T03:00:00.000000Z"
    # No receipt yet: guardian stop and output digest are unknown, never guessed.
    assert attempt["stop_confirmed"] is None and attempt["output_sha256"] is None
    assert facts["give_up_events"] == "unknown" and facts["lease_expired_events"] == "unknown"
    assert facts["lost_lease_events"] == 0


def test_an_unreadable_fence_stays_unknown(tmp_path, monkeypatch):
    s = _world(tmp_path, monkeypatch, {"fenced": None, "first_issued_at": None})
    facts, connection = _facts(s)
    connection.close()
    (attempt,) = facts["attempts"]
    assert attempt["hung"] is None and attempt["lease_fenced"] is None
    assert attempt["predicted_clear_at"] is None


@pytest.mark.parametrize(
    "offset, code",
    [
        (timedelta(seconds=7200 + 1800), None),  # at the boundary
        (timedelta(seconds=7200 + 1799), "hang_too_early"),  # just under
        (timedelta(seconds=7200 + 1801), None),  # just over
    ],
)
def test_hang_gate_boundary(tmp_path, monkeypatch, offset, code):
    s = _world(tmp_path, monkeypatch, {"fenced": True, "first_issued_at": FIRST})
    _facts_, connection = _facts(s)
    try:
        campaign = connection.execute("SELECT * FROM campaigns WHERE id=?", (s.cid,)).fetchone()
        now = datetime(2026, 12, 5, 1, 0, tzinfo=UTC) + offset
        if code is None:
            assert ops.hang_gate(connection, campaign, "a", 1, now)["attempt_id"] == "att_a"
        else:
            with pytest.raises(ToolRefused) as refused:
                ops.hang_gate(connection, campaign, "a", 1, now)
            assert refused.value.code == code
    finally:
        connection.close()


@pytest.mark.parametrize(
    "fence, code",
    [
        ({"fenced": False, "first_issued_at": FIRST}, "hang_not_fenced"),
        ({"fenced": None, "first_issued_at": FIRST}, "hang_fence_unknown"),
        ({"fenced": True, "first_issued_at": None}, "hang_timestamp_unknown"),
    ],
)
def test_hang_gate_refuses_on_fence_and_time(tmp_path, monkeypatch, fence, code):
    s = _world(tmp_path, monkeypatch, fence)
    _f, connection = _facts(s)
    try:
        campaign = connection.execute("SELECT * FROM campaigns WHERE id=?", (s.cid,)).fetchone()
        with pytest.raises(ToolRefused) as refused:
            ops.hang_gate(connection, campaign, "a", 1, datetime(2027, 1, 1, tzinfo=UTC))
        assert refused.value.code == code
        with pytest.raises(ToolRefused) as refused:
            ops.hang_gate(connection, campaign, "a", 2, datetime(2027, 1, 1, tzinfo=UTC))
        assert refused.value.code == "hang_not_running"
    finally:
        connection.close()


def test_exit1_facts_are_digests_only_and_lost_leases_counted_by_distinct_event(tmp_path):
    s = _exit1_world(tmp_path)
    _crash(s, "att_a", log="SECRET-OUTPUT-TEXT")
    for _ in range(2):
        s.env.execute(
            "INSERT INTO events (org_id, project_id, event_type, resource_revision, "
            "actor_principal_id, created_at, payload_json) SELECT org_id, project_id, "
            "'campaign.salad_route_lost_no_receipt', 1, submitted_by_principal_id, "
            "'2026-12-05T00:00:00Z', ? FROM campaigns WHERE id=?",
            json.dumps({"attempt_id": "att_a", "campaign_id": s.cid}),
            s.cid,
        )
    facts, connection = _facts(s)
    connection.close()
    (attempt,) = facts["attempts"]
    assert attempt["exit_code"] == 1 and attempt["stop_confirmed"] is True
    assert attempt["exposure_open"] is False and len(attempt["output_sha256"]) == 64
    assert attempt["hung"] is False
    assert facts["lost_lease_events"] == 2 and len(set(facts["lost_lease_event_ids"])) == 2
    assert "SECRET-OUTPUT-TEXT" not in json.dumps(facts)


# -- the read: tessera_campaign_watch_facts (GET /campaigns/{id}/watch-facts) ------------------


def test_watch_facts_read_is_own_campaign_for_an_agent_and_redacted(tmp_path):
    from tessera_control.agent_campaign_reads import AgentCampaignReads
    from tessera_control.store import NotFound
    from tessera_control.tool_registry import ToolForbidden

    s = _exit1_world(tmp_path)
    _crash(s, "att_a", log="SECRET-OUTPUT-TEXT")
    reads = AgentCampaignReads(s.env.state)
    view = reads.campaign_watch_facts(s.agent, s.cid)
    assert view["campaign_id"] == s.cid and view["give_up_events"] == "unknown"
    text = json.dumps(view)
    assert "SECRET-OUTPUT-TEXT" not in text and "lines" not in text
    # The owner reads any campaign.
    assert reads.campaign_watch_facts(s.env.owner, s.cid)["campaign_id"] == s.cid
    # Another agent principal with the same scope: refused, never shown.
    other = s.env.agent(["campaign:read", "campaign:logs"], "other-agent")
    with pytest.raises((ToolForbidden, NotFound)) as refused:
        reads.campaign_watch_facts(other, s.cid)
    assert getattr(refused.value, "code", "not_found") in {"not_own_campaign", "not_found"}
    # A person's campaign is not the agent's either: the server's own check says so.
    owner_campaign = s.env.approve(s.env.submit(None, s.env.spec()))
    with pytest.raises((ToolForbidden, NotFound)) as refused:
        reads.campaign_watch_facts(s.agent, owner_campaign["id"])
    assert getattr(refused.value, "code", "not_found") in {"not_own_campaign", "not_found"}


def test_watch_facts_is_a_loop_callable_logs_read():
    from tessera_control.tool_registry_mcp_table import MCP_TOOLS
    from tessera_control.tool_registry_platform import LOOP_CALLABLE_TOOLS

    decl = MCP_TOOLS["tessera_campaign_watch_facts"]
    assert (decl.scope, decl.method, decl.path) == (
        "campaign:logs",
        "GET",
        "/campaigns/{campaign_id}/watch-facts",
    )
    assert "tessera_campaign_watch_facts" in LOOP_CALLABLE_TOOLS
