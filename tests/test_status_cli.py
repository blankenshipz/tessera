"""ADR 0295: `tessera status` is a read-only, plain-words view over existing routes."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime

from tessera_control import status_cli
from tessera_control.cli import parser

NOW = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)

PHANTOM = "campaign_0cff3d82"
LIVE = "campaign_live"
WAITING = "campaign_wait"


def _routes(
    *,
    health_status=200,
    slots=True,
    holder_extra=None,
    waiting_pending=None,
    holds=None,
    stuck=None,
):
    holders = [
        {"attempt_id": "a1", "campaign_id": LIVE, "stage_key": "train", "reason": "live_route"},
        {
            "attempt_id": "a2",
            "campaign_id": PHANTOM,
            "stage_key": "ft-settransformer-s29",
            "reason": "unknown_unreconciled",
            **(holder_extra or {}),
        },
    ]
    salad = {"held_slots": 3, "free_slots": 0, "binding_limit": "control_width"}
    return {
        "/projects/p1/campaigns?offset=0&limit=200": (
            200,
            {
                "campaigns": [
                    {"id": LIVE, "status": "running", "updated_at": "2026-12-12T15:50:00Z"},
                    {"id": WAITING, "status": "running", "updated_at": "2026-12-12T15:00:00Z"},
                    {"id": "campaign_done", "status": "succeeded"},
                ]
            },
        ),
        "/projects/p1/salad-slots": (
            200,
            {
                "project_id": "p1",
                "providers": [
                    {
                        "held": holders,
                        "held_elsewhere": {"live_route": 1},
                        "limits": {"control_width": 3},
                        "free_slots": 0,
                        "binding_limit": "control_width",
                        "defer_reason": None,
                    }
                ],
            },
        )
        if slots
        else (404, None),
        f"/campaigns/{PHANTOM}": (
            200,
            {"id": PHANTOM, "status": "cancelled", "updated_at": "2026-11-28T16:00:00Z"},
        ),
        f"/campaigns/{LIVE}/report?detail=false": (
            200,
            {
                "campaign": {
                    "name": "deep-sets s103",
                    "cost": {"cap_cents": 2500, "spent_cents": 120, "held_cents": 296},
                },
                "stages": [
                    {"state": "succeeded", "attempts": 1},
                    {"state": "in_progress", "attempts": 2, "retried_because": "an earlier..."},
                    {"state": "failed", "attempts": 1},
                ],
            },
        ),
        f"/campaigns/{LIVE}/concurrency-limits": (200, {"in_flight": {"salad": salad}}),
        f"/campaigns/{WAITING}/report?detail=false": (
            200,
            {
                "campaign": {"name": "xgboost rerun", "cost": {"cap_cents": 1854}},
                "stages": [{"state": "not_started", "attempts": 0}],
            },
        ),
        f"/campaigns/{WAITING}/concurrency-limits": (200, {"in_flight": {"salad": salad}}),
        f"/campaigns/{WAITING}": (
            200,
            {"id": WAITING, "status": "running", "pending_human_approval": waiting_pending or []},
        ),
        f"/campaigns/{WAITING}/stage-status": (
            200,
            {"stages": [{"stage_key": "g1", "operator_holds": holds or []}]},
        ),
        "/projects/p1/campaign-stuck?status=open": (
            200,
            {
                "findings": stuck
                or [
                    {
                        "id": "f1",
                        "campaign_id": WAITING,
                        "code": "no_progress",
                        "state": "open",
                        "first_seen_at": "2026-12-12T14:45:00Z",
                    }
                ]
            },
        ),
        "/operator/health": (health_status, {"status": "ok", "alerts": []}),
    }


class FakeTransport:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, path, body=None, key=None):
        self.calls.append((method, path, body, key))
        assert method == "GET" and body is None and key is None
        status, payload = self.routes.get(path, (404, None))
        return status, (payload if 200 <= status < 300 else None)


def _view(**kwargs):
    transport = FakeTransport(_routes(**kwargs))
    return status_cli.build_view(status_cli.gather(transport, "p1"), NOW), transport


def test_status_reads_only_and_skips_terminal_campaign_reports():
    _, transport = _view()
    assert all(call[0] == "GET" for call in transport.calls)
    paths = [call[1] for call in transport.calls]
    assert not any("campaign_done" in p for p in paths)
    # The phantom holder's terminal campaign is read for its status, not its report.
    assert f"/campaigns/{PHANTOM}" in paths
    assert f"/campaigns/{PHANTOM}/report?detail=false" not in paths


def test_campaign_lines_say_running_or_waiting_and_what_unblocks():
    view, _ = _view()
    by_name = {c["name"]: c for c in view["campaigns"]}
    assert set(by_name) == {"deep-sets s103", "xgboost rerun"}
    live = by_name["deep-sets s103"]
    assert live["state"] == "running"
    assert live["losses"] == {"failed_stages": 1, "retried_attempts": 1}
    waiting = by_name["xgboost rerun"]
    assert waiting["state"] == "waiting"
    assert "no free cloud slot" in waiting["line"]
    assert "Unblocks when: a held cloud slot is freed" in waiting["line"]
    assert view["spend"] == {
        "spent_cents": 120,
        "held_cents": 296,
        "cap_cents": 4354,
        "complete": False,
    }


def test_phantom_slot_line_names_campaign_stage_age_and_next_step():
    view, _ = _view()
    slots = view["slots"]
    assert slots["held"] == 3 and slots["width"] == 3 and slots["free"] == 0
    phantom = next(h for h in slots["holders"] if h["campaign_id"] == PHANTOM)
    assert phantom["campaign_status"] == "cancelled"
    assert phantom["age_seconds"] == 14 * 86400
    line = phantom["line"]
    assert "unconfirmed run of campaign campaign_0cff3d82 (cancelled)" in line
    assert "stage ft-settransformer-s29" in line
    assert "14 days" in line
    assert "takes 1 of 3 slots" in line
    assert "Next step: a person reconciles that run" in line


def test_holder_age_from_another_lane_is_preferred():
    view, _ = _view(holder_extra={"age_seconds": 7200, "next_step": "reconcile grant g1"})
    phantom = next(h for h in view["slots"]["holders"] if h["campaign_id"] == PHANTOM)
    assert phantom["age_seconds"] == 7200
    assert "held for 2 h" in phantom["line"]
    assert phantom["line"].endswith("Next step: reconcile grant g1")


def test_stuck_findings_and_missing_reads_are_plain_words():
    view, _ = _view(health_status=403, slots=False)
    assert view["slots"] is None
    [finding] = view["stuck"]
    assert finding["line"].startswith("xgboost rerun has not changed for a long time")
    assert "seen for 1 h 15 min" in finding["line"]
    assert "platform health needs the owner credential; skipped" in view["notices"]
    assert "could not read cloud slots (404)" in view["notices"]
    text = status_cli.render_text(view)
    assert "Stuck (1):" in text
    assert "no_progress" not in text and "unknown_unreconciled" not in text


def test_render_text_has_no_internal_codes():
    view, _ = _view()
    text = status_cli.render_text(view)
    for code in ("live_route", "unknown_unreconciled", "in_progress", "control_width"):
        assert code not in text, code
    assert "Cloud slots: 3 held of 3, 0 free" in text
    assert "1 held by other projects (running)" in text


def test_human_duration():
    assert status_cli.human_duration(45) == "45 s"
    assert status_cli.human_duration(720) == "12 min"
    assert status_cli.human_duration(3 * 3600 + 300) == "3 h 5 min"
    assert status_cli.human_duration(86400) == "1 day"
    assert status_cli.human_duration(None) is None


def test_watch_prints_only_on_change():
    views = [
        {"as_of": "t1", "campaigns": [{"line": "a", "last_change_seconds": 1}]},
        {"as_of": "t2", "campaigns": [{"line": "a", "last_change_seconds": 61}]},
        {"as_of": "t3", "campaigns": [{"line": "b", "last_change_seconds": 1}]},
    ]
    out, sleeps = [], []
    status_cli.watch(
        iter(views).__next__,
        out.append,
        interval=60,
        as_json=True,
        sleep=sleeps.append,
        iterations=3,
    )
    assert [json.loads(o)["as_of"] for o in out] == ["t1", "t3"]
    assert sleeps == [60, 60]


def test_cli_wires_status_and_json(tmp_path, capsys):
    header = tmp_path / "owner.header"
    header.write_text("Authorization: Bearer test-token\n", encoding="utf-8")
    header.chmod(0o600)
    arguments = parser().parse_args(
        ["status", "--project-id", "p1", "--owner-header", str(header), "--json"]
    )
    assert isinstance(arguments, argparse.Namespace) and arguments.command == "status"
    routes = _routes()
    code = status_cli.run_status(arguments, lambda origin, auth: FakeTransport(routes))
    assert code == 0
    body = json.loads(capsys.readouterr().out)
    assert body["schema"] == "tessera.status.v1"
    assert len(body["slots"]["holders"]) == 2


def test_watch_refuses_short_interval(tmp_path):
    header = tmp_path / "owner.header"
    header.write_text("Authorization: Bearer test-token\n", encoding="utf-8")
    header.chmod(0o600)
    arguments = parser().parse_args(
        ["status", "--project-id", "p1", "--owner-header", str(header), "--watch", "5"]
    )
    assert status_cli.run_status(arguments, lambda o, a: FakeTransport(_routes())) == 2


def test_a_stage_waiting_for_a_source_assessment_says_so():
    """ADR 0302: the wait comes before any attempt exists; status names it, not "the next pass"."""
    item = {
        "kind": "source_assessment",
        "stage_key": "g1",
        "awaiting": "a person's assessment of the stage's study source",
        "source_id": "source_1",
    }
    view, transport = _view(waiting_pending=[item])
    paths = [call[1] for call in transport.calls]
    # Read only for the running campaign with no stage in progress.
    assert f"/campaigns/{WAITING}" in paths and f"/campaigns/{LIVE}" not in paths
    waiting = {c["name"]: c for c in view["campaigns"]}["xgboost rerun"]
    assert waiting["state"] == "waiting for source review"
    assert "stage g1 needs a person to assess its study source" in waiting["line"]
    assert "next pass" not in waiting["line"]
    text = status_cli.render_text(view)
    assert "waiting for source review" in text and "source_assessment" not in text


def test_an_unreadable_campaign_view_keeps_the_old_wording():
    routes = _routes()
    routes.pop(f"/campaigns/{WAITING}")
    transport = FakeTransport(routes)
    view = status_cli.build_view(status_cli.gather(transport, "p1"), NOW)
    waiting = {c["name"]: c for c in view["campaigns"]}["xgboost rerun"]
    assert waiting["state"] == "waiting"
    assert "could not read campaign (404)" in view["notices"]


def test_a_stage_held_on_a_changed_operator_config_says_so_and_for_how_long():
    """ADR 0304 addendum: not "the next pass decides" but the file to apply and the wait."""
    hold = {
        "kind": "operator_config_stale",
        "since": "2026-12-12T15:18:00Z",
        "age_seconds": 42 * 60,
        "files": ["/srv/tessera/operator.toml"],
    }
    stuck = [
        {
            "id": "f2",
            "campaign_id": WAITING,
            "stage_key": "g1",
            "code": "no_progress",
            "state": "open",
            "first_seen_at": "2026-12-12T15:48:00Z",
            "evidence": {"operator_hold": "operator_config_stale", "held_seconds": 1860},
        }
    ]
    view, transport = _view(holds=[hold], stuck=stuck)
    paths = [call[1] for call in transport.calls]
    assert f"/campaigns/{WAITING}/stage-status" in paths
    assert f"/campaigns/{LIVE}/stage-status" not in paths  # a stage is running there
    waiting = {c["name"]: c for c in view["campaigns"]}["xgboost rerun"]
    assert waiting["state"] == (
        "waiting on operator config (restart control to apply the changed file: "
        "/srv/tessera/operator.toml)"
    )
    assert waiting["hold"] == {
        "kind": "operator_config_stale",
        "stage_key": "g1",
        "waited_seconds": 42 * 60,
        "since": "2026-12-12T15:18:00Z",
    }
    assert "stage g1 has waited 42 min" in waiting["line"]
    assert "next pass" not in waiting["line"]
    (finding,) = view["stuck"]
    assert "held on a changed operator config" in finding["line"]
    assert "restart control to apply the changed file" in finding["line"]
    assert "check cloud capacity" not in finding["line"]


def test_a_stage_held_on_a_credential_version_says_so_with_labels_only():
    hold = {
        "kind": "credential_version_mismatch",
        "since": "2026-12-12T13:00:00Z",
        "age_seconds": 3 * 3600,
        "pinned_version": 1,
        "version": 2,
    }
    view, _ = _view(holds=[hold])
    waiting = {c["name"]: c for c in view["campaigns"]}["xgboost rerun"]
    assert waiting["state"].startswith("waiting on credential version (")
    assert "pins version 1, the enrolled version is 2" in waiting["state"]
    assert "stage g1 has waited 3 h" in waiting["line"]
    assert "credential_version and restarts control" in waiting["unblocks"]


def test_no_open_hold_keeps_the_old_wording():
    view, _ = _view()
    waiting = {c["name"]: c for c in view["campaigns"]}["xgboost rerun"]
    assert waiting["hold"] is None and not waiting["state"].startswith("waiting on")
