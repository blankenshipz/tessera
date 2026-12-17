"""ADR 0044 amendment (2026-12-16): a prior plan use counts 0 against ``max_total_cents`` only
when its attempt is terminal and settled exactly 0 on a basis that proves nothing was spent.

Every other case (no attempt row, not final, held, provisional, non-zero, a zero on another
basis) keeps the full approved cents. No cap is raised: the campaign cap still binds."""

from __future__ import annotations

import pytest
from salad_campaign_fixture import salad_provider_reset, salad_stage  # noqa: F401
from test_campaign_salad_preapproval import PreWorld

from tessera_control import campaign_preapproval as pre
from tessera_control.campaign_receipts import build_receipt

HOLD = 20  # the fixture stage's max_exposure_cents


def _opt_in(env):
    stage = salad_stage(env, max_duration_seconds=600)
    stage["retry"]["wait_for_person_on_declined_review"] = True
    return [stage]


def _prior_use(world, attempt: int, cents: int = HOLD) -> None:
    row = world.row("SELECT * FROM campaign_review_preapprovals")
    world.env.execute(
        "INSERT INTO campaign_review_preapproval_uses (id, preapproval_id, campaign_id, stage_key,"
        " kind, subject_id, attempt, review_digest, cents, intent_id, decision_class, created_at)"
        " VALUES (?, ?, ?, 'g1', 'plan', ?, ?, ?, ?, NULL, 'campaign_delegated', 'now')",
        f"u{attempt}",
        row["id"],
        row["campaign_id"],
        f"other-{attempt}",
        attempt,
        "2" * 64,
        cents,
    )


def _prior_attempt(world, attempt: int, status: str, settled, basis) -> None:
    world.env.execute(
        "INSERT INTO campaign_stage_attempts (id, campaign_id, stage_key, attempt, status,"
        " hold_cents, settled_cents, settlement_basis, revision, created_at, updated_at)"
        " VALUES (?, ?, 'g1', ?, ?, ?, ?, ?, 1, 'now', 'now')",
        f"campaign_attempt_prior{attempt}",
        world.campaign_id,
        attempt,
        status,
        HOLD,
        settled,
        basis,
    )


def _waiting(tmp_path, prior_attempts=(5,)) -> PreWorld:
    """The total equals one hold; earlier plan uses fill it, so the live attempt's plan review
    is declined and (opted in) waits for a person with its decision still pending."""
    world = PreWorld(tmp_path, stages=_opt_in, preapprove_reviews=True)
    world.start_pre(max_attempt_cents=HOLD, max_total_cents=HOLD)
    world.tick_until_phase("awaiting_lease")
    for number in prior_attempts:
        _prior_use(world, number)
    world.lease_and_package()
    world.tick_until(lambda: world.events("campaign.stage_awaiting_human") != [])
    declined = world.events("campaign.preapproval_declined")
    assert "total_cap" in [d["reason"] for d in declined if d["kind"] == "plan"]
    return world


def _evaluate(world) -> pre.Verdict:
    row = world.row("SELECT * FROM campaign_review_preapprovals")
    salad = world.salad()
    assert (
        world.row("SELECT status FROM decision_requests WHERE id=?", salad["plan_decision_id"])[
            "status"
        ]
        == "pending"
    )
    with world.env.store.runner_connection() as connection:
        return pre.evaluate(
            connection,
            campaign_id=row["campaign_id"],
            approval_id=row["approval_id"],
            stage_key="g1",
            kind="plan",
            subject_id=salad["plan_decision_id"],
        )


def test_no_attempt_row_counts_in_full(tmp_path):
    world = _waiting(tmp_path)
    assert _evaluate(world).reason == "total_cap"


@pytest.mark.parametrize("basis", ["unclaimed_zero", "local_zero"])
def test_a_prior_attempt_settled_zero_on_a_zero_only_basis_is_released(tmp_path, basis):
    world = _waiting(tmp_path)
    _prior_attempt(world, 5, "failed_transient", 0, basis)
    verdict = _evaluate(world)
    assert verdict.reason is None
    assert verdict.cents == HOLD
    with world.env.store.runner_connection() as connection:
        row = connection.execute("SELECT id FROM campaign_review_preapprovals").fetchone()
        assert pre.plan_cents_counted(connection, row["id"]) == (0, HOLD)


