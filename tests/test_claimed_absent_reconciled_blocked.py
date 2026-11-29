"""ADR 0233: a claimed create the guardian reads ``absent``, reconciled as retryable at 0, settles
on the next pass of its blocked campaign as ``infra_reconciled_retryable`` and the stage returns
to ``preparing``; a provider resource recorded after the reconcile keeps the wait.

Fakes only (the Salad campaign world, its guardian reader and executor doubles; no network)."""

from __future__ import annotations

from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_absent_reconcile_control_evidence import _record_state
from test_cancelled_reconciled_unknown_settle import _first, _reconcile_absent, _unknown

from tessera_control.campaign_infra_retry import INFRA_RECONCILED_RETRYABLE


def _stage(world):
    return world.row(
        "SELECT status FROM campaign_stages WHERE campaign_id=? AND stage_key='g1'",
        world.campaign_id,
    )["status"]


def test_the_next_blocked_pass_settles_zero_and_the_stage_prepares_again(tmp_path):
    world = _unknown(tmp_path)
    assert world.status() == "blocked" and _stage(world) == "blocked_unknown"
    assert _reconcile_absent(world)[1]["settlement_cents"] == 0
    world.tick()
    first = _first(world)
    assert (first["status"], first["failure_class"]) == (
        "failed_transient",
        INFRA_RECONCILED_RETRYABLE,
    )
    assert (first["settled_cents"], first["settlement_basis"]) == (0, "human_reconcile")
    (retried,) = world.events("campaign.attempt_reconciled_retryable")
    assert retried["retried"] is True and retried["settlement_cents"] == 0
    assert world.status() == "running"
    assert _stage(world) not in ("blocked_unknown", "failed")


def test_a_provider_id_recorded_after_the_reconcile_keeps_the_wait(tmp_path):
    world = _unknown(tmp_path)
    _reconcile_absent(world)
    _record_state(world, provider_id="provider-group-1")
    world.tick(2)
    first = _first(world)
    assert first["status"] == "unknown" and first["settled_cents"] is None
    assert world.events("campaign.attempt_reconciled_retryable") == []
