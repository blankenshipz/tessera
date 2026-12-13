"""ADR 0302: a bare approval is refused while the approver holds a covering review delegation,
``no_review_delegation`` states a deliberate manual review, and a stage waiting for a source
assessment before any attempt exists is listed as awaited.

Synthetic fixtures only: the real stores and runner, a test-driven executor; no provider call.
"""

from __future__ import annotations

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_campaign_cli import owner_header  # noqa: F401
from test_campaign_cli_review_delegation import _approve
from test_deferred_launch_preclear import RULE
from test_owner_bound_review_delegation import Direct

from tessera_control.campaign_models import ApproveCampaign, approve_payload
from tessera_control.store import Conflict


@pytest.fixture
def world(tmp_path):
    return Direct(tmp_path)


def _not_named(world: Direct, submitted: dict, **extra) -> str:
    with pytest.raises(Conflict) as caught:
        world.try_approve(submitted, **extra)
    assert world.counts(submitted["id"]) == (0, 0, 0)
    assert world.row("SELECT status FROM campaigns WHERE id=?", submitted["id"])["status"] == (
        "submitted"
    )
    return str(caught.value)


def test_bare_approval_with_a_covering_delegation_is_refused_naming_it(world):
    first = world.delegate()
    second = world.delegate()
    message = _not_named(world, world.submit())
    assert message.startswith("review_delegation_not_named:")
    assert first["id"] in message and second["id"] in message
    assert "--review-delegation-id" in message and "--no-review-delegation" in message


def test_no_review_delegation_approves_for_a_manual_review(world):
    world.delegate()
    world.approve_direct(no_review_delegation=True)
    assert world.status() == "running"
    assert world.events("campaign.review_delegation_bound") == []
    (approved,) = world.events("campaign.approved")
    assert "review_delegation_id" not in approved


def test_naming_the_delegation_still_binds_it(world):
    delegation = world.delegate()
    world.approve_direct(review_delegation_id=delegation["id"])
    (bound,) = world.events("campaign.review_delegation_bound")
    assert bound["delegation_id"] == delegation["id"]


def test_naming_both_is_refused(world):
    delegation = world.delegate()
    submitted = world.submit()
    with pytest.raises(Conflict, match="review_delegation_refused:.*no_review_delegation"):
        world.try_approve(
            submitted, review_delegation_id=delegation["id"], no_review_delegation=True
        )
    assert world.counts(submitted["id"]) == (0, 0, 0)


@pytest.mark.parametrize("case", ["none", "revoked", "no_review_rule", "rule_does_not_cover"])
def test_bare_approval_without_a_covering_delegation_is_unchanged(world, case):
    if case == "revoked":
        world.revoke(world.delegate())
    elif case == "no_review_rule":
        world.delegate(review_rule=None)
    elif case == "rule_does_not_cover":
        world.delegate(review_rule={**RULE, "max_duration_seconds": 60})
    world.approve_direct()
    assert world.status() == "running"
    assert world.events("campaign.review_delegation_bound") == []


def test_another_humans_delegation_does_not_refuse(world):
    from datetime import UTC, datetime, timedelta

    from tessera_control.store import canonical_digest

    other = world.env.human("second-owner")
    body = {
        "terms": {
            "budget_ceiling_cents": 100,
            "per_run_cap_cents": 50,
            "allowed_providers": ["salad"],
            "review_rule": RULE,
        },
        "expires_at": (datetime.now(UTC) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    status, _ = world.delegations.create_approval_delegation(
        other, world.env.project["id"], world.key("deleg"), canonical_digest(body), body
    )
    assert status == 201
    world.approve_direct()
    assert world.status() == "running"


def test_the_recorded_payload_omits_a_false_flag():
    body = ApproveCampaign(expected_revision=1, expected_spec_digest="a" * 64)
    assert approve_payload(body) == {"expected_revision": 1, "expected_spec_digest": "a" * 64}
    flagged = ApproveCampaign(
        expected_revision=1, expected_spec_digest="a" * 64, no_review_delegation=True
    )
    assert approve_payload(flagged)["no_review_delegation"] is True
    with pytest.raises(ValueError):
        ApproveCampaign(
            expected_revision=1, expected_spec_digest="a" * 64, no_review_delegation="yes"
        )


def test_cli_flag_sends_no_review_delegation(capsys, owner_header):  # noqa: F811
    body = _approve(capsys, owner_header, "--no-review-delegation")
    assert body["no_review_delegation"] is True
    assert "review_delegation_id" not in body


def test_a_source_assessment_wait_is_listed_before_any_attempt(world):
    world.approve_direct()
    world.start()
    world.tick_until(
        lambda: (
            world.row("SELECT source_id FROM campaign_salad_stages WHERE source_id IS NOT NULL")
            is not None
        )
    )
    world.tick(2)
    assert world.env.query("SELECT 1 FROM campaign_stage_attempts") == []
    source_id = world.row("SELECT source_id FROM campaign_salad_stages")["source_id"]
    assert world.pending() == [
        {
            "kind": "source_assessment",
            "stage_key": "g1",
            "awaiting": "a person's assessment of the stage's study source",
            "source_id": source_id,
        }
    ]
    world.assess_source()
    assert world.pending() == []
