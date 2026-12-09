"""The owner's audited ``rejudge-late-outputs`` command (completion-output-on-time-v1).

Rows stored ``late=1`` because the run's own completion stop fenced its grant before upload are
re-judged on the owner's call only: one ``artifact.late_rejudged`` event per changed operation and
one ``campaign.late_outputs_rejudged`` audit event; no grant, lease, stage, attempt or settlement
row changes. The scenario follows production order (cancel, confirmed stop, upload, exit).
"""

from __future__ import annotations

import argparse
import json

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_completion_cancel_success import driver_cancel, human_grant_cancel
from test_normal_completion_outputs_not_late import CLEAN_FINAL

from tessera_control.store import Forbidden, canonical_digest

REASON = "stored late before the on-time rule"
TABLES = (
    "campaigns",
    "campaign_stages",
    "campaign_stage_attempts",
    "campaign_salad_attempts",
    "execution_grants",
    "execution_leases",
    "external_operations",
)


def late_world(world: SaladWorld, monkeypatch, *, before=None) -> None:
    """Production order with the automatic rule disabled: the outputs stay stored late."""
    world.to_route_started()
    row = world.salad()
    world.env.store.mark_salad_executing(world.worker, row["attempt_id"], world.key("executing"))
    world.claim("create")
    world.claim("start")
    if before is not None:
        before(world)
    driver_cancel(world)
    world.terminate_route()
    manifest = world.upload_manifest(placed=True)
    world.observe_exit()
    content = b'{"score": 1}'
    import hashlib

    receipt = {
        "schema": "tessera.salad.live-check.v1",
        "status": "passed",
        "reason": "verified_journey",
        "stop_confirmed": True,
        "cancel_recorded": True,
        "cancel_cause": {
            "class": "execution_complete",
            "exception": None,
            "guardian_refusal": None,
        },
        "outputs": [
            {
                "name": "output.json",
                "sha256": hashlib.sha256(content).hexdigest(),
                "bytes": len(content),
            }
        ],
    }
    assert late_flags(world) == ([1], [1]), "the upload after the fence is stored late"
    with monkeypatch.context() as patch:
        patch.setattr(
            "tessera_control.completion_output_lateness.rejudge_operation", lambda *a, **k: {}
        )
        world.env.store.record_salad_outcome(
            world.worker,
            row["attempt_id"],
            world.key("outcome"),
            dict(
                route_id=row["route_id"],
                live_receipt=receipt,
                manifest_id=manifest["id"],
                provider_id="provider-group-1",
                estimated_exposure={"estimated_exposure_cents": 7},
                guardian_final=CLEAN_FINAL,
            ),
        )
        world.tick(3)
    assert late_flags(world) == ([1], [1])


def late_flags(world: SaladWorld) -> tuple[list[int], list[int]]:
    artifacts = [r["late"] for r in world.env.query("SELECT late FROM artifacts ORDER BY id")]
    manifests = [r["late"] for r in world.env.query("SELECT late FROM artifact_manifests")]
    return artifacts, manifests


def snapshot(world: SaladWorld) -> dict:
    return {
        table: [tuple(r) for r in world.env.query(f"SELECT * FROM {table} ORDER BY 1")]
        for table in TABLES
    }


def call(world: SaladWorld, key: str = "k1", principal=None, **over):
    body = {"reason": REASON, "dry_run": False, **over}
    return world.env.store.rejudge_late_outputs(
        principal or world.human, world.campaign_id, key, canonical_digest(body), body
    )


def dry(world: SaladWorld, principal=None):
    return world.env.store.list_late_outputs(principal or world.human, world.campaign_id)


def test_dry_run_reports_would_rejudge_and_changes_nothing(tmp_path, monkeypatch):
    world = SaladWorld(tmp_path)
    late_world(world, monkeypatch)
    before = snapshot(world)
    events = len(world.env.query("SELECT 1 FROM events"))
    for report in (dry(world), call(world, dry_run=True)[1]):
        assert report["dry_run"] is True and report["campaign_id"] == world.campaign_id
        assert (report["late_rows"], report["would_rejudge_rows"]) == (2, 2)
        (entry,) = report["attempts"]
        assert entry["verdict"] == "would_rejudge" and entry["refusal"] is None
        assert entry["operation_id"] == world.salad()["operation_id"]
        assert entry["manifest_late"] is True
        assert [
            (a["relative_path"], a["late"], a["would_be_late"]) for a in entry["artifacts"]
        ] == [("output.json", True, False)]
    assert late_flags(world) == ([1], [1])
    assert world.events("artifact.late_rejudged") == []
    assert world.events("campaign.late_outputs_rejudged") == []
    assert len(world.env.query("SELECT 1 FROM events")) == events
    assert snapshot(world) == before


