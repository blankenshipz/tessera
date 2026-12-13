"""ADR 0295 addendum: the stuck scan's optional acting step.

Each safe class acts only when the sanctioned operator command it calls would accept, and records
a refusal (once) when not; ``off`` makes zero actions; ``dry-run`` records ``would_act`` only; the
per-pass cap holds; a non-owner campaign actor never acts. Real stores, runner and detector
(``SaladWorld``); the guardian and executor are test doubles (no network)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import pytest
from salad_campaign_fixture import HOLD, salad_provider_reset  # noqa: F401
from test_salad_admission_denied_not_started import (
    FIELD_RECEIPT,
    REACHED_SALAD,
    _blocked_by_old_build,
    _claim,
    _claim_refused,
    _executing,
    _field_route,
    _outcome,
)
from test_salad_admission_denied_not_started import _world as _unclaimed_world
from test_salad_limbo_exits import STOPPED, _first, _held_unknown

from tessera_control import campaign_stuck
from tessera_control import campaign_stuck_act as act
from tessera_control.campaign_infra_retry import RETRYABLE_RECONCILE_EVENT
from tessera_control.campaign_unclaimed_recovery import REQUEST_EVENT
from tessera_control.salad_retryable_reconcile import SaladRetryableReconcileStore
from tessera_control.status_cli import build_view, render_text


def _db(world):
    return world.env.state / "tessera.sqlite3"


def _scan(world) -> None:
    assert campaign_stuck.scan_all(_db(world)) >= 1


def _pass(world, mode: str = "on", limit: int = 2) -> dict[str, int]:
    return act.act_once(
        _db(world),
        act.ActSettings(mode=mode, limit=limit),
        world.env.store,
        SaladRetryableReconcileStore(world.env.state),
    )


def _actions(world) -> list[dict]:
    return world.events(act.ACTION_EVENT)


def _reconcilable(tmp_path, monkeypatch):
    """A blocked campaign whose unknown attempt ``reconcile-unclaimed-attempts`` accepts."""
    world = _unclaimed_world(tmp_path)
    _executing(world)
    _claim(world)
    _claim_refused(world)
    _field_route(world)
    _outcome(world)
    _blocked_by_old_build(world, monkeypatch)
    world.tick(2)
    assert world.status() == "blocked" and _first(world)["status"] == "unknown"
    _scan(world)
    return world


def _unknown_finding(world) -> dict:
    (row,) = world.env.query(
        "SELECT * FROM campaign_stuck_findings WHERE code='attempt_outcome_unknown'"
    )
    return dict(row)


# -- off ---------------------------------------------------------------------------------------


def test_off_makes_zero_actions_and_writes_nothing(tmp_path, monkeypatch):
    world = _reconcilable(tmp_path, monkeypatch)
    before = world.env.query("SELECT COUNT(*) AS n FROM events")[0]["n"]
    assert act.make_pass(_db(world), act.ActSettings(), world.env.store, None) is None
    summary = _pass(world, mode="off")
    assert set(summary.values()) == {0}
    assert world.env.query("SELECT COUNT(*) AS n FROM events")[0]["n"] == before
    assert not world.events(REQUEST_EVENT) and not _actions(world)
    world.tick(3)
    assert world.status() == "blocked" and _first(world)["status"] == "unknown"


def test_the_default_setting_is_off_and_bad_settings_refuse():
    assert act.ActSettings().mode == "off"
    for bad in ({"mode": "yes"}, {"mode": "on", "limit": 0}, {"mode": "on", "limit": 11}):
        with pytest.raises(ValueError):
            act.ActSettings(**bad)


# -- unclaimed zero ------------------------------------------------------------------------------


def test_an_unclaimed_attempt_is_requested_through_the_owners_command(tmp_path, monkeypatch):
    world = _reconcilable(tmp_path, monkeypatch)
    finding = _unknown_finding(world)
    summary = _pass(world)
    assert summary["acted"] == 1
    (asked,) = world.events(REQUEST_EVENT)
    assert asked["attempt_id"] == finding["subject"]
    # The authority is the approver's; the request says no person decided it (same transaction).
    assert asked["requested_by_principal_id"] == world.human["id"]
    assert (asked["automatic"], asked["requested_by"]) == (True, "campaign_stuck_act")
    (action,) = [a for a in _actions(world) if a["outcome"] == "acted"]
    assert action["finding_id"] == finding["id"] and action["occurrence"] == 1
    assert (action["class"], action["command"]) == (
        "unclaimed_zero",
        "reconcile-unclaimed-attempts",
    )
    assert action["requested_attempt_ids"] == [finding["subject"]]
    assert action["automatic"] is True and action["settlement_cents"] == 0
    # The runner applies its own unwind: zero settlement, the stage requeued.
    world.tick_until(lambda: world.attempt()["attempt"] == 2)
    first = _first(world)
    assert (first["status"], first["failure_class"], first["settled_cents"]) == (
        "failed_transient",
        "not_started",
        0,
    )
    (unwound,) = world.events("campaign.attempt_unclaimed_reconciled")
    assert (unwound["automatic"], unwound["requested_by"]) == (True, "campaign_stuck_act")
    # A second pass at the same occurrence does nothing more.
    _pass(world)
    assert len(world.events(REQUEST_EVENT)) == 1
    assert len([a for a in _actions(world) if a["outcome"] == "acted"]) == 1


def test_the_step_lifts_a_stages_limit_at_most_once(tmp_path, monkeypatch):
    """The step's request lifts the runner's per-stage automatic limit like the owner's, so it
    makes one per campaign stage; a later unclaimed attempt of that stage is left for a person."""
    from tessera_control.store import canonical_digest

    world = _reconcilable(tmp_path, monkeypatch)
    body = {"reason": "an earlier automatic request", "dry_run": False}
    world.env.store.reconcile_unclaimed_attempts(
        world.human, world.campaign_id, world.key("earlier"), canonical_digest(body), body,
        automatic=True,
    )  # fmt: skip
    # As if that request had been for an earlier attempt of the same stage.
    world.env.execute(
        """UPDATE events SET payload_json=json_set(payload_json,'$.attempt_id','earlier')
        WHERE event_type=?""",
        REQUEST_EVENT,
    )
    for mode in ("dry-run", "on"):
        summary = _pass(world, mode=mode)
        assert summary["acted"] == summary["would_act"] == 0
    (action,) = _actions(world)
    assert (action["outcome"], action["reason"]) == (
        "record_only",
        act.STAGE_NEEDS_PERSON,
    )
    assert len(world.events(REQUEST_EVENT)) == 1
    # The owner's own command still accepts the attempt.
    _status, response = world.env.store.reconcile_unclaimed_attempts(
        world.human, world.campaign_id, world.key("owner"), canonical_digest(body), body
    )
    assert response["requested"] == [_first(world)["id"]]


@pytest.mark.parametrize("shape", ["create_post_refused", "receipt_provider_id"])
def test_a_claimed_create_is_refused_and_recorded_once(tmp_path, shape):
    receipt, route = REACHED_SALAD[shape]
    world = _unclaimed_world(tmp_path)
    _executing(world)
    _claim(world)
    _field_route(world, {**FIELD_RECEIPT, **receipt}, route)
    _outcome(world)
    world.tick(3)
    assert world.status() == "blocked"
    _scan(world)
    summary = _pass(world)
    assert summary["acted"] == 0 and summary["refused"] == 1
    (action,) = _actions(world)
    assert action["outcome"] == "refused" and "create_claimed" in action["reason"]
    assert not world.events(REQUEST_EVENT) and not world.events(RETRYABLE_RECONCILE_EVENT)
    _pass(world)
    assert len(_actions(world)) == 1  # recorded once per occurrence and reason
    assert _first(world)["status"] == "unknown" and _first(world)["settled_cents"] is None


def test_dry_run_records_would_act_and_changes_nothing(tmp_path, monkeypatch):
    world = _reconcilable(tmp_path, monkeypatch)
    summary = _pass(world, mode="dry-run")
    assert summary["would_act"] == 1 and summary["acted"] == 0
    (action,) = _actions(world)
    assert (action["outcome"], action["mode"]) == ("would_act", "dry-run")
    assert not world.events(REQUEST_EVENT)
    _pass(world, mode="dry-run")
    assert len(_actions(world)) == 1
    world.tick(3)
    assert world.status() == "blocked" and _first(world)["status"] == "unknown"


def test_a_campaign_actor_that_is_not_an_owner_never_acts(tmp_path, monkeypatch):
    world = _reconcilable(tmp_path, monkeypatch)
    monkeypatch.setattr(act, "campaign_actor", lambda connection, cid: world.worker["id"])
    summary = _pass(world)
    assert summary["acted"] == 0 and summary["refused"] == 1
    (action,) = _actions(world)
    assert action["reason"] == "actor_not_owner"
    assert not world.events(REQUEST_EVENT)


# -- retryable infrastructure at the guardian's bound ----------------------------------------------


@pytest.mark.parametrize("mode", ["on", "dry-run"])
def test_a_closed_frame_is_left_for_a_person_with_the_guardians_bound(tmp_path, mode):
    """ADR 0216 keeps ``reconcile-retryable`` a person's: the step never runs it (ADR 0295)."""
    world = _held_unknown(tmp_path, STOPPED)
    _scan(world)
    for _ in range(3):
        summary = _pass(world, mode=mode)
        assert summary["acted"] == 0 and summary["would_act"] == 0
    (action,) = _actions(world)
    assert (action["outcome"], action["reason"]) == ("record_only", "closed_frame_needs_a_person")
    assert (action["class"], action["command"]) == ("retryable_infra", "reconcile-retryable")
    assert action["settlement_cents"] == HOLD
    assert not world.events(RETRYABLE_RECONCILE_EVENT)
    assert _first(world)["status"] == "unknown" and _first(world)["settled_cents"] is None


