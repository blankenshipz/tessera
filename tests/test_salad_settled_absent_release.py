"""ADR 0294: a cancelled run's unknown attempt whose guardian reads the frame absent, whose stored
guardian final is closed but shows accrued cost (the Nov 28 s29 shape), is reconciled at its hold
only after two provider reads (some time apart) show the container group absent. Every other
doubt still refuses with ``absent_accrual_unproven`` or a closed ADR 0294 code."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_salad_limbo_exits import (
    ATTESTED,
    HOLD,
    STOPPED,
    _first,
    _held_unknown,
    _reconcile_retryable,
)

from tessera_control.campaign_infra_retry import (
    INFRA_RECONCILED_RETRYABLE,
    RETRYABLE_RECONCILE_EVENT,
)
from tessera_control.campaign_reconciled_unknown import SETTLED_EVENT
from tessera_control.campaign_slot_reclaim import SLOT_FREED_EVENT
from tessera_control.salad_retryable_reconcile import REFUSALS, SaladRetryableReconcileStore
from tessera_control.salad_settled_absent import (
    GROUP_STATE_EVENT,
    PROVIDER_ABSENT_MIN_GAP_SECONDS,
    SETTLED_ABSENT_BASIS,
    prior_absent_read,
)
from tessera_control.store import Conflict, _connect, canonical_digest

# The s29 final: stopped, clean, 3.2 cents accrued (within the hold).
SETTLED = dict(STOPPED, estimated_exposure_cents="3.2", actual_billed_cost_cents=None)
# The same accrual closed only by an operator's attested reconcile (not the guardian's own close).
ATTESTED_ACCRUED = dict(ATTESTED, allocation_uncertain=False)


def _world(tmp_path, final=SETTLED, *, cancel=True, outcome="absent"):
    world = _held_unknown(tmp_path, final)
    world.guardian.verdict = "absent"
    replies = {"outcome": outcome}

    def group_state(reservation):
        if replies["outcome"] == "error":
            return {"outcome": "unavailable", "code": None}
        return {
            "outcome": "answered",
            "reply": {"outcome": replies["outcome"], "read_at": "now", "provider_reads": 2},
        }

    world.guardian.group_state = group_state
    world.replies = replies
    if cancel:
        world.cancel()
        world.tick_until(lambda: world.status() == "cancelled")
    return world


def _prior_read(world, *, age: int = PROVIDER_ABSENT_MIN_GAP_SECONDS + 60, outcome="absent"):
    attempt = _first(world)
    org = world.row("SELECT org_id FROM campaigns WHERE id=?", attempt["campaign_id"])["org_id"]
    at = (datetime.now(UTC) - timedelta(seconds=age)).isoformat()
    connection = _connect(SaladRetryableReconcileStore(world.env.state).database_path)
    try:
        connection.execute(
            """INSERT INTO operator_audit_events (org_id,project_id,event_type,decision,
            actor_principal_id,created_at,payload_json) VALUES (?,?,?,?,?,?,?)""",
            (
                org,
                None,
                GROUP_STATE_EVENT,
                "allowed",
                world.human["id"],
                at,
                json.dumps({"attempt_id": attempt["id"], "outcome": outcome}),
            ),
        )
        connection.commit()
    finally:
        connection.close()


def _held_slot(world) -> bool:
    from tessera_control.campaign_provider_salad import UNKNOWN_ROUTE_SQL

    return bool(world.row(UNKNOWN_ROUTE_SQL.replace("SELECT", "SELECT 1 AS x,", 1) + " LIMIT 1"))


def test_the_s29_shape_is_refused_without_an_earlier_provider_read(tmp_path):
    world = _world(tmp_path)
    with pytest.raises(Conflict) as refused:
        _reconcile_retryable(world)
    assert str(refused.value) == REFUSALS["provider_absence_unrepeated"]
    assert world.events(RETRYABLE_RECONCILE_EVENT) == []


def test_the_s29_shape_dry_runs_then_settles_at_the_hold_and_frees_the_slot(tmp_path):
    world = _world(tmp_path)
    _prior_read(world)
    grant = world.row("SELECT * FROM execution_grants WHERE id=?", _first(world)["grant_id"])
    status, preview = _reconcile_retryable(
        world, {"expected_revision": grant["revision"], "dry_run": True}
    )
    assert status == 200 and preview["would_reconcile"] is True
    assert preview["settlement_cents"] == HOLD
    assert preview["settlement_basis"] == SETTLED_ABSENT_BASIS
    assert world.events(RETRYABLE_RECONCILE_EVENT) == []
    assert (
        world.row("SELECT status FROM execution_grants WHERE id=?", grant["id"])["status"]
        != "reconciled"
    )

    payload = {"expected_revision": grant["revision"]}
    status, body = SaladRetryableReconcileStore(world.env.state).reconcile_retryable(
        world.human, grant["id"], world.key("retryable-real"), canonical_digest(payload), payload
    )
    assert status == 200 and body["settlement_cents"] == HOLD
    assert HOLD >= 4  # never below the guardian's final (3.2 cents, rounded up)
    (event,) = world.events(RETRYABLE_RECONCILE_EVENT)
    assert event["settlement_basis"] == SETTLED_ABSENT_BASIS
    assert event["provider_absence"]["outcome"] == "absent"
    assert event["guardian_final_estimate_cents"] == "3.2"
    assert not _held_slot(world)


@pytest.mark.parametrize(
    "final",
    [
        pytest.param(dict(SETTLED, escalation_pending=True), id="escalation"),
        pytest.param(dict(SETTLED, orphan=True), id="orphan"),
        pytest.param(dict(SETTLED, estimated_exposure_cents="100000"), id="above_hold"),
        pytest.param(dict(SETTLED, actual_billed_cost_cents=100000), id="billed_above_hold"),
        pytest.param(dict(SETTLED, retained_before_move=True), id="output_retained"),
    ],
)
def test_an_unsettled_final_refuses(tmp_path, final):
    world = _world(tmp_path, final)
    _prior_read(world)
    with pytest.raises(Conflict):
        _reconcile_retryable(world)
    assert world.events(RETRYABLE_RECONCILE_EVENT) == []
    assert _held_slot(world)


def test_a_live_campaign_keeps_the_old_refusal(tmp_path):
    world = _world(tmp_path, cancel=False)
    _prior_read(world)
    with pytest.raises(Conflict) as refused:
        _reconcile_retryable(world)
    # the old refusal stands (this fixture records a provider id: ADR 0233's refusal)
    assert str(refused.value) == REFUSALS["create_acknowledged"]


@pytest.mark.parametrize("outcome", ["error", "exists", "stopped", "unreadable"])
def test_a_fresh_provider_read_other_than_absent_refuses(tmp_path, outcome):
    world = _world(tmp_path, outcome=outcome)
    _prior_read(world)
    with pytest.raises(Conflict) as refused:
        _reconcile_retryable(world)
    assert str(refused.value) == REFUSALS["provider_absence_unconfirmed"]


@pytest.mark.parametrize("prior", ["too_recent", "not_absent"])
def test_the_earlier_read_must_be_absent_and_old_enough(tmp_path, prior):
    world = _world(tmp_path)
    if prior == "too_recent":
        _prior_read(world, age=5)
    else:
        _prior_read(world, outcome="exists")
    with pytest.raises(Conflict) as refused:
        _reconcile_retryable(world)
    assert str(refused.value) == REFUSALS["provider_absence_unrepeated"]


def test_an_earlier_read_of_another_attempt_does_not_count(tmp_path):
    world = _world(tmp_path)
    _prior_read(world)
    connection = _connect(SaladRetryableReconcileStore(world.env.state).database_path)
    try:
        attempt = _first(world)
        org = world.row("SELECT org_id FROM campaigns WHERE id=?", attempt["campaign_id"])
        now = datetime.now(UTC)
        assert prior_absent_read(connection, org["org_id"], attempt["id"], now) is not None
        assert prior_absent_read(connection, org["org_id"], "another-attempt", now) is None
    finally:
        connection.close()


def test_other_campaigns_held_slot_words_come_from_the_reason_table(tmp_path):
    from tessera_control.campaign_limits import _salad_layers
    from tessera_control.campaign_salad_slots import _REASON_WORDS

    world = _world(tmp_path)
    attempt = _first(world)
    project = world.row("SELECT project_id FROM campaigns WHERE id=?", attempt["campaign_id"])
    connection = _connect(SaladRetryableReconcileStore(world.env.state).database_path)
    try:
        view = _salad_layers(
            connection, project["project_id"], now=datetime.now(UTC), campaign_id="someone-else"
        )
    finally:
        connection.close()
    (holder,) = view["in_flight"]["held_slot_holders"]
    assert "attempt_id" not in holder and "campaign_id" not in holder
    assert holder["explanation"] == (
        "slot held by another campaign of this project: "
        + _REASON_WORDS[holder["reason"]]
        + "; GET /projects/{project_id}/salad-slots names it"
    )


def test_the_held_slot_is_explained_in_plain_words(tmp_path):
    from tessera_control.campaign_salad_slots import _held, _Reader, describe_holders

    world = _world(tmp_path)
    connection = _connect(SaladRetryableReconcileStore(world.env.state).database_path)
    try:
        held = _held(_Reader(connection), None)
        (holder,) = [h for h in describe_holders(connection, held, now=datetime.now(UTC))]
    finally:
        connection.close()
    assert holder["reason"] == "unknown_unreconciled"
    assert holder["campaign_status"] == "cancelled" and holder["age_seconds"] >= 0
    text = holder["explanation"]
    assert text.startswith(f"slot held by cancelled run {holder['campaign_id']}")
    assert "salad-group-state" in text and "reconcile-retryable" in text and "--dry-run" in text


def _reconcile(world):
    grant = world.row("SELECT * FROM execution_grants WHERE id=?", _first(world)["grant_id"])
    payload = {"expected_revision": grant["revision"]}
    return SaladRetryableReconcileStore(world.env.state).reconcile_retryable(
        world.human, grant["id"], world.key("retryable-real"), canonical_digest(payload), payload
    )


def test_the_unknown_attempt_sweep_settles_the_reconciled_attempt(tmp_path):
    """ADR 0233's sweep takes the settled-absent reconcile to a terminal, settled attempt: the
    hold is spent (never released at 0), the campaign hold is freed and the event names the
    settled-absent basis."""
    world = _world(tmp_path)
    _prior_read(world)
    held = world.row("SELECT held_cents FROM campaigns WHERE id=?", world.campaign_id)
    assert held["held_cents"] == HOLD
    assert _reconcile(world)[1]["settlement_cents"] == HOLD
    world.tick()
    attempt = _first(world)
    assert (attempt["status"], attempt["failure_class"]) == (
        "failed_permanent",
        INFRA_RECONCILED_RETRYABLE,
    )
    assert (attempt["settled_cents"], attempt["settlement_basis"]) == (HOLD, "human_reconcile")
    campaign = world.row("SELECT * FROM campaigns WHERE id=?", world.campaign_id)
    assert campaign["status"] == "cancelled" and campaign["held_cents"] == 0
    (settled,) = world.events(SETTLED_EVENT)
    assert settled["attempt_id"] == attempt["id"] and settled["settlement_cents"] == HOLD
    assert settled["reconcile_basis"] == SETTLED_ABSENT_BASIS
    assert settled["hold_released_cents"] == HOLD and settled["retryable"] is True
    freed = [e for e in world.events(SLOT_FREED_EVENT) if e["reason"] == "grant_reconciled"]
    assert len(freed) == 1 and not _held_slot(world)
    world.tick(2)
    assert len(world.events(SETTLED_EVENT)) == 1


def test_an_acknowledged_create_needs_the_guardians_own_close(tmp_path):
    """Control's records show a provider resource (``create_acknowledged``): an operator's
    attested reconcile of an accrued frame is not the guardian's bound, so it still refuses."""
    world = _world(tmp_path, ATTESTED_ACCRUED)
    _prior_read(world)
    with pytest.raises(Conflict) as refused:
        _reconcile(world)
    assert str(refused.value) == REFUSALS["guardian_frame_not_closed"]
    assert world.events(RETRYABLE_RECONCILE_EVENT) == [] and _held_slot(world)