@pytest.mark.parametrize(
    ("status", "settled", "basis"),
    [
        ("failed_transient", HOLD, "provider_billed"),  # charged
        ("failed_transient", 1, "human_charge"),  # any non-zero settlement
        ("running", None, None),  # still held
        ("unknown", None, None),  # terminal but never settled
        ("failed_transient", 0, "guardian_bounded_hold"),  # provisional, not final
        ("failed_transient", 0, "human_reconcile"),  # a zero on a non-proof basis
        ("failed_transient", 0, "provider_billed"),
        ("granted", 0, "unclaimed_zero"),  # not terminal
        ("failed_transient", None, "unclaimed_zero"),  # no settled amount
        # A non-zero amount on a zero-only basis (a late charge before the relabel, or a row
        # written outside apply_late_charge) still counts: the amount, not the label, decides.
        ("failed_transient", 5, "unclaimed_zero"),
    ],
)
def test_every_other_prior_attempt_counts_in_full(tmp_path, status, settled, basis):
    world = _waiting(tmp_path)
    _prior_attempt(world, 5, status, settled, basis)
    assert _evaluate(world).reason == "total_cap"


def test_two_zero_settled_attempts_then_a_charged_one_declines_the_next(tmp_path):
    world = _waiting(tmp_path, prior_attempts=(2, 3, 4))
    _prior_attempt(world, 2, "failed_transient", 0, "unclaimed_zero")
    _prior_attempt(world, 3, "cancelled", 0, "local_zero")
    _prior_attempt(world, 4, "failed_permanent", HOLD, "provider_billed")
    assert _evaluate(world).reason == "total_cap"
    with world.env.store.runner_connection() as connection:
        row = connection.execute("SELECT id FROM campaign_review_preapprovals").fetchone()
        assert pre.plan_cents_counted(connection, row["id"]) == (HOLD, 2 * HOLD)


def test_two_zero_settled_attempts_alone_leave_room_for_the_next(tmp_path):
    world = _waiting(tmp_path, prior_attempts=(2, 3))
    _prior_attempt(world, 2, "failed_transient", 0, "unclaimed_zero")
    _prior_attempt(world, 3, "cancelled", 0, "local_zero")
    assert _evaluate(world).reason is None


def test_the_receipt_shows_the_released_amount(tmp_path):
    world = _waiting(tmp_path, prior_attempts=(4, 5))
    _prior_attempt(world, 4, "failed_transient", 0, "unclaimed_zero")
    _prior_attempt(world, 5, "failed_transient", HOLD, "provider_billed")
    with world.env.store.runner_connection() as connection:
        campaign = connection.execute("SELECT * FROM campaigns").fetchone()
        receipt, _ = build_receipt(connection, campaign, "running")
    [entry] = receipt["preapprovals"]
    assert entry["released_cents"] == HOLD
    by_attempt = {r["attempt"]: r for r in entry["resolutions"] if r["kind"] == "plan"}
    assert by_attempt[4]["released_cents"] == HOLD and by_attempt[4]["cents"] == HOLD
    assert "released_cents" not in by_attempt[5]


def test_a_receipt_without_a_release_keeps_its_shape(tmp_path):
    world = _waiting(tmp_path)
    with world.env.store.runner_connection() as connection:
        campaign = connection.execute("SELECT * FROM campaigns").fetchone()
        receipt, _ = build_receipt(connection, campaign, "running")
    [entry] = receipt["preapprovals"]
    assert "released_cents" not in entry
    assert all("released_cents" not in r for r in entry["resolutions"])
    assert all(
        set(r) == {"kind", "subject_id", "attempt", "review_digest", "cents", "decision_class"}
        for r in entry["resolutions"]
    )


def test_the_campaign_cap_still_refuses_a_retry_a_release_would_admit(tmp_path):
    """The release only changes the pre-approval sum; the hold is still refused when the
    campaign's held plus settled money plus the new hold exceeds its cap."""
    world = PreWorld(tmp_path, preapprove_reviews=True, stages=_opt_in)
    world.start_pre(max_attempt_cents=HOLD, max_total_cents=HOLD)
    _prior_use(world, 5)
    _prior_attempt(world, 5, "failed_transient", 0, "unclaimed_zero")
    cap = world.row("SELECT budget_cap_cents FROM campaigns WHERE id=?", world.campaign_id)[
        "budget_cap_cents"
    ]
    world.env.execute(
        "UPDATE campaigns SET settled_cents=? WHERE id=?", cap - HOLD + 1, world.campaign_id
    )
    world.tick_until(
        lambda: world.env.query(
            "SELECT 1 FROM campaign_stage_attempts WHERE campaign_id=? AND status='refused_budget'",
            world.campaign_id,
        )
        != [],
        limit=10,
    )
    with world.env.store.runner_connection() as connection:
        row = connection.execute("SELECT id FROM campaign_review_preapprovals").fetchone()
        assert pre.plan_cents_counted(connection, row["id"]) == (0, HOLD)


def test_the_final_attempt_set_matches_the_runner_terminal_set():
    """``_FINAL_ATTEMPT`` mirrors ``campaign_runner.TERMINAL_ATTEMPT`` (a direct import would
    be circular); a status added to one must be added to the other."""
    from tessera_control import campaign_runner

    assert pre._FINAL_ATTEMPT == campaign_runner.TERMINAL_ATTEMPT