@pytest.mark.parametrize("mode", ["frame_open", "unreachable", "escalation"])
def test_a_frame_the_command_would_refuse_is_recorded_not_settled(tmp_path, mode):
    final = dict(STOPPED, escalation_pending=True) if mode == "escalation" else STOPPED
    world = _held_unknown(tmp_path, final)
    if mode == "frame_open":
        world.guardian.verdict = "open"
    elif mode == "unreachable":
        world.guardian.unreachable = True
    _scan(world)
    summary = _pass(world)
    assert summary["acted"] == 0 and summary["refused"] == 1
    (action,) = _actions(world)
    assert action["outcome"] == "refused" and action["class"] is None
    assert not world.events(RETRYABLE_RECONCILE_EVENT)
    assert _first(world)["status"] == "unknown" and _first(world)["settled_cents"] is None
    # Once the guardian reads the frame closed, the next pass records that a person may now
    # settle it (a new reason, same finding); it still never runs the reconcile itself.
    if mode != "escalation":
        world.guardian.verdict = None
        world.guardian.unreachable = False
        assert _pass(world)["record_only"] == 1
        assert _actions(world)[-1]["reason"] == "closed_frame_needs_a_person"
        assert not world.events(RETRYABLE_RECONCILE_EVENT)


# -- record-only and the cap ----------------------------------------------------------------------


