"""An attempt recorded before the move markers existed settles on the guardian's own evidence.

The recorded final was closed by the safety service's provider-confirmed reconcile, but carries
no ``retained_before_move`` and the attempt no move class (it was recorded by an older release).
Control's own read of the guardian record confirms the frame closed; the estimate is finite and
within the hold, so it settles at the rounded-up estimate (at least 1 cent), provisional
(``guardian_bounded_hold``), with no person recording a charge. With no usable estimate (none
recorded, or an unknown rate) the same closed final settles at once at the whole hold, never at
the estimate (ADR 0294 §5), once the route's termination is confirmed. An estimate above the
hold, an operator's attested reconcile, an orphan or a frame not confirmed closed still wait for
a charge, a human charge already posted is never doubled, and replaying changes nothing.

Fakes only (the Salad campaign world and its guardian reader); no network.
"""

from __future__ import annotations

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_salad_runtime_settle_classify import (
    RECONCILED,
    _attempts,
    _retained_world,
    _settled_at_the_hold,
    _waits_until_termination_is_confirmed,
)

from tessera_control.campaign_models import SALAD_NOT_PASSED_CLASSES
from tessera_control.salad_guardian import RECONCILE_OPERATOR


def _settled(world):
    world.tick_until(lambda: world.attempt()["settled_cents"] is not None)
    row = world.row("SELECT * FROM campaign_stage_attempts WHERE attempt=1")
    return row["settled_cents"], row["settlement_basis"]


def test_a_legacy_provider_closed_attempt_settles_at_the_estimate_without_a_charge(tmp_path):
    world = _retained_world(tmp_path, RECONCILED)
    assert _settled(world) == (4, "guardian_bounded_hold")
    assert world.events("campaign.late_charge") == []
    # The basis is on the attempt's receipt entry, provisional until a charge confirms it.
    world.tick(3)
    assert _settled(world) == (4, "guardian_bounded_hold")  # idempotent
    # Only the settlement changes: the attempt keeps its outcome class (a workload verdict, not
    # an infrastructure move), so there is no retry and no output is accepted.
    world.tick_until(lambda: world.attempt()["status"] not in ("resolved", "running"))
    attempts = _attempts(world)
    assert len(attempts) == 1
    first = attempts[0]
    assert (
        first["status"] == "failed_permanent" and first["failure_class"] in SALAD_NOT_PASSED_CLASSES
    )
    assert first["manifest_id"] is None
    assert world.env.query("SELECT * FROM campaign_stage_io WHERE direction='output'") == []


def test_a_zero_estimate_settles_at_one_cent(tmp_path):
    world = _retained_world(tmp_path, dict(RECONCILED, estimated_exposure_cents="0"))
    assert _settled(world) == (1, "guardian_bounded_hold")


@pytest.mark.parametrize(
    "change",
    [
        dict(estimated_exposure_cents="9999"),  # above the hold
        dict(reason=RECONCILE_OPERATOR),  # an operator's attestation never qualifies
        dict(orphan=True),
    ],
)
def test_a_final_that_does_not_bound_the_cost_waits_for_a_charge(tmp_path, change):
    world = _retained_world(tmp_path, dict(RECONCILED, **change))
    world.tick_until_phase("awaiting_charge")
    world.tick(3)
    assert world.phase() == "awaiting_charge"
    assert world.attempt()["settled_cents"] is None


@pytest.mark.parametrize(
    "change",
    [dict(estimated_exposure_cents=None), dict(rate_unknown=True)],
    ids=["no_estimate", "rate_unknown"],
)
def test_a_closed_final_without_a_usable_estimate_settles_at_the_hold(tmp_path, change):
    world = _retained_world(tmp_path, dict(RECONCILED, **change))
    _settled_at_the_hold(world)
    # Only the settlement changes: the same outcome class, no retry, no accepted output.
    world.tick_until(lambda: world.status() == "failed")
    (first,) = _attempts(world)
    assert (
        first["status"] == "failed_permanent" and first["failure_class"] in SALAD_NOT_PASSED_CLASSES
    )
    assert first["manifest_id"] is None
    assert world.env.query("SELECT * FROM campaign_stage_io WHERE direction='output'") == []
    world.tick(3)
    _settled_at_the_hold(world)  # idempotent


def test_a_closed_final_with_unconfirmed_termination_waits(tmp_path):
    world = _retained_world(tmp_path, dict(RECONCILED, estimated_exposure_cents=None))
    _waits_until_termination_is_confirmed(world)


def test_a_frame_not_confirmed_closed_waits_for_a_charge(tmp_path):
    world = _retained_world(tmp_path, RECONCILED)
    world.guardian.verdict = "open"
    world.tick_until_phase("awaiting_charge")
    world.tick(3)
    assert world.phase() == "awaiting_charge" and world.attempt()["settled_cents"] is None


def test_a_human_charge_already_posted_is_never_doubled(tmp_path):
    world = _retained_world(tmp_path, RECONCILED)
    world.guardian.verdict = "open"  # not yet confirmed closed: the attempt waits
    world.tick_until_phase("awaiting_charge")
    world.record_charge(2)
    world.guardian.verdict = "stopped"
    world.tick_until(lambda: world.attempt()["settled_cents"] is not None)
    row = world.row("SELECT * FROM campaign_stage_attempts WHERE attempt=1")
    assert (row["settled_cents"], row["settlement_basis"]) == (2, "human_charge")
    world.tick(3)
    total = world.env.query(
        "SELECT COALESCE(SUM(amount_cents),0) AS n FROM experiment_budget_entries "
        "WHERE category='compute'"
    )[0]["n"]
    assert total == 2
