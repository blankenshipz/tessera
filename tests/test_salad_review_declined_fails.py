"""v0.149.0: a review the delegation declines for a durable money cap fails the stage at 0."""

from __future__ import annotations

import pytest
from salad_campaign_fixture import salad_provider_reset, salad_stage  # noqa: F401
from test_campaign_salad_preapproval import PreWorld

from tessera_control import campaign_salad
from tessera_control.campaign_models import RetryPolicy, parse_spec_json
from tessera_control.interaction import InteractionStore


def _short(env):
    return [salad_stage(env, max_duration_seconds=600)]


def _short_two(env):
    return [salad_stage(env, max_duration_seconds=600, attempts=2)]


def _opt_in(env):
    stage = salad_stage(env, max_duration_seconds=600)
    stage["retry"]["wait_for_person_on_declined_review"] = True
    return [stage]


def _exhaust_total(world) -> None:
    """Earlier delegated attempts already consumed the pre-approval's whole total cap."""
    row = world.row("SELECT * FROM campaign_review_preapprovals")
    world.env.execute(
        "INSERT INTO campaign_review_preapproval_uses (id, preapproval_id, campaign_id, stage_key,"
        " kind, subject_id, attempt, review_digest, cents, intent_id, decision_class, created_at)"
        " VALUES ('u1', ?, ?, 'g1', 'plan', 'other', 9, ?, ?, NULL, 'campaign_delegated', 'now')",
        row["id"],
        row["campaign_id"],
        "2" * 64,
        row["max_total_cents"],
    )


def _declined_world(tmp_path, stages=_short) -> PreWorld:
    world = PreWorld(tmp_path, stages=stages, preapprove_reviews=True)
    world.start_pre()
    world.tick_until_phase("awaiting_lease")
    _exhaust_total(world)
    world.lease_and_package()
    return world


def _stage_status(world) -> str:
    return world.row("SELECT status FROM campaign_stages WHERE stage_key='g1'")["status"]


def test_total_cap_decline_fails_stage_promptly_with_plain_reason(tmp_path):
    world = _declined_world(tmp_path)
    world.tick_until(lambda: _stage_status(world) == "failed", limit=10)
    assert world.events("campaign.stage_awaiting_human") == []
    declined = world.events("campaign.preapproval_declined")
    assert "total_cap" in [d["reason"] for d in declined if d["kind"] == "plan"]
    (failed,) = world.events("campaign.stage_review_declined")
    assert failed["reason"] == "review_declined_by_delegation"
    assert failed["detail"].startswith(
        "plan and source-use review declined by the review delegation: total_cap."
    ) or failed["detail"].startswith("plan review declined by the review delegation: total_cap.")
    assert "Nothing was sent and no money is held" in failed["detail"]


def test_decline_releases_hold_at_zero_and_sends_nothing(tmp_path):
    world = _declined_world(tmp_path)
    world.tick_until(lambda: _stage_status(world) == "failed", limit=10)
    salad = world.salad()
    assert salad["route_id"] is None
    grant = world.row("SELECT * FROM execution_grants WHERE id=?", salad["grant_id"])
    assert grant["status"] == "reconciled"
    assert int(grant["settlement_cents"]) == 0
    attempt = world.row("SELECT * FROM campaign_stage_attempts WHERE id=?", salad["attempt_id"])
    assert attempt["failure_class"] == "review_declined_by_delegation"


def test_decline_does_not_spend_a_scientific_retry(tmp_path):
    world = _declined_world(tmp_path, stages=_short_two)
    world.tick_until(lambda: _stage_status(world) == "failed", limit=10)
    for _ in range(3):
        world.runner.tick()
    attempts = world.env.query("SELECT * FROM campaign_stage_attempts WHERE stage_key='g1'")
    assert len(attempts) == 1  # no retry meets the same decline
    assert _stage_status(world) == "failed"


def test_transient_decline_reason_keeps_waiting(tmp_path):
    # digest_mismatch (and any code not a pure money cap) still waits for a person.
    world = PreWorld(tmp_path, stages=_short, preapprove_reviews=True)
    world.start_pre(mutate=lambda e: e.update(plan_digest="1" * 64))
    world.to_leased()
    world.tick_until(lambda: world.events("campaign.stage_awaiting_human") != [])
    assert world.phase() == "awaiting_review"
    assert world.events("campaign.stage_review_declined") == []
    assert _stage_status(world) != "failed"