def _synthetic_finding(world, subject: str, attempt_id: str) -> str:
    stamp = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    fid = campaign_stuck.finding_id(world.campaign_id, "stale_execution_lease", subject)
    row = world.row("SELECT org_id, project_id FROM campaigns WHERE id=?", world.campaign_id)
    world.env.execute(
        """INSERT INTO campaign_stuck_findings (id, org_id, project_id, campaign_id, stage_key,
        code, subject, suggested_action, status, occurrences, first_seen_at, last_seen_at,
        evidence_json, receipt_sha256) VALUES (?,?,?,?,?,?,?,?,'open',1,?,?,?,?)""",
        fid, row["org_id"], row["project_id"], world.campaign_id, "g1", "stale_execution_lease",
        subject, campaign_stuck.CODES["stale_execution_lease"], stamp, stamp,
        json.dumps({"attempt_id": attempt_id, "lease_id": subject}), "0" * 64,
    )  # fmt: skip
    return fid


def test_a_lapsed_lease_on_a_live_attempt_is_left_for_a_person(tmp_path):
    from salad_campaign_fixture import SaladWorld

    world = SaladWorld(tmp_path)
    world.to_route_started()
    attempt = world.attempt()
    assert attempt["status"] != "unknown"
    _synthetic_finding(world, "lease-x", attempt["id"])
    summary = _pass(world)
    assert summary["acted"] == 0 and summary["record_only"] == 1
    (action,) = _actions(world)
    assert (action["outcome"], action["reason"]) == ("record_only", "attempt_not_unknown")
    _pass(world)
    assert len(_actions(world)) == 1


def test_the_per_pass_cap_bounds_actions(tmp_path, monkeypatch):
    world = _reconcilable(tmp_path, monkeypatch)
    attempt_id = _first(world)["id"]
    for n in range(3):
        _synthetic_finding(world, f"lease-{n}", attempt_id)
    summary = _pass(world, mode="dry-run", limit=1)
    assert summary["would_act"] == 1 and summary["capped"] == 3
    assert len(_actions(world)) == 1
    summary = _pass(world, mode="dry-run", limit=2)
    assert summary["would_act"] == 2 and summary["capped"] == 1