def test_real_call_clears_only_the_late_flags_and_is_audited(tmp_path, monkeypatch):
    world = SaladWorld(tmp_path)
    late_world(world, monkeypatch)
    before = snapshot(world)
    attempts = len(world.env.query("SELECT 1 FROM campaign_stage_attempts"))
    status, response = call(world)
    assert status == 200 and response["dry_run"] is False and response["rejudged"] == 1
    (entry,) = response["attempts"]
    assert entry["verdict"] == "rejudged" and len(entry["rejudged"]) == 1
    assert entry["manifest_late_cleared"] is True
    assert late_flags(world) == ([0], [0])
    (rejudged,) = world.events("artifact.late_rejudged")
    assert rejudged["cause"] == "operator" and rejudged["rule"] == "completion-output-on-time-v1"
    assert rejudged["reason"] == REASON and rejudged["artifact_ids"] == entry["rejudged"]
    (audit,) = world.events("campaign.late_outputs_rejudged")
    assert audit["campaign_id"] == world.campaign_id and audit["reason"] == REASON
    assert audit["attempts"][0]["rejudged"] == entry["rejudged"]
    assert snapshot(world) == before
    assert len(world.env.query("SELECT 1 FROM campaign_stage_attempts")) == attempts


def test_second_call_is_a_noop_and_a_replay_returns_the_same_response(tmp_path, monkeypatch):
    world = SaladWorld(tmp_path)
    late_world(world, monkeypatch)
    first = call(world, "k1")
    assert call(world, "k1") == first
    assert len(world.events("artifact.late_rejudged")) == 1
    status, second = call(world, "k2")
    assert status == 200 and second["rejudged"] == 0
    assert second["attempts"][0]["verdict"] == "on_time"
    assert len(world.events("artifact.late_rejudged")) == 1
    assert len(world.events("campaign.late_outputs_rejudged")) == 2  # every real call is audited
    assert late_flags(world) == ([0], [0])
    assert dry(world)["late_rows"] == 0


def test_an_operator_grant_cancel_before_the_driver_is_refused(tmp_path, monkeypatch):
    world = SaladWorld(tmp_path)
    late_world(world, monkeypatch, before=human_grant_cancel)
    (entry,) = dry(world)["attempts"]
    assert (entry["verdict"], entry["refusal"]) == ("refused", "cancel_not_driver_completion")
    status, response = call(world)
    assert status == 200 and response["rejudged"] == 0
    assert response["attempts"][0]["refusal"] == "cancel_not_driver_completion"
    assert late_flags(world) == ([1], [1])
    assert world.events("artifact.late_rejudged") == []
    assert len(world.events("campaign.late_outputs_rejudged")) == 1


def test_only_the_owner_credential_may_rejudge(tmp_path, monkeypatch):
    world = SaladWorld(tmp_path)
    late_world(world, monkeypatch)
    with pytest.raises(Forbidden):
        call(world, "k-worker", principal=world.worker)
    with pytest.raises(Forbidden):
        dry(world, principal=world.worker)
    assert late_flags(world) == ([1], [1])
    assert world.events("campaign.late_outputs_rejudged") == []


def test_cli_dry_run_reads_and_a_real_call_posts_one_keyed_request_per_campaign(capsys):
    from tessera_control.cli import parser

    argv = ["campaign", "rejudge-late-outputs", "--owner-header", "owner.json"]
    parsed = parser().parse_args([*argv, "--campaign-id", "campaign_a", "--dry-run"])
    assert parsed.campaign_action == "rejudge-late-outputs" and parsed.dry_run is True
    parsed = parser().parse_args(
        [*argv, "--campaign-id", "campaign_a", "--campaign-id", "campaign_b", "--reason", "r"]
    )
    assert parsed.campaign_id == ["campaign_a", "campaign_b"] and parsed.dry_run is False
    from tessera_control.cli import _reconcile_completion_cancels

    calls = []

    def transport(method, path, body, key):
        calls.append((method, path, body, key))
        return 200, {"ok": True}

    arguments = argparse.Namespace(campaign_id=["campaign_a"], reason="r", dry_run=True)
    kwargs = dict(
        listing="/late-outputs", action="/rejudge-late-outputs", prefix="rejudge-late-outputs-"
    )
    assert _reconcile_completion_cancels(arguments, transport, None, **kwargs) == 0
    assert [c[:2] for c in calls] == [("GET", "/campaigns/campaign_a/late-outputs")]
    calls.clear()
    arguments.dry_run = False
    assert _reconcile_completion_cancels(arguments, transport, "k", **kwargs) == 0
    assert calls == [
        (
            "POST",
            "/campaigns/campaign_a/rejudge-late-outputs",
            {"reason": "r", "dry_run": False},
            "k-campaign_a",
        )
    ]
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["results"]


def test_cli_dispatch_routes_the_verb_through_run_campaign(tmp_path, capsys):
    from tessera_control.cli import parser, run_campaign

    header = tmp_path / "owner.json"
    header.write_text("Authorization: Bearer x\n", encoding="utf-8")
    header.chmod(0o600)
    calls = []

    class Fake:
        def __init__(self, origin, owner):
            pass

        def __call__(self, method, path, body, key):
            calls.append((method, path, body, key))
            return 200, {}

    base = ["campaign", "rejudge-late-outputs", "--owner-header", str(header)]
    base += ["--campaign-id", "campaign_a"]
    assert run_campaign(parser().parse_args([*base, "--dry-run"]), Fake) == 0
    assert (
        run_campaign(parser().parse_args([*base, "--reason", "r", "--idempotency-key", "k"]), Fake)
        == 0
    )
    assert calls[0][:2] == ("GET", "/campaigns/campaign_a/late-outputs")
    assert calls[1][:3] == (
        "POST",
        "/campaigns/campaign_a/rejudge-late-outputs",
        {"reason": "r", "dry_run": False},
    )