@pytest.mark.parametrize(
    ("reason", "durable"),
    [
        ("total_cap", True),
        ("attempt_cap", True),
        ("review_cap_exceeded", False),  # stage-level: no pre-approval, person path
        ("digest_mismatch", False),
        ("preapproval_expired", False),
        ("evaluation_error", False),
        ("program_budget_unavailable", False),
        ("total_cap,evaluation_error", False),
        ("something_new", False),
        ("", False),
    ],
)
def test_only_money_cap_codes_are_durable(reason, durable):
    assert campaign_salad.money_cap_decline(reason) is durable


def test_person_approved_review_is_not_failed(tmp_path):
    world = _declined_world(tmp_path, stages=_opt_in)
    world.tick_until(lambda: world.events("campaign.stage_awaiting_human") != [])
    salad = world.salad()
    for decision_id in (salad["plan_decision_id"], salad["source_decision_id"]):
        row = world.row("SELECT status, revision FROM decision_requests WHERE id=?", decision_id)
        if row["status"] == "pending":
            InteractionStore(world.env.plain).resolve_decision(
                world.human,
                world.key(f"resolve-{decision_id}"),
                decision_id,
                row["revision"],
                "approve",
                "human reviewed",
            )
    world.tick_until_phase("route_started")
    assert world.events("campaign.stage_review_declined") == []


def test_opt_in_keeps_the_person_wait(tmp_path):
    world = _declined_world(tmp_path, stages=_opt_in)
    world.tick_until(lambda: world.events("campaign.stage_awaiting_human") != [])
    assert world.phase() == "awaiting_review"
    assert world.events("campaign.stage_review_declined") == []
    assert _stage_status(world) != "failed"


def test_opt_in_false_is_not_dumped_and_keeps_digest(tmp_path):
    assert "wait_for_person_on_declined_review" not in RetryPolicy().model_dump()
    assert RetryPolicy(wait_for_person_on_declined_review=False).model_dump() == (
        RetryPolicy().model_dump()
    )
    assert RetryPolicy(wait_for_person_on_declined_review=True).model_dump()[
        "wait_for_person_on_declined_review"
    ]
    world = PreWorld(tmp_path, stages=_short, preapprove_reviews=True)
    submitted = world.env.submit(spec=world.spec)
    stored = world.row("SELECT spec_json FROM campaigns WHERE id=?", submitted["id"])
    assert "wait_for_person_on_declined_review" not in stored["spec_json"]
    parse_spec_json(stored["spec_json"])


def test_grant_not_released_at_zero_falls_through_to_ordinary_abandon(tmp_path, monkeypatch):
    # S4: when the unwind finishes but the grant is not reconciled at exactly 0, the
    # declined-review path does not explain it; the attempt still gets an end state through
    # ``_abandon``'s ordinary handling instead of being left unset every pass.
    world = _declined_world(tmp_path)
    original_unwind = campaign_salad.SaladStageDriver.unwind
    state = {"used": False}

    def unwind(self, ctx, key, attempt):
        done = original_unwind(self, ctx, key, attempt)
        if done and not state["used"]:
            state["used"] = True
            runner = self.runner
            real = runner._observe

            def observe_once(attempt_row):
                monkeypatch.setattr(runner, "_observe", real)
                seen = dict(real(attempt_row))
                seen["grant"] = {**dict(seen["grant"]), "settlement_cents": 7}
                return seen

            monkeypatch.setattr(runner, "_observe", observe_once)
        return done

    monkeypatch.setattr(campaign_salad.SaladStageDriver, "unwind", unwind)
    salad_id = world.salad()["attempt_id"]
    world.tick_until(
        lambda: world.row("SELECT status FROM campaign_stage_attempts WHERE id=?", salad_id)[
            "status"
        ].startswith("failed"),
        limit=10,
    )
    assert state["used"]
    attempt = world.row("SELECT * FROM campaign_stage_attempts WHERE id=?", salad_id)
    assert attempt["status"] == "failed_transient"
    assert attempt["failure_class"] == "t1_salad_unclaimed"
    assert attempt["failure_detail"] == "review_declined_by_delegation"
    assert world.events("campaign.stage_review_declined") == []