def test_a_command_refusal_is_recorded_once_and_frees_the_cap(tmp_path, monkeypatch):
    """The plan accepts but the store refuses: one record, no retry at that occurrence, and the
    refused finding does not starve the next one of the per-pass cap."""
    from tessera_control.store import Conflict

    world = _reconcilable(tmp_path, monkeypatch)
    first = _unknown_finding(world)
    _synthetic_finding(world, "lease-0", _first(world)["id"])
    real = type(world.env.store).reconcile_unclaimed_attempts
    calls = []

    def refusing(self, principal, campaign_id, key, digest, payload, **kw):
        calls.append(key)
        if key.startswith(f"stuck-act:{first['id']}:"):
            raise Conflict("The campaign moved; try again.")
        return real(self, principal, campaign_id, key, digest, payload, **kw)

    monkeypatch.setattr(type(world.env.store), "reconcile_unclaimed_attempts", refusing)
    assert _pass(world, limit=1) == {**dict.fromkeys(_pass(world, mode="off"), 0),
                                     "refused": 1, "capped": 1}  # fmt: skip
    for _ in range(3):
        summary = _pass(world, limit=1)
        assert summary["refused"] == 0 and summary["skipped"] == 1
    refused = [a for a in _actions(world) if a["outcome"] == "refused"]
    assert len(refused) == 1 and refused[0]["refused_by"] == "command"
    assert "moved" in refused[0]["reason"] and refused[0]["finding_id"] == first["id"]
    assert len([c for c in calls if c.startswith(f"stuck-act:{first['id']}:")]) == 1
    # The second finding got the cap place on the next pass and acted.
    assert len([a for a in _actions(world) if a["outcome"] == "acted"]) == 1
    assert len(world.events(REQUEST_EVENT)) == 1


def test_a_dry_run_preview_does_not_block_a_later_real_action(tmp_path, monkeypatch):
    world = _reconcilable(tmp_path, monkeypatch)
    assert _pass(world, mode="dry-run")["would_act"] == 1
    assert _pass(world, mode="dry-run")["would_act"] == 0
    summary = _pass(world, mode="on")
    assert summary["acted"] == 1
    assert [a["outcome"] for a in _actions(world)] == ["would_act", "acted"]
    assert len(world.events(REQUEST_EVENT)) == 1
    assert _pass(world, mode="on")["acted"] == 0


# -- visibility ----------------------------------------------------------------------------------


def test_status_shows_the_command_and_the_automatic_record(tmp_path, monkeypatch):
    world = _reconcilable(tmp_path, monkeypatch)
    _pass(world, mode="dry-run")
    scope = world.row("SELECT org_id, project_id FROM campaigns WHERE id=?", world.campaign_id)
    connection = sqlite3.connect(_db(world))
    connection.row_factory = sqlite3.Row
    try:
        findings = campaign_stuck.list_findings(connection, scope["org_id"], scope["project_id"])
        actions = act.last_actions(connection, scope["project_id"], findings)
    finally:
        connection.close()
    for finding in findings:
        if finding["id"] in actions:
            finding["last_action"] = actions[finding["id"]]
    (unknown,) = [f for f in findings if f["code"] == "attempt_outcome_unknown"]
    assert unknown["last_action"]["outcome"] == "would_act"
    view = build_view({"project_id": "p", "campaigns": [], "stuck": {"findings": findings}})
    text = render_text(view)
    assert "Command: tessera campaign reconcile-unclaimed-attempts" in text
    assert "the automatic step (dry run) would run reconcile-unclaimed-attempts" in text


def test_earlier_occurrences_never_crowd_out_current_records(tmp_path, monkeypatch):
    """The bounded action-record read counts only records at each finding's current occurrence:
    many records of another finding's earlier occurrence never hide this one's."""
    world = _reconcilable(tmp_path, monkeypatch)
    assert _pass(world, mode="dry-run")["would_act"] == 1
    other = _synthetic_finding(world, "lease-old", _first(world)["id"])
    connection = sqlite3.connect(_db(world))
    connection.row_factory = sqlite3.Row
    try:
        (row,) = connection.execute(
            "SELECT * FROM campaign_stuck_findings WHERE id=?", (other,)
        ).fetchall()
        earlier = {**dict(row), "occurrences": 1}
        plan_ = act._Plan(None, act.RECORD_ONLY, "earlier")
        for _ in range(act.MAX_ACTION_ROWS + 10):
            act._record(connection, earlier, None, "on", plan_, act.RECORD_ONLY, "x", {})
        connection.execute("UPDATE campaign_stuck_findings SET occurrences=2 WHERE id=?", (other,))
        connection.commit()
        findings = act._open_findings(connection)
        records = act._recorded(connection, findings)
    finally:
        connection.close()
    current = _unknown_finding(world)
    assert [p["outcome"] for p, _ in records[current["id"]]] == ["would_act"]
    assert records[other] == []
